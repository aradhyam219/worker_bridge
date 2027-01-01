"""Slow supervisor Git operations must keep the loop responsive and serialized."""
import asyncio
import sys
from contextlib import nullcontext
from pathlib import Path
import tempfile
import threading
import time
import types
import unittest
from unittest import mock


def _stub_mcp_dependencies():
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

from ordo_mentium import server  # noqa: E402


class SlowCounter:
    def __init__(self):
        self.lock = threading.Lock()
        self.current = 0
        self.maximum = 0
        self.calls = 0
        self.started = threading.Event()
        self.completed = threading.Event()

    def enter(self):
        with self.lock:
            self.current += 1
            self.calls += 1
            self.maximum = max(self.maximum, self.current)
        self.started.set()

    def exit(self):
        with self.lock:
            self.current -= 1
        self.completed.set()


class SupervisorResponsiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.counter = SlowCounter()
        self.delay = {'value': 0.35}
        self.record = {'owner': 'owner', 'checkout': str(self.repo),
                       'branch': 'refs/heads/codex/supervisor-test',
                       'destination': str(self.repo), 'destination_branch': 'refs/heads/main',
                       'base': 'b' * 40, 'head': 'b' * 40, 'pending': None, 'integrated': []}
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'PROJECT_ROOT', self.repo),
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'supervisor_state',
                              return_value=(self.runs / 'supervisor.json', self.record)),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:A'}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        server.active.clear()
        self.addCleanup(server.active.clear)

    async def heartbeat(self):
        ticks = []

        async def beat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        task = asyncio.create_task(beat())
        return task, ticks

    async def run_with_heartbeat(self, operation):
        beat, ticks = await self.heartbeat()
        try:
            result = await asyncio.wait_for(operation, 5)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        self.assertGreaterEqual(len(ticks), 12)
        self.assertLess(max(gaps), 0.2)
        return result

    def slow_start(self, root, file, owner):
        self.counter.enter()
        try:
            time.sleep(self.delay['value'])
            return self.record
        finally:
            self.counter.exit()

    def make_run(self, digest='a' * 64):
        directory = self.root / ('run-' + digest[:4])
        directory.mkdir(parents=True, exist_ok=True)
        cwd = self.root / ('checkout-' + digest[:4])
        cwd.mkdir(parents=True, exist_ok=True)
        state = {'target': 'project', 'backend': 'live', 'execution': 'native', 'image': None,
                 'base': 'b' * 40, 'checkout': str(cwd), 'edit_paths': ['app.py'],
                 'checks': [['python', '-m', 'unittest']], 'settings': {'privacy': {}},
                 'limits': {'request_bytes': 100000}, 'usage': [],
                 'attempts': [{'dispatched_at': 0}], 'status': 'accepted', 'summary': '',
                 'attention': None, 'reason': None, 'subagent_test': None, 'session': 'sess-1',
                 'supervisor': 'owner', 'workspace': None, 'verification': None}
        return server.Run('0' * 32, directory, state), digest

    async def test_supervisor_start_heartbeat_and_overlap_serialize(self):
        patcher = mock.patch.object(server.integration, 'start', self.slow_start)
        patcher.start()
        self.addCleanup(patcher.stop)
        first, second = await asyncio.gather(
            self.run_with_heartbeat(server.supervisor_start(mock.Mock())),
            server.supervisor_start(mock.Mock()))
        self.assertEqual(first['owner'], 'owner')
        self.assertEqual(second['owner'], 'owner')
        self.assertEqual(self.counter.maximum, 1)
        self.assertEqual(self.counter.calls, 2)

    async def test_supervisor_start_cancellation_drains_thread_and_frees_gate(self):
        patcher = mock.patch.object(server.integration, 'start', self.slow_start)
        patcher.start()
        self.addCleanup(patcher.stop)
        beat, ticks = await self.heartbeat()
        task = asyncio.create_task(server.supervisor_start(mock.Mock()))
        try:
            self.assertTrue(await asyncio.to_thread(self.counter.started.wait, 2))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 5)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        self.assertTrue(self.counter.completed.is_set())
        self.assertGreaterEqual(len(ticks), 8)
        self.delay['value'] = 0.01
        self.counter.started.clear()
        self.counter.completed.clear()
        result = await asyncio.wait_for(server.supervisor_start(mock.Mock()), 5)
        self.assertEqual(result['owner'], 'owner')

    async def test_supervisor_integrate_uses_snapshot_and_serializes_with_start(self):
        run, digest = self.make_run()
        run.state['verification'] = {'passed': True, 'sha256': digest}
        seen = {'snapshot': None}

        def slow_candidate():
            self.counter.enter()
            try:
                time.sleep(self.delay['value'])
                return b'patch', digest
            finally:
                self.counter.exit()

        def slow_stage(file, state, staged_run, patch, value, expected_head, commands):
            seen['snapshot'] = staged_run
            self.counter.enter()
            try:
                time.sleep(self.delay['value'])
                staged_run.state['status'] = 'mutated_in_thread'
                state['pending'] = {'subagent_id': staged_run.subagent_id, 'sha256': value,
                                    'base': expected_head, 'commands': commands,
                                    'verification': None, 'status': 'staged'}
            finally:
                self.counter.exit()

        run.candidate = slow_candidate
        patchers = [
            mock.patch.object(server, 'get', return_value=run),
            mock.patch.object(server.integration, 'stage', slow_stage),
            mock.patch.object(server.integration, 'start', self.slow_start),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        operation = server.supervisor_integrate(run.subagent_id, digest, 'b' * 40, mock.Mock())
        start_task = asyncio.create_task(server.supervisor_start(mock.Mock()))
        result, started = await asyncio.wait_for(
            asyncio.gather(self.run_with_heartbeat(operation), start_task), 5)
        self.assertEqual(result['pending']['sha256'], digest)
        self.assertEqual(started['owner'], 'owner')
        self.assertEqual(self.counter.maximum, 1)
        self.assertIsNot(seen['snapshot'], run)
        self.assertIsNot(seen['snapshot'].state, run.state)
        self.assertEqual(run.state['status'], 'accepted')

    async def test_supervisor_commit_heartbeat(self):
        revision = 'c' * 40
        self.record['pending'] = {'subagent_id': '0' * 32, 'sha256': 'a' * 64,
                                  'base': 'b' * 40, 'commands': [], 'verification': None}

        def slow_commit(file, state, sha256, subject, body):
            self.counter.enter()
            try:
                time.sleep(self.delay['value'])
                state['pending'] = None
                state['head'] = revision
                state['integrated'] = [{'sha256': sha256, 'commit': revision}]
                return revision
            finally:
                self.counter.exit()

        patcher = mock.patch.object(server.integration, 'commit', slow_commit)
        patcher.start()
        self.addCleanup(patcher.stop)
        result = await self.run_with_heartbeat(
            server.supervisor_commit('a' * 64, 'subject', 'body', mock.Mock()))
        self.assertEqual(result['head'], revision)
        self.assertIsNone(result['pending'])

    async def test_subagent_verification_fingerprint_heartbeat(self):
        run, digest = self.make_run('e' * 64)
        run.state['status'] = 'ready_for_review'
        run.state['edit_paths'] = []
        run.state['checks'] = []
        run.state['verification'] = None

        def slow_candidate():
            self.counter.enter()
            try:
                time.sleep(0.25)
                return b'', digest
            finally:
                self.counter.exit()

        run.candidate = slow_candidate
        run.save = lambda *args, **kwargs: None
        patchers = [
            mock.patch.object(server.project, 'acquire', lambda owner: None),
            mock.patch.object(server.project, 'release', lambda: None),
            mock.patch.object(server, 'open_supervisor_state', return_value=None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        beat, ticks = await self.heartbeat()
        try:
            await asyncio.wait_for(
                server._start_verification_async(run, 'owner', 30), 5)
            job = run.verification_job
            while not job.task.done():
                await asyncio.sleep(0.01)
            result = job.result
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        self.assertEqual(result['fingerprint'], digest)
        self.assertEqual(self.counter.maximum, 1)
        self.assertGreaterEqual(len(ticks), 12)
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        self.assertLess(max(gaps), 0.2)

    async def test_supervisor_verification_fingerprint_serializes_with_commit(self):
        made = []

        class FakeVerification:
            result = {'status': 'running'}

            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                made.append(self)

        self.record['pending'] = {'subagent_id': '0' * 32, 'sha256': 'a' * 64,
                                  'base': 'b' * 40, 'commands': [], 'verification': None,
                                  'status': 'staged'}

        def slow_fingerprint(state):
            self.counter.enter()
            try:
                time.sleep(self.delay['value'])
                return 'd' * 64, 'tree'
            finally:
                self.counter.exit()

        def slow_commit(file, state, sha256, subject, body):
            self.counter.enter()
            try:
                time.sleep(0.2)
                state['pending'] = None
                state['head'] = 'c' * 40
                return 'c' * 40
            finally:
                self.counter.exit()

        patchers = [
            mock.patch.object(server, 'Verification', FakeVerification),
            mock.patch.object(server.integration, 'fingerprint', slow_fingerprint),
            mock.patch.object(server.integration, 'save', lambda file, value: None),
            mock.patch.object(server.integration, 'commit', slow_commit),
            mock.patch.object(server.project, 'acquire', lambda owner: None),
            mock.patch.object(server.project, 'release', lambda: None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.run_with_heartbeat(server.supervisor_verify_start(mock.Mock(), timeout_seconds=30))
        self.assertEqual(len(made), 1)
        fingerprint = made[0].args[2]
        self.counter.started.clear()
        self.counter.completed.clear()
        self.counter.maximum = 0
        beat, ticks = await self.heartbeat()
        fingerprint_task = asyncio.create_task(fingerprint())
        try:
            self.assertTrue(await asyncio.to_thread(self.counter.started.wait, 2))
            commit_task = asyncio.create_task(
                server.supervisor_commit('d' * 64, 'subject', 'body', mock.Mock()))
            value, committed = await asyncio.wait_for(
                asyncio.gather(fingerprint_task, commit_task), 5)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        self.assertEqual(value, 'd' * 64)
        self.assertEqual(committed['head'], 'c' * 40)
        self.assertEqual(self.counter.maximum, 1)
        self.assertGreaterEqual(len(ticks), 8)

    async def test_subagent_accept_heartbeat(self):
        run, digest = self.make_run('b' * 64)
        run.state['status'] = 'ready_for_review'
        run.state['verification'] = {'passed': True, 'sha256': digest}

        def slow_candidate():
            self.counter.enter()
            try:
                time.sleep(self.delay['value'])
                return b'patch', digest
            finally:
                self.counter.exit()

        run.candidate = slow_candidate
        patchers = [
            mock.patch.object(server, 'get', return_value=run),
            mock.patch.object(server, 'open_supervisor_state', return_value=None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        result = await self.run_with_heartbeat(
            server.subagent_accept(run.subagent_id, digest, mock.Mock()))
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(self.counter.maximum, 1)

    async def test_subagent_accept_rejects_candidate_changed_during_thread(self):
        run, digest = self.make_run('c' * 64)
        run.state['status'] = 'ready_for_review'
        run.state['verification'] = {'passed': True, 'sha256': digest}

        def changing_candidate():
            time.sleep(0.05)
            run.state['verification'] = {'passed': True, 'sha256': 'f' * 64}
            return b'patch', digest

        run.candidate = changing_candidate
        patchers = [
            mock.patch.object(server, 'get', return_value=run),
            mock.patch.object(server, 'open_supervisor_state', return_value=None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'stale'):
            await server.subagent_accept(run.subagent_id, digest, mock.Mock())
        self.assertEqual(run.state['status'], 'ready_for_review')

    async def test_supervisor_close_releases_gate_during_export(self):
        run, _digest = self.make_run('d' * 64)
        run.state.update(execution='isolated', image='img:A', status='accepted',
                         export_pending=True, environment_released=False)
        closed = []

        class FakeWorkspace:
            def __init__(self, directory, image, resources=None):
                self.directory = directory

            async def close(self):
                closed.append(self.directory)

        export_started = asyncio.Event()
        export_release = asyncio.Event()

        async def slow_export():
            export_started.set()
            await export_release.wait()
            run.state['export_pending'] = False

        run.export_isolated = slow_export
        patchers = [
            mock.patch.object(server, 'selected_runs', return_value=[run]),
            mock.patch.object(server.integration, 'require_clean', lambda cwd: None),
            mock.patch.object(server.integration, 'save', lambda file, value: None),
            mock.patch.object(server.integration, 'start',
                              lambda root, file, owner: self.record),
            mock.patch.object(server, 'make_isolated_workspace',
                              lambda directory, image, resources=None:
                              FakeWorkspace(directory, image, resources)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        close_task = asyncio.create_task(server.supervisor_close(mock.Mock()))
        await asyncio.wait_for(export_started.wait(), 5)
        started = await asyncio.wait_for(server.supervisor_start(mock.Mock()), 5)
        export_release.set()
        result = await asyncio.wait_for(close_task, 5)
        self.assertEqual(started['owner'], 'owner')
        self.assertTrue(result['closed'])
        self.assertEqual(closed, [run.directory])
        self.assertTrue(run.state['environment_released'])


if __name__ == '__main__':
    unittest.main()
