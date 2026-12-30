import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import uuid

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from recovery import database
from events import Turn
from codex_rpc import Unavailable, account_key, identity_key
from quota_switch import (
    BACKFILL_WINDOW, DesktopReads, DesktopRollouts, NS, control, cycle, find_backfill,
    init, read_status, request_backfill, run_worker, toggle,
)
from verification import receipt_name, arm, current, verify_next


THREAD = str(uuid.UUID(int=1))
FAILED = str(uuid.UUID(int=2))
RESUMED = str(uuid.UUID(int=3))
ACCOUNT = "isolated-account"
USER = "isolated-login"
QUOTA_ERROR = {"message": "Your workspace is out of credits. Add credits to continue.",
               "codexErrorInfo": "usageLimitExceeded"}


class Source:
    def __init__(self, rows):
        self.rows = rows

    def scan(self):
        yield from self.rows


class Process:
    def __init__(self, result):
        self.result = result

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def wait(self, *, timeout):
        return self.result


class Codex:
    def __init__(self, thread=THREAD, failed=FAILED, resumed=RESUMED, account=ACCOUNT, user=USER):
        self.methods = []
        self.sends = []
        self.offline = False
        self.allowed = False
        self.account = account
        self.user = user
        self.thread = thread
        self.resumed = resumed
        self.recovery_started = 56
        self.reset = 40
        self.used = 100
        self.thread_source = "agent_created_thread"
        self.cwd = str(Path.cwd())
        self.parent = None
        self.latest = {"id": failed, "status": "failed", "error": QUOTA_ERROR}
        self.receipt = False
        self.exit = 0
        self.handle_queue_read = None
        self.queued = []

    @contextmanager
    def read(self):
        yield DesktopReads(self)

    def request(self, method, params):
        self.methods.append(method)
        if self.offline:
            raise Unavailable("Test connection is offline")
        if method == "config/read":
            return {"config": {"cli_auth_credentials_store": "file"}}
        if method == "account/read":
            if params != {"refreshToken": False}:
                raise AssertionError("Unexpected account metadata request")
            return {"account": {"type": "chatgpt"}, "userId": self.user,
                    "workspaceRouting": {"chatgptAccountId": self.account}}
        if method == "account/rateLimits/read":
            return {"accountId": self.account, "ordinaryUsageAllowed": self.allowed,
                    "rateLimits": {"primary": {"usedPercent": self.used, "resetsAt": self.reset}}}
        self._check_thread(params)
        if method == "thread/read":
            return {"thread": {"id": self.thread, "ephemeral": False, "threadSource": self.thread_source,
                               "parentThreadId": self.parent, "status": {"type": "notLoaded"}, "cwd": self.cwd}}
        if method == "thread/queue/list":
            if self.handle_queue_read:
                self.handle_queue_read()
            return {"data": self.queued}
        if method == "thread/turns/list":
            if self.receipt and (params["itemsView"] == "full" or params.get("limit") == 30):
                return {"data": [{"id": self.resumed, "status": "inProgress", "startedAt": self.recovery_started, "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": self.sends[0][1]}]},
                ]}, self.latest]}
            return {"data": [self.latest]}
        if method == "thread/items/list" and params["turnId"] == self.resumed:
            return {"data": [{"turnId": self.resumed, "item": {"type": "userMessage", "content": [
                {"type": "text", "text": self.sends[0][1]}
            ]}}]}
        raise AssertionError(method)

    def _check_thread(self, params):
        if params.get("threadId") != self.thread:
            raise AssertionError("Attempted a read in another chat")

    def start(self, thread, prompt):
        self.sends.append((thread, prompt))
        return Process(self.exit)

    def recover(self):
        self.allowed = True
        self.used = 0


class QuotaSwitchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="quota-switch-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.journal = self.state / "watcher.sqlite3"
        manager = database(self.journal)
        self.db = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        init(self.db)
        self.activation = toggle(self.db, 10 * NS)
        self.client = Codex()
        self.turn = Turn(THREAD, FAILED, account_key({"accountId": ACCOUNT}), 1, owner_user_key=identity_key(USER))
        self.source = Source([(self.turn, 20, "quota_failure")])

    def step(self, now):
        cycle(self.db, self.source, self.activation, self.client.read, self.client.start, now)

    def state_of_job(self):
        return self.db.execute("SELECT id, state, due_at FROM desktop_jobs").fetchone()

    def test_off_and_normal_or_historical_turns_have_no_rpc_or_recovery(self):
        self.source = Source([(self.turn, 8, "quota_failure"), (self.turn, 20, "completed"),
                              (self.turn, 21, "quota_failure_with_pending_tools")])
        self.step(22)
        self.assertIsNone(self.state_of_job())
        self.assertEqual(self.client.methods, [])
        toggle(self.db, 30 * NS)
        self.source = Source([(self.turn, 35, "quota_failure")])
        self.step(36)
        self.assertIsNone(self.state_of_job())
        self.assertEqual(self.client.methods, [])

    def test_existing_user_turn_waits_for_reset_then_starts_once_in_same_chat(self):
        self.step(20)
        self.assertEqual(tuple(self.state_of_job())[1:], ("pending", 55))
        self.step(54)
        self.assertEqual([], self.client.sends)
        self.assertEqual(1, self.client.methods.count("account/rateLimits/read"))
        self.client.recover()
        self.step(55)
        self.assertEqual("submitted", self.state_of_job()["state"])
        self.client.receipt = True
        self.step(56)
        self.assertEqual("delivered", self.state_of_job()["state"])
        self.step(70)
        self.assertEqual(1, len(self.client.sends))
        self.assertEqual(THREAD, self.client.sends[0][0])
        self.assertIn("QUOTA_RESUME_", self.client.sends[0][1])
        self.assertEqual(3, self.client.methods.count("account/rateLimits/read"))

    def test_reconnect_after_reset_recovers_from_the_persisted_failure(self):
        self.client.offline = True
        self.step(20)
        self.assertIsNone(self.state_of_job())
        self.source = Source([])
        self.step(79)
        self.assertEqual(["account/read"], self.client.methods)
        self.client.offline = False
        self.client.recover()
        self.step(80)
        self.assertEqual(80, self.state_of_job()["due_at"])
        self.step(81)
        self.assertEqual(1, len(self.client.sends))

    def test_unknown_reset_waits_for_confirmed_allowance(self):
        self.client.used = 25
        self.step(20)
        self.assertEqual(320, self.state_of_job()["due_at"])
        self.step(320)
        self.assertEqual("pending", self.state_of_job()["state"])
        self.assertEqual([], self.client.sends)
        self.client.recover()
        self.step(620)
        self.assertEqual(1, len(self.client.sends))

    def test_rearming_has_a_new_boundary_and_does_not_send_an_older_job(self):
        self.step(20)
        toggle(self.db, 30 * NS)
        self.activation = toggle(self.db, 32 * NS)
        self.client.recover()
        self.step(70)
        self.assertEqual("cancelled", self.state_of_job()["state"])
        self.assertEqual([], self.client.sends)

    def test_disabling_during_final_preflight_blocks_queueing(self):
        self.step(20)
        self.client.recover()

        def toggle_after_second_queue_check():
            if self.client.methods.count("thread/queue/list") == 2:
                toggle(self.db, 55 * NS)

        self.client.handle_queue_read = toggle_after_second_queue_check
        self.step(55)
        self.assertEqual("cancelled", self.state_of_job()["state"])
        self.assertEqual([], self.client.sends)

    def test_manual_input_or_account_switch_prevents_delivery(self):
        self.step(20)
        self.client.recover()
        self.client.account = "new-account"
        self.step(55)
        self.assertEqual("pending", self.state_of_job()["state"])
        self.client.account = ACCOUNT
        self.client.latest = {"id": RESUMED, "status": "completed"}
        self.step(355)
        self.assertEqual("cancelled", self.state_of_job()["state"])
        self.assertEqual([], self.client.sends)

    def append_start(self, trigger, started=22, turn_id=RESUMED, parent=None, partial=False):
        event = {"type": "event_msg", "payload": {
            "type": "task_started", "turn_id": turn_id, "started_at": started,
            "root_turn_id": parent or turn_id,
            "turn_attribution": {"turn_id": turn_id, "turn_trigger": trigger, "parent_turn_id": parent},
        }}
        with next(self.sessions.glob("rollout-*.jsonl")).open("ab") as stream:
            stream.write(json.dumps(event).encode())
            if not partial:
                stream.write(b"\n")

    def test_new_user_start_cancels_before_due_even_after_switch_with_no_rpc(self):
        self.write_rollout("user", "composer")
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(20)
        self.assertEqual(self.state_of_job()["state"], "pending")
        self.client.user = "another-login"
        self.client.methods.clear()
        self.append_start("composer", partial=True)
        self.step(23)
        self.assertEqual(self.state_of_job()["state"], "pending")
        with next(self.sessions.glob("rollout-*.jsonl")).open("ab") as stream:
            stream.write(b"\n")
        self.step(24)
        self.step(55)
        self.assertEqual(tuple(self.db.execute("SELECT state,last_reason FROM desktop_jobs").fetchone()),
                         ("cancelled", "human_takeover"))
        self.assertEqual(self.client.methods, [])
        self.assertFalse(self.client.sends)
        self.assertEqual(current(self.db)["status"], "waiting_for_real_quota_failure")

    def test_restart_recognizes_intervention_and_skips_pending_identity_probe(self):
        self.step(20)
        self.client.user = "different-login"
        self.step(55)
        self.assertEqual(current(self.db)["status"], "waiting_for_account")
        self.client.methods.clear()
        self.write_rollout("user", "composer")
        self.append_start("composer", started=56)
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(120)
        self.assertEqual(self.state_of_job()["state"], "cancelled")
        self.assertFalse(self.client.methods)
        self.assertEqual(self.db.execute("SELECT count(*) FROM desktop_jobs").fetchone()[0], 1)

    def test_direct_input_in_another_chat_keeps_original_deadline(self):
        self.step(20)
        original = tuple(self.state_of_job())
        self.client.methods.clear()
        self.write_rollout("user", "queue")
        self.append_start("composer")
        path = next(self.sessions.glob("rollout-*.jsonl"))
        other = str(uuid.UUID(int=4))
        path.write_text(path.read_text(encoding="utf-8").replace(THREAD, other), encoding="utf-8")
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(25)
        self.assertIn(other, self.source.user_starts)
        self.assertEqual(tuple(self.state_of_job()), original)
        self.assertFalse(self.client.methods)

    def test_takeover_while_waiting_for_login_skips_registration_on_return(self):
        self.write_rollout("user", "composer")
        self.source = DesktopRollouts(self.sessions, 10)
        self.client.user = "different-login"
        self.step(20)
        self.assertEqual(current(self.db)["status"], "waiting_for_account")
        self.assertIsNone(self.state_of_job())
        self.client.methods.clear()
        self.append_start("composer")
        self.step(23)
        self.client.user = USER
        self.step(90)
        self.assertEqual(self.db.execute("SELECT decision FROM project_turns").fetchone()[0], "superseded")
        self.assertIsNone(self.state_of_job())
        self.assertFalse(self.client.methods)
        self.assertFalse(self.client.sends)

    def test_handoff_or_child_does_not_impersonate_manual_takeover(self):
        self.write_rollout("user", "composer")
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(20)
        self.append_start("queue")
        self.append_start("composer", parent=FAILED)
        self.append_start("app_tool_send_message")
        self.append_start("composer", started=1)
        self.step(25)
        self.assertEqual(self.state_of_job()["state"], "pending")
        self.append_start("remote_android", started=26)
        self.step(26)
        self.assertEqual(self.state_of_job()["state"], "cancelled")
        self.assertFalse(self.client.sends)

    def test_out_of_order_file_delivery_and_late_tick_retire_unsent_candidates(self):
        self.write_rollout("user", "composer")
        self.append_start("composer", started=24)
        self.source = DesktopRollouts(self.sessions, 10)
        self.client.offline = True
        self.step(22)
        self.client.methods.clear()
        self.step(25)
        self.assertEqual(self.db.execute("SELECT decision FROM project_turns").fetchone()[0], "superseded")
        self.assertFalse(self.client.methods)
        self.assertIsNone(self.state_of_job())

    def test_takeover_in_first_scan_does_not_register_an_old_failure(self):
        self.write_rollout("user", "composer")
        self.append_start("composer")
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(23)
        self.assertEqual(self.db.execute("SELECT decision FROM project_turns").fetchone()[0], "superseded")
        self.assertFalse(self.client.methods)
        self.assertIsNone(self.state_of_job())

    def test_takeover_does_not_rewrite_an_already_submitted_job(self):
        self.write_rollout("user", "composer")
        self.source = DesktopRollouts(self.sessions, 10)
        self.step(20)
        self.client.recover()
        self.step(55)
        self.append_start("composer", started=56)
        self.step(57)
        self.assertEqual(self.state_of_job()["state"], "submitted")
        self.assertEqual(len(self.client.sends), 1)

    def test_unconfirmed_submission_only_checks_receipt(self):
        self.step(20)
        self.client.recover()
        self.client.exit = 1
        self.step(55)
        self.assertEqual("uncertain", self.state_of_job()["state"])
        self.step(56)
        self.step(80)
        self.assertEqual("uncertain", self.state_of_job()["state"])
        self.assertEqual(1, len(self.client.sends))

    def test_native_preflight_rejects_actual_subagents_before_reading_quota(self):
        self.client.parent = RESUMED
        self.step(20)
        self.assertEqual(["account/read", "thread/read"], self.client.methods)
        self.assertIsNone(self.state_of_job())

    def test_running_worker_off_never_looks_for_codex(self):
        toggle(self.db, 30 * NS)

        def forbidden():
            self.fail("An off worker must not even probe for Codex")

        run_worker(self.root, self.state, once=True, detect=forbidden)
        self.assertFalse(control(self.db)["activation"])
        self.assertGreater(control(self.db)["heartbeat"], 0)

    def test_enabled_worker_waits_locally_when_codex_is_closed(self):
        with patch("quota_switch.cycle") as recover:
            run_worker(self.root, self.state, once=True, detect=lambda: None)
        self.assertTrue(control(self.db)["activation"])
        self.assertFalse(control(self.db)["desktop_open"])
        recover.assert_not_called()

    def test_backfill_requires_an_explicit_request_and_accepts_only_that_old_turn(self):
        toggle(self.db, 30 * NS)
        self.source = Source([(self.turn, 20, "quota_failure"),
                              (Turn(THREAD, RESUMED, self.turn.account, 3), 21, "quota_failure")])
        self.step(31)
        self.assertIsNone(self.state_of_job())
        self.assertTrue(request_backfill(self.db, self.turn, 20, 32 * NS))
        self.activation = control(self.db)["activation"]
        self.assertFalse(request_backfill(self.db, self.turn, 20, 33 * NS))
        self.step(33)
        self.assertEqual("pending", self.state_of_job()["state"])
        self.client.recover()
        self.step(55)
        self.step(60)
        self.assertEqual(1, len(self.client.sends))
        self.assertEqual(1, self.db.execute("SELECT count(*) FROM desktop_jobs").fetchone()[0])

    def test_rejects_stale_failure_and_any_new_input_before_backfill_quota_read(self):
        toggle(self.db, 30 * NS)
        self.assertFalse(request_backfill(self.db, self.turn, 20, (21 + BACKFILL_WINDOW) * NS))
        self.assertFalse(control(self.db)["activation"])
        self.assertTrue(request_backfill(self.db, self.turn, 20, 31 * NS))
        self.activation = control(self.db)["activation"]
        self.client.queued = [{"id": "human-input"}]
        self.step(31)
        self.assertIsNone(self.state_of_job())
        self.assertNotIn("account/rateLimits/read", self.client.methods)
        self.assertEqual("superseded", self.db.execute("SELECT decision FROM project_turns").fetchone()[0])

    def test_backfill_search_omits_a_chat_after_a_newer_turn(self):
        self.write_rollout("agent_created_thread", "composer")
        index_entry = {"id": THREAD, "thread_name": "Isolated chat name"}
        (self.root / "session_index.jsonl").write_text(json.dumps(index_entry) + "\n", encoding="utf-8")
        found = find_backfill(self.root, self.db, 25)
        self.assertEqual((FAILED, 20, "Isolated chat name"), (found[0].turn_id, found[1], found[2]))
        path = next(self.sessions.glob("rollout-*.jsonl"))
        newer = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": RESUMED,
                 "root_turn_id": RESUMED, "started_at": 21,
                 "turn_attribution": {"turn_id": RESUMED, "turn_trigger": "composer"}}}
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(newer) + "\n")
        self.assertIsNone(find_backfill(self.root, self.db, 25))

    def test_status_does_not_create_a_missing_database_or_initialize_existing_tables(self):
        nonexistent = self.root / "absent"
        self.assertFalse(read_status(nonexistent)["enabled"])
        self.assertFalse(nonexistent.exists())
        self.assertTrue(read_status(self.state)["enabled"])

    def test_scheduler_launch_exits_immediately_if_switch_is_off(self):
        toggle(self.db, 30 * NS)
        run_worker(self.root, self.state, stop_when_idle=True, detect=lambda: self.fail("App probe while off"))
        self.assertEqual(0, read_status(self.state)["workerPid"])

    def test_periodic_repair_when_off_does_not_initialize_or_scan_anything(self):
        empty = self.root / "unused"
        entry = (APP / "quota_switch.py")
        subprocess.run([sys.executable, "-B", str(entry), "--home", str(empty), "--state", str(empty), "run"],
                       check=True, timeout=5)
        self.assertFalse(empty.exists())

    def test_armed_verification_is_local_until_a_real_delivery_receipt(self):
        arm(self.db, 10)
        verify_next(self.db, self.client.read, self.state, 19)
        self.assertEqual(self.client.methods, [])
        self.assertEqual(current(self.db)["status"], "waiting_for_real_quota_failure")
        self.step(20)
        verify_next(self.db, self.client.read, self.state, 40)
        self.assertEqual(1, self.client.methods.count("account/rateLimits/read"))
        self.assertFalse((self.state / receipt_name()).exists())
        self.client.recover()
        self.step(55)
        self.client.receipt = True
        self.step(56)
        verify_next(self.db, self.client.read, self.state, 57)
        proof = json.loads((self.state / receipt_name()).read_text(encoding="utf-8"))
        self.assertEqual(("verified", THREAD, FAILED, RESUMED, 1, 0), (
            proof["status"], proof["threadId"], proof["failedTurnId"], proof["recoveryTurnId"],
            proof["nativeRecoveryInputs"], proof["backgroundInferenceRequests"],
        ))
        self.assertIs(proof["ordinaryUsageAllowedAtEnrollment"], False)
        self.assertEqual(3, self.client.methods.count("account/rateLimits/read"))
        self.assertEqual(1, len(self.client.sends))

    def test_a_matching_input_still_in_the_queue_defers_live_verification(self):
        arm(self.db, 10)
        self.step(20)
        self.client.recover()
        self.step(55)
        self.client.receipt = True
        self.step(56)
        self.client.queued = [{"text": self.client.sends[0][1]}]
        verify_next(self.db, self.client.read, self.state, 57)
        self.assertFalse((self.state / receipt_name()).exists())
        self.client.queued = []
        verify_next(self.db, self.client.read, self.state, 117)
        self.assertEqual(current(self.db)["status"], "verified")
        self.assertEqual(1, len(self.client.sends))

    def test_manually_backfilled_failure_cannot_pass_the_live_trial(self):
        arm(self.db, 10)
        toggle(self.db, 30 * NS)
        self.assertTrue(request_backfill(self.db, self.turn, 20, 31 * NS))
        self.activation = control(self.db)["activation"]
        self.step(31)
        self.client.recover()
        self.step(55)
        self.client.receipt = True
        self.step(56)
        count = len(self.client.methods)
        verify_next(self.db, self.client.read, self.state, 57)
        self.assertEqual(len(self.client.methods), count)
        self.assertEqual(current(self.db)["status"], "waiting_for_real_quota_failure")
        self.assertFalse((self.state / receipt_name()).exists())

    def write_rollout(self, source, trigger, turn_id=FAILED, pending=False, account_scoped=True, submitted=None,
                      delegation_call_id=None):
        delegated = trigger == "app_tool_send_message"
        records = [
            {"type": "session_meta", "payload": {"id": THREAD, "model_provider": "openai",
              "originator": "Codex Desktop", "thread_source": source, "account_scoped": account_scoped,
              "creator_account_id": ACCOUNT, "creator_user_id": USER}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id,
              "root_turn_id": RESUMED if delegated else turn_id, "started_at": 15 if delegated else 1,
              "turn_attribution": {"turn_id": turn_id, "turn_trigger": trigger,
                                   "parent_turn_id": RESUMED if delegated else None}}},
            {"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": str(self.root)}},
        ]
        if submitted is not None and delegation_call_id is not None:
            records.append({"type": "response_item", "payload": {"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": "Project instructions"}]}})
            delegated_text = f"<codex_delegation>\n  <source_thread_id>{THREAD}</source_thread_id>\n  <input>{submitted}</input>\n</codex_delegation>"
            payload = {"type": "function_call_output", "output": delegated_text}
            if delegation_call_id:
                payload["call_id"] = delegation_call_id
            records.append({"type": "response_item", "payload": payload})
        elif submitted is not None:
            records.append({"type": "response_item", "payload": {"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": submitted}]}})
        if pending:
            records.append({"type": "response_item", "payload": {"type": "function_call", "call_id": "pending"}})
        records.append({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id,
            "completed_at": 20, "error": {"codex_error_info": "usage_limit_exceeded"}}})
        (self.sessions / f"rollout-{source}-{trigger}-{turn_id}.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def test_parser_accepts_owned_composer_turns_across_projects_and_ignores_queue_turns(self):
        self.write_rollout("agent_created_thread", "composer")
        self.write_rollout("user", "queue", RESUMED)
        self.write_rollout("subagent", "composer", RESUMED)
        self.write_rollout("user", "composer", RESUMED, pending=True)
        rows = list(DesktopRollouts(self.sessions, 10).scan())
        self.assertEqual({(FAILED, "quota_failure"), (RESUMED, "quota_failure_with_pending_tools")},
                         {(turn.turn_id, outcome) for turn, _, outcome in rows})


if __name__ == "__main__":
    unittest.main()
