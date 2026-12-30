"""Release-specific authorization, evidence, portability and notification checks."""

import hashlib
import json
import os
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import test_switch as fixtures

sys.path.insert(0, str(fixtures.APP.parent))
import build_release
import local_logins
from codex_rpc import identity_key
from events import DesktopRollouts, Turn, project_matches
from quota_switch import (DesktopLocator, DesktopReads, LOGIN_FALLBACK, NS, approve_handoff, control, cycle,
                          describe, find_backfill, process_image, request_backfill, selected_project, set_project,
                          verification_label)
from release_info import VERSION, default_home, default_state, runtime_digest
from verification import configure_notice, current, display_notice, maybe_notify, receipt_name, verify_next


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.QuotaSwitchTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def complete(self):
        c = self.case
        c.step(20)
        c.client.recover()
        c.step(55)
        c.client.receipt = True
        c.step(56)
        verify_next(c.db, c.client.read, c.state, 57)

    def test_portable_home_and_private_state(self):
        path = self.case.root
        with patch.dict(os.environ, {"CODEX_HOME": str(path / "profile"), "LOCALAPPDATA": str(path)}):
            self.assertEqual(default_home(), path / "profile")
            self.assertEqual(default_state(), path / "CodexQuotaResume" / "state")
        with patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.home", return_value=path):
            self.assertEqual(default_home(), path / ".codex")
        self.assertEqual(len(runtime_digest()), 64)

    def test_archive_is_reproducible_and_never_picks_up_adjacent_private_files(self):
        folder = self.case.root / 'source'
        for name in build_release.FILES:
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(build_release.ROOT / name, target)
        for name in ('watcher.sqlite3', 'app/watcher.log', 'tests/private-session.jsonl'):
            (folder / name).write_text('private test sentinel', encoding='utf-8')
        with patch.object(build_release, 'ROOT', folder):
            first, checksum = build_release.build(self.case.root / 'one')
            second, _ = build_release.build(self.case.root / 'two')
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(), checksum)
        self.assertEqual(first.with_suffix('.sha256').read_text().split(), [checksum, first.name])
        with ZipFile(first) as package:
            self.assertEqual(sorted(package.namelist()), sorted(first.stem + '/' + name for name in build_release.FILES))

    def test_running_desktop_reuses_verified_executable_until_process_changes(self):
        cli = self.case.root / 'codex.exe'
        cli.touch()
        desktop = self.case.root / 'desktop.exe'
        locate = DesktopLocator()
        with patch('quota_switch.discover_desktop', side_effect=[(20, desktop, cli), None]) as search:
            with patch('quota_switch.process_image', side_effect=[desktop, desktop.with_name('unrelated.exe')]):
                self.assertEqual(locate(), cli)
                self.assertEqual(locate(), cli)
                self.assertEqual(search.call_count, 1)
                self.assertIsNone(locate())
                self.assertEqual(search.call_count, 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows process image API')
    def test_current_process_image_is_readable_without_a_helper_process(self):
        image = process_image(os.getpid())
        self.assertTrue(image.is_absolute() and image.is_file())
        self.assertTrue(image.name.lower().startswith('python'))

    def test_specific_project_does_not_include_siblings_or_nested_projects(self):
        c = self.case
        c.write_rollout("user", "composer")
        self.assertTrue(list(DesktopRollouts(c.sessions, 0, c.root).scan()))
        self.assertEqual(list(DesktopRollouts(c.sessions, 0, c.root.parent).scan()), [])
        self.assertFalse(project_matches(str(c.root / "other"), c.root))
        self.assertFalse(project_matches(None, c.root))

    def test_scope_change_cancels_pending_and_keeps_enabled_preference(self):
        c = self.case
        c.step(20)
        set_project(c.db, c.root, 30 * NS)
        self.assertEqual(str(c.root), selected_project(c.db))
        self.assertEqual("cancelled", c.state_of_job()["state"])
        self.assertEqual(30 * NS, control(c.db)["activation"])
        set_project(c.db, c.root, 40 * NS)
        self.assertEqual(30 * NS, control(c.db)["activation"])
        c.client.recover()
        c.step(55)
        self.assertEqual(c.client.sends, [])

    def test_saved_source_and_native_head_must_both_match_scope(self):
        c = self.case
        set_project(c.db, c.root, 15 * NS)
        c.activation = control(c.db)["activation"]
        c.turn.cwd = str(c.root)
        c.step(20)
        self.assertIsNone(c.state_of_job())
        self.assertNotIn("account/rateLimits/read", c.client.methods)
        self.assertEqual(c.client.sends, [])

    def test_project_changed_at_final_preflight(self):
        c = self.case
        c.client.cwd = str(c.root)
        c.turn.cwd = str(c.root)
        set_project(c.db, c.root, 15 * NS)
        c.activation = control(c.db)["activation"]
        c.step(20)
        self.assertEqual("pending", c.state_of_job()["state"])
        c.client.recover()
        def move_chat():
            c.client.cwd = str(c.root / "another-project")
        c.client.handle_queue_read = move_chat
        c.step(55)
        self.assertEqual("cancelled", c.state_of_job()["state"])
        self.assertEqual(c.client.sends, [])

    def test_backfill_confirmation_rechecks_scope(self):
        c = self.case
        c.write_rollout("user", "composer")
        found = find_backfill(c.root, c.db, 25)
        other = c.root / "second"
        other.mkdir()
        set_project(c.db, other, 30 * NS)
        self.assertFalse(request_backfill(c.db, found[0], found[1], 31 * NS))
        self.assertEqual(find_backfill(c.root, c.db, 32), None)

    def test_two_logins_keep_independent_jobs_and_only_other_login_certifies_trial(self):
        c = self.case
        a = c.client
        thread, failed, resumed = (str(uuid.UUID(int=i)) for i in (11, 12, 13))
        b = fixtures.Codex(thread, failed, resumed, account='other-workspace', user='other-login')
        other_turn = Turn(thread, failed, identity_key(b.account), 2, owner_user_key=identity_key(b.user))
        source = fixtures.Source([(c.turn, 20, 'quota_failure'), (other_turn, 21, 'quota_failure')])
        configure_notice(c.db, 10, different_from=(identity_key(a.account), identity_key(a.user)))

        cycle(c.db, source, c.activation, a.read, a.start, 20)
        a.methods.clear()
        cycle(c.db, source, c.activation, a.read, a.start, 21)
        self.assertEqual(a.methods, ['account/read'])
        self.assertEqual(describe(c.db)['waitingForAccount'], 1)

        b.recover()
        cycle(c.db, source, c.activation, b.read, b.start, 55)
        self.assertEqual(b.methods, ['account/read'])
        self.assertEqual(describe(c.db)['waitingForAccount'], 2)
        cycle(c.db, source, c.activation, b.read, b.start, 81)
        cycle(c.db, source, c.activation, b.read, b.start, 82)
        b.receipt, b.recovery_started = True, 83
        cycle(c.db, source, c.activation, b.read, b.start, 83)
        verify_next(c.db, b.read, c.state, 84)
        self.assertEqual([thread], [target for target, _ in b.sends])
        self.assertFalse(a.sends)
        self.assertTrue(current(c.db)['differentAccountVerified'])
        self.assertEqual(current(c.db)['threadId'], thread)

        a.recover()
        cycle(c.db, source, c.activation, a.read, a.start, 115)
        cycle(c.db, source, c.activation, a.read, a.start, 116)
        self.assertEqual([fixtures.THREAD], [target for target, _ in a.sends])

    def test_wrong_user_in_shared_workspace_is_blocked_before_quota_or_chat_reads(self):
        c = self.case
        c.client.recover()
        c.client.user = 'other-login-on-same-workspace'
        c.step(20)
        self.assertEqual(c.client.methods, ['account/read'])
        self.assertIsNone(c.state_of_job())
        self.assertEqual(describe(c.db)['waitingForAccount'], 1)
        c.client.user = fixtures.USER
        c.step(80)
        c.step(81)
        self.assertEqual(len(c.client.sends), 1)

    def test_switch_during_claim_or_final_queue_read_never_submits(self):
        c = self.case
        c.step(20)
        c.client.recover()
        for now, queue_checks in ((55, 1), (115, 2)):
            c.client.user = fixtures.USER
            c.client.methods.clear()
            def switch_user():
                if c.client.methods.count('thread/queue/list') == queue_checks:
                    c.client.user = 'other-login-on-same-workspace'
            c.client.handle_queue_read = switch_user
            c.step(now)
            self.assertFalse(c.client.sends)
            self.assertEqual(c.state_of_job()['due_at'], now + 60)
            self.assertEqual(describe(c.db)['waitingForAccount'], 1)

    def test_legacy_unscoped_failure_is_visible_and_never_sent(self):
        c = self.case
        c.write_rollout('user', 'composer', account_scoped=False)
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(21)
        self.assertEqual(describe(c.db)['unverifiedAccount'], 1)
        self.assertFalse(c.client.methods)
        self.assertFalse(c.client.sends)
        self.assertIsNone(find_backfill(c.root, c.db, 25))

    def test_existing_observation_recovers_ownership_from_the_same_saved_turn(self):
        c = self.case
        c.db.execute('''INSERT INTO project_turns
            (thread_id,turn_id,account_key,started_at,ended_at,outcome) VALUES(?,?,?,?,?,'quota_failure')''',
            (fixtures.THREAD, fixtures.FAILED, c.turn.account, 1, 20))
        c.db.commit()
        c.step(20)
        owner = c.db.execute('SELECT owner_user_key FROM project_turns').fetchone()[0]
        self.assertEqual(owner, c.turn.owner_user_key)
        self.assertEqual(c.state_of_job()['state'], 'pending')

    def test_baseline_account_can_resume_without_releasing_different_account_notice(self):
        c = self.case
        configure_notice(c.db, 10, different_from=(identity_key(c.client.account), identity_key(c.client.user)))
        self.complete()
        self.assertEqual(len(c.client.sends), 1)
        self.assertTrue(current(c.db)['requiresDifferentAccount'])
        self.assertEqual(current(c.db)['status'], 'waiting_for_real_quota_failure')
        maybe_notify(c.db, c.state, lambda kind: self.fail('Reminder sent for the baseline login'), 60)

    def verify_recovery(self, ordinal, cross_login):
        c = self.case
        thread, failed, resumed = (str(uuid.UUID(int=100 * ordinal + n)) for n in (1, 2, 3))
        start = ordinal * 100
        client = fixtures.Codex(thread, failed, resumed, user='paired-login' if cross_login else fixtures.USER)
        client.reset = start + 30
        client.recovery_started = start + 46
        turn = Turn(thread, failed, identity_key(client.account), start + 1, owner_user_key=identity_key(fixtures.USER))
        source = fixtures.Source([(turn, start + 20, 'quota_failure')])
        c.db.execute('INSERT INTO login_intervals(first_ns,through_ns,workspace,user) VALUES (?,?,?,?)',
                     (start * NS, (start + 50) * NS, turn.account, identity_key(client.user)))
        c.db.commit()
        kind = 'cross_login' if cross_login else 'ordinary'
        cycle(c.db, source, c.activation, client.read, client.start, start + 20)
        if not (c.state / receipt_name(kind)).exists():
            self.assertEqual(current(c.db)['byKind'][kind]['status'], 'waiting_for_quota')
        client.recover()
        cycle(c.db, source, c.activation, client.read, client.start, start + 45)
        if not (c.state / receipt_name(kind)).exists():
            self.assertEqual(current(c.db)['byKind'][kind]['status'], 'waiting_for_native_receipt')
        client.receipt = True
        cycle(c.db, source, c.activation, client.read, client.start, start + 46)
        verify_next(c.db, client.read, c.state, start + 47)
        self.assertEqual([target for target, _ in client.sends], [thread])
        return thread

    def test_two_independent_receipts_notices_and_resumed_work_after_first_success(self):
        c = self.case
        self.approve_owned_pair()
        configure_notice(c.db, 10, 'Both logins')
        first = self.verify_recovery(1, False)
        original = (c.state / receipt_name('ordinary')).read_bytes()
        self.assertFalse((c.state / receipt_name('cross_login')).exists())
        self.assertEqual(current(c.db)['byKind']['cross_login']['status'], 'waiting_for_real_quota_failure')
        launches = []
        maybe_notify(c.db, c.state, launches.append, 148)
        with patch('verification.time.time', return_value=149):
            display_notice(c.db, c.state, ask=lambda *_: 2, kind='ordinary')
        second = self.verify_recovery(2, True)
        maybe_notify(c.db, c.state, launches.append, 248)
        display_notice(c.db, c.state, ask=lambda *_: 1, kind='cross_login')
        maybe_notify(c.db, c.state, launches.append, 3748)
        self.assertEqual(launches, ['ordinary', 'cross_login'])
        maybe_notify(c.db, c.state, launches.append, 3749)
        display_notice(c.db, c.state, ask=lambda *_: 1, kind='ordinary')
        self.assertEqual(launches, ['ordinary', 'cross_login', 'ordinary'])
        self.verify_recovery(3, False)
        by_kind = current(c.db)['byKind']
        self.assertEqual(by_kind['ordinary']['threadId'], first)
        self.assertEqual(by_kind['cross_login']['threadId'], second)
        self.assertFalse(by_kind['ordinary']['crossLoginVerified'])
        self.assertTrue(by_kind['cross_login']['crossLoginVerified'])
        self.assertTrue(all(v['noticeAcknowledged'] for v in by_kind.values()))
        self.assertEqual(verification_label(by_kind).count('已验证'), 2)
        self.assertEqual((c.state / receipt_name('ordinary')).read_bytes(), original)
        maybe_notify(c.db, c.state, lambda _: self.fail('Duplicate alert'), 5000)

    def test_cross_login_first_and_lost_file_recovery_do_not_block_ordinary_notice(self):
        c = self.case
        self.approve_owned_pair()
        configure_notice(c.db, 10)
        self.verify_recovery(1, True)
        cross_path = c.state / receipt_name('cross_login')
        cross_receipt = cross_path.read_bytes()
        cross_path.unlink()
        self.verify_recovery(2, False)
        self.assertEqual(cross_path.read_bytes(), cross_receipt)
        for kind in ('cross_login', 'ordinary'):
            content = json.loads((c.state / receipt_name(kind)).read_bytes())
            self.assertEqual(content['kind'], kind)
            self.assertEqual(content['runtimeSHA256'], runtime_digest())
        self.assertEqual(c.db.execute('SELECT count(*) FROM release_receipts').fetchone()[0], 2)
        self.assertEqual(c.db.execute('SELECT count(*) FROM switch_backfill').fetchone()[0], 0)

    def test_inactive_login_waits_locally_until_return_with_no_early_quota_read(self):
        c = self.case
        self.approve_owned_pair()
        tracker = local_logins.LoginIntervals(c.root)
        c.turn.started_at = 13
        source = fixtures.Source([])
        with patch('local_logins.file_generation') as stamp, patch('local_logins.time.time_ns') as clock:
            def tick(now):
                clock.return_value = now * NS
                cycle(c.db, source, c.activation, c.client.read, c.client.start, now, tracker)
            stamp.return_value = (1, 2, 10 * NS, 10 * NS, 5)
            tick(11)
            source.rows.append((c.turn, 20, 'quota_failure'))
            tick(21)
            source.rows.clear()
            c.client.user = 'paired-login'
            stamp.return_value = (1, 3, 30 * NS, 30 * NS, 7)
            tick(32)
            self.assertEqual(c.state_of_job()['due_at'], 55)
            tick(55)
            self.assertEqual(c.state_of_job()['due_at'], 55 + LOGIN_FALLBACK)
            self.assertEqual(current(c.db)['byKind']['ordinary']['status'], 'waiting_for_account')
            c.client.methods.clear()
            for instant in (60, 120, 360, 650):
                tick(instant)
            self.assertFalse(c.client.methods)
            c.client.user = fixtures.USER
            c.client.recover()
            stamp.return_value = (1, 4, 655 * NS, 655 * NS, 8)
            tick(660)
            self.assertEqual(len(c.client.sends), 1)

    def approve_owned_pair(self):
        c = self.case
        a = (identity_key(c.client.account), identity_key(c.client.user))
        b = (a[0], identity_key('paired-login'))
        local_logins.approve_login(c.db, a, 5 * NS)
        local_logins.approve_login(c.db, b, 9 * NS)
        return a, b

    def test_second_login_recovers_same_old_chat_after_its_own_allowance_refreshes(self):
        c = self.case
        a, b = self.approve_owned_pair()
        configure_notice(c.db, 10, different_from=a, cross_login_only=True)
        tracker = local_logins.LoginIntervals(c.root)
        source = fixtures.Source([])
        c.turn.started_at = 17
        c.turn.completed_ns = 20 * NS + 100
        with patch('local_logins.file_generation') as file_stamp, patch('local_logins.time.time_ns') as clock:
            file_stamp.return_value = (1, 1, 8 * NS, 8 * NS, 5)
            clock.return_value = 11 * NS
            cycle(c.db, source, c.activation, c.client.read, c.client.start, 11, tracker)
            self.assertNotIn('account/rateLimits/read', c.client.methods)
            c.client.user = 'paired-login'
            file_stamp.return_value = (1, 2, 15 * NS, 15 * NS, 5)
            source.rows.append((c.turn, 20, 'quota_failure'))
            clock.return_value = 21 * NS
            cycle(c.db, source, c.activation, c.client.read, c.client.start, 21, tracker)
            saved = c.db.execute('SELECT account_key, owner_user_key, login_binding FROM project_turns').fetchone()
            self.assertEqual(tuple(saved), (*b, 'cross_login'))
            self.assertEqual(c.state_of_job()['due_at'], 55)
            quota_checks = c.client.methods.count('account/rateLimits/read')
            c.client.user = fixtures.USER
            file_stamp.return_value = (1, 3, 47 * NS, 47 * NS, 5)
            clock.return_value = 55 * NS
            cycle(c.db, source, c.activation, c.client.read, c.client.start, 55, tracker)
            self.assertEqual(quota_checks, c.client.methods.count('account/rateLimits/read'))
            self.assertEqual(describe(c.db)['waitingForAccount'], 1)
            self.assertFalse(c.client.sends)
            c.client.user = 'paired-login'
            c.client.recover()
            file_stamp.return_value = (1, 4, 110 * NS, 110 * NS, 6)
            clock.return_value = 115 * NS
            cycle(c.db, source, c.activation, c.client.read, c.client.start, 115, tracker)
            c.client.receipt, c.client.recovery_started = True, 116
            clock.return_value = 116 * NS
            cycle(c.db, source, c.activation, c.client.read, c.client.start, 116, tracker)
            verify_next(c.db, c.client.read, c.state, 117)
        self.assertTrue(current(c.db)['crossLoginVerified'])
        self.assertEqual([fixtures.THREAD], [target for target, _ in c.client.sends])

    def test_unscoped_chat_can_recover_with_a_confirmed_turn_login(self):
        c = self.case
        _, b = self.approve_owned_pair()
        c.db.execute('INSERT INTO login_intervals(first_ns,through_ns,workspace,user) VALUES (?,?,?,?)', (10 * NS, 24 * NS, *b))
        c.db.commit()
        c.turn.account, c.turn.owner_user_key, c.turn.started_at = '', None, 11
        c.client.user = 'paired-login'
        configure_notice(c.db, 10, cross_login_only=True)
        self.complete()
        case = c.db.execute('SELECT login_binding FROM project_turns').fetchone()[0]
        self.assertEqual(case, 'unknown_creator')
        self.assertEqual(len(c.client.sends), 1)
        self.assertEqual(current(c.db)['status'], 'waiting_for_real_quota_failure')

    def test_unknown_creator_only_proves_ordinary_recovery_when_both_are_selected(self):
        c = self.case
        _, b = self.approve_owned_pair()
        c.db.execute('INSERT INTO login_intervals(first_ns,through_ns,workspace,user) VALUES (?,?,?,?)', (10 * NS, 24 * NS, *b))
        c.db.commit()
        c.turn.account, c.turn.owner_user_key, c.turn.started_at = '', None, 11
        c.client.user = 'paired-login'
        configure_notice(c.db, 10)
        self.complete()
        kinds = current(c.db)['byKind']
        self.assertEqual(kinds['ordinary']['status'], 'verified')
        self.assertEqual(kinds['ordinary']['loginAttribution'], 'unknown_creator')
        self.assertFalse(kinds['ordinary']['crossLoginVerified'])
        self.assertEqual(kinds['cross_login']['status'], 'waiting_for_real_quota_failure')

    def test_midturn_switch_or_unpaired_creator_cannot_be_assigned_to_new_login(self):
        c = self.case
        a, b = self.approve_owned_pair()
        c.db.executemany('INSERT INTO login_intervals(first_ns,through_ns,workspace,user) VALUES (?,?,?,?)',
                         [(10 * NS, 14 * NS, *a), (15 * NS, 24 * NS, *b)])
        c.db.commit()
        c.turn.started_at = 12
        c.client.user = 'paired-login'
        c.step(21)
        self.assertEqual(describe(c.db)['unverifiedAccount'], 1)
        self.assertFalse(c.client.methods)
        external = Turn(fixtures.THREAD, fixtures.FAILED, a[0], 17, owner_user_key=identity_key('third-person'))
        self.assertIs(local_logins.attribute(c.db, external, 20), external)
        with self.assertRaises(ValueError):
            local_logins.approve_login(c.db, (a[0], external.owner_user_key), 21 * NS)

    def test_revocation_between_preflight_and_send_cancels_cross_login_task(self):
        c = self.case
        _, b = self.approve_owned_pair()
        c.db.execute('INSERT INTO login_intervals(first_ns,through_ns,workspace,user) VALUES (?,?,?,?)', (10 * NS, 24 * NS, *b))
        c.db.commit()
        c.turn.started_at = 12
        c.client.user = 'paired-login'
        c.step(21)
        c.source = fixtures.Source([])
        c.client.recover()
        def revoke():
            if c.client.methods.count('thread/queue/list') == 2:
                local_logins.clear_pair(c.db)
        c.client.handle_queue_read = revoke
        c.step(55)
        self.assertEqual(c.state_of_job()['state'], 'cancelled')
        self.assertFalse(c.client.sends)
        self.assertEqual(describe(c.db)['pairedLocalLogins'], 0)

    def test_revocation_does_not_guess_the_login_of_a_previously_unconfirmed_turn(self):
        c = self.case
        self.approve_owned_pair()
        c.turn.started_at = 12
        c.step(21)
        self.assertEqual(describe(c.db)['unverifiedAccount'], 1)
        local_logins.clear_pair(c.db)
        c.client.recover()
        c.step(23)
        self.assertFalse(c.client.methods)
        self.assertIsNone(c.state_of_job())
        self.assertEqual(c.db.execute('SELECT login_binding FROM project_turns').fetchone()[0], 'unconfirmed')

    def test_unchanged_file_needs_only_one_identity_read_and_auth_file_is_never_opened(self):
        c = self.case
        self.approve_owned_pair()
        tracker = local_logins.LoginIntervals(c.root)
        auth = c.root / 'auth.json'
        auth.touch()
        with patch.object(Path, 'open', side_effect=AssertionError('read of the login file')):
            tracker.sample(c.db, c.client.read)
            tracker.sample(c.db, c.client.read)
        self.assertEqual(c.client.methods, ['config/read', 'account/read'])
        self.assertIsNotNone(tracker.interval)
        self.assertEqual(c.db.execute('SELECT count(*) FROM login_intervals').fetchone()[0], 1)

    def test_restart_keeps_observed_turn_covered_only_for_the_unchanged_login_generation(self):
        c = self.case
        self.approve_owned_pair()
        a = local_logins.LoginIntervals(c.root)
        b = local_logins.LoginIntervals(c.root)
        stamp = (1, 1, 9 * NS, 9 * NS, 5)
        with patch('local_logins.file_generation', return_value=stamp) as current_file, patch('local_logins.time.time_ns') as clock:
            clock.return_value=10 * NS
            a.sample(c.db,c.client.read)
            clock.return_value=25 * NS
            b.sample(c.db,c.client.read)
            self.assertEqual(a.interval,b.interval)
            self.assertEqual(c.db.execute('SELECT count(*) FROM login_intervals').fetchone()[0],1)
            current_file.return_value = (1, 2, 29 * NS, 29 * NS, 6)
            clock.return_value=30 * NS
            next_worker=local_logins.LoginIntervals(c.root)
            next_worker.sample(c.db,c.client.read)
            self.assertNotEqual(a.interval[0],next_worker.interval[0])

    def test_only_the_exact_user_authorized_api_handoff_can_register_once(self):
        c = self.case
        text = 'Inspect the selected configuration.'
        exact = hashlib.sha256(text.encode()).hexdigest()
        c.write_rollout('user', 'app_tool_send_message', submitted=text)
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(21)
        self.assertIsNone(c.state_of_job())
        approve_handoff(c.db, fixtures.THREAD, exact, 12)
        c.write_rollout('user', 'app_tool_send_message', submitted='Different message')
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(22)
        self.assertIsNone(c.state_of_job())
        c.write_rollout('user', 'app_tool_send_message', submitted=text, delegation_call_id='regular-tool-call')
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(22)
        self.assertIsNone(c.state_of_job())
        c.write_rollout('user', 'app_tool_send_message', submitted=text, delegation_call_id='')
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(23)
        self.assertEqual(c.state_of_job()['state'], 'pending')
        approve_handoff(c.db, fixtures.THREAD, exact, 24)
        self.assertEqual(c.db.execute('SELECT matched_turn FROM approved_handoffs').fetchone()[0], fixtures.FAILED)
        another = str(uuid.UUID(int=17))
        c.write_rollout('user', 'app_tool_send_message', turn_id=another, submitted=text)
        c.source = DesktopRollouts(c.sessions, 10)
        c.step(25)
        self.assertEqual(c.db.execute('SELECT count(*) FROM desktop_jobs').fetchone()[0], 1)

    def test_notification_waits_for_native_proof_and_is_acknowledged_once(self):
        c = self.case
        target = str(uuid.UUID(int=4))
        configure_notice(c.db, 10, "Synthetic private note", target)
        launches, links, messages = [], [], []
        maybe_notify(c.db, c.state, launches.append, 19)
        c.step(20)
        c.client.recover()
        c.step(55)
        maybe_notify(c.db, c.state, launches.append, 55)
        self.assertEqual(launches, [])
        c.client.receipt = True
        c.step(56)
        verify_next(c.db, c.client.read, c.state, 57)
        proof = current(c.db)
        self.assertEqual((proof["status"], proof["version"], proof["runtimeSHA256"]),
                         ("verified", VERSION, runtime_digest()))
        maybe_notify(c.db, c.state, launches.append, 57)
        maybe_notify(c.db, c.state, launches.append, 59)
        self.assertEqual(["ordinary"], launches)
        def accept(message, chat):
            messages.append(message)
            self.assertEqual(chat, target)
            return 6
        display_notice(c.db, c.state, ask=accept, open_link=links.append)
        display_notice(c.db, c.state, ask=accept, open_link=links.append)
        self.assertEqual(links, ["codex://threads/" + target])
        self.assertEqual(len(messages), 1)
        self.assertIn("Synthetic private note", messages[0])
        self.assertNotIn("Synthetic private note", (c.state / receipt_name()).read_text(encoding="utf-8"))

    def test_user_can_defer_and_receive_reminder_after_relaunch(self):
        c = self.case
        configure_notice(c.db, 10)
        self.complete()
        with patch("verification.time.time", return_value=60):
            display_notice(c.db, c.state, ask=lambda *_: 2)
        launches = []
        maybe_notify(c.db, c.state, launches.append, 3659)
        self.assertFalse(launches)
        maybe_notify(c.db, c.state, launches.append, 3660)
        self.assertTrue(launches)
        display_notice(c.db, c.state, ask=lambda *_: 1)
        self.assertIsNotNone(c.db.execute("SELECT acknowledged_at FROM release_receipts").fetchone()[0])

    def test_intervening_turn_or_interrupted_restart_cannot_certify_a_release(self):
        c = self.case
        c.step(20)
        c.client.recover()
        c.step(55)
        c.client.receipt = True
        c.step(56)
        real_request = c.client.request
        other = str(uuid.UUID(int=7))
        def history(method, params):
            if method == 'thread/items/list' and params['turnId'] == other:
                return {'data': []}
            data = real_request(method, params)
            if method == 'thread/turns/list' and params.get('limit') == 30:
                if intervened:
                    data['data'].insert(1, {'id': other, 'status': 'completed'})
                else:
                    data['data'][0]['status'] = 'interrupted'
            return data
        with patch.object(c.client, 'request', side_effect=history):
            for intervened, when in ((True, 57), (False, 120)):
                verify_next(c.db, c.client.read, c.state, when)
                self.assertNotEqual(current(c.db)['status'], 'verified')
        verify_next(c.db, c.client.read, c.state, 181)
        self.assertEqual(current(c.db)['status'], 'verified')

    def test_other_build_manual_file_and_missing_preflight_cannot_raise_reminder(self):
        c = self.case
        configure_notice(c.db, 10)
        (c.state / receipt_name()).write_text('{"status":"verified"}', encoding="utf-8")
        c.step(20)
        c.client.recover()
        c.step(55)
        c.client.receipt = True
        c.step(56)
        c.db.execute("UPDATE release_checks SET build=?", ("f" * 64,))
        c.db.commit()
        methods = len(c.client.methods)
        verify_next(c.db, c.client.read, c.state, 57)
        self.assertEqual(methods, len(c.client.methods))
        self.assertNotEqual(current(c.db)["status"], "verified")
        maybe_notify(c.db, c.state, lambda kind: self.fail("Notification without this build's proof"), 60)

    def test_invalid_discussion_is_rejected_without_arming_a_notification(self):
        c = self.case
        with self.assertRaises(ValueError):
            configure_notice(c.db, 10, "demo", "https://example.invalid")
        self.assertFalse(current(c.db)["reminderEnabled"])

    def test_read_transport_has_no_model_start_method(self):
        c = self.case
        for name in ("turn/start", "thread/queue/add", "thread/goal/set", "accountSession/switch", "account/logout"):
            with self.assertRaises(ValueError):
                DesktopReads(c.client).request(name)
        self.assertFalse(c.client.methods)
