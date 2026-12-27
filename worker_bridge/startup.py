"""Opt-in admission for concurrent OpenCode startup.

Disabled unless ``WORKER_BRIDGE_STARTUP_SLOTS`` is ``auto`` or a positive
integer.  The gate is a lightweight per-event-loop semaphore: a slot is
held through startup (isolated initialization and session open) and
released exactly once, before the first prompt, on success, error, or
cancellation.  No polling, threads, or daemons are involved.
"""
import asyncio
import math
import os
import weakref
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

ENV_VAR = 'WORKER_BRIDGE_STARTUP_SLOTS'
_CGROUP_CPU_MAX = Path('/sys/fs/cgroup') / 'cpu.max'
_PROBE = object()

__all__ = [
    'ENV_VAR',
    'StartupGate',
    'StartupToken',
    'admitted_startup',
    'auto_slots',
    'effective_cpus',
    'parse_cpu_max',
    'parse_slots',
    'slots_from_env',
    'startup_gate',
]


def parse_cpu_max(text):
    """Parse cgroup v2 ``cpu.max`` content into CPUs, or None if unlimited/unusable."""
    if not text:
        return None
    parts = str(text).split()
    if not parts or parts[0] == 'max':
        return None
    try:
        quota = int(parts[0])
        period = int(parts[1]) if len(parts) > 1 else 100000
    except ValueError:
        return None
    if quota < 0 or period <= 0:
        return None
    return quota / period


def _read_cgroup_cpus(path=_CGROUP_CPU_MAX):
    try:
        return parse_cpu_max(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError):
        return None


def _affinity_cpus():
    getaffinity = getattr(os, 'sched_getaffinity', None)
    if getaffinity is None:
        return None
    try:
        return len(getaffinity(0))
    except (OSError, ValueError):
        return None


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def effective_cpus(affinity=_PROBE, cpu_count=_PROBE, quota_cpus=_PROBE, *, cpu_max_text=None):
    """Minimum of the probed CPU sources (explicit None ignores a source)."""
    candidates = []
    if affinity is _PROBE:
        value = _positive(_affinity_cpus())
    else:
        value = _positive(affinity)
    if value is not None:
        candidates.append(value)
    if cpu_count is _PROBE:
        value = _positive(os.cpu_count())
    else:
        value = _positive(cpu_count)
    if value is not None:
        candidates.append(value)
    if cpu_max_text is not None:
        value = _positive(parse_cpu_max(cpu_max_text))
    elif quota_cpus is _PROBE:
        value = _positive(_read_cgroup_cpus())
    else:
        value = _positive(quota_cpus)
    if value is not None:
        candidates.append(value)
    return min(candidates) if candidates else None


def auto_slots(**hints):
    """One slot per two effective CPUs, floored at one (fail-closed)."""
    effective = effective_cpus(**hints)
    if effective is None:
        return 1
    return max(1, int(effective // 2))


def parse_slots(value, **auto_hints):
    """Return the slot count for an env value, or None when admission is off."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text == 'auto':
        return auto_slots(**auto_hints)
    try:
        slots = int(text, 10)
    except ValueError:
        return None
    return slots if slots > 0 else None


def slots_from_env(env=None, **auto_hints):
    source = os.environ if env is None else env
    try:
        value = source.get(ENV_VAR)
    except AttributeError:
        return None
    return parse_slots(value, **auto_hints)


class StartupToken:
    """Idempotent handle releasing one startup slot."""

    __slots__ = ('_gate', '_released')

    def __init__(self, gate):
        self._gate = gate
        self._released = False

    @property
    def released(self):
        return self._released

    def release(self):
        if not self._released:
            self._released = True
            self._gate._release_slot()


class StartupGate:
    """FIFO asyncio semaphore bound to the loop that uses it."""

    def __init__(self, slots):
        if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
            raise ValueError('Startup slots must be a positive integer')
        self.slots = slots
        self._available = slots
        self._waiters = deque()

    @property
    def available(self):
        return self._available

    @property
    def waiting(self):
        return len(self._waiters)

    def _release_slot(self):
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        if self._available < self.slots:
            self._available += 1

    async def acquire(self):
        if self._available > 0 and not self._waiters:
            self._available -= 1
            return StartupToken(self)
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except BaseException:
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            # Granted (result set) but cancelled before resuming: pass the
            # slot on instead of leaking it.
            if waiter.done() and not waiter.cancelled():
                self._release_slot()
            raise
        return StartupToken(self)

    @asynccontextmanager
    async def hold(self):
        token = await self.acquire()
        try:
            yield token
        finally:
            token.release()


@asynccontextmanager
async def admitted_startup(gate, before, make_session):
    """Hold a slot through ``before`` and session entry; release before the body.

    ``before`` (e.g. isolated initialization) and ``make_session`` entry run
    under the slot.  The slot is released as soon as the session has opened,
    before the ``async with`` body issues its first prompt, and in a
    ``finally`` on any error or cancellation before that point.
    """
    token = await gate.acquire() if gate is not None else None
    try:
        if before is not None:
            await before()
        async with make_session() as worker:
            if token is not None:
                token.release()
            yield worker
    finally:
        if token is not None:
            token.release()


_gates = weakref.WeakKeyDictionary()


def startup_gate(**auto_hints):
    """Return the cached gate for this loop and env value, or None if disabled."""
    slots = slots_from_env(**auto_hints)
    if slots is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return StartupGate(slots)
    try:
        by_slots = _gates.setdefault(loop, {})
    except TypeError:
        return StartupGate(slots)
    gate = by_slots.get(slots)
    if gate is None:
        gate = StartupGate(slots)
        by_slots[slots] = gate
    return gate
