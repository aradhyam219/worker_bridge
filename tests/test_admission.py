"""CPU-aware startup admission (ordo_mentium.startup) and its supervise wiring."""
import asyncio
import gc
import os
import threading
import time
import unittest
import weakref
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import tempfile

from ordo_mentium import server
from ordo_mentium.startup import admitted_startup, startup_gate

EXPECTED = 'openrouter/meta/muse-ember-1.1'
INSTRUCTION = 'Fix the thing in the assigned scope.'
TIMEOUT = 2
ENV = 'ORDO_MENTIUM_STARTUP_SLOTS'


async def available_slots(semaphore):
    """Count immediately-acquireable slots without relying on internals."""
    held = 0
    try:
        while held < 16:
            try:
                await asyncio.wait_for(semaphore.acquire(), 0.05)
            except TimeoutError:
                break
            held += 1
        return held
    finally:
        for _ in range(held):
            semaphore.release()


class EnvGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_invalid_are_disabled(self):
        for value in ('', '   ', '0', '-3', 'banana', '2.5', 'auto2'):
            with self.subTest(value=value), \
                    mock.patch.dict('os.environ', {ENV: value}):
                self.assertIsNone(startup_gate())
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertIsNone(startup_gate())

    async def test_positive_integer_and_per_value_cache(self):
        with mock.patch.dict('os.environ', {ENV: ' 1 '}):
            first = startup_gate()
            self.assertIs(first, startup_gate())
            self.assertEqual(await available_slots(first), 1)
        with mock.patch.dict('os.environ', {ENV: '2'}):
            second = startup_gate()
            self.assertIsNot(first, second)
            self.assertEqual(await available_slots(second), 2)

    async def _auto_slots(self, affinity, cpu_count, cgroup):
        def getaffinity(_pid):
            if affinity is None:
                raise OSError('no affinity')
            return set(range(affinity))

        patches = ExitStack()
        patches.enter_context(mock.patch.dict('os.environ', {ENV: 'auto'}))
        patches.enter_context(mock.patch.object(
            os, 'sched_getaffinity', getaffinity, create=True))
        patches.enter_context(mock.patch.object(
            os, 'cpu_count', return_value=cpu_count))
        if isinstance(cgroup, BaseException):
            patches.enter_context(mock.patch.object(
                Path, 'read_text', side_effect=cgroup))
        else:
            patches.enter_context(mock.patch.object(
                Path, 'read_text', return_value=cgroup))
        with patches:
            return await available_slots(startup_gate())

    async def test_auto_is_min_of_sources_one_per_two_cpus(self):
        cases = [
            # affinity, cpu_count, cpu.max -> effective -> slots
            ((8, 16, '600000 100000'), 3),
            ((8, None, 'max 100000'), 4),
            ((None, 5, OSError('no cgroup')), 2),
            ((None, None, '350000 100000'), 1),
            ((None, None, OSError('no cgroup')), 1),  # fail-closed floor
            ((1, 1, 'garbage'), 1),
        ]
        for (affinity, cpu_count, cgroup), expected in cases:
            with self.subTest(affinity=affinity, cpu_count=cpu_count, cgroup=cgroup):
                self.assertEqual(
                    await self._auto_slots(affinity, cpu_count, cgroup), expected)


