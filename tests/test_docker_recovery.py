"""Simulated Docker lifecycle recovery tests; no Docker daemon required."""
import asyncio
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import worker_bridge.isolation as iso


def tar_bytes(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def busy_error():
    return subprocess.CalledProcessError(
        1, ['docker', 'volume', 'rm'], stderr=b'Error: volume is being used by a container')


class FakeStdin:
    def __init__(self):
        self.lines = []
        self.closed = False

    def write(self, data):
        self.lines.append(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, returncode=0, hang_wait=False):
        self.stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
        self.stdin = FakeStdin()
        self.returncode = returncode
        self.hang_wait = hang_wait
        self.wait_calls = 0

    async def wait(self):
        self.wait_calls += 1
        if self.hang_wait:
            await asyncio.sleep(10)
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.hang_wait = False


class HungProcess:
    """Asyncio-process double that exits only when this lifecycle signals it.

    Mirrors the object returned by ``IsolatedWorkspace.command``: ``wait`` and
    ``communicate`` stay pending while the (fake) Docker CLI is hung, e.g. on a
    dead daemon, and only ``kill()`` on this exact object releases them.
    No real Docker or OS process is involved.
    """

    def __init__(self):
        self.stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
        self.stdin = FakeStdin()
        self.returncode = None
        self.killed = False
        self._exited = asyncio.Event()

    def _exit(self, code):
        if self.returncode is None:
            self.returncode = code
            self._exited.set()

    async def wait(self):
        await self._exited.wait()
        return self.returncode

    async def communicate(self):
        await self._exited.wait()
        return (b'', b'')

    def kill(self):
        self.killed = True
        self._exit(-9)


async def assert_settled(test):
    for _ in range(100):
        pending = [task for task in asyncio.all_tasks()
                   if task is not asyncio.current_task() and not task.done()]
        tracked = [task for task in iso._BACKGROUND_TASKS if not task.done()]
        if not pending and not tracked:
            return
        await asyncio.sleep(0.01)
    test.fail(f'dangling tasks: pending={pending!r} tracked={tracked!r}')


class VolumeRemovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_volume_retries_until_delayed_release(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) < 3:
                raise busy_error()
            return ''

        with mock.patch.object(iso, 'docker', fake_docker):
            await iso.remove_volume('temp-volume', retry_delay=0.01, retry_timeout=5)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call[0] == ('volume', 'rm', 'temp-volume') for call in calls))

    async def test_real_volume_failure_is_not_retried(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            raise subprocess.CalledProcessError(1, list(args), stderr=b'permission denied')

        with mock.patch.object(iso, 'docker', fake_docker), \
                self.assertRaises(subprocess.CalledProcessError):
            await iso.remove_volume('temp-volume', retry_delay=0.01, retry_timeout=5)
        self.assertEqual(len(calls), 1)

    async def test_busy_volume_retry_is_bounded_and_retains_volume(self):
        calls = 0

        def fake_docker(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise busy_error()

        started = time.monotonic()
        with mock.patch.object(iso, 'docker', fake_docker), \
                self.assertRaises(subprocess.CalledProcessError):
            await iso.remove_volume('temp-volume', retry_delay=0.02, retry_timeout=0.15)
        self.assertLess(time.monotonic() - started, 3)
        self.assertGreaterEqual(calls, 2)

    async def test_missing_volume_is_success_without_retry(self):
        calls = 0

        def fake_docker(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise subprocess.CalledProcessError(1, list(args), stderr=b'no such volume')

        with mock.patch.object(iso, 'docker', fake_docker):
            await iso.remove_volume('gone-volume', retry_delay=0.01, retry_timeout=5)
        self.assertEqual(calls, 1)

    async def test_volume_cancellation_waits_for_thread_then_stops(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            started.set()
            release.wait(5)
            return ''

        with mock.patch.object(iso, 'docker', fake_docker):
            task = asyncio.create_task(iso.remove_volume('temp-volume', retry_delay=0.01))
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.05)
            self.assertFalse(task.done(), 'cancellation abandoned the in-flight Docker thread')
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(calls), 1)
        await assert_settled(self)


class CloseTests(unittest.IsolatedAsyncioTestCase):
    async def make_workspace(self, root):
        workspace = iso.IsolatedWorkspace(root)
        workspace.require_stopped = mock.AsyncMock()
        return workspace

    async def test_close_retries_busy_persistent_volume(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = await self.make_workspace(temp)
            calls = []

            def fake_docker(*args, **kwargs):
                calls.append(args[2])
                if args[2] == workspace.volume and calls.count(workspace.volume) == 1:
                    raise busy_error()
                return ''

            with mock.patch.object(iso, 'docker', fake_docker):
                await workspace.close()
            self.assertEqual(calls, [workspace.volume, workspace.volume, workspace.profile_volume])

    async def test_close_attempts_both_volumes_and_raises_first_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = await self.make_workspace(temp)
            calls = []

            def fake_docker(*args, **kwargs):
                calls.append(args[2])
                if args[2] == workspace.volume:
                    raise subprocess.CalledProcessError(1, list(args), stderr=b'permission denied')
                return ''

            with mock.patch.object(iso, 'docker', fake_docker), \
                    self.assertRaises(subprocess.CalledProcessError):
                await workspace.close()
            # The failed persistent volume is retained (error propagates) but
            # the profile volume is still attempted instead of abandoned.
            self.assertEqual(calls, [workspace.volume, workspace.profile_volume])


class AgentStartupTests(unittest.IsolatedAsyncioTestCase):
    def make_agent(self, root, transport):
        profile = Path(root) / 'profile'
        (profile / 'config/opencode').mkdir(parents=True)
        (profile / 'config/opencode/opencode.json').write_text('{}', encoding='utf-8')
        workspace = iso.IsolatedWorkspace(root)
        workspace.prepare = mock.AsyncMock()
        workspace.require_stopped = mock.AsyncMock()
        workspace.command = mock.AsyncMock(return_value=transport)
        agent = workspace.agent(profile, 'http://127.0.0.1:9/v1', 'tok')
        return workspace, agent

    async def test_early_exit_fails_fast_before_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport(returncode=7)
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 30
            started = time.monotonic()

            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()) as remove:
                task = asyncio.create_task(agent.__aenter__())
                while agent.relay_reader is None:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)  # let the relay reach its readline await
                transport.stdout.feed_eof()
                with self.assertRaisesRegex(RuntimeError, 'exited before ready \\(rc=7\\)'):
                    await asyncio.wait_for(task, 5)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(workspace.active)
            remove.assert_awaited()
            self.assertTrue(agent.reader.done())
            self.assertTrue(agent.relay_reader.done())
            self.assertTrue(agent.heartbeat.done())
            await assert_settled(self)

    async def test_ready_after_cold_delay_within_startup_bound(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport()
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 5

            async def feed_ready():
                await asyncio.sleep(0.15)
                transport.stdout.feed_data(b'{"kind":"ready"}\n')

            feeder = asyncio.create_task(feed_ready())
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                async with agent:
                    self.assertTrue(agent.ready.is_set())
            await feeder
            self.assertIsNone(workspace.active)
            await assert_settled(self)

    async def test_ready_while_relay_remains_active_returns_promptly(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport()
            transport.stdout.feed_data(b'{"kind":"ready"}\n')
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 30
            started = time.monotonic()
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                async with agent:
                    # Ready wins the race while the relay stays alive for the
                    # session; startup must not wait for the relay to finish.
                    self.assertTrue(agent.ready.is_set())
                    self.assertFalse(agent.relay_reader.done())
                    self.assertLess(time.monotonic() - started, 2)
            self.assertIsNone(workspace.active)
            await assert_settled(self)

    async def test_immediate_eof_after_ready_fails_startup(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport(returncode=3)
            transport.stdout.feed_data(b'{"kind":"ready"}\n')
            transport.stdout.feed_eof()
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 30
            started = time.monotonic()
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()), \
                    self.assertRaisesRegex(RuntimeError, 'exited before ready \\(rc=3\\)'):
                await asyncio.wait_for(agent.__aenter__(), 5)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(workspace.active)
            self.assertTrue(agent.relay_reader.done())
            await assert_settled(self)

    async def test_startup_timeout_when_guest_alive_but_never_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport()
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 0.15
            started = time.monotonic()
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()), \
                    self.assertRaises(TimeoutError):
                await agent.__aenter__()
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(workspace.active)
            self.assertTrue(agent.reader.done())
            await assert_settled(self)

    async def test_cancellation_during_startup_leaves_no_dangling_tasks(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport()
            workspace, agent = self.make_agent(temp, transport)
            agent.startup_timeout = 30
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()) as remove:
                task = asyncio.create_task(agent.__aenter__())
                while agent.reader is None:
                    await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertIsNone(workspace.active)
            remove.assert_awaited()
            for thread_task in (agent.reader, agent.relay_reader, agent.heartbeat):
                if thread_task is not None:
                    self.assertTrue(thread_task.done())
            await assert_settled(self)

    async def test_delayed_teardown_is_bounded_and_does_not_mask_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = FakeTransport()
            transport.stdout.feed_data(b'{"kind":"ready"}\n')
            workspace, agent = self.make_agent(temp, transport)
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()) as remove:
                await agent.__aenter__()
                agent.shutdown_timeout = 0.15
                agent.teardown_timeout = 0.15
                transport.hang_wait = True
                transport.returncode = None
                started = time.monotonic()
                await asyncio.wait_for(agent.__aexit__(), 3)
                self.assertLess(time.monotonic() - started, 2)
            self.assertIsNone(workspace.active)
            self.assertGreaterEqual(transport.wait_calls, 2)
            self.assertGreaterEqual(remove.await_count, 2)
            await assert_settled(self)

    async def test_teardown_reaps_cli_when_remove_fails_during_outage(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = HungProcess()
            transport.stdout.feed_data(b'{"kind":"ready"}\n')
            workspace, agent = self.make_agent(temp, transport)
            failing_remove = mock.AsyncMock(
                side_effect=RuntimeError('cannot connect to the docker daemon'))
            with mock.patch.object(iso, 'remove_container', new=failing_remove):
                await agent.__aenter__()
                agent.shutdown_timeout = 0.15
                agent.teardown_timeout = 0.15
                started = time.monotonic()
                await asyncio.wait_for(agent.__aexit__(), 3)
                self.assertLess(time.monotonic() - started, 2)
            self.assertIsNone(workspace.active)
            self.assertTrue(transport.killed)
            self.assertIsNotNone(transport.returncode)
            await assert_settled(self)


class ExportPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_export_startup_timeout_before_first_byte(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            process = SimpleNamespace(stdout=stdout, wait=mock.AsyncMock(return_value=0), returncode=0)
            workspace.command = mock.AsyncMock(return_value=process)
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                with self.assertRaisesRegex(TimeoutError, 'during startup'):
                    await workspace._export(workspace.volume, Path(temp) / 'out',
                                            startup_timeout=0.15, transfer_timeout=2,
                                            teardown_timeout=0.5)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_export_transfer_deadline_starts_at_first_byte(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            data = tar_bytes({'a.txt': b'hello'})
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            process = SimpleNamespace(stdout=stdout, wait=mock.AsyncMock(return_value=0), returncode=0)
            workspace.command = mock.AsyncMock(return_value=process)

            async def feed():
                await asyncio.sleep(0.05)
                stdout.feed_data(data[:10])
                await asyncio.sleep(0.35)
                stdout.feed_data(data[10:])
                stdout.feed_eof()

            feeder = asyncio.create_task(feed())
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                modes = await workspace._export(
                    workspace.volume, Path(temp) / 'out',
                    startup_timeout=0.2, transfer_timeout=2, teardown_timeout=0.5)
            await feeder
            self.assertEqual(modes['a.txt'], 0o100644)
            self.assertEqual((Path(temp) / 'out/a.txt').read_bytes(), b'hello')

    async def test_export_early_failure_not_masked_by_cleanup_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            stdout.feed_eof()
            process = SimpleNamespace(stdout=stdout, wait=mock.AsyncMock(return_value=1), returncode=1)
            workspace.command = mock.AsyncMock(return_value=process)
            failing_remove = mock.AsyncMock(side_effect=RuntimeError('container rm failed'))
            with mock.patch.object(iso, 'remove_container', new=failing_remove):
                with self.assertRaisesRegex(ValueError, 'export failed'):
                    await workspace._export(workspace.volume, Path(temp) / 'out',
                                            startup_timeout=2, transfer_timeout=2,
                                            teardown_timeout=0.5)
            await assert_settled(self)

    async def test_export_reaps_cli_when_remove_fails_during_outage(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            process = HungProcess()
            workspace.command = mock.AsyncMock(return_value=process)
            failing_remove = mock.AsyncMock(
                side_effect=RuntimeError('cannot connect to the docker daemon'))
            started = time.monotonic()
            with mock.patch.object(iso, 'remove_container', new=failing_remove):
                with self.assertRaisesRegex(TimeoutError, 'during startup'):
                    await workspace._export(workspace.volume, Path(temp) / 'out',
                                            startup_timeout=0.15, transfer_timeout=0.5,
                                            teardown_timeout=0.5)
            self.assertLess(time.monotonic() - started, 3)
            # Only our own hung CLI subprocess is signalled/reaped; the
            # original export timeout above is not masked by the failed rm.
            self.assertTrue(process.killed)
            self.assertIsNotNone(process.returncode)
            await assert_settled(self)

    async def test_export_reaps_real_child_when_remove_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-c', 'import time; time.sleep(60)',
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            workspace.command = mock.AsyncMock(return_value=process)
            failing_remove = mock.AsyncMock(
                side_effect=RuntimeError('cannot connect to the docker daemon'))
            started = time.monotonic()
            try:
                with mock.patch.object(iso, 'remove_container', new=failing_remove):
                    with self.assertRaisesRegex(TimeoutError, 'during startup'):
                        await workspace._export(workspace.volume, Path(temp) / 'out',
                                                startup_timeout=0.2, transfer_timeout=0.5,
                                                teardown_timeout=0.5)
                self.assertLess(time.monotonic() - started, 3)
                self.assertIsNotNone(process.returncode)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            await assert_settled(self)


class VerifyCleanupTests(unittest.IsolatedAsyncioTestCase):
    def make_workspace(self, root):
        workspace = iso.IsolatedWorkspace(root)
        workspace.prepare = mock.AsyncMock()
        return workspace

    def export_process(self, snapshot):
        data = tar_bytes({'a.txt': (snapshot / 'a.txt').read_bytes()})
        stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
        stdout.feed_data(data)
        stdout.feed_eof()
        return SimpleNamespace(stdout=stdout, wait=mock.AsyncMock(return_value=0), returncode=0)

    async def test_verify_temporary_volume_busy_retry_preserves_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / 'snapshot'
            snapshot.mkdir()
            (snapshot / 'a.txt').write_text('hello', encoding='utf-8')
            workspace = self.make_workspace(temp)
            verify_process = SimpleNamespace(wait=mock.AsyncMock(return_value=0), returncode=0)
            export_process = self.export_process(snapshot)

            async def fake_command(name, volume, mode, *args, **kwargs):
                return verify_process if mode == 'verify' else export_process

            workspace.command = fake_command
            volume_calls = []

            def fake_docker(*args, **kwargs):
                if args[:2] == ('volume', 'create'):
                    self.assertIn('--label', args)
                    return args[-1]
                self.assertEqual(args[:2], ('volume', 'rm'))
                volume_calls.append(args)
                if len(volume_calls) < 3:
                    raise busy_error()
                return ''

            from worker_bridge.python_checks import RUNNER_VERSION
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()), \
                    mock.patch.object(iso, 'docker', fake_docker), \
                    mock.patch.object(iso, 'image_verifier_version', return_value=RUNNER_VERSION):
                result = await workspace.verify(snapshot, ['custom-check'], 5, root / 'verify.log')
            self.assertTrue(result['passed'])
            self.assertEqual(len(volume_calls), 3)
            removed = {call[2] for call in volume_calls}
            self.assertEqual(len(removed), 1)
            self.assertNotIn(workspace.volume, removed)
            self.assertNotIn(workspace.profile_volume, removed)
            await assert_settled(self)

    async def test_verify_cancellation_cleans_up_without_dangling_tasks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / 'snapshot'
            snapshot.mkdir()
            (snapshot / 'a.txt').write_text('hello', encoding='utf-8')
            workspace = self.make_workspace(temp)
            started = asyncio.Event()

            verify_process = HungProcess()

            async def fake_command(name, volume, mode, *args, **kwargs):
                started.set()
                return verify_process

            workspace.command = fake_command
            volume_calls = []

            def fake_docker(*args, **kwargs):
                if args[:2] == ('volume', 'create'):
                    self.assertIn('--label', args)
                    return args[-1]
                self.assertEqual(args[:2], ('volume', 'rm'))
                volume_calls.append(args)
                return ''

            from worker_bridge.python_checks import RUNNER_VERSION
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()) as remove, \
                    mock.patch.object(iso, 'docker', fake_docker), \
                    mock.patch.object(iso, 'image_verifier_version', return_value=RUNNER_VERSION):
                task = asyncio.create_task(
                    workspace.verify(snapshot, ['custom-check'], 5, root / 'verify.log'))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            remove.assert_awaited()
            self.assertEqual(len(volume_calls), 1)
            self.assertEqual({path.name for path in root.iterdir()}, {'snapshot', 'verify.log', iso.VERIFY_MARKER_DIRNAME})
            self.assertFalse(list((root / iso.VERIFY_MARKER_DIRNAME).iterdir()))
            await assert_settled(self)

    async def test_verify_cancellation_reaps_cli_when_remove_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = root / 'snapshot'
            snapshot.mkdir()
            (snapshot / 'a.txt').write_text('hello', encoding='utf-8')
            workspace = self.make_workspace(temp)
            started = asyncio.Event()
            process = HungProcess()

            async def fake_command(name, volume, mode, *args, **kwargs):
                started.set()
                return process

            workspace.command = fake_command
            volume_calls = []

            def fake_docker(*args, **kwargs):
                if args[:2] == ('volume', 'create'):
                    return args[-1]
                self.assertEqual(args[:2], ('volume', 'rm'))
                volume_calls.append(args)
                return ''

            from worker_bridge.python_checks import RUNNER_VERSION
            failing_remove = mock.AsyncMock(
                side_effect=RuntimeError('cannot connect to the docker daemon'))
            with mock.patch.object(iso, 'remove_container', new=failing_remove), \
                    mock.patch.object(iso, 'docker', fake_docker), \
                    mock.patch.object(iso, 'image_verifier_version', return_value=RUNNER_VERSION):
                task = asyncio.create_task(
                    workspace.verify(snapshot, ['custom-check'], 5, root / 'verify.log'))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            self.assertTrue(process.killed)
            self.assertIsNotNone(process.returncode)
            self.assertEqual(len(volume_calls), 1)
            self.assertFalse(list((root / iso.VERIFY_MARKER_DIRNAME).iterdir()))
            await assert_settled(self)


class SeedReapTests(unittest.IsolatedAsyncioTestCase):
    async def test_seed_cancellation_reaps_cli_when_remove_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            workspace.prepare = mock.AsyncMock()
            workspace.require_stopped = mock.AsyncMock()
            process = HungProcess()
            started = asyncio.Event()

            async def fake_command(name, volume, mode, *args, **kwargs):
                started.set()
                return process

            workspace.command = fake_command

            def fake_seed_bundle(trusted_base, bundle):
                Path(bundle).write_bytes(b'bundle')
                return 'rev123'

            failing_remove = mock.AsyncMock(
                side_effect=RuntimeError('cannot connect to the docker daemon'))
            with mock.patch.object(iso, '_seed_bundle', fake_seed_bundle), \
                    mock.patch.object(iso, 'remove_volume', new=mock.AsyncMock()), \
                    mock.patch.object(iso, 'remove_container', new=failing_remove):
                task = asyncio.create_task(workspace.initialize(temp))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            self.assertTrue(process.killed)
            self.assertIsNotNone(process.returncode)
            await assert_settled(self)


if __name__ == '__main__':
    unittest.main()
