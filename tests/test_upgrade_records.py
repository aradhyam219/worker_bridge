"""v1.2.7 legacy worker_* field normalization at state boundaries.

Legacy forms: supervisor pending/integrated ``worker_id``, subagent status
``worker_test``, and recovery journal ``workers``.  Loads normalize them to
``subagent_id`` / ``subagent_test`` / ``subagents`` in memory only; files are
never rewritten on read, nested/arbitrary payloads are untouched, and
conflicting old+new forms fail closed.
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ordo_mentium import integration, project, recovery, state_store
from ordo_mentium.fixture import git


W1 = f'{1:032x}'
W2 = f'{2:032x}'


def supervisor_record(**overrides):
    record = {'owner': 'old-owner', 'checkout': '/tmp/checkout',
              'branch': 'refs/heads/codex/supervisor-test',
              'destination': '/tmp/destination', 'destination_branch': 'refs/heads/main',
              'base': 'b' * 40, 'head': 'b' * 40, 'pending': None, 'integrated': []}
    record.update(overrides)
    return record


def subagent_record(**overrides):
    record = {'status': 'needs_attention', 'backend': 'live', 'supervisor': 'old-owner',
              'usage': [], 'attempts': [], 'verification': None}
    record.update(overrides)
    return record


def legacy_pending(**overrides):
    pending = {'worker_id': W1, 'sha256': 'a' * 64, 'base': 'b' * 40, 'status': 'staged',
               'staged_at': 1.0, 'commands': ['check'],
               'verification': {'worker_id': 'nested-keep', 'worker_test': {'exit_code': 9}}}
    pending.update(overrides)
    return pending


def normalized_pending():
    pending = legacy_pending()
    pending['subagent_id'] = pending.pop('worker_id')
    return pending


def legacy_integrated():
    return [{'commit': 'f' * 40, 'worker_id': W2, 'sha256': 'c' * 64,
             'payload': {'worker_id': 'nested-keep'}}]


class LegacyStateStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_raw(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
        return path.read_bytes()

    def test_pending_worker_id_normalized_in_memory_only(self):
        path = self.root / 'supervisor.json'
        before = self.write_raw(path, supervisor_record(pending=legacy_pending()))
        loaded = state_store.load(path)
        self.assertEqual(loaded['pending'], normalized_pending())
        self.assertNotIn('worker_id', loaded['pending'])
        # Nested verification payload is not a boundary field: untouched.
        self.assertEqual(loaded['pending']['verification']['worker_id'], 'nested-keep')
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(state_store.backup_path(path).exists())

    def test_integrated_worker_id_normalized_and_payload_preserved(self):
        path = self.root / 'supervisor.json'
        before = self.write_raw(path, supervisor_record(integrated=legacy_integrated()))
        loaded = state_store.load(path)
        row = loaded['integrated'][0]
        self.assertEqual(row['subagent_id'], W2)
        self.assertNotIn('worker_id', row)
        self.assertEqual(row['payload'], {'worker_id': 'nested-keep'})
        self.assertEqual(path.read_bytes(), before)

    def test_both_forms_equal_collapse_to_current_name(self):
        pending = legacy_pending(subagent_id=W1)
        path = self.root / 'supervisor.json'
        self.write_raw(path, supervisor_record(pending=pending))
        self.assertEqual(state_store.load(path)['pending'], normalized_pending())

        status = self.root / 'status.json'
        test = {'exit_code': 0, 'output': 'ok'}
        self.write_raw(status, subagent_record(worker_test=test, subagent_test=test))
        loaded = state_store.load(status, 'subagent')
        self.assertEqual(loaded['subagent_test'], test)
        self.assertNotIn('worker_test', loaded)

    def test_conflicting_supervisor_forms_fail_closed_without_writes(self):
        cases = [
            supervisor_record(pending=legacy_pending(subagent_id=W2)),
            supervisor_record(integrated=[{**legacy_integrated()[0], 'subagent_id': W1}]),
        ]
        for value in cases:
            with self.subTest(value=value):
                path = self.root / 'supervisor.json'
                before = self.write_raw(path, value)
                with self.assertRaisesRegex(state_store.StateValidationError, 'conflicting'):
                    state_store.load(path)
                self.assertEqual(path.read_bytes(), before)
                # Save is also a boundary: validation runs before any write.
                fresh = self.root / 'fresh' / 'supervisor.json'
                with self.assertRaises(state_store.StateValidationError):
                    state_store.save(fresh, copy.deepcopy(value))
                self.assertFalse(fresh.exists())
                self.assertFalse(state_store.backup_path(fresh).exists())

    def test_nonstring_legacy_worker_ids_fail_closed(self):
        for pending, integrated in (
                (legacy_pending(worker_id=123), []),
                (None, [{**legacy_integrated()[0], 'worker_id': ''}])):
            path = self.root / 'supervisor.json'
            self.write_raw(path, supervisor_record(pending=pending, integrated=integrated))
            with self.assertRaises(state_store.StateValidationError):
                state_store.load(path)

    def test_save_writes_current_form_to_primary_and_backup(self):
        path = self.root / 'supervisor.json'
        value = supervisor_record(pending=legacy_pending(), integrated=legacy_integrated())
        saved = state_store.save(path, value)
        self.assertEqual(saved['pending'], normalized_pending())
        for candidate in (path, state_store.backup_path(path)):
            on_disk = json.loads(candidate.read_text(encoding='utf-8'))
            self.assertEqual(on_disk['pending']['subagent_id'], W1)
            self.assertEqual(on_disk['integrated'][0]['subagent_id'], W2)
            self.assertNotIn('worker_id', on_disk['pending'])
            self.assertNotIn('worker_id', on_disk['integrated'][0])

    def test_legacy_backup_explicit_load_and_restore(self):
        path = self.root / 'supervisor.json'
        legacy = supervisor_record(pending=legacy_pending())
        backup_before = self.write_raw(state_store.backup_path(path), legacy)
        path.write_bytes(b'garbage')
        with self.assertRaises(state_store.CorruptStateError):
            state_store.load(path)
        loaded = state_store.load(path, allow_backup=True)
        self.assertEqual(loaded['pending'], normalized_pending())
        self.assertEqual(path.read_bytes(), b'garbage')  # read fall-back rewrites nothing
        self.assertEqual(state_store.backup_path(path).read_bytes(), backup_before)
        restored = state_store.restore_backup(path)
        self.assertEqual(restored['pending'], normalized_pending())
        for candidate in (path, state_store.backup_path(path)):
            on_disk = json.loads(candidate.read_text(encoding='utf-8'))
            self.assertEqual(on_disk['pending']['subagent_id'], W1)
            self.assertNotIn('worker_id', on_disk['pending'])

    def test_diagnose_legacy_ok_conflict_reported_and_read_only(self):
        path = self.root / 'supervisor.json'
        before = self.write_raw(path, supervisor_record(pending=legacy_pending()))
        info = state_store.diagnose(path)
        self.assertTrue(info['ok'], info)
        self.assertEqual(path.read_bytes(), before)
        before = self.write_raw(path, supervisor_record(pending=legacy_pending(subagent_id=W2)))
        info = state_store.diagnose(path)
        self.assertFalse(info['ok'])
        self.assertIn('conflicting', info['error'])
        self.assertEqual(path.read_bytes(), before)

    def test_supervisor_history_file_uses_supervisor_boundary(self):
        path = self.root / 'supervisor-history' / 'supervisor-g0.json'
        before = self.write_raw(path, supervisor_record(pending=legacy_pending()))
        self.assertEqual(state_store.infer_kind(path), 'supervisor')
        self.assertEqual(state_store.load(path)['pending'], normalized_pending())
        self.assertEqual(path.read_bytes(), before)

    def test_subagent_worker_test_normalized_and_nested_preserved(self):
        test = {'exit_code': 1, 'output': 'red'}
        record = subagent_record(worker_test=test,
                                 attempts=[{'worker_test': {'exit_code': 99}}],
                                 verification={'worker_test': {'exit_code': 7}})
        path = self.root / W1 / 'status.json'
        before = self.write_raw(path, record)
        loaded = state_store.load(path, 'subagent')
        self.assertEqual(loaded['subagent_test'], test)
        self.assertNotIn('worker_test', loaded)
        self.assertEqual(loaded['attempts'], [{'worker_test': {'exit_code': 99}}])
        self.assertEqual(loaded['verification'], {'worker_test': {'exit_code': 7}})
        self.assertEqual(path.read_bytes(), before)

    def test_subagent_worker_test_none_and_conflict(self):
        path = self.root / 'status.json'
        self.write_raw(path, subagent_record(worker_test=None))
        loaded = state_store.load(path, 'subagent')
        self.assertIsNone(loaded['subagent_test'])
        self.assertNotIn('worker_test', loaded)
        before = self.write_raw(path, subagent_record(
            worker_test={'exit_code': 1}, subagent_test={'exit_code': 2}))
        with self.assertRaisesRegex(state_store.StateValidationError, 'conflicting'):
            state_store.load(path, 'subagent')
        self.assertEqual(path.read_bytes(), before)
        fresh = self.root / 'fresh' / 'status.json'
        with self.assertRaises(state_store.StateValidationError):
            state_store.save(fresh, subagent_record(worker_test={'exit_code': 1},
                                                    subagent_test={'exit_code': 2}))
        self.assertFalse(fresh.exists())

    def test_subagent_save_writes_current_form_and_backup(self):
        path = self.root / 'status.json'
        state_store.save(path, subagent_record(worker_test={'exit_code': 0}), 'subagent')
        for candidate in (path, state_store.backup_path(path)):
            on_disk = json.loads(candidate.read_text(encoding='utf-8'))
            self.assertEqual(on_disk['subagent_test'], {'exit_code': 0})
            self.assertNotIn('worker_test', on_disk)


class BoundaryScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_usage_and_unknown_records_are_not_normalized(self):
        usage = [{'generation': 'gen-1', 'usage': {'cost': 0.5}, 'worker_id': W1,
                  'worker_test': {'exit_code': 3}}]
        path = self.root / 'usage.json'
        path.write_text(json.dumps(usage), encoding='utf-8')
        self.assertEqual(state_store.load(path), usage)
        unknown = {'worker_id': W1, 'worker_test': {'exit_code': 3}, 'workers': [W1]}
        self.assertEqual(state_store.validate(copy.deepcopy(unknown), self.root / 'notes.json'),
                         unknown)


class RecoveryJournalTests(unittest.TestCase):
    def journal(self, **overrides):
        raw = {'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
               'generation': 1, 'started_at': 1.0}
        raw.update(overrides)
        return raw

    def test_workers_normalized_without_mutating_input(self):
        raw = self.journal(workers=[W1])
        original = copy.deepcopy(raw)
        journal, error = recovery._validate_journal(raw)
        self.assertIsNone(error)
        self.assertEqual(journal['subagents'], [W1])
        self.assertNotIn('workers', journal)
        self.assertEqual(raw, original)

    def test_both_journal_forms_equal_collapse(self):
        journal, error = recovery._validate_journal(
            self.journal(workers=[W1], subagents=[W1]))
        self.assertIsNone(error)
        self.assertEqual(journal['subagents'], [W1])
        self.assertNotIn('workers', journal)

    def test_conflicting_and_invalid_workers_fail_closed(self):
        journal, error = recovery._validate_journal(
            self.journal(workers=[W1], subagents=[W2]))
        self.assertIsNone(journal)
        self.assertIn('conflicting', error)
        for workers in ('not-a-list', [W1, W1], ['nope'], [123]):
            with self.subTest(workers=workers):
                journal, error = recovery._validate_journal(self.journal(workers=workers))
                self.assertIsNone(journal)
                self.assertTrue(error)


class RecoveryDiagnoseLegacyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name) / 'runs'
        self.runs.mkdir()

    def write_raw(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
        return path.read_bytes()

    def populate(self, journal):
        files = [
            self.write_raw(self.runs / 'supervisor.json',
                           supervisor_record(pending=legacy_pending(),
                                             integrated=legacy_integrated())),
            self.write_raw(self.runs / W1 / 'status.json',
                           subagent_record(worker_test={'exit_code': 0})),
            self.write_raw(self.runs / recovery.JOURNAL_NAME, journal),
        ]
        paths = [self.runs / 'supervisor.json', self.runs / W1 / 'status.json',
                 self.runs / recovery.JOURNAL_NAME]
        return paths, files

    def assert_unchanged(self, paths, before):
        for path, content in zip(paths, before):
            self.assertEqual(path.read_bytes(), content)

    def test_diagnose_normalizes_boundaries_without_rewriting_files(self):
        journal = {'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
                   'generation': 1, 'workers': [W1], 'started_at': 1.0}
        paths, before = self.populate(journal)
        report = recovery.diagnose(self.runs)
        self.assertEqual(report['damaged'], [])
        self.assertEqual(report['supervisor']['pending_subagent_id'], W1)
        self.assertEqual(report['transfer_journal']['subagents'], [W1])
        self.assertNotIn('workers', report['transfer_journal'])
        self.assert_unchanged(paths, before)
        self.assertFalse(state_store.backup_path(paths[0]).exists())
        self.assertFalse(state_store.backup_path(paths[1]).exists())

    def test_conflicting_journal_blocks_diagnose_and_transfer(self):
        journal = {'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
                   'generation': 1, 'workers': [W1], 'subagents': [W2], 'started_at': 1.0}
        paths, before = self.populate(journal)
        report = recovery.diagnose(self.runs)
        self.assertIsNone(report['transfer_journal'])
        self.assertIn('conflicting', report['journal_error'])
        self.assertTrue(any('invalid transfer journal' in b for b in report['blockers']))
        with self.assertRaises(recovery.RecoveryError):
            recovery.transfer(self.runs, 'new-owner')
        self.assert_unchanged(paths, before)


class GitRecoveryLegacyTests(unittest.TestCase):
    """Journal replay / archive-restart with on-disk v1.2.7 records."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base_dir = Path(self.temp.name)
        self.root = self.base_dir / 'repo'
        self.root.mkdir()
        git(self.root, 'init', '-q')
        git(self.root, 'config', 'user.name', 'Upgrade Test')
        git(self.root, 'config', 'user.email', 'upgrade@example.invalid')
        (self.root / 'app.txt').write_text('one\n', encoding='utf-8')
        git(self.root, 'add', '--', 'app.txt')
        git(self.root, 'commit', '-qm', 'initial')
        self.runs = self.base_dir / 'runs'
        self.runs.mkdir()
        patcher = patch.object(project, 'WORKTREES', self.base_dir / 'worktrees')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.supervisor_file = self.runs / 'supervisor.json'
        self.state = integration.start(self.root, self.supervisor_file, 'old-owner')
        self._seq = 0

    def write_raw(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')

    def legacy_subagent(self):
        self._seq += 1
        wid = f'{self._seq:032x}'
        directory = self.runs / wid
        record = subagent_record(status='ready_for_review',
                                 worker_test={'exit_code': 0, 'output': 'ok'},
                                 base=self.state['head'], verification=None)
        self.write_raw(directory / 'status.json', record)
        ledger = [{'generation': 'gen-1', 'usage': {'cost': 0.5}}]
        self.write_raw(directory / 'usage.json', ledger)
        (directory / 'request-count.txt').write_text('1', encoding='utf-8')
        return wid

    def legacy_supervisor_on_disk(self, wid):
        state = copy.deepcopy(self.state)
        state['pending'] = legacy_pending(worker_id=wid)
        state['integrated'] = [{**legacy_integrated()[0], 'worker_id': wid}]
        self.write_raw(self.supervisor_file, state)

    def assert_no_top_level_worker_fields(self, supervisor):
        rows = list(supervisor.get('integrated') or [])
        if supervisor.get('pending'):
            rows.append(supervisor['pending'])
        for row in rows:
            self.assertNotIn('worker_id', row)

    def test_transfer_resume_with_workers_journal_and_history_archive(self):
        wid = self.legacy_subagent()
        self.legacy_supervisor_on_disk(wid)
        self.write_raw(self.runs / recovery.JOURNAL_NAME,
                       {'kind': 'transfer', 'from': 'old-owner', 'to': 'new-owner',
                        'generation': 1, 'workers': [wid], 'started_at': 1.0})
        result = recovery.transfer(self.runs, 'new-owner', expect_owner='old-owner')
        self.assertEqual(result['transferred_subagents'], [wid])
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())
        live = integration.load(self.supervisor_file)
        self.assertEqual(live['owner'], 'new-owner')
        self.assertEqual(live['pending']['subagent_id'], wid)
        self.assertEqual(live['integrated'][0]['subagent_id'], wid)
        self.assert_no_top_level_worker_fields(live)
        archives = sorted((self.runs / 'supervisor-history').glob('*.json'))
        self.assertEqual(len(archives), 1)
        archived = json.loads(archives[0].read_text(encoding='utf-8'))
        self.assertEqual(archived['owner'], 'old-owner')
        self.assertEqual(archived['pending']['subagent_id'], wid)
        self.assert_no_top_level_worker_fields(archived)
        subagent = json.loads((self.runs / wid / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(subagent['supervisor'], 'new-owner')
        self.assertEqual(subagent['subagent_test'], {'exit_code': 0, 'output': 'ok'})
        self.assertNotIn('worker_test', subagent)

    def test_archive_restart_with_legacy_records(self):
        wid = self.legacy_subagent()
        self.legacy_supervisor_on_disk(wid)
        result = recovery.archive_restart(self.runs, self.root, expect_owner='old-owner')
        self.assertEqual(result['generation'], 1)
        self.assertFalse((self.runs / recovery.JOURNAL_NAME).exists())
        live = integration.load(self.supervisor_file)
        self.assertEqual(live['ownership_generation'], 1)
        self.assertEqual(live['owner_history'][-1]['via'], 'archive-restart')
        archives = sorted((self.runs / 'supervisor-history').glob('*.json'))
        self.assertTrue(archives)
        saw_pending = False
        for archive in archives:
            archived = json.loads(archive.read_text(encoding='utf-8'))
            self.assert_no_top_level_worker_fields(archived)
            if archived.get('pending'):
                saw_pending = True
                self.assertEqual(archived['pending']['subagent_id'], wid)
        self.assertTrue(saw_pending)
        subagent = json.loads((self.runs / wid / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(subagent['supervisor'], 'old-owner')
        self.assertEqual(subagent['ownership_generation'], 1)
        self.assertEqual(subagent['subagent_test'], {'exit_code': 0, 'output': 'ok'})
        self.assertNotIn('worker_test', subagent)


if __name__ == '__main__':
    unittest.main()
