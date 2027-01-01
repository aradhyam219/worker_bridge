"""v1.2.7 upgrade: approved_image legacy rejection + legacy scratch cleanup.

Minimal behaviour tests: rejection uses only approved_image's existing
inspect (one image inspect, exact legacy label/entrypoint, migration
error, no re-pin), and cleanup reclaims legacy-prefix scratch only under
its own exact three labels with the same lease/owner/exclusion checks.
"""
import json
import os
import tempfile
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, patch

import ordo_mentium.isolation as iso


PINNED = 'sha256:' + 'a' * 64
LEGACY_ENTRYPOINT = ['python', '-B', '/opt/worker-bridge/guest.py']
CURRENT_ENTRYPOINT = ['python', '-B', '/opt/ordo-mentium/guest.py']


def inspect_payload(labels=None, entrypoint=None):
    return json.dumps([{
        'Id': PINNED, 'Os': 'linux', 'Architecture': 'amd64',
        'Config': {'Labels': labels or {}, 'Entrypoint': entrypoint or []}}])


def context_payload():
    host = ('npipe:////./pipe/docker_engine' if os.name == 'nt'
            else 'unix:///var/run/docker.sock')
    return json.dumps([{'Endpoints': {'docker': {'Host': host}}}])


class ApprovedImageLegacyTests(unittest.TestCase):

    def approved(self, payload):
        calls = []

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('context', 'inspect'):
                return context_payload()
            if args[:2] == ('image', 'inspect'):
                return payload
            raise AssertionError(args)

        with patch.object(iso, 'docker', fake), patch.dict(os.environ):
            os.environ.pop('DOCKER_HOST', None)
            os.environ.pop('DOCKER_CONTEXT', None)
            return iso.approved_image(PINNED), calls

    def assert_migration_error(self, payload):
        calls = []

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('context', 'inspect'):
                return context_payload()
            if args[:2] == ('image', 'inspect'):
                return payload
            raise AssertionError(args)

        with patch.object(iso, 'docker', fake), patch.dict(os.environ):
            os.environ.pop('DOCKER_HOST', None)
            os.environ.pop('DOCKER_CONTEXT', None)
            with self.assertRaises(ValueError) as raised:
                iso.approved_image(PINNED)
        message = str(raised.exception)
        self.assertIn('v1.2.7', message)
        self.assertIn('rebuild', message)
        self.assertIn('fresh', message)
        self.assertNotIn('worker-bridge', message.casefold())
        # The rejection reuses approved_image's single existing inspect.
        self.assertEqual(
            sum(call[:2] == ('image', 'inspect') for call in calls), 1)

    def test_legacy_verifier_label_rejected(self):
        self.assert_migration_error(inspect_payload(
            labels={'worker-bridge-verifier': '1'},
            entrypoint=CURRENT_ENTRYPOINT))

    def test_exact_legacy_entrypoint_rejected(self):
        self.assert_migration_error(inspect_payload(
            labels={'ordo-mentium-verifier': '3'},
            entrypoint=LEGACY_ENTRYPOINT))

    def test_near_miss_entrypoint_not_rejected(self):
        result, _calls = self.approved(inspect_payload(
            labels={'ordo-mentium-verifier': '3'},
            entrypoint=LEGACY_ENTRYPOINT + ['--extra']))
        self.assertEqual(result, PINNED)

    def test_current_image_approved(self):
        result, calls = self.approved(inspect_payload(
            labels={'ordo-mentium-verifier': '3'},
            entrypoint=CURRENT_ENTRYPOINT))
        self.assertEqual(result, PINNED)
        self.assertEqual(
            sum(call[:2] == ('image', 'inspect') for call in calls), 1)


