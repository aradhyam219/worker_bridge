"""Phase-5 responsiveness tests for slow project dispatch.

A slow checkout must not block the event loop. Heartbeat ticks keep
arriving, overlapping dispatches serialize, cancellation drains the
started checkout and cleans only the newly created worktree, a stale
supervisor revision is rejected after the await, and checkout errors
propagate without leaking the partial worktree or run directory.
"""
import asyncio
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

from ordo_mentium import project as git_project, server  # noqa: E402


def supervisor_record(root, **overrides):
    record = {'owner': 'owner', 'checkout': str(root),
              'branch': 'refs/heads/codex/supervisor-test',
              'destination': str(root), 'destination_branch': 'refs/heads/main',
              'base': 'b' * 40, 'head': 'b' * 40, 'pending': None, 'integrated': []}
    record.update(overrides)
    return record


class SlowDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'keep.txt').write_text('user file\n', encoding='utf-8')
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.worktrees = self.root / 'worktrees'
        self.launched = []
        self.checkout_state = {'current': 0, 'maximum': 0, 'calls': 0}
        self.checkout_lock = threading.Lock()
        self.started = threading.Event()
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'PROJECT_ROOT', self.repo),
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(git_project, 'WORKTREES', self.worktrees),
            mock.patch.object(server, 'load_project_policy', return_value={}),
            mock.patch.object(server, 'merge_policy', return_value={'mode': 'standard'}),
            mock.patch.object(server, 'model_settings',
                              return_value={'model': 'm', 'route': 'r', 'effort': 'high'}),
            mock.patch.object(server, 'endpoint_limits', lambda settings: {}),
            mock.patch.object(server, 'call_limits', return_value={'request_bytes': 100000}),
            mock.patch.object(server, 'resolve_skill_guidance', return_value=({}, {})),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:A'}),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server.integration, 'load', return_value=None),
            mock.patch.object(server.Run, 'launch',
                              lambda run, instruction, owner: self.launched.append(run)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        server.active.clear()
        self.addCleanup(server.active.clear)

    def destination(self, subagent_id):
        return self.worktrees / f'subagent-{subagent_id}' / self.repo.name

    def install_checkout(self, delay=0.0, error=None):
        def checkout(root, subagent_id, base=None, isolated=False):
            with self.checkout_lock:
                self.checkout_state['current'] += 1
                self.checkout_state['calls'] += 1
                self.checkout_state['maximum'] = max(
                    self.checkout_state['maximum'], self.checkout_state['current'])
            self.started.set()
            try:
                if delay:
                    time.sleep(delay)
                destination = self.worktrees / f'subagent-{subagent_id}' / Path(root).name
                destination.mkdir(parents=True)
                (destination / 'work.txt').write_text('partial\n', encoding='utf-8')
                if error is not None:
                    raise error
                return ('b' * 40, destination)
            finally:
                with self.checkout_lock:
                    self.checkout_state['current'] -= 1

        patcher = mock.patch.object(git_project, 'checkout_project', checkout)
        patcher.start()
        self.addCleanup(patcher.stop)
        return checkout

    async def dispatch(self):
        return await server.subagent_start_project(
            'do it', 'm', 'r', mock.Mock(), edit_paths=['app.py'],
            checks=[['python', '-m', 'unittest']])

    async def test_slow_checkout_keeps_heartbeat_and_loop_responsive(self):
        self.install_checkout(delay=0.4)
        ticks = []

        async def heartbeat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        try:
            result = await asyncio.wait_for(self.dispatch(), 5)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        self.assertEqual(result['execution'], 'native')
        self.assertEqual(len(self.launched), 1)
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        self.assertGreaterEqual(len(ticks), 15)
        self.assertLess(max(gaps), 0.2)

    async def test_overlapping_dispatches_serialize_checkout(self):
        self.install_checkout(delay=0.25)
        first = asyncio.create_task(self.dispatch())
        second = asyncio.create_task(self.dispatch())
        results = await asyncio.wait_for(asyncio.gather(first, second), 5)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.launched), 2)
        self.assertEqual(self.checkout_state['maximum'], 1)

    async def test_cancellation_drains_checkout_and_cleans_new_worktree(self):
        self.install_checkout(delay=0.4)
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        task = asyncio.create_task(self.dispatch())
        queue = beat
        try:
            self.assertTrue(await asyncio.to_thread(self.started.wait, 2))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 5)
        finally:
            queue.cancel()
            await asyncio.gather(queue, return_exceptions=True)
        self.assertEqual(self.launched, [])
        self.assertGreaterEqual(ticks, 10)
        leftovers = [path for path in self.worktrees.rglob('*') if path.name == 'work.txt'] \
            if self.worktrees.is_dir() else []
        self.assertEqual(leftovers, [])
        self.assertEqual([path.name for path in self.runs.iterdir()], [])
        self.assertEqual((self.repo / 'keep.txt').read_text(encoding='utf-8'), 'user file\n')
        self.assertEqual(server.project.claims, 0)

    async def test_stale_supervisor_revision_after_checkout_is_rejected(self):
        self.install_checkout(delay=0.3)
        heads = {'value': 'b' * 40}

        def moving_head(state):
            if self.started.is_set():
                return 'c' * 40
            return heads['value']

        patchers = [
            mock.patch.object(server.integration, 'load',
                              return_value=supervisor_record(self.repo)),
            mock.patch.object(server.integration, 'recover', lambda file, state: None),
            mock.patch.object(server.integration, 'head', moving_head),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'drift differs'):
            await asyncio.wait_for(self.dispatch(), 5)
        self.assertEqual(self.launched, [])
        leftovers = [path for path in self.worktrees.rglob('*') if path.name == 'work.txt'] \
            if self.worktrees.is_dir() else []
        self.assertEqual(leftovers, [])
        self.assertEqual([path.name for path in self.runs.iterdir()], [])
        self.assertTrue((self.repo / 'keep.txt').is_file())

    async def test_checkout_error_propagates_and_cleans_up(self):
        self.install_checkout(delay=0.05, error=ValueError('git boom'))
        with self.assertRaisesRegex(ValueError, 'git boom'):
            await asyncio.wait_for(self.dispatch(), 5)
        self.assertEqual(self.launched, [])
        leftovers = [path for path in self.worktrees.rglob('*') if path.name == 'work.txt'] \
            if self.worktrees.is_dir() else []
        self.assertEqual(leftovers, [])
        self.assertEqual([path.name for path in self.runs.iterdir()], [])
        self.assertTrue((self.repo / 'keep.txt').is_file())
        # The failure released serialization so a later dispatch can run.
        patcher = mock.patch.object(git_project, 'checkout_project',
                                    lambda root, subagent_id, base=None, isolated=False: (
                                        'b' * 40,
                                        self.worktrees / f'subagent-{subagent_id}' / Path(root).name))
        patcher.start()
        self.addCleanup(patcher.stop)
        result = await asyncio.wait_for(self.dispatch(), 5)
        self.assertEqual(result['execution'], 'native')
        self.assertEqual(len(self.launched), 1)

    def test_discard_checkout_refuses_paths_outside_worktrees(self):
        victim = self.root / 'victim'
        victim.mkdir()
        (victim / 'keep.txt').write_text('user file\n', encoding='utf-8')
        git_project.discard_checkout(self.repo, 'a' * 32, victim, isolated=True)
        self.assertEqual((victim / 'keep.txt').read_text(encoding='utf-8'), 'user file\n')


if __name__ == '__main__':
    unittest.main()
