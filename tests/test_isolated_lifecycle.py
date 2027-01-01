"""Mocked regression tests for the isolated subagent export/discard lifecycle."""
import asyncio
from contextlib import nullcontext
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest import mock


def _stub_mcp_dependencies():
    """Let this mocked suite run under a plain interpreter without MCP deps.

    The real packages are used whenever they are installed (the MCP suites
    exercise registration end to end); the stubs only satisfy server.py's
    imports here, with tool() returning the wrapped function unchanged.
    """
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

from ordo_mentium import server
import ordo_mentium.isolation as isolation


class FakeSubagent:
    session = 'sess-1'

    async def open(self, session):
        return {'configOptions': [{'id': 'model', 'currentValue': 'expected/model'}]}

    async def prompt(self, instruction):
        return {'stopReason': 'end_turn', 'usage': {'input_tokens': 1}}


class FakeAgentSession:
    async def __aenter__(self):
        return FakeSubagent()

    async def __aexit__(self, *args):
        return False


class FakeWorkspace:
    created = []
    closed = []
    agent_calls = []
    export_error = None
    export_gate = None
    export_started = None

    def __init__(self, directory, image=None, resources=None):
        self.directory = Path(directory)
        self.image = image
        self.resources = resources
        type(self).created.append(self)

    async def initialize(self, cwd):
        pass

    async def export(self, destination):
        if type(self).export_started is not None:
            type(self).export_started.set()
        if type(self).export_gate is not None:
            await type(self).export_gate.wait()
        if type(self).export_error is not None:
            raise type(self).export_error
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
        return {}

    async def close(self):
        type(self).closed.append(self.directory)

    def agent(self, profile, broker_url, broker_token, on_update, request_bytes=None):
        type(self).agent_calls.append(request_bytes)
        return FakeAgentSession()


def fake_normalize_resources(resources=None):
    """Mirror the merged backend contract: cpu float, memory_mb/tmpfs_mb int, defaults."""
    if resources is None:
        resources = {}
    if not isinstance(resources, dict):
        raise ValueError('Isolated resources must be an object of resource limits')
    return {'cpu': float(resources.get('cpu', 2.0)),
            'memory_mb': int(resources.get('memory_mb', 2048)),
            'tmpfs_mb': int(resources.get('tmpfs_mb', 512))}


def fake_sync_mirror(snapshot, mirror, modes):
    mirror = Path(mirror)
    for source in Path(snapshot).rglob('*'):
        if source.is_file():
            target = mirror / source.relative_to(snapshot)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())


def make_run(root, name='run', **overrides):
    directory = Path(root) / name
    cwd = Path(root) / f'{name}-checkout'
    directory.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    state = {
        'target': 'project', 'backend': 'live', 'execution': 'isolated',
        'base': 'b' * 40, 'checkout': str(cwd), 'image': 'img:1',
        'isolated_resources': {'cpu': 1.0, 'memory_mb': 1024, 'tmpfs_mb': 256},
        'edit_paths': ['app.py'], 'checks': [], 'settings': {},
        'limits': {'request_bytes': 111}, 'usage': [], 'attempts': [{'dispatched_at': 0}],
        'status': 'running', 'summary': '', 'attention': None, 'subagent_test': None,
        'session': None, 'supervisor': 'owner', 'verification': None,
        'isolation_initialized': True, 'export_pending': False,
    }
    state.update(overrides)
    run = server.Run('0' * 32, directory, state)
    run.gateway = SimpleNamespace(url='http://127.0.0.1:9/v1', token='tok',
                                  limits={'request_bytes': 424242})
    return run


class IsolatedLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeWorkspace.created = []
        FakeWorkspace.closed = []
        FakeWorkspace.agent_calls = []
        FakeWorkspace.export_error = None
        FakeWorkspace.export_gate = None
        FakeWorkspace.export_started = None
        server.group_observations.clear()
        patchers = [
            mock.patch.object(isolation, 'IsolatedWorkspace', FakeWorkspace),
            mock.patch.object(isolation, 'sync_mirror', fake_sync_mirror),
            # Absent in this worktree's backend; present in the merged one.
            mock.patch.object(isolation, 'normalize_resources', fake_normalize_resources, create=True),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def claim_patch(self):
        return mock.patch.object(server.project, 'claim', lambda owner: nullcontext())

    def tool_patches(self, run):
        return [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            self.claim_patch(),
            mock.patch.object(server, 'get', return_value=run),
        ]

    async def test_transient_export_failure_preserves_completion_and_blocks_review(self):
        FakeWorkspace.export_error = OSError('docker unavailable')
        run = make_run(self.root)
        await run.supervise(run.directory / 'profile', 'fix it', 'expected/model')
        self.assertEqual(run.state['status'], 'ready_for_review')
        self.assertTrue(run.state['export_pending'])
        self.assertIn('docker unavailable', run.state['export_error'])
        with self.assertRaisesRegex(ValueError, 'Recover and export'):
            run.candidate()
        # The actual gateway limit, not the older state fallback, is forwarded.
        self.assertEqual(FakeWorkspace.agent_calls, [424242])
        self.assertEqual(FakeWorkspace.created[0].resources,
                         {'cpu': 1.0, 'memory_mb': 1024, 'tmpfs_mb': 256})
        self.assertEqual(FakeWorkspace.created[0].image, 'img:1')
        # Actionable evidence is surfaced compactly once the task is done,
        # while the preserved agent outcome remains the observed status.
        compact = server.compact_subagent(run, None)
        self.assertEqual(compact['status'], 'ready_for_review')
        self.assertTrue(compact['export_pending'])
        self.assertIn('docker unavailable', compact['export_error'])
        # subagent_result retries the export and still blocks review on failure.
        patches = self.tool_patches(run)
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'Recover and export'):
            await server.subagent_result(run.subagent_id, mock.Mock())
        self.assertTrue(run.state['export_pending'])
        # A later successful export clears the block and syncs the mirror off-loop.
        FakeWorkspace.export_error = None
        self.assertTrue(await run.export_isolated())
        self.assertFalse(run.state['export_pending'])
        self.assertNotIn('export_error', run.state)
        self.assertEqual((run.cwd / 'app.py').read_text(encoding='utf-8'), 'VALUE = 2\n')

    async def test_wait_and_result_stay_running_until_export_and_task_done(self):
        gate = asyncio.Event()
        started = asyncio.Event()
        FakeWorkspace.export_gate = gate
        FakeWorkspace.export_started = started
        run = make_run(self.root)
        task = asyncio.create_task(run.supervise(run.directory / 'profile', 'fix it', 'expected/model'))
        run.task = task
        await asyncio.wait_for(started.wait(), 5)
        # The prompt has finished but the export (and therefore the task) has not.
        self.assertEqual(run.state['status'], 'running')
        self.assertEqual(run.state.get('agent_outcome'), 'ready_for_review')
        run.gateway = None
        patches = self.tool_patches(run) + [
            mock.patch.object(server, 'selected_runs', return_value=[run]),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server, 'PROJECT_ROOT', None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        waited = await server.subagent_wait(run.subagent_id, mock.Mock(), seconds=1)
        self.assertEqual(waited['status'], 'running')
        group = await server.subagent_wait_group(mock.Mock(), subagent_ids=[run.subagent_id], seconds=1)
        row = group['subagents'][0]
        self.assertEqual(row['status'], 'running')
        self.assertTrue(row['export_pending'])
        self.assertEqual(row['agent_outcome'], 'ready_for_review')
        self.assertEqual(server.public(run)['status'], 'running')
        with self.assertRaisesRegex(ValueError, 'Wait for the subagent'):
            await server.subagent_result(run.subagent_id, mock.Mock())
        gate.set()
        await asyncio.wait_for(task, 5)
        self.assertTrue(task.done())
        self.assertEqual(run.state['status'], 'ready_for_review')
        self.assertNotIn('agent_outcome', run.state)
        self.assertFalse(run.state['export_pending'])
        group = await server.subagent_wait_group(mock.Mock(), subagent_ids=[run.subagent_id], seconds=1)
        self.assertEqual(group['subagents'][0]['status'], 'ready_for_review')
        self.assertNotIn('export_pending', group['subagents'][0])
        run.candidate = lambda: (b'+VALUE = 2\n', 'a' * 64)
        result = await server.subagent_result(run.subagent_id, mock.Mock())
        self.assertEqual(result['status'], 'ready_for_review')
        self.assertIn('+VALUE = 2', result['patch'])

    async def test_hard_kill_in_export_persists_outcome_and_get_publishes_it(self):
        gate = asyncio.Event()
        started = asyncio.Event()
        FakeWorkspace.export_gate = gate
        FakeWorkspace.export_started = started
        run = make_run(self.root, name='0' * 32)
        task = asyncio.create_task(run.supervise(run.directory / 'profile', 'fix it', 'expected/model'))
        await asyncio.wait_for(started.wait(), 5)
        # Simulate a hard kill now: only the durable record survives, in both
        # the primary and its last-known-good backup.
        for name in ('status.json', 'status.json.bak'):
            saved = json.loads((run.directory / name).read_text(encoding='utf-8'))
            self.assertEqual(saved['status'], 'running')
            self.assertEqual(saved['agent_outcome'], 'ready_for_review')
            self.assertTrue(saved['export_pending'])
        original_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(original_active)))
        with mock.patch.object(server, 'RUNS', self.root):
            reloaded = server.get(run.subagent_id, 'owner')
        self.assertEqual(reloaded.state['status'], 'ready_for_review')
        self.assertNotIn('agent_outcome', reloaded.state)
        self.assertTrue(reloaded.state['export_pending'])  # pending export preserved
        persisted = json.loads((run.directory / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(persisted['status'], 'ready_for_review')
        self.assertTrue(persisted['export_pending'])
        gate.set()
        await asyncio.wait_for(task, 5)

    def test_get_publishes_saved_outcomes_and_replay_guard(self):
        original_active = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(original_active)))

        def accounting(run, kind):
            (run.directory / 'request-count.txt').write_text('1\n', encoding='ascii')
            cost = 0.1 if kind == 'settled' else None
            server.write_usage(run.directory / 'usage.json',
                               {'gen-1': {'generation': 'gen-1', 'usage': {'cost': cost}}})

        cases = [
            # label, saved outcome, accounting, overrides, published status
            ('ready settled', 'ready_for_review', 'settled',
             {'reason': 'stale reason'}, 'ready_for_review'),
            ('ready unresolved', 'ready_for_review', 'unresolved',
             {'reason': None}, 'needs_attention'),
            ('failed settled', 'failed', 'settled',
             {'reason': 'boom'}, 'failed'),
            ('attention settled', 'needs_attention', 'settled',
             {'reason': 'prompt stopped', 'attention': 'review me'}, 'needs_attention'),
            ('cancelled unresolved', 'cancelled', 'unresolved',
             {'reason': 'stop requested'}, 'cancelled'),
            ('cancelled settled', 'cancelled', 'settled',
             {'reason': 'stop requested'}, 'cancelled'),
            ('invalid settled', 'bogus', 'settled',
             {'reason': None}, 'cancelled'),
            ('invalid unresolved', 'bogus', 'unresolved',
             {'reason': None}, 'cancelled'),
        ]
        for label, outcome, kind, overrides, expected in cases:
            with self.subTest(label=label):
                server.active.clear()
                run = make_run(self.root, name='0' * 32, agent_outcome=outcome,
                               export_pending=True, **overrides)
                run.gateway = None
                run.save()
                accounting(run, kind)
                with mock.patch.object(server, 'RUNS', self.root):
                    reloaded = server.get(run.subagent_id, 'owner')
                self.assertEqual(reloaded.state['status'], expected)
                self.assertNotIn('agent_outcome', reloaded.state)
                self.assertTrue(reloaded.state['export_pending'])
                persisted = json.loads((run.directory / 'status.json').read_text(encoding='utf-8'))
                self.assertEqual(persisted['status'], expected)
                self.assertTrue(persisted['export_pending'])
                if kind == 'unresolved':
                    self.assertIs(reloaded.state['replay_blocked'], True)
                else:
                    self.assertNotIn('replay_blocked', reloaded.state)
                if label == 'ready settled':
                    self.assertIsNone(reloaded.state['reason'])
                elif label == 'ready unresolved':
                    self.assertEqual(reloaded.state['reason'], server.REPLAY_BLOCKED_REASON)
                    self.assertEqual(reloaded.state['attention'], server.REPLAY_BLOCKED_ATTENTION)
                elif label == 'failed settled':
                    self.assertEqual(reloaded.state['reason'], 'boom')
                elif label == 'attention settled':
                    self.assertEqual(reloaded.state['reason'], 'prompt stopped')
                    self.assertEqual(reloaded.state['attention'], 'review me')
                elif outcome == 'cancelled':
                    self.assertEqual(reloaded.state['reason'], 'stop requested')
                else:  # an invalid saved outcome is no outcome at all
                    self.assertIn('Previous Ordo Mentium process exited', reloaded.state['reason'])

    async def test_launch_clears_stale_agent_outcome(self):
        run = make_run(self.root, status='ready_for_review', agent_outcome='failed',
                       reason='old failure')
        run.gateway = None
        seen = []

        async def fake_execute(instruction):
            seen.append(dict(run.state))

        run.execute = fake_execute
        with mock.patch.object(server, 'project', mock.Mock()):
            run.launch('continue', 'owner')
            await run.task
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]['status'], 'running')
        self.assertNotIn('agent_outcome', seen[0])
        self.assertIsNone(run._agent_status)
        persisted = json.loads((run.directory / 'status.json').read_text(encoding='utf-8'))
        self.assertNotIn('agent_outcome', persisted)

    async def test_correction_resume_after_rejected_export(self):
        run = make_run(self.root, session='sess-1', status='ready_for_review',
                       export_pending=True, export_error='rejected: symlink in snapshot')
        run.gateway = None
        run.launch = mock.Mock()
        run.export_isolated = mock.AsyncMock(side_effect=OSError('still rejected'))
        patches = self.tool_patches(run) + [
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'isolated', 'image': 'img:1'}),
            mock.patch.object(server, 'normalize_policy', return_value={}),
            mock.patch.object(server, 'merge_policy', return_value={}),
            mock.patch.object(server, 'load_project_policy', return_value={}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        await server.subagent_message(run.subagent_id, 'remove the symlink and retest', mock.Mock())
        run.export_isolated.assert_not_called()
        run.launch.assert_called_once()
        self.assertIn('remove the symlink', run.launch.call_args.args[0])

    async def test_discarded_candidate_cannot_resume_or_accept(self):
        run = make_run(self.root, session='sess-1', status='cancelled',
                       discarded_unexported=True, environment_released=True)
        run.gateway = None
        run.launch = mock.Mock()
        patches = self.tool_patches(run) + [
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'isolated', 'image': 'img:1'}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'discarded'):
            await server.subagent_message(run.subagent_id, 'try again', mock.Mock())
        run.launch.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'discarded'):
            await server.subagent_accept(run.subagent_id, 'a' * 64, mock.Mock())
        with self.assertRaisesRegex(ValueError, 'discarded'):
            run.candidate()

    async def test_sync_mirror_cancellation_never_releases_while_write_running(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocking_sync(snapshot, mirror, modes):
            started.set()
            release.wait(10)
            finished.set()

        run = make_run(self.root, status='cancelled', export_pending=True)
        with mock.patch.object(isolation, 'sync_mirror', blocking_sync):
            export_task = asyncio.create_task(run.export_isolated())
            release_task = asyncio.create_task(server.release_isolated_environment(run))
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(started.is_set())
            # The event loop stays responsive while the sync runs in a thread.
            await asyncio.wait_for(asyncio.sleep(0.01), 1)
            await asyncio.sleep(0.05)
            self.assertFalse(release_task.done())
            release_task.cancel()
            await asyncio.sleep(0.1)
            self.assertFalse(release_task.done(), 'release proceeded while mirror write was running')
            self.assertEqual(FakeWorkspace.closed, [])
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await release_task
            self.assertTrue(finished.is_set())
            self.assertEqual(FakeWorkspace.closed, [])
            self.assertTrue(await export_task)
        self.assertFalse(run.state['export_pending'])
        result = await server.release_isolated_environment(run)
        self.assertTrue(result['environment_released'])
        self.assertEqual(FakeWorkspace.closed, [run.directory])

    async def test_release_requires_explicit_discard_and_records_evidence(self):
        FakeWorkspace.export_error = ValueError('unsafe snapshot path')
        run = make_run(self.root, status='cancelled', export_pending=True)
        patches = self.tool_patches(run)
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'discard_unexported=True'):
            await server.subagent_release_environment(run.subagent_id, mock.Mock())
        self.assertFalse(run.state.get('discarded_unexported'))
        self.assertEqual(FakeWorkspace.closed, [])
        result = await server.subagent_release_environment(
            run.subagent_id, mock.Mock(), discard_unexported=True,
            discard_reason='guest created a symlink; unrecoverable')
        self.assertTrue(result['discarded_unexported'])
        self.assertTrue(run.state['environment_released'])
        self.assertEqual(run.state['discard_reason'], 'guest created a symlink; unrecoverable')
        self.assertIn('unsafe snapshot path', run.state['discard_evidence']['export_error'])
        self.assertTrue(run.state['discard_evidence']['export_pending_at_discard'])
        self.assertIn('discarded_at', run.state['discard_evidence'])
        self.assertEqual(FakeWorkspace.closed, [run.directory])
        with self.assertRaisesRegex(ValueError, 'discarded'):
            run.launch('again', 'owner')

    async def test_discard_not_allowed_for_ready_or_accepted(self):
        FakeWorkspace.export_error = OSError('export still failing')
        for index, status in enumerate(('ready_for_review', 'accepted')):
            with self.subTest(status=status):
                run = make_run(self.root, f'run{index}', status=status, export_pending=True)
                with self.assertRaises(ValueError):
                    await server.release_isolated_environment(run, discard_unexported=True)
                self.assertFalse(run.state.get('discarded_unexported'))
                self.assertFalse(run.state.get('environment_released'))
        self.assertEqual(FakeWorkspace.closed, [])

    async def test_supervisor_close_requires_explicit_discard_and_handles_failed(self):
        FakeWorkspace.export_error = ValueError('guest export rejected')
        run = make_run(self.root, status='failed', export_pending=True)
        state = {'owner': 'owner', 'pending': None, 'integrated': [], 'head': 'h' * 40,
                 'checkout': str(self.root), 'closed': False}
        saved = []
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            self.claim_patch(),
            mock.patch.object(server, 'supervisor_state',
                              return_value=(self.root / 'supervisor.json', state)),
            mock.patch.object(server, 'selected_runs', return_value=[run]),
            mock.patch.object(server.integration, 'require_clean', lambda cwd: None),
            mock.patch.object(server.integration, 'save', lambda file, value: saved.append(dict(value))),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'discard_unexported=True'):
            await server.supervisor_close(mock.Mock())
        self.assertFalse(state.get('closed'))
        self.assertEqual(saved, [])
        self.assertEqual(FakeWorkspace.closed, [])
        self.assertFalse(run.state.get('discarded_unexported'))
        result = await server.supervisor_close(mock.Mock(), discard_unexported=True)
        self.assertTrue(result['closed'])
        self.assertTrue(run.state['discarded_unexported'])
        self.assertTrue(run.state['environment_released'])
        self.assertIn('guest export rejected', run.state['discard_evidence']['export_error'])
        self.assertEqual(FakeWorkspace.closed, [run.directory])

    async def test_subagent_execution_stores_isolated_resources(self):
        saved = {}
        current = {'mode': 'native', 'image': isolation.IMAGE}
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server, 'PROJECT_ROOT', self.root),
            mock.patch.object(server, 'integration_check', None),
            self.claim_patch(),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'selected_runs', return_value=[]),
            mock.patch.object(server, 'load_execution_policy', lambda: dict(current)),
            mock.patch.object(server.integration, 'save',
                              lambda file, policy: saved.update(policy)),
            mock.patch.object(isolation, 'resolve_image', lambda image: image),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        policy = await server.subagent_execution(mock.Mock(), mode='isolated', image=isolation.IMAGE,
                                               isolated_resources={'memory_mb': 4096})
        expected = {'cpu': 2.0, 'memory_mb': 4096, 'tmpfs_mb': 512}
        self.assertEqual(policy['isolated_resources'], expected)
        self.assertEqual(saved['isolated_resources'], expected)
        defaults = await server.subagent_execution(mock.Mock(), mode='isolated')
        self.assertEqual(defaults['image'], isolation.IMAGE)
        self.assertEqual(defaults['isolated_resources'],
                         {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512})
        # Unauthorized changes are refused without approval: a custom image
        # (even on first opt-in) and a downgrade from isolated to native.
        saved.clear()
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='isolated', image='img:1')
        current.update(mode='isolated',
                       isolated_resources={'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512})
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='native')
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='isolated', image='img:1')
        self.assertEqual(saved, {})
        current.update(mode='native')
        current.pop('isolated_resources', None)
        with self.assertRaisesRegex(ValueError, 'only available for isolated'):
            await server.subagent_execution(mock.Mock(), mode='native',
                                          isolated_resources={'memory_mb': 4096})
        native = await server.subagent_execution(mock.Mock(), mode='native')
        self.assertNotIn('isolated_resources', native)
        with self.assertRaisesRegex(ValueError, 'must be an object'):
            await server.subagent_execution(mock.Mock(), mode='isolated',
                                          isolated_resources=['memory_mb'])

    def test_workspace_and_agent_forwarding_new_contract(self):
        # Authoritative backend API: resources/request_bytes are always
        # forwarded, never silently dropped by a compatibility fallback.
        resources = {'cpu': 1.5, 'memory_mb': 1024, 'tmpfs_mb': 256}
        workspace = server.make_isolated_workspace(self.root, 'img:1', resources)
        self.assertEqual(workspace.image, 'img:1')
        self.assertEqual(workspace.resources, resources)
        # Normalization goes through the backend (mocked with the merged defaults).
        self.assertEqual(server.normalized_isolated_resources({'memory_mb': '1024'}),
                         {'cpu': 2.0, 'memory_mb': 1024, 'tmpfs_mb': 512})
        self.assertEqual(server.normalized_isolated_resources(None),
                         {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512})
        # Old saved run without isolated_resources passes resources=None through.
        run = make_run(self.root, 'old')
        del run.state['isolated_resources']
        run.isolated_workspace()
        self.assertIsNone(FakeWorkspace.created[-1].resources)
        self.assertEqual(FakeWorkspace.created[-1].image, 'img:1')

        calls = []

        class ModernAgent:
            def agent(self, profile, url, token, on_update, request_bytes=None):
                calls.append(request_bytes)
                return request_bytes

        self.assertEqual(
            server.make_isolated_agent(ModernAgent(), 'p', 'u', 't', lambda event: None,
                                       request_bytes=99), 99)
        self.assertEqual(calls, [99])

    def test_tool_signatures_expose_new_options(self):
        start = inspect.signature(server.subagent_start_project).parameters
        self.assertIn('isolated_resources', start)
        self.assertIsNone(start['isolated_resources'].default)
        execution = inspect.signature(server.subagent_execution).parameters
        self.assertIn('isolated_resources', execution)
        release = inspect.signature(server.subagent_release_environment).parameters
        self.assertIn('discard_unexported', release)
        self.assertFalse(release['discard_unexported'].default)
        close = inspect.signature(server.supervisor_close).parameters
        self.assertIn('discard_unexported', close)
        self.assertFalse(close['discard_unexported'].default)


if __name__ == '__main__':
    unittest.main()