class PinnedLegacyLifecycleTests(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def legacy_docker(self):
        calls = []
        payload = inspect_payload(labels={'worker-bridge-verifier': '1'},
                                  entrypoint=CURRENT_ENTRYPOINT)

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('context', 'inspect'):
                return context_payload()
            if args[:2] == ('image', 'inspect'):
                return payload
            raise AssertionError(args)

        return fake, calls

    async def test_prepare_refusal_preserves_pin(self):
        workspace = iso.IsolatedWorkspace(self.root, image=PINNED)
        fake, calls = self.legacy_docker()
        with patch.object(iso, 'docker', fake), patch.dict(os.environ):
            os.environ.pop('DOCKER_HOST', None)
            os.environ.pop('DOCKER_CONTEXT', None)
            with self.assertRaisesRegex(ValueError, 'v1.2.7'):
                await workspace.prepare()
        self.assertEqual(workspace.image, PINNED)
        self.assertEqual(
            sum(call[:2] == ('image', 'inspect') for call in calls), 1)

    async def test_initialize_refused_before_volume_removal(self):
        workspace = iso.IsolatedWorkspace(self.root, image=PINNED)
        workspace.command = AsyncMock()
        fake, calls = self.legacy_docker()
        with patch.object(iso, 'docker', fake), patch.dict(os.environ):
            os.environ.pop('DOCKER_HOST', None)
            os.environ.pop('DOCKER_CONTEXT', None)
            with self.assertRaisesRegex(ValueError, 'v1.2.7'):
                await workspace.initialize(self.root)
        self.assertEqual(workspace.command.await_count, 0)
        self.assertFalse(any(call[0] == 'volume' for call in calls))


class LegacyScratchCleanupTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.owner = 'a' * 32

    def legacy_volume(self):
        return 'worker-bridge-verify-' + 'b' * 32

    def new_volume(self):
        return f'ordo-mentium-verify-{1:032x}'

    def legacy_labels(self, volume, owner=None):
        return {iso.LEGACY_VERIFY_LABEL_OWNER: self.owner if owner is None else owner,
                iso.LEGACY_VERIFY_LABEL_KIND: iso.VERIFY_VOLUME_KIND,
                iso.LEGACY_VERIFY_LABEL_ID: volume.rsplit('-', 1)[-1]}

    def new_labels(self, volume):
        return {iso.VERIFY_LABEL_OWNER: self.owner,
                iso.VERIFY_LABEL_KIND: iso.VERIFY_VOLUME_KIND,
                iso.VERIFY_LABEL_ID: iso._verify_volume_id(volume)}

    def legacy_marker(self, volume):
        marker_dir = self.root / iso.VERIFY_MARKER_DIRNAME
        marker_dir.mkdir(parents=True, exist_ok=True)
        path = marker_dir / volume
        path.write_text(
            f'owner={self.owner}\nvolume={volume}\ncontainer={volume}-run\n',
            encoding='utf-8')
        return path

    def dead_new_marker(self, volume):
        marker = iso._VerifyMarker.create(self.root, self.owner, volume)
        marker.finish(remove_file=False)
        return self.root / iso.VERIFY_MARKER_DIRNAME / volume

    def make_fake(self, labels):
        calls = []

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('volume', 'inspect'):
                return json.dumps([{'Name': args[2], 'Labels': labels(args[2])}])
            if args[:2] == ('ps', '-a'):
                return ''
            if args[:2] == ('volume', 'rm'):
                return ''
            raise AssertionError(args)

        return fake, calls

    def cleanup(self, fake, excluded=()):
        with patch.object(iso, 'docker', fake):
            return iso._cleanup_abandoned_verify_volumes_sync(
                self.root, self.owner, excluded)

    def test_exact_legacy_labels_and_dead_lease_reclaimed(self):
        path = self.legacy_marker(self.legacy_volume())
        fake, calls = self.make_fake(self.legacy_labels)
        self.assertEqual(self.cleanup(fake), 1)
        self.assertFalse(path.exists())
        self.assertEqual([call[2] for call in calls if call[:2] == ('volume', 'rm')],
                         [self.legacy_volume()])

    def test_legacy_name_with_new_labels_not_reclaimed(self):
        path = self.legacy_marker(self.legacy_volume())
        fake, calls = self.make_fake(
            lambda name: self.new_labels(self.new_volume()))
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    def test_new_name_with_legacy_labels_not_reclaimed(self):
        path = self.dead_new_marker(self.new_volume())
        fake, calls = self.make_fake(self.legacy_labels)
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('ps', '-a') for call in calls))
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    def test_legacy_wrong_owner_not_reclaimed(self):
        path = self.legacy_marker(self.legacy_volume())
        fake, calls = self.make_fake(
            lambda name: self.legacy_labels(name, owner='b' * 32))
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    def test_legacy_live_lease_not_reclaimed(self):
        path = self.legacy_marker(self.legacy_volume())

        def fake(*args, timeout=60):
            raise AssertionError(args)

        handle = path.open('r+')
        try:
            iso._file_lock(handle)
            self.assertEqual(self.cleanup(fake), 0)
        finally:
            with suppress(Exception):
                handle.close()
        self.assertTrue(path.exists())

    def test_excluded_and_persistent_legacy_names_untouched(self):
        legacy = self.legacy_marker(self.legacy_volume())
        persistent_name = f'worker-bridge-{self.owner}-workspace'
        persistent = self.legacy_marker(persistent_name)

        def fake(*args, timeout=60):
            raise AssertionError(args)

        self.assertEqual(self.cleanup(fake, excluded=(self.legacy_volume(),)), 0)
        self.assertTrue(legacy.exists())
        self.assertTrue(persistent.exists())

    def test_label_exactness_no_mixed_schemes(self):
        self.assertEqual(
            (iso.LEGACY_VERIFY_LABEL_OWNER, iso.LEGACY_VERIFY_LABEL_KIND,
             iso.LEGACY_VERIFY_LABEL_ID),
            ('worker-bridge.owner', 'worker-bridge.kind', 'worker-bridge.verify-id'))
        legacy = self.legacy_volume()
        self.assertTrue(iso._verify_labels_ok(
            legacy, self.legacy_labels(legacy), self.owner))
        self.assertFalse(iso._verify_labels_ok(
            legacy, {**self.legacy_labels(legacy), 'extra': 'x'}, self.owner))
        self.assertFalse(iso._verify_labels_ok(
            legacy, self.legacy_labels(legacy), self.owner,
            excluded=(legacy,)))
        self.assertFalse(iso._verify_labels_ok(
            self.new_volume(), self.legacy_labels(self.new_volume()), self.owner))

    def test_marker_create_remains_new_prefix_only(self):
        with self.assertRaisesRegex(ValueError, 'Invalid ephemeral'):
            iso._VerifyMarker.create(self.root, self.owner, self.legacy_volume())

    def test_new_scratch_still_reclaimed(self):
        path = self.dead_new_marker(self.new_volume())
        fake, _calls = self.make_fake(self.new_labels)
        self.assertEqual(self.cleanup(fake), 1)
        self.assertFalse(path.exists())


if __name__ == '__main__':
    unittest.main()
