"""CPU-aware startup admission (worker_bridge.startup) and its supervise wiring."""
import asyncio
import threading
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import tempfile

from worker_bridge import server
from worker_bridge.startup import (StartupGate, admitted_startup, effective_cpus,
                                   parse_cpu_max, parse_slots, slots_from_env, startup_gate)

EXPECTED = 'openrouter/meta/muse-ember-1.1'
INSTRUCTION = 'Fix the thing in the assigned scope.'
TIMEOUT = 2


class ParseSlotsTests(unittest.TestCase):
    def test_default_and_invalid_are_disabled(self):
        for value in (None, '', '   ', '0', '-3', 'banana', '2.5', 'auto2'):
            with self.subTest(value=value):
                self.assertIsNone(parse_slots(value, affinity=8, cpu_count=None, quota_cpus=None))

    def test_positive_integer(self):
        self.assertEqual(parse_slots('1'), 1)
        self.assertEqual(parse_slots(' 3 '), 3)
        self.assertEqual(slots_from_env({'WORKER_BRIDGE_STARTUP_SLOTS': '2'}), 2)
        self.assertIsNone(slots_from_env({}))

    def test_auto_is_min_of_sources_one_per_two_cpus(self):
        # affinity 8, cpu_count 16, quota 6 -> effective 6 -> 3 slots
        self.assertEqual(parse_slots('auto', affinity=8, cpu_count=16, quota_cpus=6), 3)
        self.assertEqual(parse_slots('AUTO', affinity=8, cpu_count=None, quota_cpus=None), 4)
        self.assertEqual(parse_slots('auto', affinity=None, cpu_count=5, quota_cpus=None), 2)
        self.assertEqual(parse_slots('auto', affinity=None, cpu_count=None, quota_cpus=3.5), 1)

    def test_auto_floors_at_one(self):
        for hints in ({'affinity': 1, 'cpu_count': None, 'quota_cpus': None},
                      {'affinity': None, 'cpu_count': 2, 'quota_cpus': None},
                      {'affinity': None, 'cpu_count': None, 'quota_cpus': 0.5},
                      {'affinity': None, 'cpu_count': None, 'quota_cpus': None}):
            with self.subTest(hints=hints):
                self.assertEqual(parse_slots('auto', **hints), 1)

    def test_effective_cpus_takes_minimum_of_available_sources(self):
        self.assertEqual(effective_cpus(affinity=8, cpu_count=4, quota_cpus=None), 4)
        self.assertEqual(effective_cpus(affinity=None, cpu_count=None, quota_cpus=2.5), 2.5)
        self.assertIsNone(effective_cpus(affinity=None, cpu_count=None, quota_cpus=None))
        self.assertEqual(effective_cpus(affinity=None, cpu_count=None, quota_cpus=None,
                                        cpu_max_text='300000 100000'), 3.0)

    def test_parse_cpu_max_cgroup_v2(self):
        self.assertEqual(parse_cpu_max('200000 100000\n'), 2.0)
        self.assertEqual(parse_cpu_max('50000 100000'), 0.5)
        self.assertEqual(parse_cpu_max('400000'), 4.0)
        self.assertIsNone(parse_cpu_max('max 100000'))
        self.assertIsNone(parse_cpu_max('garbage'))
        self.assertIsNone(parse_cpu_max(''))
        self.assertIsNone(parse_cpu_max(None))


class StartupGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_acquire_waits_with_one_slot(self):
        gate = StartupGate(1)
        first = await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        self.assertEqual(gate.waiting, 1)
        first.release()
        second = await asyncio.wait_for(waiter, TIMEOUT)
        second.release()
        self.assertEqual(gate.available, 1)

    async def test_two_slots_admit_two_before_waiting(self):
        gate = StartupGate(2)
        first = await gate.acquire()
        second = await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        first.release()
        third = await asyncio.wait_for(waiter, TIMEOUT)
        second.release()
        third.release()
        self.assertEqual(gate.available, 2)

    async def test_double_release_does_not_create_a_slot(self):
        gate = StartupGate(1)
        token = await gate.acquire()
        token.release()
        token.release()
        self.assertTrue(token.released)
        self.assertEqual(gate.available, 1)
        held = await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        held.release()
        (await asyncio.wait_for(waiter, TIMEOUT)).release()

    async def test_cancelled_waiter_does_not_leak_or_block_next(self):
        gate = StartupGate(1)
        held = await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        held.release()
        self.assertEqual(gate.waiting, 0)
        nxt = await asyncio.wait_for(gate.acquire(), TIMEOUT)
        nxt.release()
        self.assertEqual(gate.available, 1)

    async def test_wait_is_bounded_by_caller_deadline(self):
        gate = StartupGate(1)
        held = await gate.acquire()
        loop = asyncio.get_running_loop()
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout_at(loop.time() + 0.05):
                await gate.acquire()
        held.release()
        token = await asyncio.wait_for(gate.acquire(), TIMEOUT)
        token.release()

    async def test_env_gate_is_cached_per_loop_and_value(self):
        with mock.patch.dict('os.environ', {'WORKER_BRIDGE_STARTUP_SLOTS': '1'}):
            first = startup_gate()
            self.assertIs(first, startup_gate())
            self.assertEqual(first.slots, 1)
        with mock.patch.dict('os.environ', {'WORKER_BRIDGE_STARTUP_SLOTS': '2'}):
            second = startup_gate()
            self.assertIsNot(first, second)
            self.assertEqual(second.slots, 2)
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertIsNone(startup_gate())

    async def test_env_auto_gate_uses_injected_cpu_hints(self):
        with mock.patch.dict('os.environ', {'WORKER_BRIDGE_STARTUP_SLOTS': 'auto'}):
            gate = startup_gate(affinity=8, cpu_count=16, quota_cpus=6)
            self.assertEqual(gate.slots, 3)


class AdmittedStartupTests(unittest.IsolatedAsyncioTestCase):
    async def _run_admitted(self, gate, calls, name, before_gate=None, session_error=None):
        async def before():
            calls.append((name, 'before'))
            if before_gate is not None:
                await before_gate.wait()

        @asynccontextmanager
        async def session():
            calls.append((name, 'open'))
            if session_error is not None:
                raise session_error
            yield SimpleNamespace(session=f'sess-{name}')

        async with admitted_startup(gate, before, session) as worker:
            calls.append((name, 'body'))
            return worker

    async def test_slot_released_before_body_so_startups_overlap_prompts(self):
        gate = StartupGate(1)
        calls = []
        first_body = asyncio.Event()
        allow_first_body = asyncio.Event()

        @asynccontextmanager
        async def session():
            calls.append('open')
            yield SimpleNamespace(session='sess')

        async def run_first():
            async with admitted_startup(gate, None, session):
                first_body.set()
                await allow_first_body.wait()

        first = asyncio.create_task(run_first())
        await asyncio.wait_for(first_body.wait(), TIMEOUT)
        # First startup is done (session open) but its body/prompt is blocked:
        # a one-slot second startup may now proceed.
        second = await asyncio.wait_for(self._admitted_once(gate, calls), TIMEOUT)
        self.assertEqual(second.session, 'sess')
        self.assertFalse(allow_first_body.is_set())
        allow_first_body.set()
        await asyncio.wait_for(first, TIMEOUT)
        self.assertEqual(gate.available, 1)

    async def _admitted_once(self, gate, calls):
        @asynccontextmanager
        async def session():
            calls.append('open2')
            yield SimpleNamespace(session='sess')

        async with admitted_startup(gate, None, session) as worker:
            return worker

    async def test_before_runs_under_slot(self):
        gate = StartupGate(1)
        calls = []
        before_release = asyncio.Event()

        async def first():
            return await self._run_admitted(gate, calls, 'first', before_gate=before_release)

        task = asyncio.create_task(first())
        await asyncio.sleep(0)
        second = asyncio.create_task(self._run_admitted(gate, calls, 'second'))
        await asyncio.sleep(0)
        self.assertEqual(calls, [('first', 'before')])
        before_release.set()
        await asyncio.wait_for(task, TIMEOUT)
        await asyncio.wait_for(second, TIMEOUT)
        self.assertEqual(calls, [('first', 'before'), ('first', 'open'), ('first', 'body'),
                                 ('second', 'before'), ('second', 'open'), ('second', 'body')])

    async def test_before_error_releases_slot(self):
        gate = StartupGate(1)
        calls = []

        async def boom():
            calls.append('before')
            raise RuntimeError('init failed')

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(session='sess')

        with self.assertRaises(RuntimeError):
            async with admitted_startup(gate, boom, session):
                pass
        token = await asyncio.wait_for(gate.acquire(), TIMEOUT)
        token.release()

    async def test_session_open_error_releases_slot(self):
        gate = StartupGate(1)
        calls = []
        with self.assertRaises(RuntimeError):
            await self._run_admitted(gate, calls, 'first', session_error=RuntimeError('open failed'))
        token = await asyncio.wait_for(gate.acquire(), TIMEOUT)
        token.release()

    async def test_cancel_during_before_releases_slot(self):
        gate = StartupGate(1)
        started = asyncio.Event()
        never = asyncio.Event()

        async def before():
            started.set()
            await never.wait()

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(session='sess')

        task = asyncio.create_task(self._enter(gate, before, session))
        await asyncio.wait_for(started.wait(), TIMEOUT)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        token = await asyncio.wait_for(gate.acquire(), TIMEOUT)
        token.release()

    async def _enter(self, gate, before, session):
        async with admitted_startup(gate, before, session):
            pass

    async def test_disabled_gate_still_runs_startup(self):
        calls = []
        worker = await self._run_admitted(None, calls, 'only')
        self.assertEqual(worker.session, 'sess-only')
        self.assertEqual(calls, [('only', 'before'), ('only', 'open'), ('only', 'body')])


