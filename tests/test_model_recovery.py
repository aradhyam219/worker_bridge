"""One bounded pre-inference model-mismatch retry in Run.supervise.

The fake ACP subagents mimic the OpenCode surface supervise() uses: an async
context manager, open(session) -> configOptions, prompt(instruction) ->
stopReason/usage, and a session id.
"""
import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest import mock


from ordo_mentium import server
import ordo_mentium.isolation as isolation


EXPECTED = 'openrouter/meta/muse-ember-1.1'
BIG_PICKLE = 'opencode/big-pickle'
INSTRUCTION = 'Fix the thing in the assigned scope.'


class FakeGateway:
    """Minimal LiveGateway accounting surface used by subagent_accounting()."""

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


class FakeACPSubagent:
    def __init__(self, harness, index, spec):
        self.harness = harness
        self.index = index
        self.spec = spec if isinstance(spec, dict) else {'model': spec}
        self.session = self.spec.get('session', f'sess-{index}')
        self.prompt_calls = []
        self.open_calls = []
        self.calls = []
        self.stopped = False

    async def open(self, session=None):
        self.calls.append('open')
        self.open_calls.append(session)
        self.harness.events.append(('open', self.index, session))
        if self.spec.get('block_open'):
            self.harness.open_started.set()
            await self.harness.open_gate.wait()
        error = self.spec.get('open_error')
        if error is not None:
            raise error
        on_open = self.spec.get('on_open')
        if on_open is not None:
            on_open(self)
        if 'options' in self.spec:
            return self.spec['options']
        if self.spec.get('missing_entry'):
            return {'configOptions': [{'id': 'effort', 'currentValue': 'high'}]}
        return {'configOptions': [
            {'id': 'model', 'currentValue': self.spec.get('model')},
            {'id': 'effort', 'currentValue': 'high'},
        ]}

    async def prompt(self, instruction):
        self.calls.append('prompt')
        self.prompt_calls.append(instruction)
        self.harness.events.append(('prompt', self.index))
        return {'stopReason': 'end_turn', 'usage': {'input_tokens': 3}}

    async def cancel(self):
        self.calls.append('cancel')
        self.harness.events.append(('cancel', self.index))


class FakeACPContext:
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


class FakeACPFactory:
    """Callable stand-in for server.OpenCode, scripting one model per process."""

    def __init__(self, models, on_exit=None):
        self.models = list(models)
        self.on_exit = on_exit
        self.events = []
        self.created = []
        self.entered = []
        self.calls = []
        self.open_started = asyncio.Event()
        self.open_gate = asyncio.Event()

    def make_context(self):
        index = len(self.created)
        spec = self.models[index] if index < len(self.models) else {'model': BIG_PICKLE}
        subagent = FakeACPSubagent(self, index, spec)
        self.created.append(subagent)
        return FakeACPContext(self, subagent)

    def __call__(self, profile, cwd, on_update):
        self.calls.append((profile, cwd, on_update))
        return self.make_context()

    @property
    def prompts(self):
        return [call for subagent in self.entered for call in subagent.prompt_calls]


class FakeWorkspace:
    created = []
    initialize_calls = 0
    export_calls = 0
    agent_calls = []
    harness = None

    def __init__(self, directory, image=None, resources=None):
        self.directory = Path(directory)
        self.image = image
        self.resources = resources
        self.volume = 'subagent-volume-1'
        self.profile_volume = 'profile-volume-1'
        type(self).created.append(self)

    async def initialize(self, cwd):
        type(self).initialize_calls += 1
        self.initialized_cwd = cwd

    async def export(self, destination):
        type(self).export_calls += 1
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
        return {}

    def agent(self, profile, broker_url, broker_token, on_update, request_bytes=None):
        type(self).agent_calls.append(
            (id(self), self.volume, self.profile_volume, profile, broker_url,
             broker_token, request_bytes))
        return type(self).harness.make_context()


def fake_sync_mirror(snapshot, mirror, modes):
    mirror = Path(mirror)
    for source in Path(snapshot).rglob('*'):
        if source.is_file():
            target = mirror / source.relative_to(snapshot)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())


def settled_records(count):
    return {f'gen-{index}': {'generation': f'gen-{index}',
                             'usage': {'cost': 0.1, 'input_tokens': 1}}
            for index in range(1, count + 1)}


