"""OpenCode ACP process-crash handling in Run.supervise and acp.OpenCode.

One bounded retry is allowed only for a proven ACP process exit during
session setup (before any prompt), under the same settled-accounting /
settings / session / deadline-lease proof as the model-mismatch retry.
A process exit after the prompt was dispatched is never replayed: the
outcome is needs_attention for a saved subagent (exporting partial work
first when isolated), or failed without a saved session.
"""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest import mock

from ordo_mentium import server
import ordo_mentium.isolation as isolation
from ordo_mentium.acp import ACPProcessExited, OpenCode

EXPECTED = 'openrouter/meta/muse-ember-1.1'
INSTRUCTION = 'Fix the thing in the assigned scope.'


class FakeGateway:
    def __init__(self):
        self.url = 'http://127.0.0.1:43123/v1'
        self.token = 'broker-token'
        self.limits = {'request_bytes': 424242}
        self.lock = threading.Lock()
        self.records = {}
        self.requests = 0
        self.exhausted = False
        self.size_error = None
        self.provider_error = None


def settled_records(count):
    return {f'gen-{i}': {'generation': f'gen-{i}', 'usage': {'cost': 0.1}}
            for i in range(1, count + 1)}


class FakeSubagent:
    def __init__(self, harness, index, spec):
        self.harness = harness
        self.index = index
        self.spec = spec if isinstance(spec, dict) else {'model': spec}
        self.session = self.spec.get('session', f'sess-{index}')
        self.prompt_calls = []
        self.open_calls = []
        self.stopped = False

    async def open(self, session=None):
        self.open_calls.append(session)
        self.harness.events.append(('open', self.index, session))
        if self.spec.get('block_open'):
            self.harness.open_started.set()
            await self.harness.open_gate.wait()
        if self.spec.get('open_error') is not None:
            raise self.spec['open_error']
        if self.spec.get('on_open') is not None:
            self.spec['on_open'](self)
        return {'configOptions': [
            {'id': 'model', 'currentValue': self.spec.get('model')},
            {'id': 'effort', 'currentValue': 'high'}]}

    async def prompt(self, instruction):
        self.prompt_calls.append(instruction)
        self.harness.events.append(('prompt', self.index))
        if self.spec.get('prompt_error') is not None:
            raise self.spec['prompt_error']
        return {'stopReason': 'end_turn', 'usage': {'input_tokens': 3}}


class FakeContext:
    def __init__(self, harness, subagent):
        self.harness = harness
        self.subagent = subagent

    async def __aenter__(self):
        self.harness.events.append(('enter', self.subagent.index))
        self.harness.entered.append(self.subagent)
        return self.subagent

    async def __aexit__(self, *args):
        self.subagent.stopped = True
        self.harness.events.append(('exit', self.subagent.index))
        if self.harness.on_exit is not None:
            self.harness.on_exit(self.subagent)
        return False


class FakeFactory:
    def __init__(self, specs, on_exit=None):
        self.specs = list(specs)
        self.on_exit = on_exit
        self.events = []
        self.entered = []
        self.created = []
        self.open_started = asyncio.Event()
        self.open_gate = asyncio.Event()

    def make_context(self):
        index = len(self.created)
        spec = self.specs[index] if index < len(self.specs) else {'model': EXPECTED}
        subagent = FakeSubagent(self, index, spec)
        self.created.append(subagent)
        return FakeContext(self, subagent)

    def __call__(self, profile, cwd, on_update):
        return self.make_context()

    @property
    def prompts(self):
        return [call for subagent in self.entered for call in subagent.prompt_calls]


class FakeWorkspace:
    created = []
    initialize_calls = 0
    export_calls = 0
    harness = None

    def __init__(self, directory, image=None, resources=None):
        self.directory = Path(directory)
        type(self).created.append(self)

    async def initialize(self, cwd):
        type(self).initialize_calls += 1

    async def export(self, destination):
        type(self).export_calls += 1
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
        return {}

    def agent(self, profile, broker_url, broker_token, on_update, request_bytes=None):
        return type(self).harness.make_context()


def fake_sync_mirror(snapshot, mirror, modes):
    mirror = Path(mirror)
    for source in Path(snapshot).rglob('*'):
        if source.is_file():
            target = mirror / source.relative_to(snapshot)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())


