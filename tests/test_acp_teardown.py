"""Cache teardown retries the transient Windows module lock, nothing else.

Incident: a subagent completed, then removing its ephemeral cache failed
with ``[WinError 5]`` on Bun's extracted ``cache/tmp/.bun-*.node`` (a
``.dll`` was also left) because job-close termination is asynchronous
relative to the main-process wait.  These tests use a
TemporaryDirectory double whose ``cleanup`` raises a chosen WinError a
fixed number of times, then delegates to the real directory.
"""
import asyncio
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ordo_mentium import acp
from ordo_mentium.acp import OpenCode

REAL_TEMPORARY_DIRECTORY = tempfile.TemporaryDirectory


def locked(winerror):
    error = PermissionError(13, 'Access denied', 'cache/tmp/.bun-locked.node')
    error.winerror = winerror
    return error


class FakeTemporaryDirectory:
    """TemporaryDirectory double: cleanup fails ``failures`` times, then works."""

    def __init__(self, real, failures=0, winerror=5, block_first_call=False):
        self.real = real
        self.name = real.name
        self.failures = failures
        self.winerror = winerror
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        if not block_first_call:
            self.release.set()
        self.block_first_call = block_first_call

    def cleanup(self):
        self.calls += 1
        if self.block_first_call and self.calls == 1:
            self.entered.set()
            if not self.release.wait(2):
                raise AssertionError('test never released the cleanup double')
        if self.calls <= self.failures:
            raise locked(self.winerror)
        self.real.cleanup()

    def remove_leftover(self):
        self.real.cleanup()


class FakeProcess:
    def __init__(self, wait_error=None):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()
        self._wait_error = wait_error

    async def wait(self):
        if self._wait_error is not None:
            raise self._wait_error
        return 0


class FakeJob:
    def __init__(self, process=None, start_error=None):
        self.process = process or FakeProcess()
        self.start_error = start_error

    async def start(self, *args, **kwargs):
        if self.start_error is not None:
            raise self.start_error
        return self.process

    def close(self):
        pass


class ACPTeardownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.candidate = self.base / 'candidate'
        self.candidate.mkdir()
        self.created = []

    def install(self, job, failures=0, winerror=5, block_first_call=False, timeout=1.0):
        """Patch ManagedProcess + TemporaryDirectory for one scenario."""
        created = self.created

        def factory(prefix=None):
            double = FakeTemporaryDirectory(
                REAL_TEMPORARY_DIRECTORY(prefix=prefix), failures, winerror, block_first_call)
            created.append(double)
            return double

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(acp, 'ManagedProcess', lambda: job))
        stack.enter_context(patch.object(acp.tempfile, 'TemporaryDirectory', factory))
        stack.enter_context(patch.object(acp, 'CACHE_CLEANUP_TIMEOUT', timeout))
        stack.enter_context(patch.object(acp, 'CACHE_CLEANUP_RETRY_DELAY', 0.01))

    def subagent(self):
        return OpenCode(self.base / 'profile', self.candidate)

    async def test_transient_windows_locks_retry_cleanup_until_removed(self):
        for winerror in (5, 32, 33):
            with self.subTest(winerror=winerror):
                self.created.clear()
                self.install(FakeJob(), failures=2, winerror=winerror)
                subagent = self.subagent()
                async with subagent:
                    double = self.created[0]
                    tmp = Path(double.name) / 'cache' / 'tmp'
                    (tmp / '.bun-2029821599-3cba9b8dc4fa4e45.node').write_bytes(b'x')
                    (tmp / 'helper.dll').write_bytes(b'x')
                self.assertEqual(double.calls, 3)
                self.assertFalse(Path(double.name).exists())
                self.assertIsNone(subagent._cache_directory)

    async def test_persistent_lock_surfaces_after_bounded_retries(self):
        self.install(FakeJob(), failures=10 ** 9, winerror=5, timeout=0.12)
        with self.assertRaises(PermissionError) as caught:
            async with self.subagent():
                double = self.created[0]
        self.assertEqual(caught.exception.winerror, 5)
        self.assertGreaterEqual(double.calls, 2)
        self.assertTrue(Path(double.name).is_dir(), 'persistent failure must not be suppressed')
        double.remove_leftover()

    async def test_non_transient_permission_error_is_not_retried(self):
        self.install(FakeJob(), failures=10 ** 9, winerror=1314)
        with self.assertRaises(PermissionError):
            async with self.subagent():
                double = self.created[0]
        self.assertEqual(double.calls, 1)
        double.remove_leftover()

    async def test_body_and_teardown_errors_are_preserved_over_cleanup_failure(self):
        # Body error wins over a persistent cleanup failure.
        self.install(FakeJob(), failures=10 ** 9, winerror=5, timeout=0.05)
        with self.assertRaisesRegex(ValueError, 'body failed'):
            async with self.subagent():
                double = self.created[0]
                raise ValueError('body failed')
        self.assertGreaterEqual(double.calls, 1)
        double.remove_leftover()
        # With a clean body, a process-wait failure wins over cleanup.
        self.created.clear()
        self.install(FakeJob(FakeProcess(wait_error=RuntimeError('wait failed'))),
                     failures=10 ** 9, winerror=5, timeout=0.05)
        with self.assertRaisesRegex(RuntimeError, 'wait failed'):
            async with self.subagent():
                double = self.created[0]
        double.remove_leftover()

    async def test_cleanup_error_not_swallowed_inside_unrelated_except(self):
        # __aexit__ on a clean body, called from inside an unrelated
        # except block: a persistent cleanup error must propagate, not
        # be noted onto (and swallowed by) the outer exception.
        self.install(FakeJob(), failures=10 ** 9, winerror=5, timeout=0.05)
        subagent = self.subagent()
        await subagent.__aenter__()
        double = self.created[0]
        with self.assertRaises(PermissionError):
            try:
                raise KeyError('outer')
            except KeyError:
                await subagent.__aexit__(None, None, None)
        double.remove_leftover()

    async def test_start_failure_preserves_error_and_retries_cleanup(self):
        self.install(FakeJob(start_error=RuntimeError('spawn failed')), failures=1, winerror=5)
        with self.assertRaisesRegex(RuntimeError, 'spawn failed'):
            await asyncio.wait_for(self.subagent().__aenter__(), 2)
        double = self.created[0]
        self.assertEqual(double.calls, 2)
        self.assertFalse(Path(double.name).exists())

    async def test_cancellation_drains_in_flight_cleanup(self):
        # With or without a body error already in flight, a cancellation
        # arriving during cleanup must surface (after draining), not be
        # swallowed as a note on the body error.
        for body_error in (None, ValueError('body failed')):
            with self.subTest(body_failed=body_error is not None):
                self.created.clear()
                self.install(FakeJob(), failures=0, winerror=5, block_first_call=True)
                subagent = self.subagent()
                await subagent.__aenter__()
                double = self.created[0]
                exc_type = type(body_error) if body_error is not None else None
                task = asyncio.create_task(subagent.__aexit__(exc_type, body_error, None))
                self.assertTrue(await asyncio.to_thread(double.entered.wait, 2))
                task.cancel()
                double.release.set()  # cleanup may now finish; cancellation must drain it
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                self.assertFalse(Path(double.name).exists(),
                                 'cleanup must complete before cancellation surfaces')


if __name__ == '__main__':
    unittest.main()
