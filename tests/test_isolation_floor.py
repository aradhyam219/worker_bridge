"""Phase-2 isolation floor: persistence, mixed-mode history and recovery.

Stdlib only. Server tools are exercised with the same MCP stubs used by the
isolated-lifecycle suite so the file runs under a plain interpreter.
"""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


def _stub_mcp_dependencies():
    import sys
    import types
    try:
        __import__('mcp.server.fastmcp')
    except Exception:
        fastmcp = types.ModuleType('mcp.server.fastmcp')

        class Context:
            pass

        class FastMCP:
            def __init__(self, *args, **kwargs):
                pass

            def tool(self, *args, **kwargs):
                def decorator(function):
                    return function
                return decorator

        fastmcp.Context = Context
        fastmcp.FastMCP = FastMCP
        package = types.ModuleType('mcp')
        server_package = types.ModuleType('mcp.server')
        server_package.fastmcp = fastmcp
        package.server = server_package
        sys.modules.setdefault('mcp', package)
        sys.modules.setdefault('mcp.server', server_package)
        sys.modules['mcp.server.fastmcp'] = fastmcp
    try:
        __import__('pydantic')
    except Exception:
        pydantic = types.ModuleType('pydantic')

        class BaseModel:
            pass

        pydantic.BaseModel = BaseModel
        sys.modules.setdefault('pydantic', pydantic)


_stub_mcp_dependencies()

from worker_bridge import integration, isolation_floor, project as git_project, server  # noqa: E402
import worker_bridge.isolation as isolation  # noqa: E402


def iso_row(image='img:A', **extra):
    row = {'worker_id': 'a' * 32, 'sha256': 'b' * 64, 'execution': 'isolated', 'image': image}
    row.update(extra)
    return row


def native_row(**extra):
    row = {'worker_id': 'c' * 32, 'sha256': 'd' * 64}
    row.update(extra)
    return row


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def supervisor_record(root, **overrides):
    """Complete supervisor record satisfying state_store validation."""
    root = Path(root)
    record = {'owner': 'owner', 'checkout': str(root), 'branch': 'refs/heads/codex/supervisor-test',
              'destination': str(root), 'destination_branch': 'refs/heads/main',
              'base': 'b' * 40, 'head': 'b' * 40, 'pending': None, 'integrated': []}
    record.update(overrides)
    return record


def make_run(root, name='run', **overrides):
    directory = Path(root) / name
    cwd = Path(root) / f'{name}-checkout'
    directory.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    state = {
        'target': 'project', 'backend': 'live', 'execution': 'native', 'image': None,
        'base': 'b' * 40, 'checkout': str(cwd), 'edit_paths': ['app.py'], 'checks': [],
        'settings': {'privacy': {}}, 'limits': {'request_bytes': 100000}, 'usage': [],
        'attempts': [{'dispatched_at': 0}], 'status': 'ready_for_review', 'summary': '',
        'attention': None, 'reason': None, 'worker_test': None, 'session': 'sess-1',
        'supervisor': 'owner', 'verification': {'passed': True, 'sha256': 'a' * 64},
    }
    state.update(overrides)
    return server.Run('0' * 32, directory, state)


class FloorUnitTests(unittest.TestCase):
    def test_pinned_from_pending_integrated_and_stored_field(self):
        self.assertIsNone(isolation_floor.pinned_image({'integrated': [], 'pending': None}))
        self.assertIsNone(isolation_floor.pinned_image(None))
        pending = {'integrated': [native_row()], 'pending': iso_row()}
        self.assertEqual(isolation_floor.pinned_image(pending), 'img:A')
        self.assertTrue(isolation_floor.refresh(pending))
        self.assertEqual(pending['isolation_image'], 'img:A')
        # The one persisted field keeps pinning after pending is cleared.
        stored = {'isolation_image': 'img:A', 'integrated': [], 'pending': None}
        self.assertEqual(isolation_floor.pinned_image(stored), 'img:A')
        self.assertFalse(isolation_floor.refresh(stored))

    def test_closed_session_ends_the_floor(self):
        closed = {'closed': True, 'isolation_image': 'img:A',
                  'integrated': [iso_row()], 'pending': None}
        self.assertIsNone(isolation_floor.pinned_image(closed))
        self.assertIsNone(isolation_floor.require(closed, 'native', None, 'dispatch'))
        self.assertFalse(isolation_floor.refresh(closed))

    def test_require_blocks_native_and_incompatible_images(self):
        state = {'integrated': [iso_row()], 'pending': None}
        isolation_floor.require(state, 'isolated', 'img:A', 'dispatch')
        with self.assertRaisesRegex(ValueError, 'Isolation floor requires isolated'):
            isolation_floor.require(state, 'native', None, 'dispatch')
        with self.assertRaisesRegex(ValueError, 'Incompatible image'):
            isolation_floor.require(state, 'isolated', 'img:B', 'dispatch')
        # No pin (fresh session): policy controls, both modes pass.
        fresh = {'integrated': [native_row()], 'pending': None}
        isolation_floor.require(fresh, 'native', None, 'dispatch')

    def test_missing_or_contradictory_image_data_fails_safely(self):
        missing = {'integrated': [{'execution': 'isolated'}], 'pending': None}
        with self.assertRaisesRegex(ValueError, 'no recorded image'):
            isolation_floor.pinned_image(missing)
        bad_stored = {'isolation_image': '', 'integrated': [], 'pending': None}
        with self.assertRaisesRegex(ValueError, 'missing or invalid'):
            isolation_floor.pinned_image(bad_stored)
        contra = {'isolation_image': 'img:B', 'integrated': [iso_row()], 'pending': None}
        with self.assertRaisesRegex(ValueError, 'Contradictory isolation images'):
            isolation_floor.pinned_image(contra)
        # Only real data counts: a row without execution='isolated' never pins.
        legacy = {'integrated': [{'image': 'img:A'}], 'pending': None}
        self.assertIsNone(isolation_floor.pinned_image(legacy))
        with self.assertRaisesRegex(ValueError, 'history is invalid'):
            isolation_floor.pinned_image({'integrated': 'nope', 'pending': None})


