"""Incremental read-only observation of local desktop session records."""

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from codex_rpc import Unavailable, identity_key

SOURCES = {"user", "agent_created_thread"}
DELEGATION = re.compile(r"<codex_delegation>\n  <source_thread_id>"
                        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                        r"</source_thread_id>\n  <input>(.*)</input>\n</codex_delegation>", re.DOTALL)


def project_matches(cwd, project):
    if not project:
        return True
    if not isinstance(cwd, (str, Path)) or not Path(cwd).is_absolute():
        return False
    return os.path.normcase(os.path.normpath(cwd)) == os.path.normcase(os.path.normpath(project))


def recorded_ns(record, second):
    value = record.get("timestamp")
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timestamp.tzinfo and int(timestamp.timestamp()) == second:
                return second * 1_000_000_000 + timestamp.microsecond * 1_000
        except ValueError:
            pass
    return None


@dataclass
class Turn:
    thread_id: str
    turn_id: str
    account: str
    started_at: int
    scoped: bool = False
    pending_tools: set = field(default_factory=set)
    cwd: str = ""
    owner_user_key: str | None = None
    started_ns: int | None = None
    completed_ns: int | None = None
    creator_identity: tuple[str | None, str | None] | None = None
    login_binding: str = "creator"
    handoff_digest: str | None = None
    handoff_matched: bool | None = None


@dataclass
class Session:
    thread_id: str
    account: str
    offset: int
    cwd: str
    owner_user_key: str | None
    creator_identity: tuple[str | None, str | None]
    head: tuple[int, str] | None = None
    turn: Turn | None = None