def make_run(root, name='run', gateway=None, **overrides):
    directory = Path(root) / name
    cwd = Path(root) / f'{name}-checkout'
    profile = directory / 'profile'
    (profile / 'config' / 'opencode').mkdir(parents=True, exist_ok=True)
    (profile / 'config' / 'opencode' / 'opencode.json').write_text(
        '{"model": "openrouter/meta/muse-ember-1.1"}\n', encoding='utf-8')
    cwd.mkdir(parents=True, exist_ok=True)
    state = {
        'target': 'project', 'backend': 'live', 'execution': 'native',
        'base': 'b' * 40, 'checkout': str(cwd),
        'settings': {'model': 'meta/muse-ember-1.1', 'route': 'meta', 'effort': 'high',
                     'privacy': {'mode': 'standard', 'strict_key_fingerprint': 'fp-1'}},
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


class ModelRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeWorkspace.created = []
        FakeWorkspace.initialize_calls = 0
        FakeWorkspace.export_calls = 0
        FakeWorkspace.agent_calls = []
        FakeWorkspace.harness = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def supervise_native(self, run, factory, instruction=INSTRUCTION):
        with mock.patch.object(server, 'OpenCode', factory):
            await run.supervise(run.directory / 'profile', instruction, EXPECTED)

    async def test_recovery_prompts_once_on_second_fresh_process(self):
        factory = FakeACPFactory([BIG_PICKLE, EXPECTED])
        run = make_run(self.root)
        settings_before = copy.deepcopy(run.state['settings'])
        profile_file = run.directory / 'profile' / 'config' / 'opencode' / 'opencode.json'
        config_before = profile_file.read_text(encoding='utf-8')

        await self.supervise_native(run, factory)

        self.assertEqual(run.state['status'], 'ready_for_review')
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertIs(run.state['model_mismatch'], False)
        self.assertEqual(len(factory.entered), 2)
        first, second = factory.entered
        # No prompt replayed on the wrong-model process; exactly one prompt total.
        self.assertEqual(first.prompt_calls, [])
        self.assertEqual(first.calls, ['open'])
        self.assertEqual(second.prompt_calls, [INSTRUCTION])
        self.assertEqual(factory.prompts, [INSTRUCTION])
        # Both were fresh sessions (no resume id carried over).
        self.assertEqual(first.open_calls, [None])
        self.assertEqual(second.open_calls, [None])
        self.assertEqual(run.state['session'], second.session)
        # First process cleanly stopped before the second started.
        self.assertLess(factory.events.index(('exit', 0)),
                        factory.events.index(('enter', 1)))
        self.assertTrue(first.stopped)
        self.assertTrue(second.stopped)
        # Exact selection, profile config and gateway endpoint preserved.
        self.assertEqual(run.state['settings'], settings_before)
        self.assertEqual(profile_file.read_text(encoding='utf-8'), config_before)
        self.assertEqual(factory.calls[0][0], factory.calls[1][0])
        self.assertEqual(factory.calls[0][1], factory.calls[1][1])
        self.assertEqual(run.gateway.requests, 0)
        self.assertEqual(run.gateway.records, {})
        # Public report carries the compact recovery outcome; privacy fingerprint stripped.
        public = server.public(run)
        self.assertEqual(public['model_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertNotIn('strict_key_fingerprint', public['settings']['privacy'])

    async def test_persistent_mismatch_fails_closed_after_one_retry(self):
        factory = FakeACPFactory([BIG_PICKLE, BIG_PICKLE, EXPECTED])
        run = make_run(self.root)
        settings_before = copy.deepcopy(run.state['settings'])
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(
                    ValueError, f'OpenCode selected {BIG_PICKLE} instead of {EXPECTED}'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 2)
        self.assertEqual(factory.prompts, [])
        self.assertTrue(all(subagent.stopped for subagent in factory.entered))
        self.assertLess(factory.events.index(('exit', 0)),
                        factory.events.index(('enter', 1)))
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'failed'})
        self.assertIs(run.state['model_mismatch'], True)
        self.assertIsNone(run.state.get('session'))
        self.assertEqual(run.state['settings'], settings_before)
        self.assertEqual(server.public(run)['model_recovery'],
                         {'count': 1, 'outcome': 'failed'})
        self.assertIs(server.public(run)['model_mismatch'], True)

    async def test_launch_clears_stale_recovery_state(self):
        run = make_run(self.root, model_recovery={'count': 1, 'outcome': 'failed'},
                       model_mismatch=True)
        seen = []

        async def fake_execute(instruction):
            seen.append(copy.deepcopy(run.state))

        run.execute = fake_execute
        fake_project = mock.Mock()
        with mock.patch.object(server, 'project', fake_project):
            run.launch(INSTRUCTION, 'owner')
            await asyncio.sleep(0.05)
        self.assertEqual(len(seen), 1)
        self.assertNotIn('model_recovery', seen[0])
        self.assertNotIn('model_mismatch', seen[0])
        self.assertNotIn('model_recovery', run.state)
        self.assertNotIn('model_mismatch', run.state)

    async def test_correct_first_model_needs_no_recovery(self):
        factory = FakeACPFactory([EXPECTED])
        run = make_run(self.root)
        await self.supervise_native(run, factory)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertNotIn('model_recovery', run.state)
        self.assertIs(run.state['model_mismatch'], False)
        self.assertEqual(run.state['status'], 'ready_for_review')

    async def test_refusals_never_retry_and_never_prompt(self):
        def set_requests(run, gateway):
            gateway.requests = 1

        def set_unresolved(run, gateway):
            gateway.requests = 1
            gateway.records = {'gen-1': {'generation': 'gen-1', 'usage': {}}}

        def invalid_price(run, gateway):
            gateway.requests = 1
            gateway.records = settled_records(1)
            gateway.records['gen-1']['usage']['cost'] = float('nan')

        cases = [
            ('invalid_cost', invalid_price, [BIG_PICKLE], None),
            ('ambiguous', lambda r, g: None, [{'options': {'configOptions': [
                {'id': 'model', 'currentValue': EXPECTED}, {'id': 'model', 'currentValue': BIG_PICKLE}
            ]}}], 'did not report'),
            ('changed_id', lambda r, g: r.state.update(session='old'), [{
                'session': 'old', 'options': {'sessionId': 'new', 'configOptions': [
                    {'id': 'model', 'currentValue': EXPECTED}]}}], 'different session'),
            ('requests_made', set_requests, [BIG_PICKLE], None),
            ('unresolved_charge', set_unresolved, [BIG_PICKLE], None),
            ('invalid_settings_model',
             lambda r, g: r.state['settings'].update(model='other/model'), [BIG_PICKLE], None),
            ('invalid_settings_route',
             lambda r, g: r.state['settings'].pop('route'), [BIG_PICKLE], None),
            ('provider_error', lambda r, g: setattr(g, 'provider_error', 'boom'), [BIG_PICKLE], None),
            ('budget_exhausted', lambda r, g: setattr(g, 'exhausted', True), [BIG_PICKLE], None),
            ('lease_expired', lambda r, g: setattr(r, 'lease_until', time.monotonic() - 1), [BIG_PICKLE], None),
            ('deadline_passed',
             lambda r, g: setattr(
                 r, 'deadline', asyncio.timeout_at(asyncio.get_running_loop().time() - 1)),
             [BIG_PICKLE], None),
            ('other_wrong_model', lambda r, g: None, ['openrouter/some-other-model'], None),
            ('missing_model_entry', lambda r, g: None, [{'missing_entry': True}], 'did not report'),
            ('non_project', lambda r, g: r.state.update(target='fixture'), [BIG_PICKLE], None),
            ('non_live_backend', lambda r, g: r.state.update(backend='fake'), [BIG_PICKLE], None),
        ]
        for index, (name, mutate, models, message) in enumerate(cases):
            with self.subTest(case=name):
                factory = FakeACPFactory(models + [EXPECTED])
                run = make_run(self.root, f'run-{index}')
                mutate(run, run.gateway)
                session_before = run.state.get('session')
                recovery_before = copy.deepcopy(run.state.get('model_recovery'))
                with mock.patch.object(server, 'OpenCode', factory):
                    with self.assertRaises(ValueError) as caught:
                        await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
                if message:
                    self.assertIn(message, str(caught.exception))
                else:
                    self.assertIn('instead of', str(caught.exception))
                self.assertEqual(len(factory.entered), 1, name)
                self.assertEqual(factory.prompts, [], name)
                self.assertEqual(factory.entered[0].calls, ['open'], name)
                self.assertTrue(factory.entered[0].stopped, name)
                self.assertEqual(run.state.get('session'), session_before, name)
                self.assertEqual(run.state.get('model_recovery'), recovery_before, name)
                self.assertIs(run.state.get('model_mismatch'), True, name)

    async def test_request_appearing_before_retry_blocks_second_process(self):
        run = make_run(self.root)
        factory = FakeACPFactory(
            [BIG_PICKLE, EXPECTED],
            on_exit=lambda subagent: setattr(run.gateway, 'requests', 1))
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(ValueError, 'instead of'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'failed'})
        self.assertIs(run.state['model_mismatch'], True)

    async def test_second_process_open_failure_records_failed_recovery(self):
        factory = FakeACPFactory([BIG_PICKLE, {'open_error': RuntimeError('ACP died')}])
        run = make_run(self.root)
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(RuntimeError, 'ACP died'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 2)
        self.assertEqual(factory.prompts, [])
        self.assertTrue(all(subagent.stopped for subagent in factory.entered))
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'failed'})

    async def test_same_saved_session_recovers_and_retains_prior_data(self):
        factory = FakeACPFactory([
            {'model': BIG_PICKLE, 'session': 'sess-old'},
            {'model': EXPECTED, 'session': 'sess-old'},
        ])
        run = make_run(
            self.root, session='sess-old', usage=[{'input_tokens': 9}],
            summary='prior summary', subagent_test={'exit_code': 0, 'output': 'ok'},
            attempts=[{'dispatched_at': 0, 'finished_at': 1, 'status': 'ready_for_review'}])
        run.gateway.requests = 2
        run.gateway.records = settled_records(2)
        settings_before = copy.deepcopy(run.state['settings'])

        await self.supervise_native(run, factory)

        self.assertEqual(len(factory.entered), 2)
        first, second = factory.entered
        # Both opens resume the exact original session; only the second prompts.
        self.assertEqual(first.open_calls, ['sess-old'])
        self.assertEqual(second.open_calls, ['sess-old'])
        self.assertEqual(first.prompt_calls, [])
        self.assertEqual(second.prompt_calls, [INSTRUCTION])
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertLess(factory.events.index(('exit', 0)),
                        factory.events.index(('enter', 1)))
        self.assertEqual(run.state['session'], 'sess-old')
        self.assertEqual(run.state['settings'], settings_before)
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertIs(run.state['model_mismatch'], False)
        self.assertEqual(run.state['status'], 'ready_for_review')
        # Prior settled accounting and prior prompt data are retained, not reset.
        self.assertEqual(run.gateway.requests, 2)
        self.assertEqual(run.gateway.records, settled_records(2))
        self.assertEqual(run.state['usage'], [{'input_tokens': 9}, {'input_tokens': 3}])
        self.assertEqual(run.state['summary'], 'prior summary')
        self.assertEqual(run.state['subagent_test'], {'exit_code': 0, 'output': 'ok'})
        self.assertEqual(run.state['attempts'],
                         [{'dispatched_at': 0, 'finished_at': 1, 'status': 'ready_for_review'}])

    async def test_same_saved_session_changed_id_blocks_prompt(self):
        factory = FakeACPFactory([
            {'model': BIG_PICKLE, 'session': 'sess-old'},
            {'model': EXPECTED, 'session': 'sess-new'},
        ])
        run = make_run(self.root, session='sess-old')
        run.gateway.requests = 2
        run.gateway.records = settled_records(2)
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(ValueError, 'different session'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 2)
        self.assertEqual(factory.prompts, [])
        self.assertTrue(all(subagent.stopped for subagent in factory.entered))
        self.assertLess(factory.events.index(('exit', 0)),
                        factory.events.index(('enter', 1)))
        self.assertEqual(run.state['session'], 'sess-old')
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'failed'})
        self.assertIs(run.state['model_mismatch'], True)

    async def test_unsettled_resumed_session_never_retries(self):
        factory = FakeACPFactory([
            {'model': BIG_PICKLE, 'session': 'sess-old'},
            {'model': EXPECTED, 'session': 'sess-old'},
        ])
        run = make_run(self.root, session='sess-old')
        run.gateway.requests = 2
        run.gateway.records = settled_records(1)
        with mock.patch.object(server, 'OpenCode', factory):
            with self.assertRaisesRegex(ValueError, 'instead of'):
                await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)
        self.assertEqual(len(factory.entered), 1)
        self.assertEqual(factory.prompts, [])
        self.assertEqual(run.state['session'], 'sess-old')
        self.assertNotIn('model_recovery', run.state)
        self.assertIs(run.state['model_mismatch'], True)

    async def test_accounting_change_during_second_open_blocks_prompt(self):
        def change_requests(gateway):
            gateway.requests = 1

        def change_records(gateway):
            gateway.records = settled_records(1)

        for index, (name, mutate) in enumerate((
                ('requests', change_requests), ('records', change_records))):
            with self.subTest(case=name):
                run = make_run(self.root, f'run-{index}')
                factory = FakeACPFactory([
                    BIG_PICKLE,
                    {'model': EXPECTED,
                     'on_open': lambda subagent, gateway=run.gateway: mutate(gateway)},
                ])
                with mock.patch.object(server, 'OpenCode', factory):
                    with self.assertRaisesRegex(ValueError, 'instead of'):
                        await run.supervise(
                            run.directory / 'profile', INSTRUCTION, EXPECTED)
                self.assertEqual(len(factory.entered), 2, name)
                self.assertEqual(factory.prompts, [], name)
                self.assertTrue(all(subagent.stopped for subagent in factory.entered), name)
                self.assertLess(factory.events.index(('exit', 0)),
                                factory.events.index(('enter', 1)), name)
                self.assertIsNone(run.state.get('session'), name)
                self.assertEqual(run.state['model_recovery'],
                                 {'count': 1, 'outcome': 'failed'}, name)
                self.assertIs(run.state['model_mismatch'], True, name)

    async def test_cancellation_during_open_never_retries(self):
        factory = FakeACPFactory([{'model': EXPECTED, 'block_open': True}, EXPECTED])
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
        self.assertTrue(factory.entered[0].stopped)
        self.assertNotIn('model_recovery', run.state)

    async def test_isolated_recovery_reuses_volumes_and_exports_once(self):
        factory = FakeACPFactory([BIG_PICKLE, EXPECTED])
        FakeWorkspace.harness = factory
        run = make_run(self.root, execution='isolated', image='img:1',
                       isolation_initialized=False, export_pending=False,
                       isolated_resources={'cpu': 1.0})
        patches = [
            mock.patch.object(isolation, 'IsolatedWorkspace', FakeWorkspace),
            mock.patch.object(isolation, 'sync_mirror', fake_sync_mirror),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        await run.supervise(run.directory / 'profile', INSTRUCTION, EXPECTED)

        self.assertEqual(run.state['status'], 'ready_for_review')
        self.assertEqual(run.state['model_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertTrue(FakeWorkspace.created)
        self.assertTrue(all(item.directory == run.directory for item in FakeWorkspace.created))
        self.assertEqual(FakeWorkspace.initialize_calls, 1)
        self.assertEqual(FakeWorkspace.export_calls, 1)
        self.assertEqual((run.cwd / 'app.py').read_text(encoding='utf-8'), 'VALUE = 2\n')
        self.assertFalse(run.state['export_pending'])
        # Same workspace/volumes and exact broker endpoint on both attempts.
        self.assertEqual(len(FakeWorkspace.agent_calls), 2)
        first, second = FakeWorkspace.agent_calls
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[1:3], ('subagent-volume-1', 'profile-volume-1'))
        self.assertEqual(first[1:3], second[1:3])
        self.assertEqual(first[3:], second[3:])
        self.assertEqual(first[5], 'broker-token')
        self.assertEqual(first[6], 424242)
        self.assertEqual(factory.prompts, [INSTRUCTION])
        self.assertEqual(factory.entered[0].prompt_calls, [])
        self.assertLess(factory.events.index(('exit', 0)),
                        factory.events.index(('enter', 1)))

    async def test_minimal_gateway_refuses_without_accounting_proof(self):
        gateways = [
            SimpleNamespace(url='http://127.0.0.1:9999/v1', token='tok',
                            limits={'request_bytes': 111}),
            None,
        ]
        for index, gateway in enumerate(gateways):
            with self.subTest(case=index):
                factory = FakeACPFactory([BIG_PICKLE, EXPECTED])
                run = make_run(self.root, f'run-{index}')
                run.gateway = gateway
                with mock.patch.object(server, 'OpenCode', factory):
                    with self.assertRaisesRegex(ValueError, 'instead of'):
                        await run.supervise(
                            run.directory / 'profile', INSTRUCTION, EXPECTED)
                self.assertEqual(len(factory.entered), 1)
                self.assertEqual(factory.prompts, [])
                self.assertTrue(factory.entered[0].stopped)
                self.assertNotIn('model_recovery', run.state)
                self.assertIs(run.state['model_mismatch'], True)
                self.assertIsNone(run.state.get('session'))

if __name__ == '__main__':
    unittest.main()
