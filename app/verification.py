"""Independent evidence and local notices for ordinary and cross-login recoveries."""

import ctypes
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from codex_rpc import Unavailable, require_identity
from native_receipt import verify_native
from recovery import writer_lock
from release_info import VERSION, runtime_digest

ORDINARY = "ordinary"
CROSS_LOGIN = "cross_login"
LABELS = {ORDINARY: "普通续跑", CROSS_LOGIN: "跨账号续跑"}
KIND_SQL = "CASE WHEN p.login_binding='cross_login' THEN 'cross_login' ELSE 'ordinary' END"
NATURAL_FAILURE = """p.outcome='quota_failure' AND p.ended_at>=r.armed_at AND p.owner_user_key IS NOT NULL
    AND (r.excluded_identity IS NULL OR r.excluded_identity<>p.account_key || ':' || p.owner_user_key)
    AND (r.cross_login_only=0 OR p.login_binding='cross_login')
    AND NOT EXISTS (SELECT 1 FROM switch_backfill b
                    WHERE b.thread_id=p.thread_id AND b.turn_id=p.turn_id)"""


def receipt_name(kind=ORDINARY):
    if kind not in LABELS:
        raise ValueError("Unknown recovery kind")
    return f"natural-recovery-{VERSION}-{runtime_digest()[:12]}-{kind}.json"


