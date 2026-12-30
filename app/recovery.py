"""Durable per-turn claims and guarded queue submission."""

import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager

from codex_rpc import AccountNotActive, Unavailable, account_key, position, quota_failure, require_identity, usage_windows
from events import project_matches

RECEIPT_STATES = ("sending", "submitted", "uncertain")


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_jobs (
            id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, expected_turn TEXT NOT NULL,
            account_key TEXT NOT NULL, due_at INTEGER NOT NULL, prompt TEXT NOT NULL,
            marker TEXT NOT NULL, test_mode INTEGER NOT NULL, state TEXT NOT NULL,
            last_reason TEXT, delivered_turn TEXT, updated_at INTEGER NOT NULL,
            UNIQUE(thread_id, expected_turn)
        )""")
        yield db


def row(db, job_id):
    result = db.execute("SELECT * FROM desktop_jobs WHERE id = ?", (job_id,)).fetchone()
    if result is None:
        raise ValueError("Unknown desktop recovery job")
    return result


def next_due(snapshot, now):
    exhausted = [
        item["resetsAt"] for item in usage_windows(snapshot).values()
        if item and type(item.get("usedPercent")) in (int, float) and item["usedPercent"] >= 100
        and type(item.get("resetsAt")) is int and item["resetsAt"] > now
    ]
    return max(exhausted) + 15 if exhausted else now + 300


def register(db, thread_id, turn, snapshot, now):
    if not quota_failure(turn):
        raise ValueError("A saved quota failure is required")
    due = next_due(snapshot, now)
    job_id = str(uuid.uuid4())
    marker = "QUOTA_RESUME_" + job_id.replace("-", "")
    prompt = (
        "继续。请核对上次额度中断时的进度，从未完成的步骤继续。"
        f"恢复标记 {marker}。如已有新的人工指令，沿用该指令并结束重复恢复。"
    )
    db.execute(
        "INSERT OR IGNORE INTO desktop_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?)",
        (job_id, thread_id, turn["id"], account_key(snapshot), due, prompt, marker, 0, now),
    )
    return dict(db.execute(
        "SELECT id, thread_id, expected_turn, due_at, marker, state FROM desktop_jobs "
        "WHERE thread_id = ? AND expected_turn = ?", (thread_id, turn["id"]),
    ).fetchone())


def public(job):
    return {key: job[key] for key in (
        "id", "thread_id", "expected_turn", "due_at", "marker", "state",
        "last_reason", "delivered_turn",
    )}


def claim(db, job_id, snapshot, saved_turn, native_head, native_status, now):
    db.execute("BEGIN IMMEDIATE")
    job = row(db, job_id)
    result = public(job)
    if job["state"] != "pending":
        db.commit()
        return result
    reason = None
    state = "pending"
    due = job["due_at"]
    if saved_turn["id"] != job["expected_turn"] or native_head != job["expected_turn"]:
        state, reason = "cancelled", "newer_turn"
    elif native_status not in ("idle", "notLoaded") or saved_turn["status"] == "inProgress":
        reason, due = "chat_active", now + 60
    elif job["test_mode"] or not quota_failure(saved_turn):
        state, reason = "cancelled", "no_usage_limit_failure"
    elif account_key(snapshot) != job["account_key"]:
        reason, due = "account_changed", now + 60
    elif now < due:
        reason = "not_due"
    elif snapshot.get("ordinaryUsageAllowed") is not True:
        reason, due = "quota_unconfirmed", next_due(snapshot, now)
    else:
        state, reason = "sending", "claimed_once"
    db.execute(
        "UPDATE desktop_jobs SET state = ?, due_at = ?, last_reason = ?, updated_at = ? WHERE id = ?",
        (state, due, reason, now, job_id),
    )
    db.commit()
    result = public(row(db, job_id))
    if state == "sending":
        result["send"] = {"hostId": "local", "threadId": job["thread_id"], "prompt": job["prompt"]}
    return result


def finish(db, job_id, outcome, delivered_turn=None):
    if outcome not in ("submitted", "uncertain", "delivered", "cancelled"):
        raise ValueError("Unknown outcome")
    db.execute("BEGIN IMMEDIATE")
    current = row(db, job_id)
    if current["state"] == "delivered" and (
        outcome in ("submitted", "uncertain") or
        (outcome == "delivered" and current["delivered_turn"] == delivered_turn)
    ):
        db.commit()
        return public(current)
    allowed = {"sending": ("submitted", "uncertain", "delivered"),
               "submitted": ("uncertain", "delivered"),
               "uncertain": ("delivered",), "pending": ("cancelled",)}
    if outcome not in allowed.get(current["state"], ()):
        raise ValueError("This job cannot move to the requested state")
    db.execute(
        "UPDATE desktop_jobs SET state = ?, delivered_turn = ?, updated_at = ? WHERE id = ?",
        (outcome, delivered_turn, int(time.time()), job_id),
    )
    db.commit()
    return public(row(db, job_id))


def queue_items(rpc, thread_id):
    response = rpc.request("thread/queue/list", {"threadId": thread_id, "limit": 100})
    if response.get("nextCursor"):
        raise Unavailable("The chat has more queued inputs than this helper can inspect")
    return response.get("data") or []


def update_before_send(db, job_id, expected_state, state, reason, now, due=None):
    db.execute(
        "UPDATE desktop_jobs SET state = ?, last_reason = ?, updated_at = ?, "
        "due_at = COALESCE(?, due_at) WHERE id = ? AND state = ?",
        (state, reason, now, due, job_id, expected_state),
    )
    db.commit()
    current = row(db, job_id)
    return {"state": current["state"], "reason": current["last_reason"]}


def dispatch(db, reader, job_id, owner_user_key, now, send, project=None):
    job = row(db, job_id)
    if job["state"] != "pending":
        return {"state": job["state"]}
    with reader() as rpc:
        require_identity(rpc, job["account_key"], owner_user_key)
        thread, turn = position(rpc, job["thread_id"])
        if turn["id"] != job["expected_turn"]:
            return update_before_send(db, job_id, "pending", "cancelled", "newer_turn", now)
        if not project_matches(thread.get("cwd"), project):
            return update_before_send(db, job_id, "pending", "cancelled", "project_changed", now)
        if queue_items(rpc, job["thread_id"]):
            return update_before_send(db, job_id, "pending", "cancelled", "existing_queued_input", now)
        quota = rpc.request("account/rateLimits/read")
    result = claim(db, job_id, quota, turn, turn["id"], thread["status"]["type"], now)
    if "send" not in result:
        return result
    # A new connection sees the saved login again after the durable claim.
    # Queue insertion has no compare-and-set field for the login or chat head.
    try:
        with reader() as rpc:
            require_identity(rpc, job["account_key"], owner_user_key)
            latest_thread, latest = position(rpc, job["thread_id"])
            if not project_matches(latest_thread.get("cwd"), project):
                return update_before_send(db, job_id, "sending", "cancelled", "project_changed", now)
            if latest["id"] != job["expected_turn"] or queue_items(rpc, job["thread_id"]):
                return update_before_send(db, job_id, "sending", "cancelled", "manual_input_before_queue", now)
            quota = rpc.request("account/rateLimits/read")
            if account_key(quota) != job["account_key"]:
                raise AccountNotActive("The allowance response belongs to a different account")
            require_identity(rpc, job["account_key"], owner_user_key)
    except AccountNotActive:
        return update_before_send(db, job_id, "sending", "pending", "account_changed", now, now + 60)
    except Unavailable:
        # Only this worker took the claim, and no queue call has been made.
        return update_before_send(db, job_id, "sending", "pending", "preflight_read_unavailable", now, now + 60)
    if latest_thread["status"]["type"] not in ("idle", "notLoaded") or latest["status"] == "inProgress":
        return update_before_send(db, job_id, "sending", "pending", "chat_active", now, now + 60)
    if job["test_mode"] or not quota_failure(latest):
        return update_before_send(db, job_id, "sending", "cancelled", "no_usage_limit_failure", now)
    if quota.get("ordinaryUsageAllowed") is not True:
        return update_before_send(db, job_id, "sending", "pending", "quota_unconfirmed", now, next_due(quota, now))
    observation = {
        "expectedTurn": latest["id"],
        "previousTurnStatus": latest["status"],
        "usageLimitFailure": quota_failure(latest),
        "ordinaryUsageAllowed": True,
        "primaryUsedPercent": (usage_windows(quota)["primary"] or {}).get("usedPercent"),
    }
    try:
        exit_code = send(job["thread_id"], result["send"]["prompt"], quota)
    except (OSError, subprocess.TimeoutExpired):
        saved = finish(db, job_id, "uncertain")
        return {"state": saved["state"], "reason": "queue_result_unknown", **observation}
    if exit_code != 0:
        saved = finish(db, job_id, "uncertain")
        return {"state": saved["state"], "reason": "queue_command_failed", **observation}
    saved = finish(db, job_id, "submitted")
    return {"state": saved["state"], **observation}


def confirm_started(db, rpc, job_id):
    job = row(db, job_id)
    if job["state"] not in RECEIPT_STATES:
        return {"state": job["state"]}
    recent = rpc.request("thread/turns/list", {
        "threadId": job["thread_id"], "limit": 5,
        "sortDirection": "desc", "itemsView": "full",
    }).get("data") or []
    for turn in recent:
        if turn["id"] == job["expected_turn"]:
            break
        if any(
            part.get("type") == "text" and part.get("text") == job["prompt"]
            for item in turn.get("items", []) if item.get("type") == "userMessage"
            for part in item.get("content", [])
        ):
            finish(db, job_id, "delivered", turn["id"])
            return {"state": "delivered", "turnId": turn["id"], "turnStatus": turn["status"]}
    return {"state": job["state"], "reason": "awaiting_receipt"}


def create_observations(db):
    db.execute("""CREATE TABLE IF NOT EXISTS project_turns (
        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, account_key TEXT NOT NULL,
        started_at INTEGER NOT NULL, ended_at INTEGER NOT NULL, outcome TEXT NOT NULL,
        decision TEXT NOT NULL DEFAULT 'observed', next_check INTEGER NOT NULL DEFAULT 0,
        job_id TEXT, owner_user_key TEXT, login_binding TEXT NOT NULL DEFAULT 'creator',
        observed_start_ns INTEGER, PRIMARY KEY (thread_id, turn_id)
    )""")
    columns = {column[1] for column in db.execute("PRAGMA table_info(project_turns)")}
    if "owner_user_key" not in columns:
        db.execute("ALTER TABLE project_turns ADD COLUMN owner_user_key TEXT")
    if "login_binding" not in columns:
        db.execute("ALTER TABLE project_turns ADD COLUMN login_binding TEXT NOT NULL DEFAULT 'creator'")
    if "observed_start_ns" not in columns:
        db.execute("ALTER TABLE project_turns ADD COLUMN observed_start_ns INTEGER")


def observe_terminal(db, turn, ended, outcome):
    owner = turn.owner_user_key
    decision = "observed" if owner else "unverified_account"
    changed = db.execute(
        "INSERT OR IGNORE INTO project_turns "
        "(thread_id, turn_id, account_key, started_at, ended_at, outcome, decision, owner_user_key, login_binding, observed_start_ns) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (turn.thread_id, turn.turn_id, turn.account, turn.started_at, ended, outcome, decision, owner,
         turn.login_binding, turn.started_ns or turn.started_at * 1_000_000_000),
    ).rowcount
    if not changed and owner:
        # Restore the ownership field for rows recorded by the preceding version.
        db.execute("""UPDATE project_turns SET owner_user_key=?, account_key=?,login_binding=?,observed_start_ns=?,
            decision=CASE WHEN decision='unverified_account' THEN 'observed' ELSE decision END
            WHERE thread_id=? AND turn_id=? AND owner_user_key IS NULL
              AND account_key IN ('',?) AND (login_binding<>'unconfirmed' OR ?<>'creator')""",
              (owner, turn.account, turn.login_binding,
                                             turn.started_ns or turn.started_at * 1_000_000_000,
                                             turn.thread_id, turn.turn_id, turn.account, turn.login_binding))
    db.commit()
    return changed


def update_observation(db, candidate, decision, next_check=0, job_id=None, commit=True):
    db.execute(
        "UPDATE project_turns SET decision = ?, next_check = ?, job_id = ? WHERE thread_id = ? AND turn_id = ?",
        (decision, next_check, job_id, candidate["thread_id"], candidate["turn_id"]),
    )
    if commit:
        db.commit()


def confirmed_reset(snapshot, now):
    return any(
        window and type(window.get("usedPercent")) in (int, float) and window["usedPercent"] >= 100
        and type(window.get("resetsAt")) is int and window["resetsAt"] > now
        for window in usage_windows(snapshot).values()
    )


@contextmanager
def writer_lock(path):
    with path.open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise ValueError("A watcher already owns this plan") from error
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("A watcher already owns this plan") from error
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
