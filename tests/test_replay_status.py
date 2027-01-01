"""LiveGateway.replay_blocked in the project subagent lifecycle (via Run.execute)."""
import asyncio
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from ordo_mentium import server


class FakeGateway:
    def __init__(self, *args, **kwargs):
        self.url = 'http://127.0.0.1:43123/v1'
        self.token = 'token'
        self.limits = {'context': 1, 'output_tokens': 1, 'request_bytes': 1}
        self.exhausted = False
        self.size_error = None
        self.provider_error = None
        self.replay_blocked = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_run(root, **overrides):
    directory = Path(root) / 'run'
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'profile' / 'config' / 'opencode').mkdir(parents=True, exist_ok=True)
    cwd = Path(root) / 'checkout'
    cwd.mkdir(parents=True, exist_ok=True)
    state = {'target': 'project', 'backend': 'live', 'execution': 'native',
             'base': 'b' * 40, 'checkout': str(cwd),
             'settings': {'model': 'meta/muse-ember-1.1', 'route': 'meta', 'effort': 'high'},
             'limits': {'request_bytes': 111}, 'edit_paths': [], 'checks': [],
             'request_limit': 20, 'usage': [], 'attempts': [{'dispatched_at': 0}],
             'status': 'running', 'session': 'sess-1', 'supervisor': 'owner',
             'timeout_seconds': 300}
    state.update(overrides)
    return server.Run('0' * 32, directory, state)


class ReplayBlockedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.gateway = FakeGateway()

    async def drive(self, fake_supervise):
        """Run execute()->prompt() with the fake gateway and a mocked supervise."""
        run = self.run = make_run(self.root)
        run.supervise = fake_supervise
        run.prompt_started = asyncio.get_running_loop().time()
        patches = [mock.patch.object(server, 'LiveGateway', lambda *a, **kw: self.gateway),
                   mock.patch.object(server, 'config', lambda *a, **kw: None)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        await run.execute('fix it')

    async def test_success_never_ready_when_blocked(self):
        async def fake_supervise(profile, instruction, expected):
            self.gateway.replay_blocked = True
            self.run._agent_status, self.run._agent_final = 'ready_for_review', 'end_turn'
            self.run._finish_with_agent_outcome()
        await self.drive(fake_supervise)
        self.assertEqual(self.run.state['status'], 'needs_attention')
        self.assertIs(self.run.state['replay_blocked'], True)
        self.assertIn('billing', self.run.state['reason'])
        self.assertEqual(self.run.state['attention'],
                         'Review partial work and billing before resuming.')
        saved = json.loads((self.run.directory / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['status'], 'needs_attention')
        self.assertIs(saved['replay_blocked'], True)

    async def test_exception_when_blocked_is_needs_attention(self):
        async def fake_supervise(profile, instruction, expected):
            self.gateway.replay_blocked = True
            raise RuntimeError('interrupted')
        await self.drive(fake_supervise)
        self.assertEqual(self.run.state['status'], 'needs_attention')
        self.assertIs(self.run.state['replay_blocked'], True)
        self.assertEqual(self.run.state['attempts'][-1]['status'], 'needs_attention')

    async def test_cancellation_preserved_when_blocked(self):
        async def fake_supervise(profile, instruction, expected):
            self.gateway.replay_blocked = True
            raise asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.drive(fake_supervise)
        self.assertEqual(self.run.state['status'], 'cancelled')
        self.assertIs(self.run.state['replay_blocked'], True)

    def accounting_files(self, run, settled):
        (run.directory / 'request-count.txt').write_text('1\n', encoding='ascii')
        if settled:
            server.write_usage(run.directory / 'usage.json',
                               {'gen-1': {'generation': 'gen-1', 'usage': {'cost': 0.1}}})

    async def test_launch_blocked_while_unresolved_and_pops_when_settled(self):
        for settled in (False, True):
            with self.subTest(settled=settled):
                run = make_run(self.root, replay_blocked=True, status='needs_attention')
                run.gateway = None
                self.accounting_files(run, settled)
                seen = []

                async def fake_execute(instruction):
                    seen.append(dict(run.state))

                run.execute = fake_execute
                with mock.patch.object(server, 'project', mock.Mock()):
                    if settled:
                        run.launch('continue', 'owner')
                        await run.task
                        self.assertEqual(len(seen), 1)
                        self.assertNotIn('replay_blocked', seen[0])
                    else:
                        with self.assertRaisesRegex(ValueError, 'unresolved charges'):
                            run.launch('continue', 'owner')
                        self.assertEqual(seen, [])
                        self.assertIs(run.state['replay_blocked'], True)

    def write_accounting(self, directory, kind):
        directory = Path(directory)
        (directory / 'usage.json').unlink(missing_ok=True)
        (directory / 'request-count.txt').unlink(missing_ok=True)
        if kind == 'none':
            return
        (directory / 'request-count.txt').write_text('1\n', encoding='ascii')
        if kind == 'settled':
            server.write_usage(directory / 'usage.json',
                               {'gen-1': {'generation': 'gen-1', 'usage': {'cost': 0.1}}})
        elif kind == 'missing':
            server.write_usage(directory / 'usage.json',
                               {'gen-1': {'generation': 'gen-1', 'usage': {}}})
        elif kind != 'ahead':
            raise AssertionError(kind)

    def persisted(self, kind, subagent_id='b' * 32, **overrides):
        """A saved run directory as a hard-killed ordo would leave it."""
        run = make_run(self.root, **overrides)
        run.save()
        runs = self.root / 'runs'
        destination = runs / subagent_id
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            shutil.rmtree(destination)
        shutil.move(str(run.directory), str(destination))
        self.write_accounting(destination, kind)
        patcher = mock.patch.object(server, 'RUNS', runs)
        patcher.start()
        self.addCleanup(patcher.stop)
        original = dict(server.active)
        server.active.clear()
        self.addCleanup(lambda: (server.active.clear(), server.active.update(original)))
        saved = json.loads((destination / 'status.json').read_text(encoding='utf-8'))
        return destination, saved

    def launch_spy(self, run):
        seen = []

        async def fake_execute(instruction):
            seen.append(dict(run.state))

        run.execute = fake_execute
        return seen

    async def assert_launch(self, run, blocked, seen):
        with mock.patch.object(server, 'project', mock.Mock()):
            if blocked:
                with self.assertRaisesRegex(ValueError, 'unresolved charges'):
                    run.launch('continue', 'owner')
                self.assertEqual(seen, [])
            else:
                run.launch('continue', 'owner')
                await run.task
                self.assertEqual(len(seen), 1)

    async def test_get_hard_kill_unresolved_persists_block_and_never_sends(self):
        for kind in ('ahead', 'missing'):
            with self.subTest(kind=kind):
                destination, saved = self.persisted(kind)
                self.assertEqual(saved['status'], 'running')
                self.assertNotIn('replay_blocked', saved)
                run = server.get('b' * 32, 'owner')
                self.assertEqual(run.state['status'], 'cancelled')
                self.assertIs(run.state['replay_blocked'], True)
                on_disk = json.loads((destination / 'status.json').read_text(encoding='utf-8'))
                self.assertEqual(on_disk['status'], 'cancelled')
                self.assertIs(on_disk['replay_blocked'], True)
                seen = self.launch_spy(run)
                await self.assert_launch(run, True, seen)
                self.assertIs(run.state['replay_blocked'], True)

    async def test_get_hard_kill_settled_or_no_send_recovers_and_launches(self):
        for kind in ('settled', 'none'):
            with self.subTest(kind=kind):
                self.persisted(kind, subagent_id='c' * 32)
                run = server.get('c' * 32, 'owner')
                self.assertEqual(run.state['status'], 'cancelled')
                self.assertNotIn('replay_blocked', run.state)
                seen = self.launch_spy(run)
                await self.assert_launch(run, False, seen)
                self.assertNotIn('replay_blocked', seen[0])

    async def test_claim_refuses_unresolved_running_and_leaves_record_untouched(self):
        destination, _ = self.persisted('ahead', subagent_id='d' * 32)
        with self.assertRaisesRegex(ValueError, 'unsettled billing'):
            server.claim_project_work('owner')
        on_disk = json.loads((destination / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(on_disk['status'], 'running')
        self.assertNotIn('replay_blocked', on_disk)

    async def test_claim_settled_running_recovers_as_plain_cancelled(self):
        destination, _ = self.persisted('settled', subagent_id='e' * 32)
        server.claim_project_work('owner')
        on_disk = json.loads((destination / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(on_disk['status'], 'cancelled')
        self.assertNotIn('replay_blocked', on_disk)

    async def test_active_cancellation_marks_unresolved_and_settled_resumes(self):
        # execute() re-raises CancelledError after recording the cancelled
        # outcome; drive() must therefore be wrapped, not awaited bare.
        async def fake_supervise(profile, instruction, expected):
            raise asyncio.CancelledError

        for kind in ('ahead', 'missing', 'settled'):
            with self.subTest(kind=kind):
                directory = self.root / 'run'
                directory.mkdir(parents=True, exist_ok=True)
                self.write_accounting(directory, kind)
                with self.assertRaises(asyncio.CancelledError):
                    await self.drive(fake_supervise)
                run = self.run
                self.assertEqual(run.state['status'], 'cancelled')
                seen = self.launch_spy(run)
                if kind == 'settled':
                    self.assertNotIn('replay_blocked', run.state)
                    await self.assert_launch(run, False, seen)
                else:
                    self.assertIs(run.state['replay_blocked'], True)
                    saved = json.loads(
                        (directory / 'status.json').read_text(encoding='utf-8'))
                    self.assertIs(saved['replay_blocked'], True)
                    await self.assert_launch(run, True, seen)

    async def test_active_cancellation_after_known_refusal_does_not_block(self):
        async def fake_supervise(profile, instruction, expected):
            self.gateway.provider_error = (
                'OpenRouter rejected the subagent request (HTTP 429)')
            raise asyncio.CancelledError

        directory = self.root / 'run'
        directory.mkdir(parents=True, exist_ok=True)
        self.write_accounting(directory, 'ahead')
        with self.assertRaises(asyncio.CancelledError):
            await self.drive(fake_supervise)
        run = self.run
        self.assertEqual(run.state['status'], 'cancelled')
        self.assertNotIn('replay_blocked', run.state)
        seen = self.launch_spy(run)
        await self.assert_launch(run, False, seen)


if __name__ == '__main__':
    unittest.main()
