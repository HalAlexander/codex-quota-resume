"""Optional turn attribution for two local users of the same Codex workspace."""

import stat
import time
from dataclasses import replace

from codex_rpc import Unavailable, active_identity

SECOND = 1_000_000_000
SHARED_BINDINGS = ("cross_login", "unknown_creator")


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS paired_logins (
        workspace TEXT NOT NULL, user TEXT PRIMARY KEY, approved_ns INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS login_intervals (
        first_ns INTEGER PRIMARY KEY, through_ns INTEGER NOT NULL,
        workspace TEXT NOT NULL, user TEXT NOT NULL, credential_generation TEXT
    )""")
    if "credential_generation" not in {column[1] for column in db.execute("PRAGMA table_info(login_intervals)")}:
        db.execute("ALTER TABLE login_intervals ADD COLUMN credential_generation TEXT")


def paired(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='paired_logins'").fetchone():
        return {}, 0
    rows = db.execute("SELECT workspace,user,approved_ns FROM paired_logins").fetchall()
    return {(workspace, user): approved for workspace, user, approved in rows}, max((r[2] for r in rows), default=0)


def approve_login(db, identity, now_ns):
    db.execute("BEGIN IMMEDIATE")
    approved, _ = paired(db)
    if identity not in approved and (len(approved) == 2 or any(key[0] != identity[0] for key in approved)):
        db.rollback()
        raise ValueError("Pair two different logins in the same workspace. Clear the existing pair first.")
    db.execute("INSERT OR IGNORE INTO paired_logins VALUES (?,?,?)", (*identity, now_ns))
    db.commit()


def clear_pair(db):
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM paired_logins")
    db.execute("DELETE FROM login_intervals")
    db.execute("""UPDATE desktop_jobs SET state='cancelled',last_reason='local_pair_revoked'
        WHERE state='pending' AND id IN (SELECT job_id FROM project_turns WHERE login_binding IN (?,?))""",
        SHARED_BINDINGS)
    db.execute("""UPDATE project_turns SET decision='superseded'
        WHERE login_binding IN (?,?) AND decision IN ('observed','retry','waiting_account')""", SHARED_BINDINGS)
    db.commit()


def pair_covers(db, identity, began_ns):
    approved, since = paired(db)
    return len(approved) == 2 and identity in approved and began_ns is not None and began_ns >= since


def file_generation(home):
    """Only filesystem metadata. Never open the login file or copy its credentials."""
    try:
        stamp = (home / "auth.json").stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(stamp.st_mode):
        return None
    return (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size)


def read_file_login(rpc):
    config = rpc.request("config/read", {"includeLayers": False}).get("config") or {}
    if config.get("cli_auth_credentials_store", "file") not in ("file", None):
        raise Unavailable("Local account pairing requires Codex's file-backed login mode")
    return active_identity(rpc)


def generation_key(stamp):
    return ":".join(str(value) for value in stamp)


class LoginIntervals:
    """Record one identity read on startup or a change of the saved-login file."""

    def __init__(self, home):
        self.home = home
        self.generation = None
        self.scope = None
        self.interval = None
        self.through = self.retry_at = 0

    def save(self, db):
        if self.interval:
            first, identity = self.interval
            db.execute("""INSERT INTO login_intervals VALUES (?,?,?,?,?) ON CONFLICT(first_ns)
                DO UPDATE SET through_ns=max(through_ns,excluded.through_ns)
                WHERE login_intervals.workspace=excluded.workspace AND login_intervals.user=excluded.user""",
                (first, self.through, *identity, generation_key(self.generation)))
            db.commit()

    def sample(self, db, reader):
        approved, since = paired(db)
        if len(approved) != 2:
            self.scope = self.generation = self.interval = None
            return
        now = time.time_ns()
        generation = file_generation(self.home)
        first = now
        if self.scope == approved and self.generation == generation:
            if self.interval:
                if self.through <= now:
                    self.through = now
                    return
                self.save(db)
                self.interval = None
            elif now < self.retry_at:
                return
        else:
            if self.scope == approved:
                if generation and self.interval and self.through <= generation[2] <= now:
                    # The current file was written after an observed older generation.
                    # Do not extrapolate across the gap for that older login.
                    first = generation[2]
                self.save(db)
            self.interval = None
        self.scope, self.generation = approved, generation
        self.retry_at = now + 60 * SECOND
        if generation is None:
            return
        try:
            with reader() as rpc:
                identity = read_file_login(rpc)
        except Unavailable:
            return
        confirmed_by = time.time_ns()
        if identity not in approved or file_generation(self.home) != generation or confirmed_by < now:
            return
        # Continue the durable observed interval when the same saved login file
        # and the same confirmed identity survive a watcher restart.
        saved = db.execute("""SELECT min(first_ns) FROM login_intervals WHERE credential_generation=?
            AND workspace=? AND user=? AND first_ns>=? AND through_ns<=?""",
            (generation_key(generation), *identity, since, confirmed_by)).fetchone()[0]
        self.interval = (saved if saved is not None else max(since, first), identity)
        self.through = confirmed_by
        self.save(db)


def attribute(db, turn, ended, ended_ns=None):
    approved, since = paired(db)
    creator = turn.creator_identity or (turn.account or None, turn.owner_user_key)
    finish_ns = ended_ns if ended_ns is not None else (ended + 1) * SECOND - 1
    if len(approved) != 2 or finish_ns < since:
        return turn
    if not any(all(recorded is None or recorded == allowed for recorded, allowed in zip(creator, identity))
               for identity in approved):
        # A known different owner retains the standard owner-only recovery.
        return turn
    start_ns = turn.started_ns if turn.started_ns is not None else turn.started_at * SECOND
    if finish_ns < start_ns:
        return replace(turn, owner_user_key=None, login_binding="unconfirmed")
    matches = db.execute("""SELECT DISTINCT workspace,user FROM login_intervals
        WHERE first_ns>=? AND first_ns<=? AND through_ns>=?""", (since, start_ns, finish_ns)).fetchall()
    if len(matches) == 1 and (identity := tuple(matches[0])) in approved:
        if all(creator) and identity != creator:
            binding = "cross_login"
        else:
            binding = "observed" if turn.owner_user_key else "unknown_creator"
        return replace(turn, account=identity[0], owner_user_key=identity[1], login_binding=binding)
    return replace(turn, owner_user_key=None, login_binding="unconfirmed")