def make_run(root, name='run', gateway=None, **overrides):
    directory = Path(root) / name
    cwd = Path(root) / f'{name}-checkout'
    (directory / 'profile' / 'config' / 'opencode').mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    state = {
        'target': 'project', 'backend': 'live', 'execution': 'native',
        'base': 'b' * 40, 'checkout': str(cwd),
        'settings': {'model': 'meta/muse-ember-1.1', 'route': 'meta', 'effort': 'high'},
        'limits': {'request_bytes': 111}, 'edit_paths': [], 'checks': [],
        'request_limit': 20, 'usage': [], 'attempts': [{'dispatched_at': 0}],
        'status': 'running', 'summary': '', 'attention': None, 'subagent_test': None,
        'session': None, 'supervisor': 'owner', 'verification': None,
        'timeout_seconds': 300,
    }
    state.update(overrides)
    run = server.Run('0' * 32, directory, state)
    run.lease_until = time.monotonic() + 60
    run.gateway = gateway or FakeGateway()
    return run


def crashed(message='OpenCode ACP process exited (EOF)'):
    return ACPProcessExited(message)


class CrashRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeWorkspace.created = []
        FakeWorkspace.initialize_calls = 0
        FakeWorkspace.export_calls = 0
        FakeWorkspace.harness = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def supervise(self, run, factory):
        with mock.patch.object(server, 'OpenCode', factory):
            await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)

    async def test_preprompt_crash_retries_once_and_prompts_once(self):
        factory = FakeFactory([{'open_error': crashed()}, EXPECTED])
        run = make_run(self.root)
        settings_before = copy.deepcopy(run.state['settings'])
        await self.supervise(run, factory)
        self.assertEqual(run.state['status'], 'ready_for_review')
        self.assertEqual(run.state['crash_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertNotIn('model_recovery', run.state)
        self.assertEqual(len(factory.entered), 2)
        first, second = factory.entered
        self.assertEqual(first.prompt_calls, [])
        self.assertEqual(second.prompt_calls, [INSTRUCTION])
        self.assertEqual(first.open_calls, [None])
        self.assertEqual(second.open_calls, [None])
        self.assertLess(factory.events.index(('exit', 0)), factory.events.index(('enter', 1)))
        self.assertEqual(run.state['session'], second.session)
        self.assertEqual(run.state['settings'], settings_before)
        self.assertEqual(run.gateway.requests, 0)

    async def test_second_preprompt_crash_fails_closed(self):
        factory = FakeFactory([{'open_error': crashed()}, {'open_error': crashed()}, EXPECTED])
        run = make_run(self.root)
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaises(ACPProcessExited):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 2)
        self.assertEqual(factory.prompts, [])
        self.assertTrue(all(w.stopped for w in factory.entered))
        self.assertEqual(run.state['crash_recovery'], {'count': 1, 'outcome': 'failed'})
        # An ordinary crash with no mismatch must not record one.
        self.assertNotIn('model_mismatch', run.state)
        self.assertNotIn('model_recovery', run.state)
        self.assertIsNone(run.state.get('session'))

    async def test_non_crash_open_errors_never_retry(self):
        cases = [
            ('auth', RuntimeError('ACP error 401: unauthorized')),
            ('timeout', TimeoutError('open timed out')),
            ('malformed', json.JSONDecodeError('bad', 'doc', 0)),
            ('generic_closed', RuntimeError('OpenCode ACP connection closed')),
            ('protocol', RuntimeError('OpenCode did not negotiate ACP 1')),
        ]
        for index, (name, error) in enumerate(cases):
            with self.subTest(case=name):
                factory = FakeFactory([{'open_error': error}, EXPECTED])
                run = make_run(self.root, f'run-{index}')
                with mock.patch.object(server, 'OpenCode', factory):
                    with self.assertRaises(type(error)):
                        await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
                self.assertEqual(len(factory.entered), 1, name)
                self.assertEqual(factory.prompts, [], name)
                self.assertNotIn('crash_recovery', run.state, name)

    async def test_cancellation_during_open_never_retries(self):
        factory = FakeFactory([{'model': EXPECTED, 'block_open': True}, EXPECTED])
        run = make_run(self.root)
        with mock.patch.object(server, 'OpenCode', factory):
            task = asyncio.create_task(
                run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED))
            for _ in range(200):
                if factory.open_started.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(factory.open_started.is_set())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertNotIn('crash_recovery', run.state)

    async def test_crash_retry_blocked_when_accounting_changes_on_exit(self):
        run = make_run(self.root)
        factory = FakeFactory([{'open_error': crashed()}, EXPECTED],
                              on_exit=lambda w: setattr(run.gateway, 'requests', 1))
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaises(ACPProcessExited):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertEqual(run.state['crash_recovery'], {'count': 1, 'outcome': 'failed'})

    async def test_crash_retry_blocked_when_lease_expires_on_exit(self):
        run = make_run(self.root)
        factory = FakeFactory(
            [{'open_error': crashed()}, EXPECTED],
            on_exit=lambda w: setattr(run, 'lease_until', time.monotonic() - 1))
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaises(ACPProcessExited):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertEqual(run.state['crash_recovery'], {'count': 1, 'outcome': 'failed'})

    async def test_crash_retry_without_settled_baseline_fails_closed(self):
        run = make_run(self.root, session='sess-old')
        run.gateway.requests = 1
        run.gateway.records = {}  # unsettled: no baseline proof
        factory = FakeFactory([{'open_error': crashed(), 'session': 'sess-old'},
                               {'model': EXPECTED, 'session': 'sess-old'}])
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaises(ACPProcessExited):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertEqual(run.state['session'], 'sess-old')
        self.assertNotIn('crash_recovery', run.state)

    async def test_crash_retry_reuses_saved_session_and_prior_data(self):
        factory = FakeFactory([{'open_error': crashed(), 'session': 'sess-old'},
                               {'model': EXPECTED, 'session': 'sess-old'}])
        run = make_run(self.root, session='sess-old', usage=[{'input_tokens': 9}],
                       summary='prior summary')
        run.gateway.requests = 2
        run.gateway.records = settled_records(2)
        settings_before = copy.deepcopy(run.state['settings'])
        await self.supervise(run, factory)
        first, second = factory.entered
        self.assertEqual(first.open_calls, ['sess-old'])
        self.assertEqual(second.open_calls, ['sess-old'])
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertEqual(run.state['session'], 'sess-old')
        self.assertEqual(run.state['settings'], settings_before)
        self.assertEqual(run.state['crash_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertEqual(run.state['usage'], [{'input_tokens': 9}, {'input_tokens': 3}])
        self.assertEqual(run.state['summary'], 'prior summary')
        self.assertEqual(run.gateway.records, settled_records(2))


class PostDispatchCrashTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeWorkspace.created = []
        FakeWorkspace.initialize_calls = 0
        FakeWorkspace.export_calls = 0
        FakeWorkspace.harness = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_post_dispatch_crash_saved_subagent_needs_attention_no_replay(self):
        # Settled charges must not authorize a replay after dispatch.
        factory = FakeFactory([{'model': EXPECTED, 'prompt_error': crashed()}, EXPECTED])
        run = make_run(self.root)
        run.gateway.requests = 1
        run.gateway.records = settled_records(1)
        with mock.patch.object(server, 'OpenCode', factory):
            await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(run.state['status'], 'needs_attention')
        self.assertIn('not replayed', run.state['reason'])
        self.assertIn('subagent_message', run.state['attention'])
        self.assertEqual(run.state['crash_recovery'],
                         {'count': 1, 'outcome': 'post_dispatch_exit', 'replayed': False})
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [INSTRUCTION])  # dispatched once, never replayed
        self.assertEqual(run.state['session'], factory.entered[0].session)
        self.assertTrue(factory.entered[0].stopped)

    async def test_post_dispatch_crash_isolated_exports_partial_work(self):
        factory = FakeFactory([{'model': EXPECTED, 'prompt_error': crashed()}, EXPECTED])
        FakeWorkspace.harness = factory
        run = make_run(self.root, execution='isolated', image='img:1',
                       isolation_initialized=False, export_pending=False)
        with mock.patch.object(isolation, 'IsolatedWorkspace', FakeWorkspace), \
                mock.patch.object(isolation, 'sync_mirror', fake_sync_mirror):
            await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(run.state['status'], 'needs_attention')
        self.assertIn('subagent_message', run.state['attention'])
        self.assertEqual(run.state['crash_recovery'],
                         {'count': 1, 'outcome': 'post_dispatch_exit', 'replayed': False})
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(FakeWorkspace.export_calls, 1)
        self.assertFalse(run.state['export_pending'])
        self.assertEqual((run.cwd / 'app.py').read_text(encoding='utf-8'), 'VALUE = 2\n')

    async def test_post_dispatch_crash_without_saved_session_is_failed(self):
        factory = FakeFactory([{'model': EXPECTED, 'session': None,
                                'prompt_error': crashed()}])
        run = make_run(self.root)
        with mock.patch.object(server, 'OpenCode', factory):
            await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(run.state['status'], 'failed')
        self.assertIsNone(run.state['attention'])
        self.assertIn('not replayed', run.state['reason'])
        self.assertEqual(run.state['crash_recovery']['outcome'], 'post_dispatch_exit')
        self.assertEqual(factory.prompts, [INSTRUCTION])

    async def test_post_dispatch_generic_error_is_not_converted_or_replayed(self):
        factory = FakeFactory([{'model': EXPECTED,
                                'prompt_error': RuntimeError('ACP error 500: boom')}, EXPECTED])
        run = make_run(self.root)
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(RuntimeError, 'ACP error 500'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertNotIn('crash_recovery', run.state)


class _FakeStdin:
    def __init__(self, drain_error=None):
        self.written = []
        self.drain_error = drain_error

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        if self.drain_error is not None:
            raise self.drain_error


def bare_opencode(stdout, stdin=None):
    subagent = OpenCode.__new__(OpenCode)
    subagent.pending = {}
    subagent.next_id = 0
    subagent.session = None
    subagent.process = SimpleNamespace(
        stdout=stdout, stdin=stdin or _FakeStdin(), returncode=None)
    return subagent


class ACPEOFKindTests(unittest.IsolatedAsyncioTestCase):
    async def test_clean_eof_fails_pending_with_process_exited(self):
        stdout = asyncio.StreamReader()
        subagent = bare_opencode(stdout)
        future = asyncio.get_running_loop().create_future()
        subagent.pending[1] = future
        reader = asyncio.create_task(subagent.read())
        stdout.feed_eof()
        with self.assertRaises(ACPProcessExited):
            await future
        await reader

    async def test_malformed_data_is_not_process_exited(self):
        stdout = asyncio.StreamReader()
        subagent = bare_opencode(stdout)
        future = asyncio.get_running_loop().create_future()
        subagent.pending[1] = future
        reader = asyncio.create_task(subagent.read())
        stdout.feed_data(b'not json\n')
        with self.assertRaises(json.JSONDecodeError):
            await reader
        error = future.exception()
        self.assertIs(type(error), RuntimeError)
        self.assertEqual(str(error), 'OpenCode ACP connection closed')

    async def test_broken_pipe_on_send_is_process_exited(self):
        subagent = bare_opencode(asyncio.StreamReader(),
                               stdin=_FakeStdin(BrokenPipeError('gone')))
        with self.assertRaises(ACPProcessExited):
            await subagent.send({'id': 1, 'method': 'initialize', 'params': {}})

    async def test_dead_process_on_send_is_process_exited(self):
        subagent = bare_opencode(asyncio.StreamReader())
        subagent.process.returncode = 3
        with self.assertRaises(ACPProcessExited):
            await subagent.send({'id': 1, 'method': 'initialize', 'params': {}})

    async def test_send_without_process_is_process_exited(self):
        # IsolatedAgent starts with process=None (and bare OpenCode has no
        # process attribute before __aenter__): send must not AttributeError.
        subagent = bare_opencode(asyncio.StreamReader())
        subagent.process = None
        with self.assertRaises(ACPProcessExited):
            await subagent.send({'id': 1, 'method': 'initialize', 'params': {}})
        subagent2 = OpenCode.__new__(OpenCode)
        with self.assertRaises(ACPProcessExited):
            await subagent2.send({'id': 1, 'method': 'initialize', 'params': {}})


if __name__ == '__main__':
    unittest.main()