def git(repo, *args, binary=False):
    result = subprocess.run(['git', '-C', str(repo), *args], check=True,
                            capture_output=True)
    return result.stdout if binary else result.stdout.decode().strip()


class IntegrationFloorTests(unittest.TestCase):
    def test_start_does_not_inherit_closed_session_and_stage_enforces_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / 'repo'
            repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
            git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'add', 'app.py')
            git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'one')
            head = git(repo, 'rev-parse', 'HEAD')
            runs = root / 'runs'
            file = runs / 'supervisor.json'
            write_json(file, {
                'owner': 'owner', 'closed': True, 'branch': 'refs/heads/codex/supervisor-old',
                'checkout': str(repo), 'destination': str(repo),
                'destination_branch': 'refs/heads/main', 'base': head, 'head': head,
                'pending': None, 'integrated': [iso_row(commit=head)]})
            worktrees = root / 'worktrees'
            with mock.patch.object(git_project, 'WORKTREES', worktrees):
                state = integration.start(repo, file, 'owner2')
                # Closing ended the old session's floor: the new open session
                # starts unpinned even though the archived file has img:A.
                self.assertNotIn('isolation_image', state)
                # Now pin *this* session with its own integrated isolated row.
                state['integrated'].append(iso_row(commit=head))
                self.assertTrue(isolation_floor.refresh(state))
                integration.save(file, state)

                worker_dir = root / 'worker-checkout'
                git(repo, 'worktree', 'add', '-q', str(worker_dir), head)
                (worker_dir / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
                patch = git(worker_dir, 'diff', '--binary', binary=True)

                class FakeRun:
                    worker_id = 'f' * 32

                    def __init__(self, directory, run_state):
                        self.directory = directory
                        self.state = run_state

                run_dir = root / 'run'
                run_dir.mkdir()
                native = FakeRun(run_dir, {'base': head, 'execution': 'native'})
                with self.assertRaisesRegex(ValueError, 'Isolation floor'):
                    integration.stage(file, state, native, b'x', 'c' * 64, head, [])
                self.assertIsNone(state['pending'])
                isolated = FakeRun(run_dir, {'base': head, 'execution': 'isolated',
                                             'image': 'img:A'})
                integration.stage(file, state, isolated, patch, 'd' * 64, head, [])
                self.assertEqual(state['pending']['execution'], 'isolated')
                saved = json.loads(file.read_text(encoding='utf-8'))
                self.assertEqual(saved['isolation_image'], 'img:A')
                self.assertEqual(saved['pending']['image'], 'img:A')

    def test_start_of_existing_open_session_infers_pin_on_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / 'repo'
            repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
            git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'add', 'app.py')
            git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'one')
            head = git(repo, 'rev-parse', 'HEAD')
            branch = git(repo, 'symbolic-ref', 'HEAD')
            file = root / 'runs' / 'supervisor.json'
            write_json(file, supervisor_record(repo, closed=False, branch=branch,
                                               destination_branch=branch, base=head, head=head,
                                               integrated=[iso_row(commit=head)]))
            state = integration.start(repo, file, 'owner')
            self.assertEqual(state['isolation_image'], 'img:A')
            saved = json.loads(file.read_text(encoding='utf-8'))
            self.assertEqual(saved['isolation_image'], 'img:A')

    def test_commit_refuses_native_pending_on_isolated_history(self):
        with tempfile.TemporaryDirectory() as temp:
            state = {'checkout': temp, 'branch': 'refs/heads/codex/s', 'head': 'h' * 40,
                     'integrated': [iso_row(commit='h' * 40)],
                     'pending': {**native_row(), 'base': 'h' * 40, 'status': 'staged',
                                 'commands': [], 'verification': {'passed': True,
                                                                  'fingerprint': 'x'}}}
            with self.assertRaisesRegex(ValueError, 'Isolation floor'):
                integration.commit(Path(temp) / 'supervisor.json', state, 'x', 'subj', 'body')


class ServerFloorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'PROJECT_ROOT', self.root),
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'integration_check', None),
            # Mirror the real claim_project_work: return the supervisor state it loaded.
            mock.patch.object(server, 'claim_project_work',
                              lambda owner, *, scope_states=None: json.loads(
                                  (self.runs / 'supervisor.json').read_text(encoding='utf-8'))
                              if (self.runs / 'supervisor.json').is_file() else None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        # Native-default project, but this open session already integrated img:A.
        write_json(self.runs / 'supervisor.json',
                   supervisor_record(self.root, base='h' * 40, head='h' * 40,
                                     integrated=[iso_row(commit='h' * 40)]))

    def tool_patches(self, run):
        return [mock.patch.object(server, 'get', return_value=run),
                mock.patch.object(server, 'load_execution_policy',
                                  return_value={'mode': 'native', 'image': 'img:B'})]

    async def test_stale_native_resume_accept_and_verify_blocked(self):
        run = make_run(self.root)
        run.launch = mock.Mock()
        run.candidate = mock.Mock(return_value=(b'patch', 'a' * 64))
        for patcher in self.tool_patches(run):
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(server, 'normalize_policy', return_value={}):
            with self.assertRaisesRegex(ValueError, 'Isolation floor'):
                await server.worker_message(run.worker_id, 'continue', mock.Mock())
        run.launch.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'Isolation floor'):
            await server.worker_accept(run.worker_id, 'a' * 64, mock.Mock())
        self.assertNotEqual(run.state['status'], 'accepted')
        with self.assertRaisesRegex(ValueError, 'Isolation floor'):
            await server._start_verification_async(run, 'owner', 120)
        self.assertIsNone(run.verification_job)

    async def test_compatible_isolated_accept_allowed_incompatible_blocked(self):
        run = make_run(self.root, execution='isolated', image='img:A')
        run.candidate = mock.Mock(return_value=(b'patch', 'a' * 64))
        for patcher in self.tool_patches(run):
            patcher.start()
            self.addCleanup(patcher.stop)
        result = await server.worker_accept(run.worker_id, 'a' * 64, mock.Mock())
        self.assertEqual(result['status'], 'accepted')

        bad = make_run(self.root, 'bad', execution='isolated', image='img:B')
        bad.candidate = mock.Mock(return_value=(b'patch', 'a' * 64))
        with mock.patch.object(server, 'get', return_value=bad):
            with self.assertRaisesRegex(ValueError, 'Incompatible image'):
                await server.worker_accept(bad.worker_id, 'a' * 64, mock.Mock())

    async def test_supervisor_integrate_blocks_stale_native(self):
        run = make_run(self.root, status='accepted')
        state = {'owner': 'owner', 'pending': None, 'integrated': [iso_row(commit='h' * 40)],
                 'branch': 'refs/heads/codex/s', 'head': 'h' * 40,
                 'checkout': str(self.root)}
        patches = self.tool_patches(run) + [
            mock.patch.object(server, 'supervisor_state',
                              return_value=(self.runs / 'supervisor.json', state))]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'Isolation floor'):
            await server.supervisor_integrate(run.worker_id, 'a' * 64, 'h' * 40, mock.Mock())

    async def test_dispatch_native_blocked_isolated_compatible_allowed(self):
        checkout = mock.Mock(return_value=('b' * 40, self.root / 'checkout'))
        launched = []
        base_patches = [
            mock.patch.object(server, 'load_project_policy', return_value={}),
            mock.patch.object(server, 'merge_policy', return_value={'mode': 'standard'}),
            mock.patch.object(server, 'model_settings',
                              return_value={'model': 'm', 'route': 'r', 'effort': 'high'}),
            mock.patch.object(server, 'endpoint_limits', lambda settings: {}),
            mock.patch.object(server, 'call_limits',
                              return_value={'request_bytes': 100000}),
            mock.patch.object(server, 'resolve_skill_guidance', return_value=({}, {})),
            # The workspace already loaded at dispatch carries the open session.
            mock.patch.object(server.integration, 'load', return_value=supervisor_record(
                self.root, integrated=[iso_row(commit='b' * 40)])),
            mock.patch.object(server.integration, 'recover', lambda file, state: None),
            mock.patch.object(server.integration, 'head', lambda state: 'b' * 40),
            mock.patch.object(git_project, 'checkout_project', checkout),
            mock.patch.object(server.Run, 'launch',
                              lambda self, instruction, owner: launched.append(self)),
        ]
        for patcher in base_patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(server, 'load_execution_policy',
                               return_value={'mode': 'native', 'image': 'img:B'}):
            with self.assertRaisesRegex(ValueError, 'Isolation floor'):
                await server.worker_start_project('do it', 'm', 'r', mock.Mock(),
                                                  edit_paths=['app.py'],
                                                  checks=[['python', '-m', 'unittest']])
            checkout.assert_not_called()
            self.assertEqual(launched, [])
        with mock.patch.object(server, 'load_execution_policy',
                               return_value={'mode': 'native', 'image': 'img:A-tag'}), \
                mock.patch.object(isolation, 'resolve_image',
                                  lambda image: 'img:A' if image == 'img:A-tag' else image):
            result = await server.worker_start_project(
                'do it', 'm', 'r', mock.Mock(), edit_paths=['app.py'],
                checks=[['python', '-m', 'unittest']], execution='isolated')
            self.assertEqual(result['execution'], 'isolated')
            self.assertEqual(result['image'], 'img:A')
            checkout.assert_called_once()

    async def test_closed_session_dispatch_and_accept_use_policy_not_old_pin(self):
        # Closing ended the floor: with a closed supervisor file, a native
        # worker may be accepted under the (native) project policy again.
        write_json(self.runs / 'supervisor.json',
                   supervisor_record(self.root, closed=True, base='h' * 40, head='h' * 40,
                                     isolation_image='img:A',
                                     integrated=[iso_row(commit='h' * 40)]))
        run = make_run(self.root)
        run.candidate = mock.Mock(return_value=(b'patch', 'a' * 64))
        for patcher in self.tool_patches(run):
            patcher.start()
            self.addCleanup(patcher.stop)
        result = await server.worker_accept(run.worker_id, 'a' * 64, mock.Mock())
        self.assertEqual(result['status'], 'accepted')

    async def test_supervisor_verify_mixed_native_pending_runs_isolated_with_floor_image(self):
        state = {'owner': 'owner', 'checkout': str(self.root), 'branch': 'refs/heads/codex/s',
                 'head': 'h' * 40,
                 'integrated': [iso_row(commit='h' * 40)],
                 'pending': {**native_row(), 'base': 'h' * 40, 'status': 'staged',
                             'commands': [['python', '-m', 'unittest']], 'verification': None}}
        workspaces = []

        class FakeWorkspace:
            def __init__(self, directory, image, resources=None):
                self.image = image
                workspaces.append(self)

            async def verify(self, cwd, argv, timeout, log):
                return {'passed': True}

        class FakeVerification:
            result = {'status': 'running'}

            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs

        made = []

        def make_verification(*args, **kwargs):
            made.append((args, kwargs))
            return FakeVerification(*args, **kwargs)
        patches = [
            mock.patch.object(server, 'supervisor_state',
                              return_value=(self.runs / 'supervisor.json', state)),
            mock.patch.object(server.integration, 'fingerprint',
                              return_value=('d' * 64, 'tree')),
            mock.patch.object(server.integration, 'save', lambda file, value: None),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:B'}),
            mock.patch.object(server, 'make_isolated_workspace',
                              lambda directory, image, resources=None:
                              FakeWorkspace(directory, image, resources)),
            mock.patch.object(server, 'Verification', side_effect=make_verification),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(server.project, 'acquire', lambda owner: None), \
                mock.patch.object(server.project, 'release', lambda: None):
            await server.supervisor_verify_start(mock.Mock(), timeout_seconds=30)
        # Native pending + isolated history + native policy: verification must
        # use the recorded floor image in isolation, never native, never img:B.
        self.assertEqual([w.image for w in workspaces], ['img:A'])
        self.assertEqual(len(made), 1)
        self.assertIn('execute_command', made[0][1])

    async def test_supervisor_verify_pending_isolated_without_image_refused(self):
        state = {'owner': 'owner', 'checkout': str(self.root), 'branch': 'refs/heads/codex/s',
                 'head': 'h' * 40, 'integrated': [],
                 'pending': {**iso_row(image=None), 'image': None, 'base': 'h' * 40,
                             'status': 'staged', 'commands': [], 'verification': None}}
        del state['pending']['image']
        patches = [
            mock.patch.object(server, 'supervisor_state',
                              return_value=(self.runs / 'supervisor.json', state)),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:B'}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'no recorded image'):
            await server.supervisor_verify_start(mock.Mock(), timeout_seconds=30)


if __name__ == '__main__':
    unittest.main()
