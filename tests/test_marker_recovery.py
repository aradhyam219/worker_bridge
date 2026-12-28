"""Focused offline regressions for Docker verifier marker cleanup.

Both regressions are exercised deterministically with a fake Docker:
marker creation must hold its lock before any valid fields are visible,
and repeated cleanup passes must rotate past a blocked oldest scan window
instead of rescanning only that window forever.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import worker_bridge.isolation as isolation


class FakeDocker:
    """Records calls; ``missing``/``foreign``/``busy`` drive inspect/ps."""

    def __init__(self, busy=(), foreign=(), missing=()):
        self.busy = set(busy)
        self.foreign = set(foreign)
        self.missing = set(missing)
        self.calls = []

    def __call__(self, *args, timeout=60):
        self.calls.append(args)
        if args[:2] == ('volume', 'inspect'):
            name = args[2]
            if name in self.missing:
                raise subprocess.CalledProcessError(1, ['docker'], stderr=b'no such volume')
            owner = 'b' * 32 if name in self.foreign else 'a' * 32
            labels = {isolation.VERIFY_LABEL_OWNER: owner,
                      isolation.VERIFY_LABEL_KIND: isolation.VERIFY_VOLUME_KIND,
                      isolation.VERIFY_LABEL_ID: isolation._verify_volume_id(name)}
            return json.dumps([{'Name': name, 'Labels': labels}])
        if args[:2] == ('volume', 'rm'):
            return ''
        if args[:2] == ('ps', '-a'):
            volume = args[args.index('--filter') + 1].removeprefix('volume=')
            return f'{volume}-run\n' if volume in self.busy else ''
        raise AssertionError(args)

    def clear(self):
        self.calls.clear()

    def inspected(self):
        return [call[2] for call in self.calls if call[:2] == ('volume', 'inspect')]

    def removed(self):
        return [call[2] for call in self.calls if call[:2] == ('volume', 'rm')]


class VerifyMarkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.owner = 'a' * 32
        self.live_markers = []
        self.addCleanup(self._finish_live_markers)

    def _finish_live_markers(self):
        for marker in self.live_markers:
            marker.finish(remove_file=False)

    def volume_name(self, number):
        return f'worker-bridge-verify-{number:032x}'

    def marker_path(self, volume):
        return self.root / isolation.VERIFY_MARKER_DIRNAME / volume

    def dead_marker(self, number):
        volume = self.volume_name(number)
        marker = isolation._VerifyMarker.create(self.root, self.owner, volume)
        marker.finish(remove_file=False)
        path = self.marker_path(volume)
        # Deterministic oldest-first order regardless of clock resolution.
        stamp = 1_700_000_000 + number * 60
        os.utime(path, (stamp, stamp))
        return path

    def cleanup(self, fake):
        with patch.object(isolation, 'docker', fake):
            return isolation._cleanup_abandoned_verify_volumes_sync(self.root, self.owner)

    def snapshot(self, path):
        return path.read_text(encoding='utf-8'), path.stat().st_mtime_ns

    def live_snapshot(self, marker):
        # A second handle cannot read the locked first byte on Windows;
        # read through the handle that owns the lock instead.
        marker.handle.seek(0)
        content = marker.handle.read()
        marker.handle.seek(0)
        return content, marker.path.stat().st_mtime_ns

    def test_create_locks_before_publishing_fields(self):
        volume = self.volume_name(1)
        path = self.marker_path(volume)
        fake = FakeDocker(missing={volume})
        real_lock = isolation._file_lock
        observed = []
        interleaved = []
        state = {'in_cleanup': False, 'done': False}

        def locking(stream):
            if state['in_cleanup'] or state['done']:
                return real_lock(stream)
            state['done'] = True
            # Pause exactly where the old code reached its lock attempt:
            # fields had already been flushed, but no lock was held yet.
            stream.seek(0)
            observed.append(stream.read())
            stream.seek(0)
            state['in_cleanup'] = True
            try:
                # A concurrent cleanup at this instant must not be able to
                # treat the live, not-yet-created volume as missing.
                interleaved.append(self.cleanup(fake))
            finally:
                state['in_cleanup'] = False
            return real_lock(stream)

        with patch.object(isolation, '_file_lock', locking):
            marker = isolation._VerifyMarker.create(self.root, self.owner, volume)
        try:
            self.assertEqual(observed, [''])  # nothing valid published pre-lock
            self.assertEqual(interleaved, [0])
            self.assertEqual(fake.calls, [])
            self.assertTrue(path.exists())
            marker.handle.seek(0)
            self.assertEqual(marker.handle.read(),
                             f'owner={self.owner}\nvolume={volume}\ncontainer={volume}-run\n')
            marker.handle.seek(0)
            # The now-live locked marker still cannot be reclaimed, even
            # though the (not yet created) volume inspects as missing.
            self.assertEqual(self.cleanup(fake), 0)
            self.assertEqual(fake.calls, [])
            self.assertTrue(path.exists())
        finally:
            marker.finish(remove_file=False)
        # Once the owner is gone, the same missing volume reclaims normally.
        self.assertEqual(self.cleanup(fake), 1)
        self.assertEqual(fake.inspected(), [volume])
        self.assertFalse(path.exists())

    def test_blocked_oldest_window_does_not_starve_later_volumes(self):
        scan = isolation.VERIFY_CLEANUP_SCAN_LIMIT
        limit = isolation.VERIFY_CLEANUP_LIMIT
        busy = {self.volume_name(n) for n in range(1, 9)}
        foreign = {self.volume_name(n) for n in range(9, scan + 1)}
        paths = {n: self.dead_marker(n) for n in range(1, 23)}
        before = {n: self.snapshot(paths[n]) for n in range(1, scan + 1)}
        fake = FakeDocker(busy=busy, foreign=foreign)

        # Pass 1 is unchanged: only the oldest scan window is examined.
        self.assertEqual(self.cleanup(fake), 0)
        self.assertEqual(fake.inspected(), [self.volume_name(n) for n in range(1, scan + 1)])
        self.assertEqual(fake.removed(), [])
        self.assertTrue(all(path.exists() for path in paths.values()))
        fake.clear()

        # Pass 2 rotates to the later abandoned volumes and stops at the
        # per-pass removal bound.
        self.assertEqual(self.cleanup(fake), limit)
        self.assertEqual(fake.inspected(),
                         [self.volume_name(n) for n in range(scan + 1, scan + 1 + limit)])
        self.assertEqual(fake.removed(), fake.inspected())
        for n in range(scan + 1, scan + 1 + limit):
            self.assertFalse(paths[n].exists())
        self.assertTrue(paths[scan + 1 + limit].exists())
        fake.clear()

        # Pass 3 resumes after the last examined candidate (now removed),
        # removes the remaining later volumes, then wraps within its scan
        # bound; blocked/foreign markers are never written or touched.
        self.assertEqual(self.cleanup(fake), 2)
        expected = [self.volume_name(n)
                    for n in range(scan + 1 + limit, scan + 7)]
        expected += [self.volume_name(n) for n in range(1, scan - 1)]
        self.assertEqual(fake.inspected(), expected)
        self.assertEqual(fake.removed(), expected[:2])
        for n in range(1, scan + 1):
            self.assertEqual(self.snapshot(paths[n]), before[n])

    def test_rotation_wraps_to_oldest_when_blocked_window_clears(self):
        scan = isolation.VERIFY_CLEANUP_SCAN_LIMIT
        limit = isolation.VERIFY_CLEANUP_LIMIT
        busy = {self.volume_name(n) for n in range(1, scan + 1)}
        paths = {n: self.dead_marker(n) for n in range(1, scan + 3)}
        fake = FakeDocker(busy=busy)

        self.assertEqual(self.cleanup(fake), 0)
        self.assertEqual(fake.inspected(), [self.volume_name(n) for n in range(1, scan + 1)])
        fake.clear()

        self.assertEqual(self.cleanup(fake), 2)
        self.assertEqual(fake.inspected(),
                         [self.volume_name(n) for n in (scan + 1, scan + 2)]
                         + [self.volume_name(n) for n in range(1, scan - 1)])
        fake.clear()

        fake.busy.clear()
        self.assertEqual(self.cleanup(fake), limit)
        self.assertEqual(fake.inspected(),
                         [self.volume_name(n) for n in (scan - 1, scan, 1, 2)])
        self.assertEqual(fake.removed(), fake.inspected())
        for n in (scan - 1, scan, 1, 2):
            self.assertFalse(paths[n].exists())
        self.assertTrue(all(paths[n].exists() for n in range(3, scan - 1)))

    def test_live_oldest_window_is_skipped_without_being_touched(self):
        scan = isolation.VERIFY_CLEANUP_SCAN_LIMIT
        paths = {}
        for n in range(1, scan + 1):
            volume = self.volume_name(n)
            marker = isolation._VerifyMarker.create(self.root, self.owner, volume)
            self.live_markers.append(marker)
            path = self.marker_path(volume)
            stamp = 1_700_000_000 + n * 60
            os.utime(path, (stamp, stamp))
            paths[n] = path
        paths[scan + 1] = self.dead_marker(scan + 1)
        paths[scan + 2] = self.dead_marker(scan + 2)
        before = {n: self.live_snapshot(self.live_markers[n - 1]) for n in range(1, scan + 1)}
        fake = FakeDocker()

        # Live owners fail the lock proof before any Docker call is made.
        self.assertEqual(self.cleanup(fake), 0)
        self.assertEqual(fake.calls, [])
        # The next pass still reaches the dead volumes behind them, and
        # rotation writes nothing to the live markers.
        self.assertEqual(self.cleanup(fake), 2)
        self.assertEqual(fake.removed(),
                         [self.volume_name(scan + 1), self.volume_name(scan + 2)])
        self.assertFalse(paths[scan + 1].exists())
        self.assertFalse(paths[scan + 2].exists())
        for n in range(1, scan + 1):
            self.assertEqual(self.live_snapshot(self.live_markers[n - 1]), before[n])


if __name__ == '__main__':
    unittest.main()