class FakeWorker:
    def __init__(self, harness, index):
        self.harness = harness
        self.index = index
        self.session = f'sess-{index}'

    async def open(self, session=None):
        self.harness.events.append(('open', self.index))
        if self.index == 0 and self.harness.block_first_open:
            self.harness.open_started.set()
            await self.harness.open_gate.wait()
        return {'configOptions': [{'id': 'model', 'currentValue': EXPECTED}]}

    async def prompt(self, instruction):
        self.harness.events.append(('prompt', self.index))
        if self.harness.block_prompts:
            if sum(1 for event in self.harness.events if event[0] == 'prompt') >= 2:
                self.harness.second_prompt_started.set()
            await self.harness.prompt_gate.wait()
        return {'stopReason': 'end_turn', 'usage': {'input_tokens': 1}}


class FakeContext:
    def __init__(self, worker):
        self.worker = worker

    async def __aenter__(self):
        return self.worker

    async def __aexit__(self, *args):
        return False


class Harness:
    def __init__(self, block_first_open=False, block_first_init=False, block_prompts=False):
        self.events = []
        self.created = 0
        self.block_first_open = block_first_open
        self.block_first_init = block_first_init
        self.block_prompts = block_prompts
        self.open_started = asyncio.Event()
        self.open_gate = asyncio.Event()
        self.prompt_gate = asyncio.Event()
        self.second_prompt_started = asyncio.Event()
        self.init_started = asyncio.Event()
        self.init_gate = asyncio.Event()
        self.init_calls = 0

    def make_worker(self):
        worker = FakeWorker(self, self.created)
        self.created += 1
        return worker

    def __call__(self, profile, cwd, on_update):
        return FakeContext(self.make_worker())


