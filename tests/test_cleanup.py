import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ordo_mentium import cleanup, integration, project
from ordo_mentium.fixture import git


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'repo'
        self.root.mkdir()
        git(self.root, 'init', '-q')
        git(self.root, 'config', 'user.name', 'Cleanup Test')
        git(self.root, 'config', 'user.email', 'cleanup@example.invalid')
        (self.root / 'app.txt').write_text('one\n', encoding='utf-8')
        git(self.root, 'add', '--', 'app.txt')
        git(self.root, 'commit', '-qm', 'initial')
        self.head = git(self.root, 'rev-parse', 'HEAD')
        self.runs = self.base / 'runs'
        self.runs.mkdir()
        self.worktrees = self.base / 'worktrees'
        patcher = patch.object(project, 'WORKTREES', self.worktrees)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.supervisor_file = self.runs / 'supervisor.json'
        self.supervisor = integration.start(self.root, self.supervisor_file, 'owner-1')
        loaded = integration.load(self.supervisor_file)
        loaded['closed'] = True
        integration.save(self.supervisor_file, loaded)
        self.supervisor = loaded
        self.supervisor_id = 'supervisor-' + Path(self.supervisor['checkout']).parent.name.split('-', 1)[1]
        self._seq = 0

    def subagent(self, status='accepted', **extra):
        self._seq += 1
        subagent_id = f'{self._seq:032x}'
        base, checkout = project.checkout_project(self.root, subagent_id, self.head)
        directory = self.runs / subagent_id
        directory.mkdir()
        ledger = [{'generation': 'gen-1', 'usage': {'cost': 0.5}}]
        state = {'target': 'project', 'status': status, 'supervisor': 'owner-1',
                 'backend': 'live', 'base': base, 'checkout': str(checkout), 'edit_paths': [],
                 'checks': [], 'settings': {'model': 'example/model'}, 'usage': ledger,
                 'request_limit': 20, 'assignment': 'fixture', 'timeout_seconds': 300,
                 'execution': 'native', 'reason': None, 'verification': {'status': 'passed'}}
        state.update(extra)
        integration.save(directory / 'status.json', state)
        (directory / 'usage.json').write_text(json.dumps(ledger), encoding='utf-8')
        (directory / 'request-count.txt').write_text('1', encoding='utf-8')
        return subagent_id, checkout

    def _recorded_worktree(self, parent_name, record_id, status='accepted', **extra):
        checkout = self.worktrees / parent_name / self.root.name
        checkout.parent.mkdir(parents=True)
        git(self.root, 'worktree', 'add', '--detach', str(checkout), self.head)
        directory = self.runs / record_id
        directory.mkdir(parents=True, exist_ok=True)
        ledger = [{'generation': 'gen-1', 'usage': {'cost': 0.5}}]
        state = {'target': 'project', 'status': status, 'supervisor': 'owner-1',
                 'backend': 'live', 'base': self.head, 'checkout': str(checkout), 'edit_paths': [],
                 'checks': [], 'settings': {'model': 'example/model'}, 'usage': ledger,
                 'request_limit': 20, 'assignment': 'fixture', 'timeout_seconds': 300,
                 'execution': 'native', 'reason': None, 'verification': {'status': 'passed'}}
        state.update(extra)
        integration.save(directory / 'status.json', state)
        (directory / 'usage.json').write_text(json.dumps(ledger), encoding='utf-8')
        (directory / 'request-count.txt').write_text('1', encoding='utf-8')
        return record_id, checkout

    def legacy_worker_subagent(self, status='accepted', **extra):
        self._seq += 1
        subagent_id = f'{self._seq:032x}'
        return self._recorded_worktree(f'worker-{subagent_id}', subagent_id, status=status, **extra)

    def blocked_by_path(self, checkout, plan):
        target = str(Path(checkout).resolve())
        for row in plan['blocked']:
            if row['path'] == target:
                return row
        return None

    def plan(self):
        return cleanup.preview(self.root, runs_dir=self.runs, worktrees_root=self.worktrees)

    def apply(self, **kwargs):
        return cleanup.apply_preview(self.root, runs_dir=self.runs, worktrees_root=self.worktrees, **kwargs)

    def eligible_ids(self, plan=None):
        return [row['id'] for row in (plan or self.plan())['eligible']]

    def blocked(self, candidate_id, plan=None):
        for row in (plan or self.plan())['blocked']:
            if row['id'] == candidate_id:
                return row
        return None

    def _junction(self, alias, target):
        comspec = os.environ.get('COMSPEC', 'cmd.exe')
        result = subprocess.run([comspec, '/c', 'mklink', '/J', str(alias), str(target)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_preview_then_apply_removes_only_worktrees(self):
        subagent_id, checkout = self.subagent()
        plan = self.plan()
        self.assertEqual(set(self.eligible_ids(plan)), {self.supervisor_id, f'subagent-{subagent_id}'})
        self.assertTrue(Path(self.supervisor['checkout']).is_dir())
        self.assertTrue(checkout.is_dir())
        with self.assertRaises(cleanup.CleanupError):
            self.apply()
        result = self.apply(digest=plan['digest'])
        self.assertEqual(set(result['removed']), {self.supervisor_id, f'subagent-{subagent_id}'})
        self.assertFalse(Path(self.supervisor['checkout']).exists())
        self.assertFalse(checkout.exists())
        self.assertTrue(self.root.is_dir())
        self.assertTrue((self.runs / subagent_id / 'status.json').is_file())
        self.assertTrue((self.runs / subagent_id / 'usage.json').is_file())
        self.assertTrue(self.supervisor_file.is_file())
        self.assertEqual(git(self.root, 'rev-parse', self.supervisor['branch']), self.head)

    def test_apply_by_exact_ids_and_wrong_ids(self):
        subagent_id, checkout = self.subagent(status='cancelled')
        ids = sorted(self.eligible_ids())
        with self.assertRaises(cleanup.CleanupError):
            self.apply(ids=[ids[0]])
        self.assertTrue(checkout.is_dir())
        result = self.apply(ids=ids)
        self.assertEqual(sorted(result['removed']), ids)
        self.assertFalse(checkout.exists())

    def test_dirty_untracked_and_ignored_files_block_subagent(self):
        subagent_id, checkout = self.subagent(status='failed')
        candidate = f'subagent-{subagent_id}'
        (checkout / 'new.txt').write_text('x\n', encoding='utf-8')
        plan = self.plan()
        self.assertIn(candidate, [row['id'] for row in plan['blocked']])
        self.assertTrue(any('dirty' in item for item in self.blocked(candidate, plan)['blockers']))
        (checkout / 'new.txt').unlink()
        exclude = Path(git(checkout, 'rev-parse', '--git-path', 'info/exclude'))
        if not exclude.is_absolute():
            exclude = checkout / exclude
        original_exclude = exclude.read_bytes() if exclude.exists() else b''
        exclude.write_bytes(original_exclude + b'ignored.log\n')
        (checkout / 'ignored.log').write_text('x\n', encoding='utf-8')
        plan = self.plan()
        self.assertTrue(any('dirty' in item for item in self.blocked(candidate, plan)['blockers']))
        (checkout / 'ignored.log').unlink()
        exclude.write_bytes(original_exclude)
        (checkout / 'app.txt').write_text('changed\n', encoding='utf-8')
        plan = self.plan()
        self.assertTrue(any('dirty' in item for item in self.blocked(candidate, plan)['blockers']))
        result = self.apply(digest=plan['digest'])
        self.assertEqual(result['removed'], [self.supervisor_id])
        self.assertTrue(checkout.is_dir())

    def test_stale_preview_after_change_refuses(self):
        subagent_id, checkout = self.subagent()
        plan = self.plan()
        (checkout / 'app.txt').write_text('changed\n', encoding='utf-8')
        with self.assertRaises(cleanup.CleanupError):
            self.apply(digest=plan['digest'])
        self.assertTrue(checkout.is_dir())
        self.assertTrue(Path(self.supervisor['checkout']).is_dir())

    def test_active_and_unfinal_subagent_blocked(self):
        for status in ('running', 'needs_attention', 'ready_for_review'):
            subagent_id, checkout = self.subagent(status=status)
            candidate = f'subagent-{subagent_id}'
            self.assertIsNotNone(self.blocked(candidate))
            shutil.rmtree(checkout)
            git(self.root, 'worktree', 'prune')

    def test_open_supervisor_and_pending_blocked(self):
        subagent_id, checkout = self.subagent()
        open_state = integration.load(self.supervisor_file)
        open_state['closed'] = False
        integration.save(self.supervisor_file, open_state)
        self.assertIsNotNone(self.blocked(self.supervisor_id))
        closed = integration.load(self.supervisor_file)
        closed['closed'] = True
        closed['pending'] = {'subagent_id': subagent_id, 'sha256': 'a' * 64, 'status': 'staged', 'base': self.head, 'commands': [], 'verification': None}
        integration.save(self.supervisor_file, closed)
        self.assertIsNotNone(self.blocked(self.supervisor_id))
        self.assertIsNotNone(self.blocked(f'subagent-{subagent_id}'))

    def test_unpromoted_supervisor_and_subagent_head_preserved(self):
        unpromoted = integration.load(self.supervisor_file)
        unpromoted['integrated'] = [{'commit': self.head, 'subagent_id': 'f' * 32}]
        integration.save(self.supervisor_file, unpromoted)
        row = self.blocked(self.supervisor_id)
        self.assertTrue(any('unpromoted' in item for item in row['blockers']))
        subagent_id, checkout = self.subagent()
        (checkout / 'direct.txt').write_text('direct\n', encoding='utf-8')
        git(checkout, 'add', '--', 'direct.txt')
        git(checkout, 'commit', '-qm', 'direct subagent commit')
        row = self.blocked(f'subagent-{subagent_id}')
        self.assertTrue(any('unpromoted' in item for item in row['blockers']))

    def test_subagent_missing_base_blocked_even_when_clean(self):
        subagent_id, checkout = self.subagent()
        state_file = self.runs / subagent_id / 'status.json'
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state.pop('base', None)
        integration.save(state_file, state)
        row = self.blocked(f'subagent-{subagent_id}')
        self.assertIsNotNone(row)
        self.assertTrue(any('base' in item for item in row['blockers']))
        self.assertTrue(checkout.is_dir())

    def test_partial_failure_reports_removed_and_preserves_rest(self):
        subagent_id, checkout = self.subagent()
        plan = self.plan()
        real_git = cleanup.git
        supervisor_checkout = Path(self.supervisor['checkout'])

        def fake(cwd, *args, **kwargs):
            if (args == ('rev-parse', 'HEAD') and Path(cwd).resolve() == checkout.resolve()
                    and not supervisor_checkout.exists()):
                raise subprocess.CalledProcessError(1, args)
            return real_git(cwd, *args, **kwargs)

        with patch.object(cleanup, 'git', fake):
            with self.assertRaises(cleanup.CleanupError) as caught:
                self.apply(digest=plan['digest'])
        self.assertEqual(caught.exception.removed, [self.supervisor_id])
        self.assertFalse(Path(self.supervisor['checkout']).exists())
        self.assertTrue(checkout.is_dir())
        self.assertTrue((checkout / 'app.txt').is_file())

    def test_active_lock_symlink_refused(self):
        subagent_id, checkout = self.subagent()
        plan = self.plan()
        target = self.base / 'lock-target.txt'
        target.write_text('keep\n', encoding='utf-8')
        try:
            (self.runs / 'active.lock').symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaises(cleanup.CleanupError):
            self.apply(digest=plan['digest'])
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep\n')
        self.assertTrue(checkout.is_dir())
        self.assertTrue(Path(self.supervisor['checkout']).is_dir())

    def test_subagent_record_dir_symlink_fails_closed(self):
        subagent_id, checkout = self.subagent()
        elsewhere = self.base / 'elsewhere'
        elsewhere.mkdir()
        (self.runs / subagent_id).rename(elsewhere / subagent_id)
        try:
            (self.runs / subagent_id).symlink_to(elsewhere / subagent_id)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        plan = self.plan()
        self.assertTrue(plan['damaged'])
        self.assertEqual(plan['eligible'], [])
        self.assertTrue(checkout.is_dir())

    def test_unexported_subagent_blocked(self):
        subagent_id, checkout = self.subagent(status='cancelled', export_pending=True)
        self.assertIsNotNone(self.blocked(f'subagent-{subagent_id}'))
        self.assertTrue(checkout.is_dir())

    def test_malicious_record_path_and_project_never_eligible(self):
        subagent_id, checkout = self.subagent()
        state_file = self.runs / subagent_id / 'status.json'
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state['checkout'] = str(self.root)
        integration.save(state_file, state)
        plan = self.plan()
        self.assertNotIn(f'subagent-{subagent_id}', self.eligible_ids(plan))
        self.assertTrue(self.root.is_dir())
        self.assertTrue(checkout.is_dir())

    def test_traversal_record_path_blocked(self):
        subagent_id, checkout = self.subagent()
        parent = checkout.parent.name
        state_file = self.runs / subagent_id / 'status.json'
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state['checkout'] = str(self.worktrees / 'x' / '..' / parent / self.root.name)
        integration.save(state_file, state)
        plan = self.plan()
        self.assertNotIn(f'subagent-{subagent_id}', self.eligible_ids(plan))
        self.assertTrue(checkout.is_dir())

    def test_symlink_inside_worktree_blocked(self):
        subagent_id, checkout = self.subagent()
        target = checkout / 'app.txt'
        link = checkout / 'link.txt'
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        row = self.blocked(f'subagent-{subagent_id}')
        self.assertIsNotNone(row)
        self.assertTrue(any('link' in item or 'dirty' in item for item in row['blockers']))

    @unittest.skipUnless(os.name == 'nt', 'Windows NTFS junctions require Windows')
    def test_junction_inside_worktree_blocks_cleanup_and_preserves_external(self):
        subagent_id, checkout = self.subagent()
        candidate = f'subagent-{subagent_id}'
        stale_plan = self.plan()
        self.assertIn(candidate, self.eligible_ids(stale_plan))
        external = self.base / 'external-target'
        external.mkdir()
        sentinel = external / 'keep.txt'
        sentinel.write_text('keep\n', encoding='utf-8')
        link = checkout / 'external-link'
        self._junction(link, external)
        self.addCleanup(link.rmdir)
        with self.assertRaises(cleanup.CleanupError):
            self.apply(digest=stale_plan['digest'])
        self.assertTrue(checkout.is_dir())
        self.assertTrue(Path(self.supervisor['checkout']).is_dir())
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep\n')
        plan = self.plan()
        self.assertNotIn(candidate, self.eligible_ids(plan))
        row = self.blocked(candidate, plan)
        self.assertIsNotNone(row)
        self.assertTrue(any('link' in item for item in row['blockers']))
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep\n')

    def test_orphan_worktree_blocked(self):
        orphan_id = 'e' * 32
        orphan = self.worktrees / f'subagent-{orphan_id}' / self.root.name
        orphan.parent.mkdir(parents=True)
        git(self.root, 'worktree', 'add', '--detach', str(orphan), self.head)
        row = self.blocked(f'subagent-{orphan_id}')
        self.assertIsNotNone(row)
        self.assertTrue(orphan.is_dir())

    def test_legacy_worker_preview_then_apply_alongside_subagent(self):
        subagent_id, subagent_checkout = self.subagent()
        worker_id, worker_checkout = self.legacy_worker_subagent()
        worker_candidate = f'worker-{worker_id}'
        plan = self.plan()
        self.assertEqual(set(self.eligible_ids(plan)),
                         {self.supervisor_id, f'subagent-{subagent_id}', worker_candidate})
        self.assertEqual(self.eligible_ids(plan),
                         [self.supervisor_id, f'subagent-{subagent_id}', worker_candidate])
        row = next(item for item in plan['eligible'] if item['id'] == worker_candidate)
        self.assertEqual(row['kind'], 'subagent')
        self.assertEqual(row['path'], str(worker_checkout.resolve()))
        ids = sorted(self.eligible_ids(plan))
        result = self.apply(ids=ids)
        self.assertEqual(sorted(result['removed']), ids)
        self.assertFalse(worker_checkout.exists())
        self.assertFalse(subagent_checkout.exists())
        self.assertFalse(Path(self.supervisor['checkout']).exists())
        self.assertTrue((self.runs / worker_id / 'status.json').is_file())
        self.assertTrue((self.runs / worker_id / 'usage.json').is_file())
        self.assertTrue(self.root.is_dir())

    def test_legacy_worker_lookalike_parents_blocked(self):
        cases = [
            (f'worker-{"b" * 31}', 'b' * 31),
            (f'worker-{"c" * 33}', 'c' * 33),
            (f'workers-{"d" * 32}', 'd' * 32),
            (f'work-{"e" * 32}', 'e' * 32),
            (f'worker_{"f" * 32}', 'f' * 32),
            (f'worker-{"1" * 32}-extra', '1' * 32),
            (f'xworker-{"2" * 32}', '2' * 32),
            (f'worker-{"g" * 32}', 'g' * 32),
        ]
        checkouts = []
        plan = None
        for parent_name, record_id in cases:
            with self.subTest(parent=parent_name):
                _, checkout = self._recorded_worktree(parent_name, record_id)
                checkouts.append(checkout)
                plan = self.plan()
                row = self.blocked_by_path(checkout, plan)
                self.assertIsNotNone(row, plan)
                self.assertIsNone(row['id'])
                self.assertTrue(any('not a direct Ordo Mentium-owned worktree path' in item
                                    for item in row['blockers']))
                self.assertTrue(checkout.is_dir())
        self.assertEqual(self.eligible_ids(plan), [self.supervisor_id])
        result = self.apply(digest=plan['digest'])
        self.assertEqual(result['removed'], [self.supervisor_id])
        for checkout in checkouts:
            self.assertTrue(checkout.is_dir())

    def test_legacy_worker_uppercase_parent_blocked(self):
        record_id, checkout = self._recorded_worktree(f'worker-{"A" * 32}', 'A' * 32)
        plan = self.plan()
        self.assertNotIn(f'worker-{record_id.lower()}', self.eligible_ids(plan))
        row = self.blocked_by_path(checkout, plan)
        self.assertIsNotNone(row, plan)
        self.assertIsNone(row['id'])
        self.assertTrue(checkout.is_dir())

    def test_worker_parent_wrong_owners_blocked(self):
        # Record directory does not match the worker- suffix.
        _, checkout = self._recorded_worktree(f'worker-{"a" * 32}', 'b' * 32)
        row = self.blocked(f'worker-{"a" * 32}')
        self.assertIsNotNone(row)
        self.assertTrue(any('record directory does not match' in item for item in row['blockers']))
        self.assertTrue(checkout.is_dir())
        # Orphan worker- worktree with no owning record.
        orphan = self.worktrees / f'worker-{"c" * 32}' / self.root.name
        orphan.parent.mkdir(parents=True)
        git(self.root, 'worktree', 'add', '--detach', str(orphan), self.head)
        row = self.blocked(f'worker-{"c" * 32}')
        self.assertIsNotNone(row)
        self.assertTrue(any('ownership is missing or ambiguous' in item for item in row['blockers']))
        self.assertTrue(orphan.is_dir())
        # Subagent record claiming a supervisor- parent (inverse prefix).
        _, claimed = self._recorded_worktree(f'supervisor-{"d" * 32}', 'd' * 32)
        row = self.blocked(f'supervisor-{"d" * 32}')
        self.assertIsNotNone(row)
        self.assertTrue(any('subagent checkout path is inconsistent' in item for item in row['blockers']))
        self.assertTrue(claimed.is_dir())
        # Supervisor record claiming a worker- checkout.
        claimed_worker = self.worktrees / f'worker-{"e" * 32}' / self.root.name
        claimed_worker.parent.mkdir(parents=True)
        git(self.root, 'worktree', 'add', '--detach', str(claimed_worker), self.head)
        supervisor_state = integration.load(self.supervisor_file)
        supervisor_state['checkout'] = str(claimed_worker)
        integration.save(self.supervisor_file, supervisor_state)
        row = self.blocked(f'worker-{"e" * 32}')
        self.assertIsNotNone(row)
        self.assertTrue(any('supervisor checkout path is inconsistent' in item for item in row['blockers']))
        self.assertTrue(claimed_worker.is_dir())

    def test_legacy_worker_traversal_record_path_blocked(self):
        worker_id, checkout = self.legacy_worker_subagent()
        state_file = self.runs / worker_id / 'status.json'
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state['checkout'] = str(self.worktrees / 'x' / '..' / f'worker-{worker_id}' / self.root.name)
        integration.save(state_file, state)
        plan = self.plan()
        self.assertNotIn(f'worker-{worker_id}', self.eligible_ids(plan))
        row = self.blocked(f'worker-{worker_id}', plan)
        self.assertIsNotNone(row)
        self.assertTrue(any('canonical' in item or 'traversal' in item for item in row['blockers']))
        self.assertTrue(checkout.is_dir())

    def test_legacy_worker_nonfinal_and_dirty_blocked(self):
        worker_id, checkout = self.legacy_worker_subagent(status='running')
        candidate = f'worker-{worker_id}'
        row = self.blocked(candidate)
        self.assertIsNotNone(row)
        self.assertTrue(any('not final' in item for item in row['blockers']))
        state_file = self.runs / worker_id / 'status.json'
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state['status'] = 'accepted'
        integration.save(state_file, state)
        (checkout / 'new.txt').write_text('x\n', encoding='utf-8')
        row = self.blocked(candidate)
        self.assertIsNotNone(row)
        self.assertTrue(any('dirty' in item for item in row['blockers']))
        (checkout / 'new.txt').unlink()
        self.assertIn(candidate, self.eligible_ids())

    def test_damaged_record_fails_closed(self):
        subagent_id, checkout = self.subagent()
        (self.runs / subagent_id / 'status.json').write_bytes(b'broken')
        plan = self.plan()
        self.assertTrue(plan['damaged'])
        self.assertEqual(plan['eligible'], [])
        with self.assertRaises(cleanup.CleanupError):
            self.apply(digest=plan['digest'])
        self.assertTrue(checkout.is_dir())

    def test_journal_present_blocks_all(self):
        subagent_id, checkout = self.subagent()
        (self.runs / 'transfer-journal.json').write_text('{}\n', encoding='utf-8')
        plan = self.plan()
        self.assertEqual(plan['eligible'], [])
        self.assertTrue(any('journal' in item for item in plan['blockers']))

    def test_isolated_clone_blocked(self):
        self._seq += 1
        subagent_id = f'{self._seq:032x}'
        _, checkout = project.checkout_project(self.root, subagent_id, self.head, isolated=True)
        directory = self.runs / subagent_id
        directory.mkdir()
        state = {'target': 'project', 'status': 'accepted', 'supervisor': 'owner-1', 'backend': 'live',
                 'base': self.head, 'checkout': str(checkout), 'usage': [], 'execution': 'isolated'}
        integration.save(directory / 'status.json', state)
        (directory / 'usage.json').write_text('[]', encoding='utf-8')
        row = self.blocked(f'subagent-{subagent_id}')
        self.assertIsNotNone(row)
        self.assertTrue(checkout.is_dir())

    def test_active_lock_blocks_apply(self):
        from ordo_mentium.host import lock
        subagent_id, checkout = self.subagent()
        plan = self.plan()
        stream = (self.runs / 'active.lock').open('a+b')
        self.addCleanup(stream.close)
        lock(stream)
        with self.assertRaises(cleanup.CleanupError):
            self.apply(digest=plan['digest'])
        self.assertTrue(checkout.is_dir())

    def test_cli_preview_default_and_apply(self):
        subagent_id, checkout = self.subagent()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cleanup.main([str(self.root)], runs_dir=self.runs, worktrees_root=self.worktrees)
        self.assertEqual(code, 0)
        plan = json.loads(out.getvalue())
        self.assertTrue(checkout.is_dir())
        out = io.StringIO()
        with redirect_stdout(out):
            code = cleanup.main([str(self.root), '--apply', '--preview-digest', plan['digest']], runs_dir=self.runs, worktrees_root=self.worktrees)
        self.assertEqual(code, 0)
        self.assertFalse(checkout.exists())

    def test_cli_dispatch_preview(self):
        from ordo_mentium import cli
        subagent_id, checkout = self.subagent()
        _, key = project.identify(self.root)
        runtime = self.base / 'runtime'
        expected_runs = runtime / 'projects' / key / 'runs'
        expected_runs.parent.mkdir(parents=True)
        self.runs.rename(expected_runs)
        out = io.StringIO()
        with patch.object(cleanup, 'RUNTIME', runtime), patch.object(sys, 'argv', ['ordo-mentium', 'cleanup', str(self.root)]), redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        plan = json.loads(out.getvalue())
        self.assertIn(f'subagent-{subagent_id}', [row['id'] for row in plan['eligible']])
        self.assertTrue(checkout.is_dir())

    def test_cli_apply_without_binding_fails(self):
        subagent_id, checkout = self.subagent()
        err = io.StringIO()
        with redirect_stderr(err):
            code = cleanup.main([str(self.root), '--apply'], runs_dir=self.runs, worktrees_root=self.worktrees)
        self.assertEqual(code, 1)
        self.assertTrue(checkout.is_dir())


if __name__ == '__main__':
    unittest.main()