def utc_time(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds") if value is not None else None


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS release_trials (
        build TEXT PRIMARY KEY, version TEXT NOT NULL, armed_at INTEGER NOT NULL, proof TEXT,
        notify INTEGER NOT NULL DEFAULT 0, note TEXT, discussion TEXT, notice_due INTEGER NOT NULL DEFAULT 0,
        acknowledged_at INTEGER, excluded_identity TEXT, cross_login_only INTEGER NOT NULL DEFAULT 0
    )""")
    columns = {column[1] for column in db.execute("PRAGMA table_info(release_trials)")}
    if "excluded_identity" not in columns:
        db.execute("ALTER TABLE release_trials ADD COLUMN excluded_identity TEXT")
    if "cross_login_only" not in columns:
        db.execute("ALTER TABLE release_trials ADD COLUMN cross_login_only INTEGER NOT NULL DEFAULT 0")
    db.execute("""CREATE TABLE IF NOT EXISTS release_checks (
        build TEXT NOT NULL, job_id TEXT NOT NULL, registered_at INTEGER NOT NULL, initial_due INTEGER NOT NULL,
        allowed_at_enrollment INTEGER, allowed_at_submission INTEGER, next_check INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (build, job_id)
    )""")
    # Keep earlier builds' single-result rows intact. A build can now earn one
    # independent receipt and one notification acknowledgement per kind.
    db.execute("""CREATE TABLE IF NOT EXISTS release_receipts (
        build TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('ordinary','cross_login')),
        proof TEXT NOT NULL, verified_at INTEGER NOT NULL, notice_due INTEGER NOT NULL DEFAULT 0,
        acknowledged_at INTEGER, PRIMARY KEY (build, kind)
    )""")


def arm(db, at):
    init(db)
    db.execute("INSERT OR IGNORE INTO release_trials(build,version,armed_at) VALUES (?,?,?)",
               (runtime_digest(), VERSION, at))
    db.commit()


def trial(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_trials'").fetchone():
        return db.execute("SELECT * FROM release_trials WHERE build=?", (runtime_digest(),)).fetchone()
    return None


def configure_notice(db, at, note="", discussion=None, different_from=None, cross_login_only=False):
    if len(note) > 500:
        raise ValueError("Reminder text must be 500 characters or fewer")
    if discussion:
        discussion = str(uuid.UUID(discussion))
    arm(db, at)
    excluded = ":".join(different_from) if different_from else None
    active = trial(db)
    verified = db.execute("SELECT 1 FROM release_receipts WHERE build=?", (runtime_digest(),)).fetchone()
    if verified and (active["excluded_identity"], bool(active["cross_login_only"])) != (excluded, cross_login_only):
        raise ValueError("This build already has a verified result with a different reminder scope")
    db.execute("UPDATE release_trials SET notify=1,note=?,discussion=?,excluded_identity=?,cross_login_only=? WHERE build=?",
               (note, discussion, excluded, int(cross_login_only), runtime_digest()))
    db.commit()


def remember_enrollment(db, candidate, job, due, usage_allowed, now):
    active = trial(db)
    if not active or candidate["ended_at"] < active["armed_at"]:
        return
    kind = CROSS_LOGIN if candidate["login_binding"] == CROSS_LOGIN else ORDINARY
    if db.execute("SELECT 1 FROM release_receipts WHERE build=? AND kind=?", (runtime_digest(), kind)).fetchone():
        return
    if active["excluded_identity"] == candidate["account_key"] + ":" + candidate["owner_user_key"]:
        return
    if active["cross_login_only"] and candidate["login_binding"] != "cross_login":
        return
    if db.execute("SELECT 1 FROM switch_backfill WHERE thread_id=? AND turn_id=?",
                  (candidate["thread_id"], candidate["turn_id"])).fetchone():
        return
    observed = int(usage_allowed) if type(usage_allowed) is bool else None
    db.execute("""INSERT OR IGNORE INTO release_checks
        (build,job_id,registered_at,initial_due,allowed_at_enrollment) VALUES (?,?,?,?,?)""",
        (runtime_digest(), job["id"], now, due, observed))


def remember_preflight(db, job_id, quota, now):
    if quota.get("ordinaryUsageAllowed") is True:
        db.execute("UPDATE release_checks SET allowed_at_submission=? WHERE build=? AND job_id=?",
                   (now, runtime_digest(), job_id))


def current(db):
    active = trial(db)
    if not active:
        return {"status": "not_armed"}
    kinds = {kind: {"status": "waiting_for_real_quota_failure", "recoveryState": None} for kind in LABELS}
    if active["cross_login_only"]:
        kinds[ORDINARY]["status"] = "excluded"
    # In-flight registrations show what we are waiting for. Delivered jobs
    # must have proof of enrollment and submission on this exact build.
    candidates = db.execute(f"""SELECT {KIND_SQL} AS kind,p.decision,j.state,j.last_reason
        FROM project_turns p JOIN release_trials r ON r.build=?
        LEFT JOIN desktop_jobs j ON j.id=p.job_id
        LEFT JOIN release_checks c ON c.job_id=p.job_id AND c.build=r.build
        WHERE {NATURAL_FAILURE} AND (
            (p.job_id IS NULL AND p.decision IN ('observed','retry','waiting_account'))
            OR (c.job_id IS NOT NULL AND j.state IN ('pending','sending','submitted','uncertain','delivered')))
        ORDER BY p.ended_at""", (runtime_digest(),))
    for row in candidates:
        stage = row["state"] or row["decision"]
        if stage == "waiting_account" or (stage == "pending" and row["last_reason"] == "account_changed"):
            status = "waiting_for_account"
        elif stage == "pending":
            status = "waiting_for_quota" if row["last_reason"] in (None, "not_due", "quota_unconfirmed") else "waiting_for_preflight"
        elif stage in ("sending", "submitted", "uncertain", "delivered"):
            status = "waiting_for_native_receipt"
        else:
            status = "checking_failure"
        kinds[row["kind"]] = {"status": status, "recoveryState": stage}
    results = db.execute("""SELECT * FROM release_receipts WHERE build=?
        ORDER BY verified_at,kind""", (runtime_digest(),))
    latest = None
    for row in results:
        latest = json.loads(row["proof"])
        kinds[row["kind"]] = {**latest, "noticeAcknowledged": row["acknowledged_at"] is not None,
                               "receiptFile": receipt_name(row["kind"])}
    summary = latest or next((v for v in kinds.values() if v.get("recoveryState")), kinds[CROSS_LOGIN])
    return {**summary, "byKind": kinds, "armedAt": utc_time(active["armed_at"]),
            "reminderEnabled": bool(active["notify"]), "requiresDifferentAccount": bool(active["excluded_identity"]),
            "requiresCrossLogin": bool(active["cross_login_only"])}


def export_result(path, text):
    staged = path.with_suffix(".tmp")
    with staged.open("w", encoding="utf-8", newline="\n") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
    staged.replace(path)


def verify_next(db, reader, directory, now):
    active = trial(db)
    if not active:
        return
    saved = db.execute("SELECT kind,proof FROM release_receipts WHERE build=?", (runtime_digest(),)).fetchall()
    for row in saved:
        path = directory / receipt_name(row["kind"])
        if not path.exists():
            export_result(path, row["proof"])
    if len(saved) == len(LABELS) or (active["cross_login_only"] and saved):
        return
    # A check belongs to this executable build. Old jobs, manual backfills,
    # test jobs and incomplete dispatch evidence cannot release the reminder.
    job = db.execute(f"""SELECT j.*, p.ended_at AS failed_at, p.owner_user_key, p.login_binding, {KIND_SQL} AS kind,
                                c.registered_at AS enrolled, c.initial_due,
                                c.allowed_at_enrollment, c.allowed_at_submission
        FROM project_turns p JOIN desktop_jobs j ON p.job_id=j.id
        JOIN release_checks c ON c.job_id=j.id JOIN release_trials r ON r.build=c.build
        WHERE {NATURAL_FAILURE} AND r.build=? AND c.allowed_at_submission IS NOT NULL AND c.next_check<=?
          AND NOT EXISTS (SELECT 1 FROM release_receipts rr WHERE rr.build=c.build AND rr.kind={KIND_SQL})
          AND p.decision='registered' AND j.thread_id=p.thread_id AND j.expected_turn=p.turn_id
          AND j.account_key=p.account_key AND j.state='delivered'
          AND j.delivered_turn<>j.expected_turn AND j.test_mode=0
        ORDER BY p.ended_at LIMIT 1""", (runtime_digest(), now)).fetchone()
    if not job:
        return
    db.execute("UPDATE release_checks SET next_check=? WHERE build=? AND job_id=?",
               (now + 60, runtime_digest(), job["id"]))
    db.commit()
    try:
        with reader() as rpc:
            require_identity(rpc, job["account_key"], job["owner_user_key"])
            thread = rpc.request("thread/read", {"threadId": job["thread_id"], "includeTurns": False})["thread"]
            resumed = verify_native(job, rpc, Path(thread["cwd"]))
    except (Unavailable, ValueError, TypeError, KeyError):
        return
    started = resumed["startedAt"]
    if resumed.get("status") not in ("inProgress", "completed") or not (
        active["armed_at"] <= job["failed_at"] <= job["enrolled"] <= job["allowed_at_submission"]
        and max(job["due_at"], job["initial_due"], job["allowed_at_submission"]) <= started <= now
    ):
        return
    permission = job["allowed_at_enrollment"]
    result = {
        "status": "verified", "version": VERSION, "runtimeSHA256": runtime_digest(),
        "armedAt": utc_time(active["armed_at"]), "threadId": job["thread_id"],
        "failedTurnId": job["expected_turn"], "recoveryTurnId": resumed["id"],
        "failureCode": "usageLimitExceeded", "failureAt": utc_time(job["failed_at"]),
        "registeredAutomaticallyAt": utc_time(job["enrolled"]),
        "ordinaryUsageAllowedAtEnrollment": bool(permission) if permission is not None else None,
        "initialRecoveryCheckAt": utc_time(job["initial_due"]),
        "originalAccountAllowanceConfirmedAt": utc_time(job["allowed_at_submission"]),
        "recoveryTurnStartedAt": utc_time(started), "verifiedAt": utc_time(now),
        "nativeRecoveryInputs": 1, "duplicateMarkerInQueue": False, "backgroundInferenceRequests": 0,
        "differentAccountVerified": bool(active["excluded_identity"]), "kind": job["kind"],
        "loginAttribution": job["login_binding"], "crossLoginVerified": job["login_binding"] == "cross_login",
    }
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    inserted = db.execute("""INSERT OR IGNORE INTO release_receipts(build,kind,proof,verified_at)
        VALUES (?,?,?,?)""", (runtime_digest(), job["kind"], text, now)).rowcount
    db.commit()
    if inserted:
        export_result(directory / receipt_name(job["kind"]), text)


def pending_notice(db, kind=None):
    active = trial(db)
    if not active or not active["notify"]:
        return None
    rows = db.execute("""SELECT rr.*,r.note,r.discussion FROM release_receipts rr
        JOIN release_trials r ON rr.build=r.build WHERE rr.build=? AND rr.acknowledged_at IS NULL
        AND (? IS NULL OR rr.kind=?) ORDER BY rr.notice_due,rr.verified_at,rr.kind""",
        (runtime_digest(), kind, kind))
    for row in rows:
        proof = json.loads(row["proof"])
        if (proof.get("status") == "verified" and proof.get("runtimeSHA256") == runtime_digest()
                and proof.get("kind") == row["kind"]):
            return row
    return None


def maybe_notify(db, state, launch, now):
    active = pending_notice(db)
    if not active or active["notice_due"] > now:
        return
    # The notice runs in its own interactive process. If the desktop closes
    # before acknowledgement, a subsequent scheduled check can show it again.
    try:
        with writer_lock(state / "notice.lock"):
            claimed = db.execute("""UPDATE release_receipts SET notice_due=? WHERE build=? AND kind=?
                AND acknowledged_at IS NULL AND notice_due<=?""",
                (now + 300, runtime_digest(), active["kind"], now)).rowcount
            db.commit()
    except ValueError:
        return
    if claimed:
        launch(active["kind"])


def show_native_notice(message, discussion):
    buttons = 3 if discussion else 1  # Yes/No/Cancel or OK/Cancel
    return ctypes.windll.user32.MessageBoxW(None, message, "Codex 额度续跑实测通过", 0x10000 | 0x40 | buttons)


def display_notice(db, state, ask=show_native_notice, open_link=None, kind=None):
    try:
        with writer_lock(state / "notice.lock"):
            active = pending_notice(db, kind)
            if not active:
                return
            kind = active["kind"]
            message = f"{VERSION} {LABELS[kind]}已通过。已核对原聊天的额度中断和唯一恢复回合。\n回执保存在 {state / receipt_name(kind)}。"
            if active["note"]:
                message += "\n\n" + active["note"]
            discussion = active["discussion"]
            if discussion:
                message += "\n\n现在打开讨论聊天吗？选择“取消”可稍后提醒。"
            choice = ask(message, discussion)
            if discussion and choice == 6:  # Yes
                (open_link or os.startfile)("codex://threads/" + str(uuid.UUID(discussion)))
            now = int(time.time())
            if choice in ((6, 7) if discussion else (1,)):
                db.execute("UPDATE release_receipts SET acknowledged_at=? WHERE build=? AND kind=?",
                           (now, runtime_digest(), kind))
            else:
                db.execute("UPDATE release_receipts SET notice_due=? WHERE build=? AND kind=?",
                           (now + 3600, runtime_digest(), kind))
            db.commit()
    except ValueError:
        return
