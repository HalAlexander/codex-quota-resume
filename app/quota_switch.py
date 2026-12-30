"""Opt-in Windows desktop quota recovery for locally owned Codex chats."""

import argparse
import ctypes
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import verification as live_trial
import local_logins
from release_info import VERSION, default_home, default_state
from codex_rpc import AccountNotActive, Unavailable, account_key, active_identity, connect, position, quota_failure, require_identity
from events import DesktopRollouts, SOURCES, project_matches
from recovery import (confirm_started, confirmed_reset, create_observations, database, dispatch,
                      observe_terminal, queue_items, register, update_before_send, update_observation, writer_lock)


READ_METHODS = {"thread/read", "thread/turns/list", "thread/items/list", "thread/queue/list",
                "config/read", "account/read", "account/rateLimits/read"}
NS = 1_000_000_000
WAIT = 60
LOGIN_FALLBACK = 15 * 60
LOOP = 5
RECEIPT_WINDOW = 24 * 60 * 60
BACKFILL_WINDOW = 24 * 60 * 60
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IN_ACTIVATION = """(p.ended_at>=? OR EXISTS (
    SELECT 1 FROM switch_backfill b WHERE b.activation=?
    AND b.thread_id=p.thread_id AND b.turn_id=p.turn_id
))"""
LOG = logging.getLogger("quota_switch")


class DesktopReads:
    def __init__(self, rpc):
        self.rpc = rpc

    def request(self, method, params=None):
        if method not in READ_METHODS:
            raise ValueError("The watcher only reads Codex through App Server")
        response = self.rpc.request(method, params)
        if method == "thread/read" and response["thread"].get("threadSource") not in SOURCES:
            raise Unavailable("Codex has not confirmed an eligible desktop chat")
        return response


def cutoff(activation):
    # The log timestamps are whole seconds. Skip the second in which it was
    # enabled unless the failure's timestamp is certainly after the click.
    return (activation + NS - 1) // NS


