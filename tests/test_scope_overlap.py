"""subagent_check_scope dry-run and dispatch scope-warning tests.

Server tools are called for real (only model/checkout/launch boundaries are
doubled in the dispatch test, as in the isolation-floor suite); subagent and
supervisor records are seeded as real validated JSON files under a temp RUNS.
"""
import asyncio
import json
import tempfile
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock


from ordo_mentium import integration, project as git_project, server


def make_ctx(owner):
    meta = types.SimpleNamespace(model_extra={'threadId': owner})
    return types.SimpleNamespace(request_context=types.SimpleNamespace(meta=meta))


def supervisor_record(root, **overrides):
    record = {'owner': 'owner', 'checkout': str(root),
              'branch': 'refs/heads/codex/supervisor-test',
              'destination': str(root), 'destination_branch': 'refs/heads/main',
              'base': 'b' * 40, 'head': 'b' * 40, 'pending': None, 'integrated': []}
    record.update(overrides)
    return record


class ScopeOverlapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'PROJECT_ROOT', self.repo),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        server.active.clear()
        self.addCleanup(server.active.clear)
        server.project.owner = None
        server.project.claims = 0
        self._seq = 0
        self.seed_supervisor()

    def seed_supervisor(self, **overrides):
        record = supervisor_record(self.repo, **overrides)
        path = self.runs / 'supervisor.json'
        path.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
        return record

    def seed_subagent(self, status='ready_for_review', edit_paths=('app.py',),
                    supervisor='owner', assignment='seeded assignment', **extra):
        self._seq += 1
        subagent_id = f'{self._seq:032x}'
        directory = self.runs / subagent_id
        directory.mkdir()
        state = {'target': 'project', 'status': status, 'backend': 'live',
                 'supervisor': supervisor, 'usage': [], 'base': 'b' * 40,
                 'checkout': str(self.repo / 'checkout'), 'edit_paths': list(edit_paths),
                 'checks': [['python', '-m', 'unittest']],
                 'settings': {'model': 'm', 'route': 'r', 'effort': 'high'},
                 'assignment': assignment, 'execution': 'native'}
        state.update(extra)
        (directory / 'status.json').write_text(
            json.dumps(state, indent=2) + '\n', encoding='utf-8')
        return subagent_id

    def snapshot_runs(self):
        files = {str(path.relative_to(self.runs)): path.read_bytes()
                 for path in sorted(self.runs.rglob('*')) if path.is_file()}
        dirs = {str(path.relative_to(self.runs))
                for path in sorted(self.runs.rglob('*')) if path.is_dir()}
        return files, dirs

    async def check(self, edit_paths, owner='owner'):
        return await server.subagent_check_scope(make_ctx(owner), edit_paths=list(edit_paths))

    async def test_same_path_warns_and_check_is_read_only(self):
        subagent_id = self.seed_subagent(edit_paths=('app.py', 'src/'))
        before = self.snapshot_runs()
        result = await self.check(['app.py'])
        self.assertTrue(result['overlap'])
        self.assertEqual(result['total_overlaps'], 1)
        self.assertFalse(result['truncated'])
        self.assertEqual(result['overlaps'], [{
            'subagent_id': subagent_id, 'status': 'ready_for_review',
            'requested_path': 'app.py', 'existing_path': 'app.py', 'relation': 'same'}])
        self.assertTrue(result['warning'])
        # Repeat calls and a sibling query mutate nothing at all.
        await self.check(['app.py'])
        sibling = await self.check(['other.py'])
        self.assertFalse(sibling['overlap'])
        self.assertEqual(self.snapshot_runs(), before)

    async def test_parent_child_and_sibling_relations(self):
        parent_subagent = self.seed_subagent(edit_paths=('src/pkg/mod.py', 'src/other.py'))
        child_subagent = self.seed_subagent(status='needs_attention', edit_paths=('src/',))
        # Requested directory contains existing files.
        result = await self.check(['src/'])
        relations = {(row['subagent_id'], row['existing_path']): row['relation']
                     for row in result['overlaps']}
        self.assertEqual(relations[(parent_subagent, 'src/pkg/mod.py')], 'parent')
        self.assertEqual(relations[(parent_subagent, 'src/other.py')], 'parent')
        self.assertEqual(relations[(child_subagent, 'src/')], 'same')
        # Requested path lies inside an existing directory (case-folded too).
        result = await self.check(['SRC/PKG/mod.py'])
        self.assertEqual({(row['subagent_id'], row['relation']) for row in result['overlaps']},
                         {(parent_subagent, 'same'), (child_subagent, 'child')})
        self.assertFalse((await self.check(['lib/', 'other/mod.py']))['overlap'])

    async def test_siblings_do_not_overlap(self):
        self.seed_subagent(edit_paths=('src/pkg/mod.py', 'src/other/'))
        self.assertFalse((await self.check(['src/pkg/sibling.py']))['overlap'])
        self.assertFalse((await self.check(['src/sibling/mod.py']))['overlap'])
        self.assertFalse((await self.check(['src/pkg2/mod.py']))['overlap'])

    async def test_accepted_not_integrated_warns_integrated_and_closed_history_do_not(self):
        integrated = self.seed_subagent(status='accepted')
        accepted = self.seed_subagent(status='accepted')
        self.seed_supervisor(integrated=[{
            'subagent_id': integrated, 'sha256': 'a' * 64, 'commit': 'c' * 40,
            'base': 'b' * 40, 'status': 'staged'}])
        result = await self.check(['app.py'])
        self.assertEqual([row['subagent_id'] for row in result['overlaps']], [accepted])
        # Archived history for a closed session is never consulted.
        history = self.runs / 'supervisor-history'
        history.mkdir()
        (history / 'supervisor-old.json').write_text(json.dumps(
            supervisor_record(self.repo, closed=True)), encoding='utf-8')
        self.seed_supervisor(closed=True, integrated=[{
            'subagent_id': accepted, 'sha256': 'a' * 64, 'commit': 'c' * 40}])
        before = self.snapshot_runs()
        result = await self.check(['app.py'])
        self.assertFalse(result['overlap'])
        self.assertEqual(result['overlaps'], [])
        self.assertEqual(self.snapshot_runs(), before)

    async def test_stale_generation_and_read_only_and_terminal_are_ignored(self):
        self.seed_supervisor(ownership_generation=1)
        self.seed_subagent(edit_paths=('app.py',), ownership_generation=0)
        self.seed_subagent(status='cancelled')
        self.seed_subagent(status='failed')
        self.seed_subagent(status='ready_for_review', edit_paths=())
        result = await self.check(['app.py'])
        self.assertFalse(result['overlap'])
        current = self.seed_subagent(status='accepted', ownership_generation=1)
        result = await self.check(['app.py'])
        self.assertEqual([row['subagent_id'] for row in result['overlaps']], [current])
        # An empty (read-only) request never overlaps anything.
        self.assertFalse((await self.check([]))['overlap'])

    async def test_different_owner_is_never_reported(self):
        other = self.seed_subagent(supervisor='other-owner',
                                 assignment='other-owner-secret-assignment')
        result = await self.check(['app.py'])
        self.assertFalse(result['overlap'])
        dumped = json.dumps(result)
        self.assertNotIn(other, dumped)
        self.assertNotIn('other-owner', dumped)
        self.assertNotIn('other-owner-secret-assignment', dumped)
        # Nor may the other chat use this open session to inspect ours.
        mine = self.seed_subagent()
        result = await self.check(['app.py'], owner='other-owner')
        self.assertFalse(result['overlap'])
        self.assertNotIn(mine, json.dumps(result))

    async def test_previous_session_branch_is_history_even_without_generation(self):
        # Generation is absent/null here; the branch stamp alone decides.
        historical = self.seed_subagent(
            status='accepted', workspace='refs/heads/codex/supervisor-old')
        current = self.seed_subagent(
            status='ready_for_review', workspace='refs/heads/codex/supervisor-test')
        legacy = self.seed_subagent(status='needs_attention')  # no workspace stamp
        result = await self.check(['app.py'])
        ids = [row['subagent_id'] for row in result['overlaps']]
        self.assertNotIn(historical, ids)
        self.assertIn(current, ids)
        self.assertIn(legacy, ids)

    async def test_check_scope_offloads_scan_to_thread(self):
        seeded = self.seed_subagent()
        real_drain = server.drain_to_thread
        calls = []

        async def counting_drain(function, *args, **kwargs):
            calls.append(function)
            return await real_drain(function, *args, **kwargs)

        with mock.patch.object(server, 'drain_to_thread', counting_drain):
            result = await self.check(['app.py'])
        self.assertEqual(len(calls), 1)
        self.assertEqual([row['subagent_id'] for row in result['overlaps']], [seeded])

    async def test_warning_payload_is_bounded(self):
        for _ in range(git_project.SCOPE_OVERLAP_LIMIT + 5):
            self.seed_subagent()
        result = await self.check(['app.py'])
        self.assertEqual(len(result['overlaps']), git_project.SCOPE_OVERLAP_LIMIT)
        self.assertEqual(result['total_overlaps'], git_project.SCOPE_OVERLAP_LIMIT + 5)
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(result['warning']), 400)
        self.assertLess(len(json.dumps(result)), 4000)

    async def test_case_differing_duplicates_in_one_scope_are_rejected(self):
        self.seed_subagent()
        before = self.snapshot_runs()
        for paths in (['App.py', 'app.py'], ['SRC/', 'src/'],
                      ['Src/Pkg/Mod.py', 'src/pkg/mod.py']):
            with self.subTest(paths=paths):
                with self.assertRaisesRegex(ValueError, 'distinct Windows names'):
                    await self.check(paths)
        self.assertEqual(self.snapshot_runs(), before)

    async def test_case_insensitive_directory_overlap_and_siblings(self):
        directory_subagent = self.seed_subagent(edit_paths=('src/Pkg/',))
        file_subagent = self.seed_subagent(edit_paths=('src/App.py',))
        # Directory-to-directory same/parent differing only by case.
        result = await self.check(['SRC/PKG/'])
        self.assertEqual(
            {(row['subagent_id'], row['existing_path'], row['relation'])
             for row in result['overlaps']},
            {(directory_subagent, 'src/Pkg/', 'same')})
        result = await self.check(['SRC/'])
        self.assertEqual(
            {(row['subagent_id'], row['existing_path'], row['relation'])
             for row in result['overlaps']},
            {(directory_subagent, 'src/Pkg/', 'parent'),
             (file_subagent, 'src/App.py', 'parent')})
        # Case-variant siblings/string prefixes are not overlaps.
        self.assertFalse((await self.check(['SRC/PKG2/App.py']))['overlap'])
        self.assertFalse((await self.check(['SRC/APP.PY.BAK']))['overlap'])

    async def test_check_scope_validates_without_mutation(self):
        self.seed_subagent()
        before = self.snapshot_runs()
        with self.assertRaisesRegex(ValueError, 'repository-relative'):
            await self.check(['../app.py'])
        with self.assertRaisesRegex(ValueError, 'supervising Codex chat'):
            await server.subagent_check_scope(make_ctx(None), edit_paths=['app.py'])
        self.assertEqual(self.snapshot_runs(), before)

    async def test_dispatch_succeeds_and_surfaces_warning(self):
        seeded = self.seed_subagent(status='ready_for_review', edit_paths=('app.py',))
        historical = self.seed_subagent(
            status='accepted', workspace='refs/heads/codex/supervisor-old')
        checkout = mock.Mock(return_value=('b' * 40, self.repo / 'checkout'))
        launched = []
        record = supervisor_record(self.repo)
        patches = [
            mock.patch.object(server, 'load_project_policy', return_value={}),
            mock.patch.object(server, 'merge_policy', return_value={'mode': 'standard'}),
            mock.patch.object(server, 'model_settings',
                              return_value={'model': 'm', 'route': 'r', 'effort': 'high'}),
            mock.patch.object(server, 'endpoint_limits', lambda settings: {}),
            mock.patch.object(server, 'call_limits', return_value={'request_bytes': 100000}),
            mock.patch.object(server, 'resolve_skill_guidance', lambda *a: ({}, {})),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:A'}),
            # The real claim_project_work scan runs; only supervisor HEAD
            # plumbing around checkout is doubled, as in the floor suite.
            mock.patch.object(server.integration, 'load', return_value=record),
            mock.patch.object(server.integration, 'recover', lambda file, state: None),
            mock.patch.object(server.integration, 'head', lambda state: 'b' * 40),
            mock.patch.object(git_project, 'checkout_project', checkout),
            mock.patch.object(server.Run, 'launch',
                              lambda self, instruction, owner: launched.append(self.subagent_id)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        result = await server.subagent_start_project(
            'do it', 'm', 'r', make_ctx('owner'), edit_paths=['app.py'],
            checks=[['python', '-m', 'unittest']])
        # Success semantics unchanged: the subagent launched, warning attached.
        self.assertEqual(launched, [result['subagent_id']])
        warning = result['scope_warning']
        self.assertEqual(warning['total_overlaps'], 1)
        self.assertEqual(warning['overlaps'][0]['subagent_id'], seeded)
        self.assertNotIn(historical, json.dumps(warning))
        self.assertEqual(warning['overlaps'][0]['relation'], 'same')
        self.assertNotIn('seeded assignment', json.dumps(warning))
        # A sibling dispatch succeeds with no warning attached.
        server.active.clear()
        result = await server.subagent_start_project(
            'do it', 'm', 'r', make_ctx('owner'), edit_paths=['sibling.py'],
            checks=[['python', '-m', 'unittest']])
        self.assertEqual(len(launched), 2)
        self.assertNotIn('scope_warning', result)


class PureRelationTests(unittest.TestCase):
    def test_sibling_string_prefix_is_not_parent(self):
        self.assertIsNone(git_project.scope_relation('src/app.py', 'src/app.py.bak'))
        self.assertIsNone(git_project.scope_relation('src/', 'src2/app.py'))
        self.assertIsNone(git_project.scope_relation('src/a.py', 'src/b.py'))
        self.assertEqual(git_project.scope_relation('SRC/', 'src/a.py'), 'parent')
        self.assertIsNone(git_project.scope_relation('SRC2/', 'src/'))
        self.assertIsNone(git_project.scope_relation('SRC/PKG2/mod.py', 'src/pkg/mod.py'))
        self.assertIsNone(git_project.scope_relation('SRC/APP.PY', 'src/app.py.bak'))


if __name__ == '__main__':
    unittest.main()
