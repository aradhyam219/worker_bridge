import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ordo_mentium import integration, project, recovery
from ordo_mentium.fixture import git


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base_dir = Path(self.temp.name)
        self.root = self.base_dir / 'repo'
        self.root.mkdir()
        git(self.root, 'init', '-q')
        git(self.root, 'config', 'user.name', 'Recovery Test')
        git(self.root, 'config', 'user.email', 'recovery@example.invalid')
        (self.root / 'app.txt').write_text('one\n', encoding='utf-8')
        git(self.root, 'add', '--', 'app.txt')
        git(self.root, 'commit', '-qm', 'initial')
        self.destination_head = git(self.root, 'rev-parse', 'HEAD')
        self.runs = self.base_dir / 'runs'
        self.runs.mkdir()
        patcher = patch.object(project, 'WORKTREES', self.base_dir / 'worktrees')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.supervisor_file = self.runs / 'supervisor.json'
        self.state = integration.start(self.root, self.supervisor_file, 'old-owner')
        self._subagent_seq = 0

    def subagent(self, status='needs_attention', *, supervisor='old-owner', billing='resolved',
               **extra):
        self._subagent_seq += 1
        subagent_id = f'{self._subagent_seq:032x}'
        directory = self.runs / subagent_id
        directory.mkdir()
        cost = None if billing == 'unresolved' else 0.5
        ledger = [{'generation': 'gen-1', 'usage': {'cost': cost}}]
        # Real subagent records carry usage (list), supervisor, backend and status.
        state = {'target': 'project', 'status': status, 'supervisor': supervisor,
                 'backend': 'live', 'base': self.state['head'],
                 'checkout': str(self.base_dir / 'subagent-checkout'), 'edit_paths': [],
                 'checks': [], 'settings': {'model': 'example/model', 'route': 'route',
                                            'effort': 'high'},
                 'usage': ledger, 'request_limit': 20, 'workspace': self.state['branch'],
                 'assignment': 'disposable recovery fixture', 'timeout_seconds': 300,
                 'execution': 'native', 'reason': None, 'summary': '', 'progress': None,
                 'verification': {'status': 'passed', 'passed': True}}
        state.update(extra)
        integration.save(directory / 'status.json', state)
        (directory / 'usage.json').write_text(json.dumps(ledger), encoding='utf-8')
        (directory / 'request-count.txt').write_text('1', encoding='utf-8')
        return subagent_id

    def load_subagent(self, subagent_id):
        return json.loads((self.runs / subagent_id / 'status.json').read_text(encoding='utf-8'))

    def direct_commit(self):
        checkout = Path(self.state['checkout'])
        (checkout / 'direct.txt').write_text('direct\n', encoding='utf-8')
        git(checkout, 'add', '--', 'direct.txt')
        git(checkout, 'commit', '-qm', 'direct commit outside Ordo Mentium')
        return git(checkout, 'rev-parse', 'HEAD')

    # -- diagnosis ---------------------------------------------------------
    def test_status_is_read_only_and_reports_drift_and_unfinished(self):
        subagent_id = self.subagent('ready_for_review')
        actual = self.direct_commit()
        before = {p: p.read_bytes() for p in
                  [self.supervisor_file, self.runs / subagent_id / 'status.json',
                   self.runs / subagent_id / 'usage.json']}
        report = recovery.diagnose(self.runs, self.root)
        self.assertTrue(report['drift']['detected'])
        self.assertEqual(report['drift']['recorded_head'], self.state['head'])
        self.assertEqual(report['drift']['actual_head'], actual)
        self.assertIn(subagent_id, report['unfinished_subagents'])
        self.assertTrue(any('drift' in b for b in report['blockers']))
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)

    def test_status_reports_damaged_subagent_and_preserves_it(self):
        subagent_id = self.subagent()
        damaged = self.runs / subagent_id / 'status.json'
        damaged.write_bytes(b'')
        report = recovery.diagnose(self.runs, self.root)
        self.assertTrue(any(row['file'] == str(damaged) for row in report['damaged']))
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(damaged.read_bytes(), b'')

    # -- owner transfer ------------------------------------------------------
    def test_transfer_including_unfinished_preserves_state_and_history(self):
        ready = self.subagent('ready_for_review')
        attention = self.subagent('needs_attention')
        accepted = self.subagent('accepted')
        self.state['pending'] = {'subagent_id': ready, 'sha256': 'a' * 64, 'status': 'staged',
                                  'base': self.state['head'], 'staged_at': 1.0, 'commands': [],
                                  'verification': None}
        self.state['integrated'] = [{'commit': 'f' * 40, 'subagent_id': ready}]
        integration.save(self.supervisor_file, self.state)
        result = recovery.transfer(self.runs, 'new-owner', expect_owner='old-owner')
        self.assertEqual(result['generation'], 1)
        live = integration.load(self.supervisor_file)
        self.assertEqual(live['owner'], 'new-owner')
        self.assertEqual(live['ownership_generation'], 1)
        self.assertEqual(live['pending'], self.state['pending'])
        self.assertEqual(live['integrated'], self.state['integrated'])
        self.assertEqual(live['head'], self.state['head'])
        self.assertEqual(live['owner_history'][0]['owner'], 'old-owner')
        for subagent_id in (ready, attention, accepted):
            self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'new-owner')
        archives = sorted((self.runs / 'supervisor-history').glob('*.json'))
        self.assertEqual(len(archives), 1)
        self.assertEqual(json.loads(archives[0].read_text())['owner'], 'old-owner')
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_safely_cancels_interrupted_running_subagent(self):
        # Under the project lock a persisted 'running' is a crashed ordo's
        # leftover, not a live subagent: transfer cancels it explicitly,
        # preserves its evidence, and does not block takeover forever.
        subagent_id = self.subagent('running', summary='partial evidence')
        before = (self.runs / subagent_id / 'status.json').read_bytes()
        report = recovery.diagnose(self.runs, self.root)
        self.assertIn(subagent_id, report['interrupted_subagents'])
        self.assertEqual((self.runs / subagent_id / 'status.json').read_bytes(), before)  # read-only
        result = recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(result['transferred_subagents'], [subagent_id])
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'cancelled')
        self.assertEqual(moved['supervisor'], 'new-owner')
        self.assertEqual(moved['ownership_generation'], 1)
        self.assertEqual(moved['summary'], 'partial evidence')
        self.assertIs(moved['replay_blocked'], True)
        self.assertIn('Previous Ordo Mentium process exited', moved['reason'])
        self.assertIn('interrupted_at', moved)
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_publishes_saved_outcomes_instead_of_cancelling(self):
        # A persisted 'running' with a valid agent_outcome completed its
        # prompt and was cut off in export: transfer publishes the outcome
        # (evidence preserved) instead of cancelling completed work. An
        # invalid outcome is no outcome and still cancels explicitly.
        ready = self.subagent('running', agent_outcome='ready_for_review',
                            reason='stale reason', summary='finished evidence')
        failed = self.subagent('running', agent_outcome='failed', reason='boom')
        invalid = self.subagent('running', agent_outcome='bogus', summary='partial evidence')
        result = recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(set(result['transferred_subagents']), {ready, failed, invalid})
        moved_ready = self.load_subagent(ready)
        self.assertEqual(moved_ready['status'], 'ready_for_review')
        self.assertIsNone(moved_ready['reason'])
        self.assertEqual(moved_ready['summary'], 'finished evidence')
        self.assertEqual((moved_ready['supervisor'], moved_ready['ownership_generation']),
                         ('new-owner', 1))
        self.assertFalse(moved_ready.get('replay_blocked'))
        moved_failed = self.load_subagent(failed)
        self.assertEqual(moved_failed['status'], 'failed')
        self.assertEqual(moved_failed['reason'], 'boom')
        self.assertEqual((moved_failed['supervisor'], moved_failed['ownership_generation']),
                         ('new-owner', 1))
        moved_invalid = self.load_subagent(invalid)
        self.assertEqual(moved_invalid['status'], 'cancelled')
        self.assertIn('Previous Ordo Mentium process exited', moved_invalid['reason'])
        self.assertIs(moved_invalid['replay_blocked'], True)
        for subagent_id in (ready, failed, invalid):
            self.assertNotIn('agent_outcome', self.load_subagent(subagent_id))
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_resume_publishes_outcome_of_already_transferred_subagent(self):
        subagent_id = self.subagent('running', agent_outcome='ready_for_review')
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'subagents': [subagent_id], 'started_at': 1.0})
        flipped = self.load_subagent(subagent_id)
        flipped.update(supervisor='new-owner', ownership_generation=1)
        integration.save(self.runs / subagent_id / 'status.json', flipped)
        recovery.transfer(self.runs, 'new-owner')
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'ready_for_review')
        self.assertNotIn('agent_outcome', moved)
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_refuses_saved_outcome_until_blockers_clear(self):
        # Publishing an outcome must not weaken the existing checks: running
        # verification, a pending export and unsettled billing each still
        # refuse the transfer and leave the record byte-for-byte untouched.
        subagent_id = self.subagent('running', agent_outcome='ready_for_review',
                                export_pending=True, verification={'status': 'running'})
        file = self.runs / subagent_id / 'status.json'
        before = file.read_bytes()
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(file.read_bytes(), before)
        state = self.load_subagent(subagent_id)
        state['verification'] = {'status': 'passed', 'passed': True}
        integration.save(file, state)
        before = file.read_bytes()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.transfer(self.runs, 'new-owner')
        self.assertTrue(any('export' in b for b in caught.exception.blockers))
        self.assertEqual(file.read_bytes(), before)
        state = self.load_subagent(subagent_id)
        state['export_pending'] = False
        integration.save(file, state)
        (self.runs / subagent_id / 'usage.json').write_text(
            json.dumps([{'generation': 'gen-1', 'usage': {'cost': None}}]), encoding='utf-8')
        before = file.read_bytes()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.transfer(self.runs, 'new-owner')
        self.assertTrue(any('billing' in b for b in caught.exception.blockers))
        self.assertEqual(file.read_bytes(), before)
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())
        (self.runs / subagent_id / 'usage.json').write_text(
            json.dumps([{'generation': 'gen-1', 'usage': {'cost': 0.5}}]), encoding='utf-8')
        recovery.transfer(self.runs, 'new-owner')
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'ready_for_review')
        self.assertNotIn('agent_outcome', moved)

    def test_transfer_refuses_interrupted_running_with_unresolved_evidence(self):
        # Interruption alone is safe to cancel; still-running verification,
        # an unexported candidate, or unsettled billing still refuse, and
        # the record is left untouched.
        cases = ({'verification': {'status': 'running'}}, {'export_pending': True},
                 {'billing': 'unresolved'})
        for extra in cases:
            with self.subTest(extra=extra):
                kwargs = dict(extra)
                billing = kwargs.pop('billing', 'resolved')
                subagent_id = self.subagent('running', billing=billing, **kwargs)
                before = (self.runs / subagent_id / 'status.json').read_bytes()
                with self.assertRaises(recovery.RecoveryError):
                    recovery.transfer(self.runs, 'new-owner')
                self.assertEqual((self.runs / subagent_id / 'status.json').read_bytes(), before)
                self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_ignores_historical_generation_subagents(self):
        # Subagents stamped with an older generation than the open supervisor
        # session are historical runs: not transferred, not blocking (even
        # with unresolved billing or a leftover 'running'), bytes untouched.
        self.state['ownership_generation'] = 1
        integration.save(self.supervisor_file, self.state)
        historical = self.subagent('accepted', ownership_generation=0, billing='unresolved')
        historical_running = self.subagent('running', ownership_generation=0, billing='unresolved')
        current = self.subagent('needs_attention', ownership_generation=1)
        before = {wid: (self.runs / wid / 'status.json').read_bytes()
                  for wid in (historical, historical_running)}
        result = recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(result['transferred_subagents'], [current])
        self.assertEqual(result['generation'], 2)
        for wid, content in before.items():
            self.assertEqual((self.runs / wid / 'status.json').read_bytes(), content)
        moved = self.load_subagent(current)
        self.assertEqual((moved['supervisor'], moved['ownership_generation']), ('new-owner', 2))

    def test_transfer_refuses_running_verification(self):
        self.subagent(verification={'status': 'running'})
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')

    def test_transfer_refuses_pending_export(self):
        self.subagent(export_pending=True)
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.transfer(self.runs, 'new-owner')
        self.assertTrue(any('export' in b for b in caught.exception.blockers))

    def test_transfer_refuses_uncertain_and_damaged_billing_without_override(self):
        subagent_id = self.subagent(billing='unresolved')
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.transfer(self.runs, 'new-owner')
        self.assertTrue(any('billing' in b for b in caught.exception.blockers))
        self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'old-owner')
        with self.assertRaises(TypeError):  # no override hatch at all
            recovery.transfer(self.runs, 'new-owner', allow_unresolved_billing=True)
        (self.runs / subagent_id / 'usage.json').write_bytes(b'not json')
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')

    def test_transfer_refuses_stale_expected_owner(self):
        self.subagent()
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner', expect_owner='someone-else')

    def test_interrupted_transfer_is_reported_and_resumed_to_same_owner_only(self):
        subagent_id = self.subagent()
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'subagents': [subagent_id], 'started_at': 1.0})
        flipped = self.load_subagent(subagent_id)
        flipped['supervisor'] = 'new-owner'
        flipped['ownership_generation'] = 1
        integration.save(self.runs / subagent_id / 'status.json', flipped)
        report = recovery.diagnose(self.runs, self.root)
        self.assertTrue(report['transfer_in_progress'])
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'different-owner')
        recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(integration.load(self.supervisor_file)['owner'], 'new-owner')
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_transfer_without_supervisor_record_moves_owned_subagents(self):
        subagent_id = self.subagent('ready_for_review')
        self.supervisor_file.unlink()
        result = recovery.transfer(self.runs, 'new-owner', expect_owner='old-owner')
        self.assertEqual(result['transferred_subagents'], [subagent_id])
        self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'new-owner')

    def test_multiple_transfers_and_closed_session(self):
        subagent_id = self.subagent('ready_for_review')
        recovery.transfer(self.runs, 'owner-2')
        result = recovery.transfer(self.runs, 'owner-3', expect_owner='owner-2')
        self.assertEqual(result['generation'], 2)
        self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'owner-3')
        self.assertEqual(len(list((self.runs / 'supervisor-history').glob('*.json'))), 2)
        closed = integration.load(self.supervisor_file)
        closed['closed'] = True
        integration.save(self.supervisor_file, closed)
        recovery.transfer(self.runs, 'owner-4', expect_owner='owner-3')
        live = integration.load(self.supervisor_file)
        self.assertTrue(live['closed'])
        self.assertEqual(live['owner'], 'owner-4')

    def test_prior_owner_subagent_does_not_block_or_move(self):
        prior = self.subagent('accepted', supervisor='previous-owner', billing='unresolved')
        current = self.subagent('needs_attention')
        recovery.transfer(self.runs, 'new-owner')
        self.assertEqual(self.load_subagent(current)['supervisor'], 'new-owner')
        self.assertEqual(self.load_subagent(prior)['supervisor'], 'previous-owner')

    def test_journal_blocks_mcp_project_acquire_until_removed(self):
        from ordo_mentium import server
        self.subagent()
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'subagents': [], 'started_at': 1.0})
        with patch.object(server, 'RUNS', self.runs):
            with self.assertRaises(ValueError) as caught:
                server.Project().acquire('old-owner')
        self.assertIn('journal', str(caught.exception).casefold())
        (self.runs / recovery.JOURNAL_NAME).unlink()
        with patch.object(server, 'RUNS', self.runs):
            claimed = server.Project()
            claimed.acquire('old-owner')
            claimed.release()

    def test_arbitrary_journal_is_never_replayed(self):
        subagent_id = self.subagent()
        before = (self.runs / subagent_id / 'status.json').read_bytes()
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
            'generation': '1', 'subagents': ['../../evil'], 'started_at': 1.0})
        report = recovery.diagnose(self.runs, self.root)
        self.assertTrue(report['transfer_in_progress'])
        self.assertTrue(report['journal_error'])
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')
        self.assertEqual((self.runs / subagent_id / 'status.json').read_bytes(), before)
        self.assertTrue((self.runs / recovery.JOURNAL_NAME).is_file())

    def test_journal_replay_refuses_subagent_outside_journaled_owners(self):
        subagent_id = self.subagent(supervisor='third-owner')
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'subagents': [subagent_id], 'started_at': 1.0})
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')

    # -- HEAD drift ------------------------------------------------------------
    def test_drift_blocks_supervisor_start_and_transfer_without_trusting_it(self):
        self.subagent()
        recorded = self.state['head']
        self.direct_commit()
        with self.assertRaises(ValueError) as caught:
            integration.start(self.root, self.supervisor_file, 'old-owner')
        self.assertIn('recover', str(caught.exception).casefold())
        self.assertEqual(integration.load(self.supervisor_file)['head'], recorded)
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')

    def test_server_supervisor_state_blocks_drift(self):
        from ordo_mentium import server
        self.direct_commit()
        with patch.object(server, 'RUNS', self.runs):
            with self.assertRaises(ValueError) as caught:
                server.supervisor_state('old-owner')
        self.assertIn('recover', str(caught.exception).casefold())

    def test_no_adopt_path_and_cli_adopt_rejected(self):
        self.assertFalse(hasattr(recovery, 'adopt_head'))
        _, key = project.identify(self.root)
        runtime = self.base_dir / 'runtime'
        expected_runs = runtime / 'projects' / key / 'runs'
        expected_runs.parent.mkdir(parents=True)
        self.runs.rename(expected_runs)
        with patch.object(recovery, 'RUNTIME', runtime), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                recovery.main([str(self.root), 'adopt', '--head', 'f' * 40,
                               '--confirm-verified'])

    def test_archive_restart_preserves_drift_dirty_and_pending_exactly(self):
        subagent_id = self.subagent('ready_for_review')
        checkout = Path(self.state['checkout'])
        retained_head = self.direct_commit()
        (checkout / 'app.txt').write_text('dirty local work\n', encoding='utf-8')
        pending = {'subagent_id': subagent_id, 'sha256': 'b' * 64, 'status': 'needs_resolution',
                   'base': self.state['head'], 'staged_at': 2.0, 'commands': [],
                   'verification': None}
        live = integration.load(self.supervisor_file)
        live['pending'] = pending
        integration.save(self.supervisor_file, live)
        result = recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertEqual(result['retained_head'], retained_head)
        self.assertEqual(result['retained_branch'], self.state['branch'])
        self.assertEqual(result['retained_checkout'], self.state['checkout'])
        self.assertEqual(result['recorded_head'], self.state['head'])
        self.assertEqual(git(self.root, 'rev-parse', result['retained_branch']), retained_head)
        self.assertEqual((checkout / 'app.txt').read_text(encoding='utf-8'), 'dirty local work\n')
        archived = json.loads(Path(result['archive_file']).read_text(encoding='utf-8'))
        self.assertEqual(archived['pending'], pending)
        self.assertEqual(archived['retained_head'], retained_head)
        fresh = integration.load(self.supervisor_file)
        self.assertIsNone(fresh['pending'])
        self.assertEqual(fresh['head'], self.destination_head)

    def test_archive_restart_preserves_old_branch_and_starts_fresh(self):
        subagent_id = self.subagent()
        old_branch_ref = self.state['branch']
        old_head = self.direct_commit()
        result = recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertEqual(result['archived_branch'], old_branch_ref)
        self.assertEqual(result['retained_head'], old_head)
        self.assertEqual(result['retained_branch'], old_branch_ref)
        self.assertEqual(result['retained_checkout'], self.state['checkout'])
        self.assertEqual(git(self.root, 'rev-parse', old_branch_ref), old_head)
        live = integration.load(self.supervisor_file)
        self.assertNotEqual(live['branch'], old_branch_ref)
        self.assertEqual(live['owner'], 'new-owner')
        self.assertEqual(live['head'], self.destination_head)
        self.assertFalse(live.get('closed'))
        self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'new-owner')
        archived = [json.loads(p.read_text()) for p in
                    (self.runs / 'supervisor-history').glob('*.json')]
        self.assertTrue(any(row.get('closed') and row['head'] == self.state['head']
                            for row in archived))
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())
        self.assertEqual(integration.start(self.root, self.supervisor_file, 'new-owner')['branch'],
                         live['branch'])

    def test_archive_restart_resumes_after_close_before_restart(self):
        subagent_id = self.subagent()
        integration.save(self.runs / recovery.JOURNAL_NAME, {
            'kind': 'archive-restart', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'branch': self.state['branch'], 'subagents': [subagent_id],
            'started_at': 1.0, 'retained_branch': self.state['branch'],
            'retained_checkout': self.state['checkout'],
            'retained_head': self.state['head'], 'recorded_head': self.state['head']})
        closed = dict(self.state, closed=True)
        integration.save(self.supervisor_file, closed)
        recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        live = integration.load(self.supervisor_file)
        self.assertEqual(live['owner'], 'new-owner')
        self.assertFalse(live.get('closed'))
        self.assertEqual(self.load_subagent(subagent_id)['supervisor'], 'new-owner')
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())

    def test_archive_restart_cancels_interrupted_running_subagent(self):
        subagent_id = self.subagent('running', summary='partial evidence')
        recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'cancelled')
        self.assertEqual(moved['supervisor'], 'new-owner')
        self.assertEqual(moved['summary'], 'partial evidence')
        self.assertIs(moved['replay_blocked'], True)
        self.assertIn('Previous Ordo Mentium process exited', moved['reason'])

    def test_archive_restart_publishes_saved_outcome_instead_of_cancelling(self):
        subagent_id = self.subagent('running', agent_outcome='needs_attention',
                                reason='crash during prompt', attention='Review the partial work',
                                summary='partial evidence')
        recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'needs_attention')
        self.assertEqual(moved['reason'], 'crash during prompt')
        self.assertEqual(moved['attention'], 'Review the partial work')
        self.assertEqual(moved['summary'], 'partial evidence')
        self.assertEqual((moved['supervisor'], moved['ownership_generation']), ('new-owner', 1))
        self.assertNotIn('agent_outcome', moved)
        self.assertFalse(moved.get('replay_blocked'))

    def test_archive_restart_crash_after_start_repairs_generation_history_and_subagents(self):
        running = self.subagent('running', summary='partial evidence')
        ready = self.subagent('ready_for_review')
        real_save = integration.save
        crashed = []

        def crashing_save(file, state, *args, **kwargs):
            if (not crashed and Path(file) == self.supervisor_file
                    and isinstance(state, dict) and state.get('ownership_generation') == 1
                    and state.get('branch') != self.state['branch']):
                crashed.append(True)
                raise RuntimeError('simulated crash after integration.start')
            return real_save(file, state, *args, **kwargs)

        with patch.object(integration, 'save', crashing_save):
            with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertTrue(crashed)
        journal_file = self.runs / recovery.JOURNAL_NAME
        journal = json.loads(journal_file.read_text(encoding='utf-8'))
        fresh = integration.load(self.supervisor_file)
        self.assertNotEqual(fresh['branch'], self.state['branch'])
        self.assertEqual(fresh['owner'], 'new-owner')
        self.assertNotIn('ownership_generation', fresh)
        self.assertNotIn('owner_history', fresh)
        crashed_running = self.load_subagent(running)
        self.assertEqual(crashed_running['status'], 'cancelled')
        self.assertIs(crashed_running['replay_blocked'], True)
        interrupted_at = crashed_running['interrupted_at']

        result = recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertTrue(result['resumed'])
        self.assertEqual(result['generation'], 1)
        self.assertEqual(result['retained_branch'], self.state['branch'])
        self.assertEqual(result['retained_head'], self.state['head'])
        repaired = integration.load(self.supervisor_file)
        self.assertEqual(repaired['branch'], fresh['branch'])
        self.assertEqual(repaired['owner'], 'new-owner')
        self.assertEqual(repaired['ownership_generation'], 1)
        self.assertEqual(result['supervisor']['ownership_generation'], 1)
        self.assertIsNone(repaired['pending'])
        self.assertEqual(repaired['integrated'], [])
        self.assertEqual(len(repaired['owner_history']), 1)
        entry = repaired['owner_history'][0]
        self.assertEqual(entry['owner'], 'old-owner')
        self.assertEqual(entry['to_owner'], 'new-owner')
        self.assertEqual(entry['generation'], 1)
        self.assertEqual(entry['via'], 'archive-restart')
        self.assertEqual(entry['previous_branch'], self.state['branch'])
        self.assertEqual(entry['previous_head'], self.state['head'])
        self.assertFalse(journal_file.exists())
        moved_running = self.load_subagent(running)
        self.assertEqual(moved_running['status'], 'cancelled')
        self.assertIs(moved_running['replay_blocked'], True)
        self.assertEqual(moved_running['interrupted_at'], interrupted_at)
        self.assertEqual(moved_running['summary'], 'partial evidence')
        self.assertEqual((moved_running['supervisor'], moved_running['ownership_generation']),
                         ('new-owner', 1))
        moved_ready = self.load_subagent(ready)
        self.assertEqual(moved_ready['status'], 'ready_for_review')
        self.assertFalse(moved_ready.get('replay_blocked'))
        self.assertEqual((moved_ready['supervisor'], moved_ready['ownership_generation']),
                         ('new-owner', 1))

        # Crash after the repair save but before journal unlink: replaying the
        # same journal must not duplicate history or recreate the branch.
        integration.save(journal_file, journal)
        result = recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertTrue(result['resumed'])
        replayed = integration.load(self.supervisor_file)
        self.assertEqual(replayed['branch'], fresh['branch'])
        self.assertEqual(replayed['ownership_generation'], 1)
        self.assertEqual(len(replayed['owner_history']), 1)
        self.assertFalse(journal_file.exists())

    def test_archive_restart_resume_after_start_refuses_wrong_owner_generation_subagents_and_history(self):
        subagent_id = self.subagent()
        journal_file = self.runs / recovery.JOURNAL_NAME
        integration.save(journal_file, {
            'kind': 'archive-restart', 'from': 'old-owner', 'to': 'new-owner',
            'generation': 1, 'branch': self.state['branch'], 'subagents': [subagent_id],
            'started_at': 1.0, 'retained_branch': self.state['branch'],
            'retained_checkout': self.state['checkout'],
            'retained_head': self.state['head'], 'recorded_head': self.state['head']})
        integration.save(self.supervisor_file, dict(self.state, closed=True))
        moved = self.load_subagent(subagent_id)
        moved.update(supervisor='new-owner', ownership_generation=1)
        integration.save(self.runs / subagent_id / 'status.json', moved)
        fresh = integration.start(self.root, self.supervisor_file, 'new-owner')
        subagent_before = (self.runs / subagent_id / 'status.json').read_bytes()
        for wrong in ({'owner': 'third-owner'}, {'ownership_generation': 99}):
            with self.subTest(wrong=wrong):
                state = dict(fresh)
                state.update(wrong)
                integration.save(self.supervisor_file, state)
                before = self.supervisor_file.read_bytes()
                with self.assertRaises(recovery.RecoveryError):
                    recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
                self.assertTrue(journal_file.is_file())
                self.assertEqual(self.supervisor_file.read_bytes(), before)
                self.assertEqual((self.runs / subagent_id / 'status.json').read_bytes(),
                                 subagent_before)
                live = integration.load(self.supervisor_file)
                self.assertEqual(live['branch'], fresh['branch'])
                self.assertNotIn('owner_history', live)
                if 'ownership_generation' in wrong:
                    self.assertEqual(live['ownership_generation'], 99)
        integration.save(self.supervisor_file, dict(fresh))
        for wrong_subagent in ({'supervisor': 'old-owner', 'ownership_generation': 0},
                             {'supervisor': 'new-owner', 'ownership_generation': 99}):
            with self.subTest(wrong_subagent=wrong_subagent):
                moved.update(wrong_subagent)
                integration.save(self.runs / subagent_id / 'status.json', moved)
                subagent_bytes = (self.runs / subagent_id / 'status.json').read_bytes()
                supervisor_before = self.supervisor_file.read_bytes()
                with self.assertRaises(recovery.RecoveryError):
                    recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
                self.assertTrue(journal_file.is_file())
                self.assertEqual(self.supervisor_file.read_bytes(), supervisor_before)
                self.assertEqual((self.runs / subagent_id / 'status.json').read_bytes(),
                                 subagent_bytes)
        (self.runs / subagent_id / 'status.json').write_bytes(subagent_before)
        conflicting = {'owner': 'third-owner', 'to_owner': 'new-owner', 'generation': 1,
                       'via': 'archive-restart', 'previous_branch': self.state['branch'],
                       'previous_head': self.state['head']}
        state = dict(fresh, owner_history=[conflicting])
        integration.save(self.supervisor_file, state)
        before = self.supervisor_file.read_bytes()
        with self.assertRaises(recovery.RecoveryError):
            recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertTrue(journal_file.is_file())
        self.assertEqual(self.supervisor_file.read_bytes(), before)
        self.assertEqual(integration.load(self.supervisor_file)['owner_history'], [conflicting])
        integration.save(self.supervisor_file, dict(fresh))

        # The preserved journal/state still repair once ownership is restored.
        result = recovery.archive_restart(self.runs, self.root, new_owner='new-owner')
        self.assertTrue(result['resumed'])
        repaired = integration.load(self.supervisor_file)
        self.assertEqual(repaired['branch'], fresh['branch'])
        self.assertEqual(repaired['ownership_generation'], 1)
        self.assertEqual(len(repaired['owner_history']), 1)
        self.assertFalse(journal_file.exists())

    # -- server claim_project_work ------------------------------------------------
    def test_claim_no_supervisor_record_and_historical_generation(self):
        from ordo_mentium import server
        saved_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(saved_active)))
        with patch.object(server, 'RUNS', self.runs):
            # No supervisor.json: must not crash on supervisor_state.get, and
            # a terminal subagent's generation has nothing to compare against.
            self.supervisor_file.unlink()
            self.subagent('accepted', supervisor='chat-1', ownership_generation=5)
            server.claim_project_work('chat-1')
            # Open session gen 2: terminal historical subagent (gen 1) does not
            # poison future work, but an unfinished stale-generation subagent
            # of the same owner is still rejected.
            self.state.update(owner='chat-1', ownership_generation=2)
            integration.save(self.supervisor_file, self.state)
            self.subagent('accepted', supervisor='chat-1', ownership_generation=1)
            server.claim_project_work('chat-1')
            self.subagent('needs_attention', supervisor='chat-1', ownership_generation=1)
            with self.assertRaisesRegex(ValueError, 'Stale ownership generation'):
                server.claim_project_work('chat-1')

    def test_claim_interrupted_running_safety(self):
        from ordo_mentium import server
        saved_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(saved_active)))
        self.state.update(owner='chat-1', ownership_generation=1)
        integration.save(self.supervisor_file, self.state)
        with patch.object(server, 'RUNS', self.runs):
            clean = self.subagent('running', supervisor='chat-1', ownership_generation=1,
                                summary='partial evidence')
            server.claim_project_work('chat-1')
            cancelled = self.load_subagent(clean)
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertEqual(cancelled['summary'], 'partial evidence')
            blocked = self.subagent('running', supervisor='chat-1', ownership_generation=1,
                                  verification={'status': 'running'})
            before = (self.runs / blocked / 'status.json').read_bytes()
            with self.assertRaisesRegex(ValueError, 'verification'):
                server.claim_project_work('chat-1')
            self.assertEqual((self.runs / blocked / 'status.json').read_bytes(), before)

    def test_claim_applies_generation_guard_to_recovered_reviewable_outcomes(self):
        # Publishing a saved outcome must not skip the ownership/generation
        # guards: a recovered ready/needs_attention record is unfinished
        # again, while a recovered cancelled record stays terminal.
        from ordo_mentium import server
        saved_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(saved_active)))
        self.state.update(owner='chat-1', ownership_generation=1)
        integration.save(self.supervisor_file, self.state)
        subagent_id = self.subagent('running', supervisor='chat-1', ownership_generation=1,
                                agent_outcome='ready_for_review', summary='finished evidence')
        file = self.runs / subagent_id / 'status.json'
        with patch.object(server, 'RUNS', self.runs):
            server.claim_project_work('chat-1')
            moved = self.load_subagent(subagent_id)
            self.assertEqual(moved['status'], 'ready_for_review')
            self.assertEqual(moved['summary'], 'finished evidence')
            self.assertNotIn('agent_outcome', moved)
            # A stale-generation prompt recovered to needs_attention is
            # still rejected for this (previous-generation) claim.
            state = self.load_subagent(subagent_id)
            state.update(status='running', agent_outcome='needs_attention',
                         attention='review me', ownership_generation=0)
            integration.save(file, state)
            with self.assertRaisesRegex(ValueError, 'Stale ownership generation'):
                server.claim_project_work('chat-1')
            guarded = self.load_subagent(subagent_id)
            self.assertEqual(guarded['status'], 'needs_attention')
            self.assertEqual(guarded['attention'], 'review me')
            self.assertNotIn('agent_outcome', guarded)
            # Cancelled semantics are preserved: a stale-generation record
            # recovered to cancelled is terminal and does not block claim.
            state = self.load_subagent(subagent_id)
            state.update(status='running', agent_outcome='cancelled',
                         reason='stop requested')
            integration.save(file, state)
            server.claim_project_work('chat-1')
            settled = self.load_subagent(subagent_id)
            self.assertEqual(settled['status'], 'cancelled')
            self.assertEqual(settled['reason'], 'stop requested')
            self.assertNotIn('agent_outcome', settled)

    def test_claim_applies_owner_guard_to_recovered_reviewable_outcome(self):
        from ordo_mentium import server
        saved_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(saved_active)))
        self.supervisor_file.unlink()
        subagent_id = self.subagent('running', supervisor='other-owner',
                                agent_outcome='ready_for_review')
        with patch.object(server, 'RUNS', self.runs):
            with self.assertRaisesRegex(ValueError, 'Another supervising chat'):
                server.claim_project_work('chat-1')
        moved = self.load_subagent(subagent_id)
        self.assertEqual(moved['status'], 'ready_for_review')
        self.assertNotIn('agent_outcome', moved)

    # -- CLI -------------------------------------------------------------------
    def test_cli_status_and_transfer_under_project_key(self):
        self.subagent()
        _, key = project.identify(self.root)
        runtime = self.base_dir / 'runtime'
        expected_runs = runtime / 'projects' / key / 'runs'
        expected_runs.parent.mkdir(parents=True)
        self.runs.rename(expected_runs)
        out = io.StringIO()
        with patch.object(recovery, 'RUNTIME', runtime), redirect_stdout(out):
            self.assertEqual(recovery.main([str(self.root), 'status']), 0)
        self.assertEqual(json.loads(out.getvalue())['supervisor']['owner'], 'old-owner')
        out = io.StringIO()
        with patch.object(recovery, 'RUNTIME', runtime), redirect_stdout(out):
            self.assertEqual(recovery.main(
                [str(self.root), 'transfer', '--to', 'cli-owner',
                 '--expect-owner', 'old-owner']), 0)
        self.assertEqual(integration.load(expected_runs / 'supervisor.json')['owner'], 'cli-owner')

    def test_cli_recover_dispatch(self):
        from ordo_mentium import cli
        _, key = project.identify(self.root)
        runtime = self.base_dir / 'runtime'
        expected_runs = runtime / 'projects' / key / 'runs'
        expected_runs.parent.mkdir(parents=True)
        self.runs.rename(expected_runs)
        out = io.StringIO()
        with patch.object(recovery, 'RUNTIME', runtime), \
                patch.object(sys, 'argv', ['ordo-mentium', 'recover', str(self.root), 'status']), \
                redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(out.getvalue())['supervisor']['owner'], 'old-owner')

    def test_cli_refusal_returns_one(self):
        self.subagent(verification={'status': 'running'})
        _, key = project.identify(self.root)
        runtime = self.base_dir / 'runtime'
        expected_runs = runtime / 'projects' / key / 'runs'
        expected_runs.parent.mkdir(parents=True)
        self.runs.rename(expected_runs)
        err = io.StringIO()
        with patch.object(recovery, 'RUNTIME', runtime), redirect_stderr(err):
            code = recovery.main([str(self.root), 'transfer', '--to', 'new-owner'])
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(err.getvalue())['blockers'])


if __name__ == '__main__':
    unittest.main()