class PerLoopGateTests(unittest.TestCase):
    def test_gate_reused_within_a_loop_only(self):
        async def capture_two():
            with mock.patch.dict('os.environ', {ENV: '1'}):
                return startup_gate(), startup_gate()

        first, again = asyncio.run(capture_two())
        self.assertIs(first, again)
        other, _ = asyncio.run(capture_two())
        self.assertIsNot(first, other)

    def test_closed_loop_is_not_retained(self):
        async def capture():
            with mock.patch.dict('os.environ', {ENV: '1'}):
                startup_gate()
                return weakref.ref(asyncio.get_running_loop())

        loop = asyncio.new_event_loop()
        try:
            loop_ref = loop.run_until_complete(capture())
        finally:
            loop.close()
        del loop
        gc.collect()
        self.assertIsNone(loop_ref())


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

        async with admitted_startup(gate, before, session) as subagent:
            calls.append((name, 'body'))
            return subagent

    async def test_slot_released_before_body_so_startups_overlap_prompts(self):
        gate = asyncio.Semaphore(1)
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
        second = await asyncio.wait_for(self._run_admitted(gate, calls, 'second'), TIMEOUT)
        self.assertEqual(second.session, 'sess-second')
        self.assertFalse(allow_first_body.is_set())
        allow_first_body.set()
        await asyncio.wait_for(first, TIMEOUT)
        self.assertEqual(await available_slots(gate), 1)

    async def test_before_runs_under_slot(self):
        gate = asyncio.Semaphore(1)
        calls = []
        before_release = asyncio.Event()

        task = asyncio.create_task(
            self._run_admitted(gate, calls, 'first', before_gate=before_release))
        await asyncio.sleep(0)
        second = asyncio.create_task(self._run_admitted(gate, calls, 'second'))
        await asyncio.sleep(0)
        self.assertEqual(calls, [('first', 'before')])
        before_release.set()
        await asyncio.wait_for(task, TIMEOUT)
        await asyncio.wait_for(second, TIMEOUT)
        self.assertEqual(calls, [('first', 'before'), ('first', 'open'), ('first', 'body'),
                                 ('second', 'before'), ('second', 'open'), ('second', 'body')])
        self.assertEqual(await available_slots(gate), 1)

    async def test_before_error_releases_slot_exactly_once(self):
        gate = asyncio.Semaphore(1)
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
        # Exactly one slot is available again (not zero, not inflated).
        self.assertEqual(await available_slots(gate), 1)
        subagent = await asyncio.wait_for(self._run_admitted(gate, calls, 'only'), TIMEOUT)
        self.assertEqual(subagent.session, 'sess-only')

    async def test_session_open_error_releases_slot(self):
        gate = asyncio.Semaphore(1)
        calls = []
        with self.assertRaises(RuntimeError):
            await self._run_admitted(gate, calls, 'first', session_error=RuntimeError('open failed'))
        self.assertEqual(await available_slots(gate), 1)

    async def test_cancel_during_before_releases_slot(self):
        gate = asyncio.Semaphore(1)
        started = asyncio.Event()
        never = asyncio.Event()

        async def before():
            started.set()
            await never.wait()

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(session='sess')

        async def enter():
            async with admitted_startup(gate, before, session):
                pass

        task = asyncio.create_task(enter())
        await asyncio.wait_for(started.wait(), TIMEOUT)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await available_slots(gate), 1)

    async def test_cancel_during_open_releases_slot(self):
        gate = asyncio.Semaphore(1)
        started = asyncio.Event()
        never = asyncio.Event()

        @asynccontextmanager
        async def session():
            started.set()
            await never.wait()
            yield SimpleNamespace(session='sess')

        async def enter():
            async with admitted_startup(gate, None, session):
                pass

        task = asyncio.create_task(enter())
        await asyncio.wait_for(started.wait(), TIMEOUT)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await available_slots(gate), 1)

    async def test_cancel_while_waiting_for_slot_does_not_leak(self):
        gate = asyncio.Semaphore(1)
        calls = []
        before_release = asyncio.Event()
        first = asyncio.create_task(
            self._run_admitted(gate, calls, 'first', before_gate=before_release))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(self._run_admitted(gate, calls, 'waiter'))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        before_release.set()
        await asyncio.wait_for(first, TIMEOUT)
        self.assertEqual(await available_slots(gate), 1)
        subagent = await asyncio.wait_for(self._run_admitted(gate, calls, 'next'), TIMEOUT)
        self.assertEqual(subagent.session, 'sess-next')

    async def test_disabled_gate_still_runs_startup(self):
        calls = []
        subagent = await self._run_admitted(None, calls, 'only')
        self.assertEqual(subagent.session, 'sess-only')
        self.assertEqual(calls, [('only', 'before'), ('only', 'open'), ('only', 'body')])


class FakeSubagent:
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
    def __init__(self, subagent):
        self.subagent = subagent

    async def __aenter__(self):
        return self.subagent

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

    def make_subagent(self):
        subagent = FakeSubagent(self, self.created)
        self.created += 1
        return subagent

    def __call__(self, profile, cwd, on_update):
        return FakeContext(self.make_subagent())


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
        return FakeContext(self.harness.make_subagent())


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
        'status': 'running', 'summary': '', 'attention': None, 'subagent_test': None,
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

    async def test_cancel_during_open_releases_slot_for_next_subagent(self):
        harness = Harness(block_first_open=True)
        first = make_run(self.root, 'run1')
        second = make_run(self.root, 'run2')
        with mock.patch.dict('os.environ', {'ORDO_MENTIUM_STARTUP_SLOTS': '1'}), \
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

        with mock.patch.dict('os.environ', {'ORDO_MENTIUM_STARTUP_SLOTS': '1'}), \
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