class DesktopRollouts:
    def __init__(self, directory, cutoff, project=None):
        self.directory = directory
        self.cutoff = cutoff
        self.project = project
        self.sessions = {}
        self.handoffs = {}
        self.user_starts = {}
        self.starts_changed = False

    def open_session(self, stream):
        line = stream.readline()
        if not line.endswith(b"\n"):
            return None
        record = json.loads(line)
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            return False
        meta = record.get("payload")
        if not isinstance(meta, dict) or (
            meta.get("originator") != "Codex Desktop" or meta.get("thread_source") not in SOURCES
            or meta.get("model_provider") != "openai"
        ):
            return False
        creator = []
        for field in ("creator_account_id", "creator_user_id"):
            try:
                creator.append(identity_key(meta.get(field)))
            except Unavailable:
                creator.append(None)
        account, user = creator if meta.get("account_scoped") is True else (None, None)
        return Session(str(uuid.UUID(str(meta.get("id")))), account or "", stream.tell(), meta.get("cwd") or "",
                       user, tuple(creator))

    def observe(self, session, record):
        kind = record.get("type")
        payload = record.get("payload") or {}
        event = payload.get("type")
        if kind == "event_msg" and event == "task_started":
            session.turn = None
            started, turn_id = payload.get("started_at"), payload.get("turn_id")
            if type(started) is not int or not isinstance(turn_id, str):
                return
            session.head = (started, turn_id)
            attribution = payload.get("turn_attribution") or {}
            trigger = attribution.get("turn_trigger")
            direct = (attribution.get("turn_id") == turn_id and not attribution.get("parent_turn_id")
                      and not attribution.get("initiating_agent_path") and payload.get("root_turn_id") == turn_id)
            if direct and trigger in ("composer", "remote_android"):
                # Mobile input can supersede a pending desktop recovery without
                # becoming a new enrollment source.
                start_ns = recorded_ns(record, started) or started * 1_000_000_000
                previous = self.user_starts.get(session.thread_id)
                if previous is None or start_ns > previous[0]:
                    self.user_starts[session.thread_id] = (start_ns, str(uuid.UUID(turn_id)))
                    self.starts_changed = True
            handoff = self.handoffs.get(session.thread_id) if trigger == "app_tool_send_message" else None
            allowed_handoff = (handoff and handoff["issued_at"] <= started <= handoff["expires_at"]
                               and handoff["matched_turn"] in (None, turn_id))
            if (direct and trigger == "composer") or (allowed_handoff and attribution.get("turn_id") == turn_id):
                session.turn = Turn(session.thread_id, str(uuid.UUID(turn_id)), session.account, started,
                                    owner_user_key=session.owner_user_key, started_ns=recorded_ns(record, started),
                                    creator_identity=session.creator_identity,
                                    handoff_digest=handoff["input_sha256"] if allowed_handoff else None)
            return
        turn = session.turn
        if turn is None:
            return
        if kind == "turn_context" and payload.get("turn_id") == turn.turn_id:
            cwd = payload.get("cwd")
            turn.scoped = isinstance(cwd, str) and Path(cwd).is_absolute() and project_matches(cwd, self.project)
            turn.cwd = cwd if isinstance(cwd, str) else ""
        if (turn.handoff_digest and turn.handoff_matched is None and kind == "response_item"
                and event == "message" and payload.get("role") == "user"):
            parts = payload.get("content") or []
            turn.handoff_matched = False
            if (parts and all(isinstance(item, dict) and item.get("type") == "input_text"
                              and isinstance(item.get("text"), str) for item in parts)):
                digest = hashlib.sha256("".join(item["text"] for item in parts).encode("utf-8")).hexdigest()
                turn.handoff_matched = digest == turn.handoff_digest
        if (turn.handoff_digest and kind == "response_item" and event == "function_call_output"
                and payload.get("call_id") in (None, "") and isinstance(payload.get("output"), str)):
            delegation = DELEGATION.fullmatch(payload["output"])
            if delegation and hashlib.sha256(delegation[1].encode("utf-8")).hexdigest() == turn.handoff_digest:
                turn.handoff_matched = True
        if kind == "response_item" and isinstance(payload.get("call_id"), str):
            if event in ("function_call", "custom_tool_call"):
                turn.pending_tools.add(payload["call_id"])
            elif event in ("function_call_output", "custom_tool_call_output"):
                turn.pending_tools.discard(payload["call_id"])
        if kind != "event_msg" or event not in ("task_complete", "turn_aborted") or payload.get("turn_id") != turn.turn_id:
            return
        session.turn = None
        ended = payload.get("completed_at")
        if type(ended) is not int and event == "turn_aborted" and isinstance(record.get("timestamp"), str):
            ended = int(datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp())
        if not turn.scoped or type(ended) is not int or (turn.handoff_digest and not turn.handoff_matched):
            return
        turn.completed_ns = recorded_ns(record, ended)
        error = payload.get("error")
        if event == "turn_aborted":
            outcome = "interrupted"
        elif not error:
            outcome = "completed"
        elif error.get("codex_error_info") != "usage_limit_exceeded":
            outcome = "other_failure"
        elif turn.pending_tools:
            outcome = "quota_failure_with_pending_tools"
        else:
            outcome = "quota_failure"
        return turn, ended, outcome

    def scan(self):
        for path in self.directory.rglob("rollout-*.jsonl"):
            session = self.sessions.get(path)
            if session is False:
                continue
            try:
                stat = path.stat()
                if stat.st_mtime < self.cutoff - 1 or (session is not None and stat.st_size == session.offset):
                    continue
                with path.open("rb") as stream:
                    if session is None or stat.st_size < session.offset:
                        session = self.open_session(stream)
                        if session is None:
                            continue
                        self.sessions[path] = session
                        if session is False:
                            continue
                    stream.seek(session.offset)
                    while line := stream.readline():
                        if not line.endswith(b"\n"):
                            break
                        session.offset = stream.tell()
                        try:
                            outcome = self.observe(session, json.loads(line))
                        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                            session.turn = None
                            continue
                        if outcome is not None:
                            yield outcome
            except (OSError, ValueError, KeyError, TypeError, Unavailable):
                continue
