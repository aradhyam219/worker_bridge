"""Opt-in admission for concurrent OpenCode startup.

Disabled unless ``ORDO_MENTIUM_STARTUP_SLOTS`` is ``auto`` or a positive
integer. A slot is held through startup (isolated initialization and
session open) and released exactly once: immediately after the session
opens, before the first prompt, or in a ``finally`` on any earlier
error or cancellation.
"""
import asyncio
import os
import weakref
from contextlib import asynccontextmanager
from pathlib import Path

ENV_VAR = 'ORDO_MENTIUM_STARTUP_SLOTS'
_CPU_MAX = Path('/sys/fs/cgroup/cpu.max')
_gates = weakref.WeakKeyDictionary()


def _cgroup_cpus():
    try:
        parts = _CPU_MAX.read_text(encoding='utf-8').split()
    except (OSError, UnicodeDecodeError):
        return None
    if not parts or parts[0] == 'max':
        return None
    try:
        quota = int(parts[0])
        period = int(parts[1]) if len(parts) > 1 else 100000
    except ValueError:
        return None
    return quota / period if quota > 0 and period > 0 else None


def _auto_slots():
    """One slot per two effective CPUs, floored at one (fail-closed)."""
    candidates = []
    affinity = getattr(os, 'sched_getaffinity', None)
    if affinity is not None:
        try:
            count = len(affinity(0))
        except (OSError, ValueError):
            count = 0
        if count > 0:
            candidates.append(count)
    if os.cpu_count():
        candidates.append(os.cpu_count())
    quota = _cgroup_cpus()
    if quota:
        candidates.append(quota)
    return max(1, int(min(candidates) // 2)) if candidates else 1


def _slots_from_env():
    value = os.environ.get(ENV_VAR)
    if value is None:
        return None
    text = value.strip().lower()
    if text == 'auto':
        return _auto_slots()
    try:
        slots = int(text, 10)
    except ValueError:
        return None
    return slots if slots > 0 else None


@asynccontextmanager
async def admitted_startup(gate, before, make_session):
    """Hold ``gate`` through ``before`` and session open, then release.

    The slot is released as soon as the session has opened, before the
    ``async with`` body issues its first prompt, and from a ``finally``
    on any error or cancellation before that point -- exactly once.
    """
    if gate is None:
        if before is not None:
            await before()
        async with make_session() as subagent:
            yield subagent
        return
    await gate.acquire()
    released = False

    def release_once():
        nonlocal released
        if not released:
            released = True
            gate.release()

    try:
        if before is not None:
            await before()
        async with make_session() as subagent:
            release_once()
            yield subagent
    finally:
        release_once()


def startup_gate():
    """Return the per-loop cached semaphore for the env value, or None."""
    slots = _slots_from_env()
    if slots is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.Semaphore(slots)
    try:
        by_slots = _gates.setdefault(loop, weakref.WeakValueDictionary())
    except TypeError:
        return asyncio.Semaphore(slots)
    gate = by_slots.get(slots)
    if gate is None:
        gate = by_slots[slots] = asyncio.Semaphore(slots)
    return gate
