"""Helpers for running blocking work off the event loop without abandoning it."""
import asyncio


async def drain_to_thread(function, /, *args, **kwargs):
    """Await a thread task to completion even when the caller is cancelled.

    Cancellation is remembered and re-raised only after the thread has
    finished, so a started mutation is never abandoned mid-write. The
    thread result, or its exception when not cancelled, is returned or
    raised in the usual way.
    """
    task = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancelled = error
            continue
    if cancelled is not None:
        raise cancelled
    return task.result()


class AsyncGate:
    """An asyncio lock bound lazily to the currently running loop.

    Used to serialize conflicting dispatch mutations for one process
    without blocking the loop and without a blanket global lock. The
    lock is recreated when a new loop is running, which keeps unit
    tests that use a fresh loop per case working.
    """

    def __init__(self):
        self._lock = None
        self._loop = None

    def _current(self):
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._loop = loop
        return self._lock

    async def __aenter__(self):
        await self._current().acquire()
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        lock = self._lock
        if lock is None or not lock.locked():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if self._loop is loop:
            lock.release()
        return False