class FakeWorkspace:
    def __init__(self, directory, harness):
        self.directory = Path(directory)
        self.harness = harness

    async def initialize(self, cwd):
        self.harness.init_calls += 1
        self.harness.events.append(('init', self.harness.init_calls))
        if self.harness.init_calls == 1 and self.harness.block_first_init:
            self.harness.init_started.set()
            await self.harness.init_gate.wait()

    async def export(self, destination):
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
        return {}

    def agent(self, profile, broker_url, broker_token, on_update, request_bytes=None):
        return FakeContext(self.harness.make_worker())


def make_run(root, name, **overrides):
    directory = Path(root) / name
    cwd = Path(root) / f'{name}-checkout'
    directory.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    state = {
        'target': 'project', 'backend': 'live', 'execution': 'native',
        'base': 'b' * 40, 'checkout': str(cwd),
        'settings': {'model': 'meta/muse-ember-1.1', 'route': 'meta', 'effort': 'high'},
        'limits': {'request_bytes': 111}, 'edit_paths': [], 'checks': [],
        'request_limit': 20, 'usage': [], 'attempts': [{'dispatched_at': 0}],
        'status': 'running', 'summary': '', 'attention': None, 'worker_test': None,
        'session': None, 'supervisor': 'owner', 'verification': None,
        'timeout_seconds': 300,
    }
    state.update(overrides)
    run = server.Run('0' * 32, directory, state)
    run.lease_until = time.monotonic() + 60
    run.gateway = SimpleNamespace(
        url='http://127.0.0.1:43123/v1', token='broker-token',
        limits={'request_bytes': 111}, lock=threading.Lock(), records={},
        requests=0, exhausted=False, size_error=None, provider_error=None)
    return run


class SuperviseAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_cancel_during_open_releases_slot_for_next_worker(self):
        harness = Harness(block_first_open=True)
        first = make_run(self.root, 'run1')
        second = make_run(self.root, 'run2')
        with mock.patch.dict('os.environ', {'WORKER_BRIDGE_STARTUP_SLOTS': '1'}), \
                mock.patch.object(server, 'OpenCode', harness):
            task = asyncio.create_task(
                first.supervise(first.directory / 'profile', INSTRUCTION, EXPECTED))
            await asyncio.wait_for(harness.open_started.wait(), TIMEOUT)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(
                second.supervise(second.directory / 'profile', INSTRUCTION, EXPECTED), TIMEOUT)
        self.assertEqual(second.state['status'], 'ready_for_review')
        self.assertEqual(harness.created, 2)

    async def test_isolated_initialize_held_then_overlap_after_open(self):
        harness = Harness(block_first_init=True, block_prompts=True)
        first = make_run(self.root, 'run1', execution='isolated')
        second = make_run(self.root, 'run2', execution='isolated')

        def make_workspace(directory, image=None, resources=None):
            return FakeWorkspace(directory, harness)

        with mock.patch.dict('os.environ', {'WORKER_BRIDGE_STARTUP_SLOTS': '1'}), \
                mock.patch.object(server, 'make_isolated_workspace', make_workspace):
            first_task = asyncio.create_task(
                first.supervise(first.directory / 'profile', INSTRUCTION, EXPECTED))
            await asyncio.wait_for(harness.init_started.wait(), TIMEOUT)
            second_task = asyncio.create_task(
                second.supervise(second.directory / 'profile', INSTRUCTION, EXPECTED))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            # Slot is held during the first isolated initialize: no second
            # initialize or session has started yet.
            self.assertEqual(harness.init_calls, 1)
            self.assertEqual(harness.created, 0)
            harness.init_gate.set()
            # First session opens and its prompt blocks; the slot was released
            # before that prompt, so the second startup overlaps it.
            await asyncio.wait_for(harness.second_prompt_started.wait(), TIMEOUT)
            self.assertFalse(first_task.done())
            harness.prompt_gate.set()
            await asyncio.wait_for(asyncio.gather(first_task, second_task), TIMEOUT)
        self.assertEqual(harness.init_calls, 2)
        self.assertEqual(first.state['status'], 'ready_for_review')
        self.assertEqual(second.state['status'], 'ready_for_review')


if __name__ == '__main__':
    unittest.main()
