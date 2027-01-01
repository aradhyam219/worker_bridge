"""Persisted v1.2.7 isolated run release: legacy names only for the exact run.

A legacy checkout sits under ``worker-<run_id>/`` while a fresh one sits
under ``subagent-<run_id>/``.  Only the exact legacy parent for that run
selects the previous ``worker-bridge`` actor/volume names (same identity
hash and close gates); lookalikes keep the current names, so
``release_isolated_environment`` removes the volumes that actually exist
instead of claiming success over the new, absent names.
"""
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def _stub_mcp_dependencies():
    """Let this suite run under a plain interpreter without MCP deps.

    Same approach as test_isolated_lifecycle: real packages when installed,
    otherwise minimal stubs satisfying server.py's imports.
    """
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
import ordo_mentium.isolation as iso

RUN_ID = 'a' * 32


def _expected_names(workspace, prefix):
    identity = hashlib.sha256(os.fsencode(str(workspace.directory))).hexdigest()[:32]
    return (f'{prefix}-{identity}-workspace',
            f'{prefix}-{identity}-profile',
            f'{prefix}-{identity}-agent')


class UpgradeReleaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.counter = 0

    def make_run(self, checkout):
        self.counter += 1
        directory = self.root / f'case{self.counter}' / 'runs' / RUN_ID
        directory.mkdir(parents=True)
        state = {'execution': 'isolated', 'status': 'cancelled',
                 'checkout': str(checkout), 'image': 'img:1'}
        run = server.Run(RUN_ID, directory, state)
        run.save = lambda *args, **kwargs: None
        return run

    def checkout(self, parent_name):
        return self.root / 'worktrees' / parent_name / 'repo'

    async def release_with_fakes(self, run, running=''):
        removed = []
        docker_calls = []

        def fake_docker(*args, timeout=60):
            docker_calls.append(args)
            return running

        async def fake_remove(name, *args, **kwargs):
            removed.append(name)

        with mock.patch.object(iso, 'docker', fake_docker), \
                mock.patch.object(iso, 'remove_volume', fake_remove):
            result = await server.release_isolated_environment(run)
        return result, removed, docker_calls

    async def test_legacy_release_removes_worker_bridge_names(self):
        run = self.make_run(self.checkout(f'worker-{RUN_ID}'))
        volume, profile, actor = _expected_names(run.isolated_workspace(), 'worker-bridge')
        result, removed, docker_calls = await self.release_with_fakes(run)
        self.assertTrue(result['environment_released'])
        self.assertTrue(run.state['environment_released'])
        self.assertEqual(removed, [volume, profile])
        self.assertTrue(any(actor in ' '.join(call) for call in docker_calls))
        self.assertFalse(any(name.startswith('ordo-mentium-') for name in removed))

    async def test_fresh_release_removes_current_names(self):
        run = self.make_run(self.checkout(f'subagent-{RUN_ID}'))
        volume, profile, actor = _expected_names(run.isolated_workspace(), 'ordo-mentium')
        result, removed, docker_calls = await self.release_with_fakes(run)
        self.assertTrue(result['environment_released'])
        self.assertEqual(removed, [volume, profile])
        self.assertTrue(any(actor in ' '.join(call) for call in docker_calls))

    async def test_legacy_release_blocked_while_actor_running(self):
        run = self.make_run(self.checkout(f'worker-{RUN_ID}'))
        removed = []

        def fake_docker(*args, timeout=60):
            return 'still-running\n'

        async def fake_remove(name, *args, **kwargs):
            removed.append(name)

        with mock.patch.object(iso, 'docker', fake_docker), \
                mock.patch.object(iso, 'remove_volume', fake_remove):
            with self.assertRaisesRegex(ValueError, 'still active'):
                await server.release_isolated_environment(run)
        self.assertFalse(run.state.get('environment_released'))
        self.assertEqual(removed, [])

    def test_lookalike_parents_keep_current_names(self):
        lookalikes = [
            self.checkout(f'subagent-{RUN_ID}'),
            self.checkout(f'worker-{"b" * 32}'),
            self.checkout(f'worker-{RUN_ID}-extra'),
            self.checkout(f'xworker-{RUN_ID}'),
            self.checkout(f'WORKER-{RUN_ID}'),
            self.checkout(f'worker-{RUN_ID.upper()}'),
            # worker-<run_id> as grandparent, not the checkout's parent.
            self.root / 'worktrees' / f'worker-{RUN_ID}' / 'inner' / 'repo',
        ]
        for checkout in lookalikes:
            with self.subTest(checkout=str(checkout)):
                workspace = self.make_run(checkout).isolated_workspace()
                self.assertEqual(
                    (workspace.volume, workspace.profile_volume, workspace.actor_name),
                    _expected_names(workspace, 'ordo-mentium'))

    def test_custom_naming_injection_rejected(self):
        for value in ('worker-bridge', 'worker-bridge-evil', 1, None):
            with self.subTest(legacy_naming=value):
                with self.assertRaises(ValueError):
                    iso.IsolatedWorkspace(self.root, legacy_naming=value)


if __name__ == '__main__':
    unittest.main()
