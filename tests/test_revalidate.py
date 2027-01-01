"""Focused tests for supervisor_integrate(auto_revalidate=...)."""
import inspect
import sys
import tempfile
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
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
        sys.modules.setdefault('mcp', types.ModuleType('mcp'))
        sys.modules.setdefault('mcp.server', types.ModuleType('mcp.server'))
        sys.modules['mcp.server.fastmcp'] = fastmcp
    try:
        __import__('pydantic')
    except Exception:
        pydantic = types.ModuleType('pydantic')

        class BaseModel:
            pass

        pydantic.BaseModel = BaseModel
        sys.modules['pydantic'] = pydantic


_stub_mcp_dependencies()

from ordo_mentium import server  # noqa: E402


class FakeVerification:
    made = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.result = {'status': 'running', 'passed': False, 'fingerprint': 'f' * 64}
        self.task = None  # falsy task handle lets prepare treat it as finished
        FakeVerification.made.append(self)


class AutoRevalidateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.subagent_base = 'b' * 40
        self.expected_head = 'e' * 40
        self.digest = 'a' * 64
        self.subagent_id = '0' * 32
        self.stage_status = 'staged'
        self.stage_calls = 0
        self.drift_after_stage = False
        self.drift_status_after_stage = False
        self.supervisor_calls = 0
        self.record = {'owner': 'owner', 'checkout': str(self.repo),
                       'branch': 'refs/heads/codex/supervisor-test',
                       'destination': str(self.repo),
                       'destination_branch': 'refs/heads/main',
                       'base': self.subagent_base, 'head': self.expected_head,
                       'pending': None, 'integrated': []}
        FakeVerification.made.clear()

        def supervisor_state(owner):
            self.supervisor_calls += 1
            if self.supervisor_calls >= 2 and self.record.get('pending'):
                # Pending drifted between integrate's stage and verify start.
                if self.drift_after_stage:
                    self.record['pending'] = {**self.record['pending'],
                                               'sha256': 'd' * 64}
                if self.drift_status_after_stage:
                    self.record['pending'] = {**self.record['pending'],
                                               'status': 'needs_resolution'}
            return self.runs / 'supervisor.json', self.record

        def fake_stage(file, state, staged_run, patch, value, expected_head, commands):
            self.stage_calls += 1
            state['pending'] = {'subagent_id': staged_run.subagent_id, 'sha256': value,
                                'base': expected_head, 'commands': commands,
                                'verification': None, 'status': self.stage_status}

        run = self.make_run()
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'PROJECT_ROOT', self.repo),
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server.project, 'acquire', lambda owner: None),
            mock.patch.object(server.project, 'release', lambda: None),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server, 'supervisor_state', supervisor_state),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native', 'image': 'img:A'}),
            mock.patch.object(server, 'get', return_value=run),
            mock.patch.object(server.integration, 'stage', fake_stage),
            mock.patch.object(server.integration, 'fingerprint',
                              return_value=('f' * 64, 'tree')),
            mock.patch.object(server.integration, 'save', lambda file, value: None),
            mock.patch.object(server.integration, 'commit',
                              side_effect=AssertionError('must never auto-commit')),
            mock.patch.object(server, 'Verification', FakeVerification),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        server.active.clear()
        self.addCleanup(server.active.clear)
        self.run = run

    def make_run(self, base=None):
        directory = self.root / 'run'
        directory.mkdir(parents=True, exist_ok=True)
        cwd = self.root / 'checkout'
        cwd.mkdir(parents=True, exist_ok=True)
        state = {'target': 'project', 'backend': 'live', 'execution': 'native',
                 'image': None, 'base': base or self.subagent_base,
                 'checkout': str(cwd), 'edit_paths': ['app.py'], 'checks': [],
                 'settings': {'privacy': {}}, 'limits': {'request_bytes': 100000},
                 'usage': [], 'attempts': [{'dispatched_at': 0}], 'status': 'accepted',
                 'summary': '', 'attention': None, 'reason': None,
                 'subagent_test': None, 'session': 'sess-1', 'supervisor': 'owner',
                 'workspace': None,
                 'verification': {'passed': True, 'sha256': self.digest}}
        run = server.Run(self.subagent_id, directory, state)
        run.candidate = lambda: (b'patch', self.digest)
        return run

    async def test_signature_defaults_off(self):
        param = inspect.signature(server.supervisor_integrate).parameters['auto_revalidate']
        self.assertIs(param.default, False)

    async def test_positive_changed_base_auto_verifies(self):
        result = await server.supervisor_integrate(
            self.subagent_id, self.digest, self.expected_head, mock.Mock(),
            auto_revalidate=True)
        self.assertEqual(len(FakeVerification.made), 1)
        self.assertEqual(result['pending']['subagent_id'], self.subagent_id)
        self.assertEqual(result['pending']['sha256'], self.digest)
        self.assertEqual(result['pending']['base'], self.expected_head)
        self.assertEqual(result['pending']['status'], 'staged')
        self.assertEqual(result['pending']['verification']['status'], 'running')
        self.assertNotIn('commit', result['pending'])

    async def test_no_opt_in_does_not_verify(self):
        result = await server.supervisor_integrate(
            self.subagent_id, self.digest, self.expected_head, mock.Mock())
        self.assertEqual(FakeVerification.made, [])
        self.assertEqual(result['pending']['status'], 'staged')
        self.assertIsNone(result['pending']['verification'])

    async def test_same_base_opt_in_does_not_verify(self):
        self.run.state['base'] = self.expected_head
        result = await server.supervisor_integrate(
            self.subagent_id, self.digest, self.expected_head, mock.Mock(),
            auto_revalidate=True)
        self.assertEqual(FakeVerification.made, [])
        self.assertEqual(result['pending']['status'], 'staged')

    async def test_conflict_does_not_verify_or_raise(self):
        self.stage_status = 'needs_resolution'
        result = await server.supervisor_integrate(
            self.subagent_id, self.digest, self.expected_head, mock.Mock(),
            auto_revalidate=True)
        self.assertEqual(FakeVerification.made, [])
        self.assertEqual(result['pending']['status'], 'needs_resolution')
        self.assertIsNone(result['pending']['verification'])

    async def test_drift_between_stage_and_verify_rejected(self):
        self.drift_after_stage = True
        with self.assertRaisesRegex(ValueError, 'before verification'):
            await server.supervisor_integrate(
                self.subagent_id, self.digest, self.expected_head, mock.Mock(),
                auto_revalidate=True)
        self.assertEqual(FakeVerification.made, [])

    async def test_public_verify_signature_unchanged(self):
        parameters = inspect.signature(server.supervisor_verify_start).parameters
        self.assertEqual(list(parameters), ['ctx', 'timeout_seconds'])
        self.assertEqual(parameters['timeout_seconds'].default, 120)

    async def test_private_helper_expected_stage_rejects_mismatch(self):
        self.record['pending'] = {'subagent_id': self.subagent_id, 'sha256': self.digest,
                                  'base': self.expected_head, 'commands': [],
                                  'verification': None, 'status': 'staged'}
        server.integration_check = None
        bound = (self.subagent_id, 'd' * 64, self.expected_head, ('f' * 64, 'tree'))
        with self.assertRaisesRegex(ValueError, 'before verification'):
            await server._start_supervisor_verification(mock.Mock(), 120, bound)
        self.assertEqual(FakeVerification.made, [])

    async def test_changed_fingerprint_rejected(self):
        # Fingerprint bound at stage time differs at verification preparation
        # (commands/tree/dirty drift): must refuse without launching.
        changed = mock.Mock(side_effect=[('f' * 64, 'tree'), ('d' * 64, 'tree2')])
        with mock.patch.object(server.integration, 'fingerprint', changed):
            with self.assertRaisesRegex(ValueError, 'before verification'):
                await server.supervisor_integrate(
                    self.subagent_id, self.digest, self.expected_head, mock.Mock(),
                    auto_revalidate=True)
        self.assertEqual(changed.call_count, 2)
        self.assertEqual(FakeVerification.made, [])

    async def test_status_changed_to_needs_resolution_rejected(self):
        self.drift_status_after_stage = True
        with self.assertRaisesRegex(ValueError, 'before verification'):
            await server.supervisor_integrate(
                self.subagent_id, self.digest, self.expected_head, mock.Mock(),
                auto_revalidate=True)
        self.assertEqual(FakeVerification.made, [])

    async def test_manual_verify_start_unchanged(self):
        await server.supervisor_integrate(
            self.subagent_id, self.digest, self.expected_head, mock.Mock())
        self.assertEqual(FakeVerification.made, [])
        result = await server.supervisor_verify_start(mock.Mock())
        self.assertEqual(len(FakeVerification.made), 1)
        self.assertEqual(result['pending']['verification']['status'], 'running')


if __name__ == '__main__':
    unittest.main()