def init(db):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    create_observations(db)
    db.execute("""CREATE TABLE IF NOT EXISTS switch_settings (
        id INTEGER PRIMARY KEY CHECK (id=1), activation INTEGER NOT NULL,
        heartbeat INTEGER NOT NULL, pid INTEGER NOT NULL, desktop_open INTEGER NOT NULL
    )""")
    db.execute("INSERT OR IGNORE INTO switch_settings VALUES (1, 0, 0, 0, 0)")
    db.execute("CREATE TABLE IF NOT EXISTS monitor_scope (id INTEGER PRIMARY KEY CHECK (id=1), project TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS switch_backfill (
        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, activation INTEGER NOT NULL,
        PRIMARY KEY (thread_id, turn_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS approved_handoffs (
        thread_id TEXT PRIMARY KEY, input_sha256 TEXT NOT NULL, activation INTEGER NOT NULL,
        issued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, matched_turn TEXT
    )""")
    local_logins.init(db)
    live_trial.init(db)
    db.commit()


def control(db):
    return db.execute("SELECT * FROM switch_settings WHERE id=1").fetchone()


def selected_project(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='monitor_scope'").fetchone():
        return None
    choice = db.execute("SELECT project FROM monitor_scope WHERE id=1").fetchone()
    return choice[0] if choice else None


def set_project(db, project, timestamp):
    if project is not None:
        path = Path(project).expanduser().resolve(strict=True)
        if not path.is_dir():
            raise ValueError("请选择现有项目文件夹")
        project = str(path)
    db.execute("BEGIN IMMEDIATE")
    old = selected_project(db)
    if old == project or (old and project and project_matches(old, project)):
        db.rollback()
        return
    db.execute("INSERT OR REPLACE INTO monitor_scope VALUES (1, ?)", (project,))
    if control(db)["activation"]:
        db.execute("UPDATE switch_settings SET activation=? WHERE id=1", (timestamp,))
    db.execute("UPDATE desktop_jobs SET state='cancelled',last_reason='scope_changed' WHERE state='pending'")
    db.commit()


def toggle(db, timestamp, desired=None):
    db.execute("BEGIN IMMEDIATE")
    previous = control(db)["activation"]
    if desired is not None and bool(previous) == desired:
        db.rollback()
        return previous
    activation = 0 if previous else timestamp
    db.execute("UPDATE switch_settings SET activation=? WHERE id=1", (activation,))
    db.execute("""UPDATE desktop_jobs SET state='cancelled', last_reason='switch_toggled'
                  WHERE state='pending'""")
    db.commit()
    if activation:
        live_trial.arm(db, cutoff(activation))
    return activation


def eligible_for_backfill(db, activation):
    return {tuple(r) for r in db.execute("""SELECT thread_id, expected_turn FROM desktop_jobs
        UNION SELECT thread_id, turn_id FROM project_turns WHERE decision='superseded' OR login_binding='unconfirmed'
        UNION SELECT thread_id, turn_id FROM switch_backfill WHERE activation=?""", (activation,))}


def approve_handoff(db, thread, digest, now):
    thread = str(uuid.UUID(thread))
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Supply the SHA-256 of the exact authorized handoff text")
    db.execute("BEGIN IMMEDIATE")
    activation = control(db)["activation"]
    if not activation:
        db.rollback()
        raise ValueError("Enable monitoring before authorizing a handoff")
    prior = db.execute("SELECT input_sha256,matched_turn FROM approved_handoffs WHERE thread_id=? AND activation=? AND expires_at>=?",
                       (thread, activation, now)).fetchone()
    if prior and prior["input_sha256"] == digest:
        db.rollback()
        return
    if prior and not prior["matched_turn"]:
        db.rollback()
        raise ValueError("This chat already has an active handoff authorization")
    db.execute("INSERT OR REPLACE INTO approved_handoffs VALUES (?,?,?,?,?,NULL)",
               (thread, digest, activation, now, now + 600))
    db.commit()


def accept_handoff_turn(db, turn, activation):
    result = db.execute("""UPDATE approved_handoffs SET matched_turn=?
        WHERE thread_id=? AND input_sha256=? AND activation=? AND issued_at<=? AND expires_at>=?
          AND (matched_turn IS NULL OR matched_turn=?)""",
        (turn.turn_id, turn.thread_id, turn.handoff_digest, activation, turn.started_at, turn.started_at, turn.turn_id))
    db.commit()
    return bool(result.rowcount)


def find_backfill(home, db, now):
    since = now - BACKFILL_WINDOW
    source = DesktopRollouts(home / "sessions", since, selected_project(db))
    failures = [(local_logins.attribute(db, turn, ended, turn.completed_ns), ended)
                for turn, ended, outcome in source.scan() if outcome == "quota_failure" and since <= ended <= now]
    latest = {}
    for session in source.sessions.values():
        if session and session.head and (session.thread_id not in latest or session.head > latest[session.thread_id].head):
            latest[session.thread_id] = session
    excluded = eligible_for_backfill(db, control(db)["activation"])
    for turn, ended in sorted(failures, key=lambda item: item[1], reverse=True):
        head = latest.get(turn.thread_id)
        if turn.owner_user_key and head and head.head[1] == turn.turn_id and (turn.thread_id, turn.turn_id) not in excluded:
            return turn, ended, title_for_chat(home, turn.thread_id, head.cwd)
    return None


def title_for_chat(home, thread_id, cwd):
    title = None
    try:
        with (home / "session_index.jsonl").open(encoding="utf-8") as index:
            for line in index:
                if thread_id in line:
                    record = json.loads(line)
                    if record.get("id") == thread_id and record.get("thread_name"):
                        title = record["thread_name"]
    except (OSError, ValueError):
        pass
    return title or Path(cwd).name or thread_id


def request_backfill(db, turn, ended, timestamp):
    now = timestamp // NS
    if not turn.owner_user_key or not now - BACKFILL_WINDOW <= ended <= now:
        return False
    db.execute("BEGIN IMMEDIATE")
    active = control(db)["activation"]
    began = turn.started_ns or turn.started_at * NS
    if turn.login_binding in local_logins.SHARED_BINDINGS and not local_logins.pair_covers(
            db, (turn.account, turn.owner_user_key), began):
        db.rollback()
        return False
    if (not project_matches(turn.cwd, selected_project(db)) or
            (turn.thread_id, turn.turn_id) in eligible_for_backfill(db, active)):
        db.rollback()
        return False
    activation = active or timestamp
    db.execute("UPDATE switch_settings SET activation=? WHERE id=1", (activation,))
    db.execute("""INSERT OR IGNORE INTO project_turns
        (thread_id, turn_id, account_key, started_at, ended_at, outcome, owner_user_key, login_binding, observed_start_ns)
        VALUES (?, ?, ?, ?, ?, 'quota_failure', ?, ?, ?)""",
        (turn.thread_id, turn.turn_id, turn.account, turn.started_at, ended, turn.owner_user_key, turn.login_binding, began))
    db.execute("""INSERT INTO switch_backfill VALUES (?, ?, ?)
        ON CONFLICT(thread_id, turn_id) DO UPDATE SET activation=excluded.activation""",
        (turn.thread_id, turn.turn_id, activation))
    db.commit()
    return True


def schedule(db, rpc, candidate, activation, now):
    existing = db.execute("""SELECT id FROM desktop_jobs WHERE thread_id=? AND expected_turn=?""",
                          (candidate["thread_id"], candidate["turn_id"])).fetchone()
    if existing:
        update_observation(db, candidate, "registered", job_id=existing["id"])
        return
    require_identity(rpc, candidate["account_key"], candidate["owner_user_key"])
    thread, turn = position(rpc, candidate["thread_id"])
    if turn["id"] != candidate["turn_id"] or not project_matches(thread.get("cwd"), selected_project(db)):
        update_observation(db, candidate, "superseded")
        return
    if thread["status"]["type"] not in ("idle", "notLoaded") or not quota_failure(turn):
        raise Unavailable("Codex has not confirmed the terminal quota failure")
    if candidate["ended_at"] < cutoff(activation) and queue_items(rpc, candidate["thread_id"]):
        update_observation(db, candidate, "superseded")
        return
    quota = rpc.request("account/rateLimits/read")
    if account_key(quota) != candidate["account_key"]:
        raise AccountNotActive("The allowance response belongs to a different account")
    db.execute("BEGIN IMMEDIATE")
    if control(db)["activation"] != activation:
        db.rollback()
        return
    if candidate["login_binding"] in local_logins.SHARED_BINDINGS and not local_logins.pair_covers(
            db, (candidate["account_key"], candidate["owner_user_key"]), candidate["observed_start_ns"]):
        update_observation(db, candidate, "superseded")
        return
    job = register(db, candidate["thread_id"], turn, quota, now)
    due = job["due_at"]
    # If the machine was offline through the reset, the first valid snapshot
    # may already show that normal use is allowed again.
    if quota.get("ordinaryUsageAllowed") is True and not confirmed_reset(quota, now):
        db.execute("UPDATE desktop_jobs SET due_at=? WHERE id=? AND state='pending'", (now, job["id"]))
        due = now
    update_observation(db, candidate, "registered", job_id=job["id"], commit=False)
    live_trial.remember_enrollment(db, candidate, job, due, quota.get("ordinaryUsageAllowed"), now)
    db.commit()
    LOG.info("Registered one quota recovery")


class Paused(Exception):
    pass


def guarded_send(db, activation, start, thread_id, prompt, quota, job_id, now):
    # Serialize only the decision and the start of queueing against the switch.
    # An input already submitted to Codex stays in Codex's queue.
    db.execute("BEGIN IMMEDIATE")
    try:
        if control(db)["activation"] != activation:
            raise Paused("switch_off")
        observation = db.execute("""SELECT account_key,owner_user_key,login_binding,observed_start_ns
            FROM project_turns WHERE job_id=?""", (job_id,)).fetchone()
        if observation and observation["login_binding"] in local_logins.SHARED_BINDINGS:
            if not local_logins.pair_covers(db, (observation["account_key"], observation["owner_user_key"]),
                                           observation["observed_start_ns"]):
                raise Paused("local_pair_revoked")
        live_trial.remember_preflight(db, job_id, quota, now)
        process = start(thread_id, prompt)
    finally:
        db.commit()
    with process:
        try:
            return process.wait(timeout=35)
        except subprocess.TimeoutExpired:
            process.kill()
            raise


def retire_superseded(db, source, activation, now):
    """Apply locally observed human takeovers before any account or queue checks."""
    if not source.user_starts:
        return
    candidates = db.execute(f"""SELECT p.thread_id,p.turn_id,p.job_id,p.ended_at,
            COALESCE(p.observed_start_ns, p.started_at * 1000000000) AS start_ns
        FROM project_turns p LEFT JOIN desktop_jobs j ON j.id=p.job_id
        WHERE {IN_ACTIVATION} AND (
            (j.state='pending' AND j.test_mode=0 AND j.thread_id=p.thread_id AND j.expected_turn=p.turn_id)
            OR (p.job_id IS NULL AND p.decision IN ('observed','retry','waiting_account'))
        )""", (cutoff(activation), activation)).fetchall()
    retry_on_next_tick = False
    for row in candidates:
        newer = source.user_starts.get(row["thread_id"])
        if not newer:
            continue
        started_ns, turn_id = newer
        if turn_id == row["turn_id"] or started_ns <= row["start_ns"] or started_ns < row["ended_at"] * NS:
            continue
        if started_ns // NS > now:
            # A new start can be appended while the first scan is running.
            retry_on_next_tick = True
            continue
        if row["job_id"]:
            db.execute("""UPDATE desktop_jobs SET state='cancelled',last_reason='human_takeover',updated_at=?
                WHERE id=? AND state='pending' AND test_mode=0""", (now, row["job_id"]))
        else:
            db.execute("""UPDATE project_turns SET decision='superseded',next_check=0
                WHERE thread_id=? AND turn_id=? AND job_id IS NULL
                  AND decision IN ('observed','retry','waiting_account')""", (row["thread_id"], row["turn_id"]))
    db.commit()
    source.starts_changed = retry_on_next_tick


def wake_login(db, identity, now):
    """Only shorten identity retries. Quota reset deadlines must stay intact."""
    db.execute("""UPDATE desktop_jobs SET due_at=?
        WHERE state='pending' AND last_reason='account_changed' AND due_at>?
          AND id IN (SELECT job_id FROM project_turns WHERE account_key=? AND owner_user_key=?)""",
        (now, now, *identity))
    db.execute("""UPDATE project_turns SET next_check=? WHERE decision='waiting_account'
        AND next_check>? AND account_key=? AND owner_user_key=?""", (now, now, *identity))
    db.commit()


def cycle(db, source, activation, reader, start, now, login_intervals=None):
    if not activation or control(db)["activation"] != activation:
        return
    since = cutoff(activation)
    project = selected_project(db)
    if isinstance(source, DesktopRollouts):
        source.handoffs = {r["thread_id"]: r for r in db.execute("SELECT * FROM approved_handoffs WHERE activation=?", (activation,))}
    failures = []
    for turn, ended, outcome in source.scan():
        if turn.handoff_digest and not accept_handoff_turn(db, turn, activation):
            continue
        if ended >= since and outcome == "quota_failure" and project_matches(turn.cwd, project):
            failures.append((turn, ended))
    login_delay = WAIT
    if login_intervals is not None:
        prior_interval = login_intervals.interval
        login_intervals.sample(db, reader)
        if login_intervals.interval:
            login_delay = LOGIN_FALLBACK
            if prior_interval != login_intervals.interval:
                wake_login(db, login_intervals.interval[1], now)
        if failures:
            login_intervals.save(db)
    for turn, ended in failures:
        attributed = local_logins.attribute(db, turn, ended, turn.completed_ns)
        if observe_terminal(db, attributed, ended, "quota_failure"):
            LOG.info("Detected one terminal Codex quota error")
    if isinstance(source, DesktopRollouts) and (failures or source.starts_changed):
        retire_superseded(db, source, activation, now)
    pending = db.execute(f"""
        SELECT j.id,p.owner_user_key FROM desktop_jobs j JOIN project_turns p ON p.job_id=j.id
        WHERE j.state='pending' AND j.test_mode=0 AND p.owner_user_key IS NOT NULL
        AND {IN_ACTIVATION} AND j.due_at<=? ORDER BY j.due_at LIMIT 1
    """, (since, activation, now)).fetchone()
    if pending:
        job_id = pending["id"]
        try:
            result = dispatch(db, reader, job_id, pending["owner_user_key"], now, project=selected_project(db),
                              send=lambda thread, prompt, quota: guarded_send(
                                  db, activation, start, thread, prompt, quota, job_id, now))
        except Paused as error:
            result = update_before_send(db, job_id, "sending", "cancelled", str(error), now)
        except AccountNotActive:
            update_before_send(db, job_id, "pending", "pending", "account_changed", now, now + login_delay)
            return
        except Unavailable:
            update_before_send(db, job_id, "pending", "pending", "read_unavailable", now, now + WAIT)
            return
        if result["state"] != "pending":
            LOG.info("Recovery state: %s", result["state"])
        return
    candidate = db.execute(f"""
        SELECT p.* FROM project_turns p WHERE {IN_ACTIVATION} AND next_check<=? AND p.ended_at<=?
        AND p.owner_user_key IS NOT NULL
        AND decision IN ('observed', 'retry', 'waiting_account') ORDER BY ended_at LIMIT 1
    """, (since, activation, now, now)).fetchone()
    if candidate:
        try:
            with reader() as rpc:
                schedule(db, rpc, candidate, activation, now)
        except AccountNotActive:
            update_observation(db, candidate, "waiting_account", now + login_delay)
        except Unavailable:
            update_observation(db, candidate, "retry", now + WAIT)
        return
    receipt = db.execute("""
        SELECT p.*, j.updated_at FROM project_turns p JOIN desktop_jobs j ON p.job_id=j.id
        WHERE j.state IN ('sending', 'submitted', 'uncertain')
        AND p.owner_user_key IS NOT NULL AND p.next_check<=? AND j.updated_at>=? ORDER BY p.next_check LIMIT 1
    """, (now, now - RECEIPT_WINDOW)).fetchone()
    if receipt:
        delay = 15 if now - receipt["updated_at"] < 120 else WAIT
        update_observation(db, receipt, "registered", now + delay, receipt["job_id"])
        try:
            with reader() as rpc:
                require_identity(rpc, receipt["account_key"], receipt["owner_user_key"])
                result = confirm_started(db, rpc, receipt["job_id"])
        except Unavailable:
            return
        if result["state"] == "delivered":
            LOG.info("Original chat started its recovery turn")


def discover_desktop():
    # Match the running app to this user's installed Store package, including after an update.
    script = r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$roots = @(Get-AppxPackage -Name OpenAI.Codex | ForEach-Object { Join-Path $_.InstallLocation 'app' })
foreach ($p in (Get-Process -Name ChatGPT,Codex -ErrorAction SilentlyContinue)) {
    if ($p.Path -and $roots -contains [IO.Path]::GetDirectoryName($p.Path)) {
        $cli = Join-Path ([IO.Path]::GetDirectoryName($p.Path)) 'resources\codex.exe'
        if ([IO.File]::Exists($cli)) { [Console]::WriteLine($p.Id); [Console]::WriteLine($p.Path); break }
    }
}
"""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                creationflags=NO_WINDOW, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = result.stdout.splitlines()
    if len(lines) == 2 and lines[0].isdigit():
        desktop = Path(lines[1])
        cli = desktop.parent / 'resources' / 'codex.exe'
        if desktop.is_absolute() and cli.is_file():
            return int(lines[0]), desktop, cli
    return None


def process_image(pid):
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32')
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                  ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value)
    finally:
        kernel.CloseHandle(handle)
    return None


class DesktopLocator:
    def __init__(self):
        self.cached = None

    def __call__(self):
        if self.cached:
            pid, desktop, cli = self.cached
            if process_image(pid) == desktop and cli.is_file():
                return cli
        self.cached = discover_desktop()
        return self.cached[2] if self.cached else None


@contextmanager
def read_codex(cli):
    with connect([str(cli), "app-server", "--listen", "stdio://"],
                 client_name="quota_resume_switch", experimental=True) as rpc:
        yield DesktopReads(rpc)


def open_queue(cli, thread, prompt):
    return subprocess.Popen([str(cli), "queue", "--thread", thread, "--message", prompt, "--resume"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=NO_WINDOW)


def run_worker(home, state, once=False, detect=None, stop_when_idle=False):
    if detect is None:
        detect = DesktopLocator()
    with ExitStack() as stack:
        try:
            stack.enter_context(writer_lock(state / "watcher.lock"))
        except ValueError:
            return
        log_handler = RotatingFileHandler(state / "watcher.log", maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
        log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(log_handler)
        LOG.setLevel(logging.INFO)
        stack.callback(log_handler.close)
        stack.callback(LOG.removeHandler, log_handler)
        LOG.info("Worker started")
        active, source, cli, next_detect, next_heartbeat = None, None, None, 0, 0
        login_intervals = local_logins.LoginIntervals(home)
        while True:
            now = int(time.time())
            try:
                with database(state / "watcher.sqlite3") as db:
                    init(db)
                    enabled = control(db)["activation"]
                    if active != enabled:
                        active = enabled
                        source = DesktopRollouts(home / "sessions", cutoff(active), selected_project(db)) if active else None
                        login_intervals = local_logins.LoginIntervals(home)
                        if active:
                            live_trial.arm(db, now + 1)
                        cli, next_detect, next_heartbeat = None, 0, 0
                    if active and time.monotonic() >= next_detect:
                        cli = detect()
                        next_detect = time.monotonic() + 15
                    if stop_when_idle and not cli:
                        live_trial.maybe_notify(db, state, lambda kind: launch_notice(home, state, kind), now)
                        db.execute("UPDATE switch_settings SET heartbeat=0, pid=0, desktop_open=0 WHERE id=1")
                        LOG.info("Worker exited while monitoring is off or Codex is closed")
                        return
                    if time.monotonic() >= next_heartbeat:
                        db.execute("UPDATE switch_settings SET heartbeat=?, pid=?, desktop_open=? WHERE id=1",
                                   (now, os.getpid(), int(bool(cli))))
                        db.commit()
                        next_heartbeat = time.monotonic() + 15
                    if cli and source:
                        cycle(db, source, active, lambda: read_codex(cli),
                              lambda thread, prompt: open_queue(cli, thread, prompt), now, login_intervals)
                        live_trial.verify_next(db, lambda: read_codex(cli), state, int(time.time()))
                        live_trial.maybe_notify(db, state, lambda kind: launch_notice(home, state, kind), int(time.time()))
            except (OSError, sqlite3.Error, ValueError, KeyError):
                LOG.exception("Watcher will retry")
                if once:
                    raise
            if once:
                return
            time.sleep(LOOP)


def describe(db):
    state = control(db)
    enabled = bool(state["activation"])
    has_backfill = db.execute("SELECT 1 FROM sqlite_master WHERE name='switch_backfill'").fetchone()
    where = IN_ACTIVATION if has_backfill else "p.ended_at>=?"
    params = (cutoff(state["activation"]), state["activation"]) if has_backfill else (cutoff(state["activation"]),)
    data = dict(db.execute(f"""SELECT j.state, count(*) FROM desktop_jobs j JOIN project_turns p ON p.job_id=j.id
                              WHERE {where} GROUP BY j.state""", params)) if enabled else {}
    waiting = db.execute(f"""SELECT count(*) FROM project_turns p WHERE {where}
        AND p.decision IN ('observed','retry','waiting_account')""", params).fetchone()[0] if enabled else 0
    waiting_account = db.execute(f"""SELECT count(*) FROM project_turns p LEFT JOIN desktop_jobs j ON p.job_id=j.id
        WHERE {where} AND (p.decision='waiting_account' OR (j.state='pending' AND j.last_reason='account_changed'))""",
        params).fetchone()[0] if enabled else 0
    unverified_account = 0
    if enabled and "owner_user_key" in {column[1] for column in db.execute("PRAGMA table_info(project_turns)")}:
        unverified_account = db.execute(f"""SELECT count(*) FROM project_turns p LEFT JOIN desktop_jobs j ON p.job_id=j.id
            WHERE {where} AND p.owner_user_key IS NULL
            AND (p.decision IN ('unverified_account','observed','retry') OR j.state='pending')""", params).fetchone()[0]
    heartbeat = state["heartbeat"]
    next_job = db.execute(f"""SELECT j.state,j.due_at,j.last_reason FROM desktop_jobs j
        JOIN project_turns p ON p.job_id=j.id WHERE {where}
        AND j.state IN ('pending','sending','submitted','uncertain') ORDER BY j.due_at LIMIT 1""",
        params).fetchone() if enabled else None
    return {"enabled": enabled, "desktopDetected": bool(state["desktop_open"]) and time.time() - heartbeat < 40,
            "workerPid": state["pid"], "heartbeat": heartbeat, "jobsThisActivation": data, "waiting": waiting,
            "waitingForAccount": waiting_account, "unverifiedAccount": unverified_account,
            "pairedLocalLogins": len(local_logins.paired(db)[0]),
            "nextJob": dict(next_job) if next_job else None,
            "project": selected_project(db), "version": VERSION, "nextRecoveryVerification": live_trial.current(db)}


def show_message(message, error=False):
    flags = 0x10000 | (0x10 if error else 0x40)
    ctypes.windll.user32.MessageBoxW(None, message, "Codex 额度续跑", flags)


def read_status(state):
    journal = state / "watcher.sqlite3"
    if not journal.is_file():
        return {"enabled": False, "desktopDetected": False, "workerPid": 0, "heartbeat": 0,
                "jobsThisActivation": {}, "waiting": 0, "waitingForAccount": 0, "unverifiedAccount": 0,
                "pairedLocalLogins": 0,
                "nextJob": None, "project": None, "version": VERSION,
                "nextRecoveryVerification": {"status": "not_armed"}}
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return describe(db)


def start_watcher(home, state, task_name=None):
    if task_name:
        scheduler = Path(os.environ["SystemRoot"]) / "System32/schtasks.exe"
        try:
            subprocess.run([str(scheduler), "/Run", "/TN", task_name], creationflags=NO_WINDOW,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("Windows 未能启动续跑后台。请重新打开此窗口重试。") from error
    else:
        subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--state", str(state),
                          "--home", str(home), "run"], creationflags=NO_WINDOW, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch_notice(home, state, kind):
    binary = Path(sys.executable).with_name("pythonw.exe") if sys.platform == "win32" else Path(sys.executable)
    subprocess.Popen([str(binary), "-B", str(Path(__file__).resolve()), "--home", str(home),
                      "--state", str(state), "notice", "--kind", kind], creationflags=NO_WINDOW, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_panel(home, state, task_name=None):
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("Codex 额度续跑")
    window.resizable(False, False)
    frame = ttk.Frame(window, padding=18)
    frame.grid()
    status = tk.StringVar()
    scope = tk.StringVar()
    detail = tk.StringVar()
    verification = tk.StringVar()
    ttk.Label(frame, textvariable=status).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
    result = queue.Queue()

    def start_if_enabled(enabled):
        if enabled:
            try:
                start_watcher(home, state, task_name)
            except (OSError, ValueError) as error:
                messagebox.showerror("后台启动失败", str(error), parent=window)

    def update_status():
        try:
            current = read_status(state)
            if current["enabled"]:
                waiting = current["waiting"] + current["jobsThisActivation"].get("pending", 0)
                if current["desktopDetected"]:
                    counts = [f"已开启 · {waiting} 条待续跑"]
                    if current["pairedLocalLogins"] == 2:
                        counts.append("双登录续跑已开启")
                    if current["waitingForAccount"]:
                        counts.append(f"{current['waitingForAccount']} 条等待切回原账号或工作区")
                    if current["unverifiedAccount"]:
                        counts.append(f"{current['unverifiedAccount']} 条尚未确认中断时的登录")
                    status.set("\n".join(counts))
                else:
                    status.set("已开启 · 等待 Codex 就绪")
            else:
                status.set("监控已关闭")
            scope.set(current["project"] or "全部本机项目")
            clear_scope.configure(state="normal" if current["project"] else "disabled")
            job = current["nextJob"]
            if job and job["state"] in ("submitted", "uncertain", "sending"):
                detail.set("等待原聊天的恢复回执")
            elif job:
                clock = datetime.fromtimestamp(job["due_at"]).strftime("%m-%d %H:%M")
                reasons = {"account_changed": "等待切回原账号或工作区", "read_unavailable": "等 Codex 就绪后核对",
                           "preflight_read_unavailable": "等 Codex 就绪后核对", "chat_active": "等待原聊天空闲"}
                detail.set(reasons.get(job["last_reason"], "等待额度可用") + " · 下次复核 " + clock)
            else:
                detail.set("补接范围为过去 24 小时内的额度中断。")
            by_kind = current["nextRecoveryVerification"].get("byKind", {})
            verification.set(verification_label(by_kind) if current["enabled"] else "")
            switch.configure(text="关闭监控" if current["enabled"] else "开启监控")
        except sqlite3.Error:
            status.set("正在读取后台状态…")

    def refresh():
        update_status()
        window.after(2_000, refresh)

    def change_switch():
        try:
            with database(state / "watcher.sqlite3") as db:
                init(db)
                enabled = bool(toggle(db, time.time_ns()))
            start_if_enabled(enabled)
        except sqlite3.Error as error:
            messagebox.showerror("未能切换", str(error), parent=window)
        update_status()

    def search_failure():
        try:
            with database(state / "watcher.sqlite3") as db:
                init(db)
                result.put((find_backfill(home, db, int(time.time())), None))
        except (OSError, sqlite3.Error, ValueError) as error:
            result.put((None, error))

    def confirm_backfill():
        try:
            candidate, error = result.get_nowait()
        except queue.Empty:
            window.after(120, confirm_backfill)
            return
        backfill.configure(state="normal", text="补接最近中断")
        if error:
            messagebox.showerror("未能查找中断", str(error), parent=window)
        elif not candidate:
            messagebox.showinfo("暂无可补接的中断", "过去 24 小时没有找到仍停在额度错误、且尚未登记的聊天。",
                                parent=window)
        else:
            turn, ended, title = candidate
            stamp = datetime.fromtimestamp(ended).strftime("%m 月 %d 日 %H:%M")
            if not messagebox.askyesno("确认补接", f"{title}\n{stamp} 因额度耗尽中断。\n\n要开启监控，并在额度可用后接回这次中断吗？",
                                       parent=window):
                return
            try:
                with database(state / "watcher.sqlite3") as db:
                    init(db)
                    accepted = request_backfill(db, turn, ended, time.time_ns())
                if accepted:
                    start_if_enabled(True)
                else:
                    messagebox.showinfo("无需重复登记", "中断已经登记，或已超出补接时间。", parent=window)
            except sqlite3.Error as error:
                messagebox.showerror("未能登记补接", str(error), parent=window)
        update_status()

    def begin_backfill():
        backfill.configure(state="disabled", text="正在查找…")
        threading.Thread(target=search_failure, daemon=True).start()
        window.after(120, confirm_backfill)

    def choose_scope(all_projects=False):
        folder = None if all_projects else filedialog.askdirectory(parent=window, title="选择要监控的项目根目录")
        if not all_projects and not folder:
            return
        latest = read_status(state)
        if latest["enabled"] and (latest["waiting"] or latest["jobsThisActivation"].get("pending")):
            if not messagebox.askyesno("切换范围", "切换范围会取消尚未发送的待办。继续吗？", parent=window):
                return
        try:
            with database(state / "watcher.sqlite3") as db:
                init(db)
                set_project(db, folder, time.time_ns())
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("未能切换范围", str(error), parent=window)
        update_status()

    switch = ttk.Button(frame, command=change_switch, width=14)
    switch.grid(row=1, column=0, sticky="ew", padx=(0, 8))
    backfill = ttk.Button(frame, text="补接最近中断", command=begin_backfill, width=17)
    backfill.grid(row=1, column=1, sticky="ew")
    ttk.Label(frame, textvariable=scope, wraplength=350).grid(row=2, column=0, columnspan=2, sticky="w", pady=(12, 4))
    ttk.Button(frame, text="选择项目…", command=choose_scope).grid(row=3, column=0, sticky="ew", padx=(0, 8))
    clear_scope = ttk.Button(frame, text="全部项目", command=lambda: choose_scope(True))
    clear_scope.grid(row=3, column=1, sticky="ew")
    ttk.Label(frame, textvariable=detail).grid(row=4, column=0, columnspan=2, sticky="w", pady=(12, 0))
    ttk.Label(frame, textvariable=verification).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
    refresh()
    if read_status(state)["enabled"]:
        window.after(100, lambda: start_if_enabled(True))
    window.mainloop()


def verification_label(by_kind):
    labels = {"verified": "已验证", "waiting_for_real_quota_failure": "等自然中断",
              "waiting_for_account": "等原登录", "waiting_for_quota": "等额度",
              "waiting_for_preflight": "等复核", "waiting_for_native_receipt": "等回执",
              "checking_failure": "核对中断", "excluded": "未选中"}
    return "  ·  ".join(f"{live_trial.LABELS[kind]} {labels[result['status']]}"
                       for kind, result in by_kind.items())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--home", type=Path, default=default_home())
    parser.add_argument("--state", type=Path, default=default_state())
    parser.add_argument("--task-name", help="Installed Windows task to start when enabled")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("run").add_argument("--once", action="store_true")
    actions.add_parser("toggle").add_argument("--quiet", action="store_true")
    actions.add_parser("status")
    actions.add_parser("panel")
    actions.add_parser("enable")
    actions.add_parser("disable")
    actions.add_parser("notice", help=argparse.SUPPRESS).add_argument("--kind", choices=live_trial.LABELS)
    pair = actions.add_parser("pair-local", help="Pair two file-backed ChatGPT logins in the same workspace")
    pair_action = pair.add_mutually_exclusive_group(required=True)
    pair_action.add_argument("--approve-current", action="store_true", help="Approve this personal login for local recovery")
    pair_action.add_argument("--clear", action="store_true", help="Remove the pair and cancel its unsent shared recoveries")
    handoff = actions.add_parser("approve-handoff", help="Authorize one user-approved message delivered by the Codex chat API")
    handoff.add_argument("--thread", required=True)
    handoff.add_argument("--input-sha256", required=True)
    project = actions.add_parser("project", help="Select an exact project folder, or all local projects")
    group = project.add_mutually_exclusive_group(required=True)
    group.add_argument("--folder", type=Path)
    group.add_argument("--all", action="store_true")
    verify = actions.add_parser("verify-next", help="Arm build-specific natural-recovery verification")
    verify.add_argument("--notify", action="store_true", help="Show a local reminder after verified success")
    verify.add_argument("--note", default="", help="Private plain text for the local reminder")
    verify.add_argument("--discussion", help="Optional local Codex chat UUID to open on confirmation")
    verify.add_argument("--different-account", action="store_true", help="Wait for a login or workspace other than the one active now")
    verify.add_argument("--cross-login", action="store_true", help="Require a confirmed recovery on a different login from the chat creator")
    args = parser.parse_args()
    state = args.state.resolve()
    home = args.home.resolve()
    if args.action == "status":
        print(json.dumps(read_status(state)))
        return
    if args.action == "run" and not args.once and not read_status(state)["enabled"]:
        journal = state / "watcher.sqlite3"
        if journal.is_file():
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as read_db:
                read_db.row_factory = sqlite3.Row
                pending = live_trial.pending_notice(read_db)
            if pending and pending["notice_due"] <= time.time():
                with database(journal) as db:
                    live_trial.maybe_notify(db, state, lambda kind: launch_notice(home, state, kind), int(time.time()))
        return
    state.mkdir(parents=True, exist_ok=True)
    if args.action == "run":
        os.environ["CODEX_HOME"] = str(home)
        run_worker(home, state, args.once, stop_when_idle=True)
        return
    if args.action == "panel":
        run_panel(home, state, args.task_name)
        return
    if args.action in ("project", "verify-next", "notice", "pair-local", "approve-handoff"):
        different_from = None
        approved_login = None
        if args.action == "verify-next" and (args.different_account or args.cross_login) and not args.notify:
            parser.error("Use --notify to configure a scoped verification")
        if (args.action == "verify-next" and args.different_account) or (args.action == "pair-local" and args.approve_current):
            cli = DesktopLocator()()
            if not cli:
                parser.error("Open Codex before approving or checking the current login")
            os.environ["CODEX_HOME"] = str(home)
            try:
                with read_codex(cli) as rpc:
                    if args.action == "pair-local":
                        if not local_logins.file_generation(home):
                            parser.error("Codex's local login file is unavailable")
                        approved_login = local_logins.read_file_login(rpc)
                    else:
                        different_from = active_identity(rpc)
            except Unavailable as error:
                parser.error(str(error))
        with database(state / "watcher.sqlite3") as db:
            init(db)
            if args.action == "project":
                set_project(db, args.folder, time.time_ns())
            elif args.action == "approve-handoff":
                try:
                    approve_handoff(db, args.thread, args.input_sha256, int(time.time()))
                except ValueError as error:
                    parser.error(str(error))
                print(json.dumps({"approved": True, "expiresInSeconds": 600}))
                return
            elif args.action == "pair-local":
                try:
                    if args.clear:
                        local_logins.clear_pair(db)
                    else:
                        local_logins.approve_login(db, approved_login, time.time_ns())
                except ValueError as error:
                    parser.error(str(error))
            elif args.action == "notice":
                live_trial.display_notice(db, state, kind=args.kind)
                return
            elif args.notify:
                live_trial.configure_notice(db, int(time.time()) + 1, args.note, args.discussion, different_from, args.cross_login)
            else:
                if args.note or args.discussion:
                    parser.error("Use --notify with --note or --discussion")
                live_trial.arm(db, int(time.time()) + 1)
            print(json.dumps(describe(db)))
        return
    try:
        with database(state / "watcher.sqlite3") as db:
            init(db)
            requested = None if args.action == "toggle" else args.action == "enable"
            enabled = bool(toggle(db, time.time_ns(), requested))
        if enabled:
            start_watcher(home, state, args.task_name)
        if args.action != "toggle" or args.quiet:
            print(json.dumps({"enabled": enabled}))
        elif enabled:
            show_message("已开启。Codex 打开后开始监控，额度恢复后接回符合条件的聊天。")
        else:
            show_message("已关闭。以后发生的中断不会登记，尚未发送的续跑已取消。")
    except (OSError, sqlite3.Error, ValueError) as error:
        if args.action != "toggle" or args.quiet:
            raise
        show_message(str(error), error=True)


if __name__ == "__main__":
    main()
