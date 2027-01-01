"""Phase-2 policy/approval regressions: partial patches, monotonic MCP, signed approvals."""
import contextlib
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ordo_mentium import cli as cli_module
from ordo_mentium import host, integration, project as project_module, server
from ordo_mentium.approvals import (LEGACY_PUBLIC_KEY_ENV, LEGACY_PUBLIC_KEY_FILE_ENV,
                                     PUBLIC_KEY_ENV, PUBLIC_KEY_FILE_ENV, PINNED_KEY_FILENAME,
                                     canonical_message, load_pinned_public_key,
                                     require_approval_when_protected, verify_approval)
from ordo_mentium.fixture import git
from ordo_mentium.privacy import (assert_monotonic_policy, load_project_policy, normalize_policy,
                                   patch_policy, policy_relaxations, save_project_policy)

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

ROUTE = 'approved/global'
KEY = 'fixture-key'
FINGERPRINT = hashlib.sha256(KEY.encode()).hexdigest()
STRICT = {'mode': 'strict_zdr', 'allowed_routes': [ROUTE], 'strict_account_confirmed': True,
          'strict_key_fingerprint': FINGERPRINT}
PROJECT = '/tmp/example-project'


def make_keypair():
    private = Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return private, public_raw


def sign(private, project, operation, old, new, expires_at):
    return private.sign(canonical_message(project, operation, old, new, expires_at)).hex()


@unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.private, self.public_raw = make_keypair()
        self.public = self.private.public_key()
        self.old, self.new = normalize_policy(STRICT), normalize_policy({**STRICT, 'mode': 'standard'})
        self.expiry = int(time.time()) + 600

    def test_valid_signature_binds_exact_change(self):
        signature = sign(self.private, PROJECT, 'privacy', self.old, self.new, self.expiry)
        self.assertTrue(verify_approval(PROJECT, 'privacy', self.old, self.new, self.expiry, signature,
                                        public_key=self.public))

    def test_tampered_wrong_project_wrong_operation_and_expired_denied(self):
        signature = sign(self.private, PROJECT, 'privacy', self.old, self.new, self.expiry)
        for kwargs in ({'new': self.old}, {'project_id': '/other'}, {'operation': 'execution'}):
            call = {'project_id': PROJECT, 'operation': 'privacy', 'old': self.old, 'new': self.new}
            call.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                verify_approval(call['project_id'], call['operation'], call['old'], call['new'],
                                self.expiry, signature, public_key=self.public)
        # boolean-shaped approval is not proof
        with self.assertRaises((ValueError, TypeError)):
            verify_approval(PROJECT, 'privacy', self.old, self.new, self.expiry, True,
                            public_key=self.public)
        expired = int(time.time()) - 1
        with self.assertRaisesRegex(ValueError, 'expired'):
            verify_approval(PROJECT, 'privacy', self.old, self.new, expired,
                            sign(self.private, PROJECT, 'privacy', self.old, self.new, expired),
                            public_key=self.public)

    def test_pinned_key_from_env_and_no_key_ordinary_mode(self):
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: self.public_raw.hex()}):
            self.assertIsNotNone(load_pinned_public_key())
            approval = {'expires_at': self.expiry,
                        'signature': sign(self.private, PROJECT, 'privacy', self.old, self.new, self.expiry)}
            self.assertTrue(require_approval_when_protected(PROJECT, 'privacy', self.old, self.new, approval))
            with self.assertRaises(ValueError):
                require_approval_when_protected(PROJECT, 'privacy', self.old, self.new, None)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(load_pinned_public_key())
            self.assertFalse(require_approval_when_protected(PROJECT, 'privacy', self.old, self.new, None))

    def test_durable_pin_survives_missing_env_and_conflict_fails_closed(self):
        _, other_raw = make_keypair()
        with tempfile.TemporaryDirectory() as directory:
            runs = Path(directory) / 'runs'
            with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: self.public_raw.hex()}):
                self.assertIsNotNone(load_pinned_public_key(runs_dir=runs))
                self.assertTrue((runs / PINNED_KEY_FILENAME).is_file())
            # Conflicting replacement key must fail.
            with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: other_raw.hex()}):
                with self.assertRaisesRegex(ValueError, 'differs from the durable'):
                    load_pinned_public_key(runs_dir=runs)
            with mock.patch.dict(os.environ, {}, clear=True):
                # Protected mode does not disappear when env is dropped.
                approval = {'expires_at': self.expiry,
                            'signature': sign(self.private, PROJECT, 'privacy', self.old, self.new, self.expiry)}
                self.assertTrue(require_approval_when_protected(
                    PROJECT, 'privacy', self.old, self.new, approval, runs_dir=runs))
                with self.assertRaises(ValueError):
                    require_approval_when_protected(PROJECT, 'privacy', self.old, self.new, None, runs_dir=runs)
            (runs / PINNED_KEY_FILENAME).write_text('not-hex\n', encoding='utf-8')
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError):  # corrupt pin: fail closed, no fallback
                    load_pinned_public_key(runs_dir=runs)

    def test_previous_key_protects_and_pins_when_no_pin(self):
        # Missing durable pin: a previous key alone must enter protected
        # mode (never ordinary mode) and create the pin.
        _, other_raw = make_keypair()
        with tempfile.TemporaryDirectory() as directory:
            runs = Path(directory) / 'runs'
            approval = {'expires_at': self.expiry,
                        'signature': sign(self.private, PROJECT, 'privacy', self.old, self.new, self.expiry)}
            with mock.patch.dict(os.environ, {LEGACY_PUBLIC_KEY_ENV: self.public_raw.hex()}, clear=True):
                self.assertIsNotNone(load_pinned_public_key(runs_dir=runs))
                self.assertEqual((runs / PINNED_KEY_FILENAME).read_text(encoding='utf-8').strip(),
                                 self.public_raw.hex())
                self.assertTrue(require_approval_when_protected(
                    PROJECT, 'privacy', self.old, self.new, approval, runs_dir=runs))
                with self.assertRaises(ValueError):
                    require_approval_when_protected(PROJECT, 'privacy', self.old, self.new, None,
                                                    runs_dir=runs)
            # The pin created from the previous key survives a missing env var.
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertTrue(require_approval_when_protected(
                    PROJECT, 'privacy', self.old, self.new, approval, runs_dir=runs))
            # A different key under either name conflicts with that pin.
            for env in ({PUBLIC_KEY_ENV: other_raw.hex()}, {LEGACY_PUBLIC_KEY_ENV: other_raw.hex()}):
                with self.subTest(env=next(iter(env))):
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaisesRegex(ValueError, 'differs from the durable'):
                            load_pinned_public_key(runs_dir=runs)

    def test_previous_key_file_protects_and_pins_when_no_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for index, payload in enumerate((f'{self.public_raw.hex()}\n'.encode('utf-8'),
                                             self.public_raw)):
                with self.subTest(payload=index):
                    key_file = base / f'previous-{index}.hex'
                    key_file.write_bytes(payload)
                    runs = base / f'runs-{index}'
                    with mock.patch.dict(os.environ,
                                         {LEGACY_PUBLIC_KEY_FILE_ENV: str(key_file)}, clear=True):
                        self.assertIsNotNone(load_pinned_public_key(runs_dir=runs))
                    self.assertEqual((runs / PINNED_KEY_FILENAME).read_text(encoding='utf-8').strip(),
                                     self.public_raw.hex())

    def test_conflicting_configuration_fails_closed(self):
        _, other_raw = make_keypair()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            other_file = base / 'other.hex'
            other_file.write_text(other_raw.hex(), encoding='utf-8')
            same_file = base / 'same.hex'
            same_file.write_text(self.public_raw.hex(), encoding='utf-8')
            runs = base / 'runs'
            conflicts = [
                {PUBLIC_KEY_ENV: self.public_raw.hex(), LEGACY_PUBLIC_KEY_ENV: other_raw.hex()},
                {PUBLIC_KEY_ENV: self.public_raw.hex(), LEGACY_PUBLIC_KEY_FILE_ENV: str(other_file)},
                {LEGACY_PUBLIC_KEY_ENV: self.public_raw.hex(), PUBLIC_KEY_FILE_ENV: str(other_file)},
                {PUBLIC_KEY_FILE_ENV: str(same_file),
                 LEGACY_PUBLIC_KEY_FILE_ENV: str(other_file)},
            ]
            for env in conflicts:
                with self.subTest(env=sorted(env)):
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaisesRegex(ValueError, 'Conflicting approval public key'):
                            load_pinned_public_key(runs_dir=runs)
                    self.assertFalse((runs / PINNED_KEY_FILENAME).exists())
            # The same key via both names is not a conflict.
            with mock.patch.dict(os.environ,
                                 {PUBLIC_KEY_ENV: self.public_raw.hex(),
                                  LEGACY_PUBLIC_KEY_ENV: self.public_raw.hex(),
                                  LEGACY_PUBLIC_KEY_FILE_ENV: str(same_file)}, clear=True):
                self.assertIsNotNone(load_pinned_public_key(runs_dir=runs))
            self.assertEqual((runs / PINNED_KEY_FILENAME).read_text(encoding='utf-8').strip(),
                             self.public_raw.hex())

    def test_invalid_previous_configuration_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            project = base / 'project'
            project.mkdir()
            inside = project / 'key.hex'
            inside.write_text(self.public_raw.hex(), encoding='utf-8')
            runs = base / 'runs'
            cases = [
                ({LEGACY_PUBLIC_KEY_ENV: 'not-hex'}, {}),
                ({LEGACY_PUBLIC_KEY_FILE_ENV: 'relative/key.hex'}, {}),
                ({LEGACY_PUBLIC_KEY_FILE_ENV: str(inside)}, {'project_root': project}),
                # An invalid previous key is not silently ignored when a valid
                # current key is also present.
                ({PUBLIC_KEY_ENV: self.public_raw.hex(), LEGACY_PUBLIC_KEY_ENV: 'not-hex'}, {}),
            ]
            for env, kwargs in cases:
                with self.subTest(env=sorted(env)):
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaises(ValueError):
                            load_pinned_public_key(runs_dir=runs, **kwargs)
                    self.assertFalse((runs / PINNED_KEY_FILENAME).exists())


class PatchPolicyTests(unittest.TestCase):
    def test_partial_route_patch_preserves_strict_confirmation(self):
        patched = patch_policy(STRICT, {'allowed_routes': [ROUTE]})
        self.assertEqual(patched, normalize_policy(STRICT))
        patched = patch_policy(STRICT, {'mode': 'standard'})
        self.assertTrue(patched['strict_account_confirmed'])
        self.assertEqual(patched['strict_key_fingerprint'], FINGERPRINT)

    def test_explicit_null_and_clear_confirmation_semantics(self):
        self.assertIsNone(patch_policy(STRICT, {'allowed_routes': None})['allowed_routes'])
        with self.assertRaises(ValueError):
            patch_policy(STRICT, {'mode': None})
        cleared = patch_policy(STRICT, {'strict_account_confirmed': False})
        self.assertFalse(cleared['strict_account_confirmed'])
        self.assertIsNone(cleared['strict_key_fingerprint'])

    def test_relaxations_detected_and_tightening_allowed(self):
        standard = normalize_policy()
        self.assertEqual(policy_relaxations(STRICT, patch_policy(STRICT, {'allowed_routes': [ROUTE]})), [])
        self.assertEqual(policy_relaxations(standard, normalize_policy(STRICT)),
                         ['strict_account_confirmed', 'strict_key_fingerprint'])
        for patch in ({'mode': 'standard'}, {'allowed_routes': None},
                      {'allowed_routes': [ROUTE, 'other/global']},
                      {'strict_account_confirmed': False}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                assert_monotonic_policy(STRICT, patch_policy(STRICT, patch))
        tightened = assert_monotonic_policy(standard, patch_policy(standard, {'mode': 'strict_zdr'}))
        self.assertEqual(tightened['mode'], 'strict_zdr')


class ServerPrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.runs = base / 'runs'  # outside the project, like real runtime runs
        self.runs.mkdir()
        save_project_policy(self.runs / 'privacy.json', STRICT)
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server, 'PROJECT_ROOT', self.root),
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server.project, 'claim', lambda owner: contextlib.nullcontext()),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'selected_runs', return_value=[]),
            mock.patch.object(server, 'strict_key', return_value=KEY),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file = self.runs / 'privacy.json'

    async def test_partial_update_preserves_confirmation(self):
        result = await server.subagent_privacy(mock.Mock(), policy={'allowed_routes': [ROUTE]})
        self.assertEqual(result['mode'], 'strict_zdr')
        self.assertTrue(result['strict_account_confirmed'])
        self.assertEqual(load_project_policy(self.file), normalize_policy(STRICT))

    async def test_relaxations_denied_without_changing_stored_policy(self):
        for patch in ({'mode': 'standard'}, {'allowed_routes': None},
                      {'allowed_routes': [ROUTE, 'other/global']},
                      {'strict_account_confirmed': False}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                await server.subagent_privacy(mock.Mock(), policy=patch)
            self.assertEqual(load_project_policy(self.file), normalize_policy(STRICT))

    async def test_self_confirmation_denied(self):
        save_project_policy(self.file, {})
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_privacy(mock.Mock(), policy={'mode': 'strict_zdr',
                                                             'strict_account_confirmed': True})
        self.assertEqual(load_project_policy(self.file), normalize_policy())

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    async def test_signed_approval_allows_exact_relaxation_only(self):
        private, public_raw = make_keypair()
        current = normalize_policy(STRICT)
        candidate = patch_policy(STRICT, {'mode': 'standard'})
        expiry = int(time.time()) + 600
        good = {'expires_at': expiry, 'signature': sign(private, str(self.root), 'privacy',
                                                        current, candidate, expiry)}
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            with self.assertRaises(ValueError):  # signature for a different new state
                await server.subagent_privacy(
                    mock.Mock(), policy={'mode': 'standard'},
                    approval={'expires_at': expiry,
                              'signature': sign(private, str(self.root), 'privacy', current, current, expiry)})
            self.assertEqual(load_project_policy(self.file), current)
            result = await server.subagent_privacy(mock.Mock(), policy={'mode': 'standard'}, approval=good)
            self.assertEqual(result['mode'], 'standard')
            self.assertEqual(load_project_policy(self.file), candidate)


class ServerExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.runs = base / 'runs'
        self.runs.mkdir()
        self.current = {'mode': 'native', 'image': 'img:0'}
        self.saved = {}
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server, 'PROJECT_ROOT', self.root),
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server.project, 'claim', lambda owner: contextlib.nullcontext()),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'selected_runs', return_value=[]),
            mock.patch.object(server, 'load_execution_policy', lambda: dict(self.current)),
            mock.patch.object(server.integration, 'save', lambda file, policy: self.saved.update(policy)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        from ordo_mentium import isolation
        patcher = mock.patch.object(isolation, 'resolve_image', lambda image: image)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_tightening_with_current_image_allowed(self):
        policy = await server.subagent_execution(mock.Mock(), mode='isolated', image='img:0')
        self.assertEqual(policy['mode'], 'isolated')
        self.assertEqual(self.saved['image'], 'img:0')
        self.saved.clear()
        policy = await server.subagent_execution(mock.Mock(), mode='isolated')
        self.assertEqual(self.saved['image'], 'img:0')

    async def test_default_tag_resolving_to_current_id_allowed(self):
        from ordo_mentium import isolation
        resolved = 'sha256:' + 'a' * 64
        self.current = {'mode': 'native', 'image': 'default:tag'}
        patcher = mock.patch.object(isolation, 'resolve_image',
                                    lambda image: resolved if image == 'default:tag' else image)
        patcher.start()
        self.addCleanup(patcher.stop)
        policy = await server.subagent_execution(mock.Mock(), mode='isolated', image='default:tag')
        self.assertEqual(policy['image'], resolved)  # validated ID pinned, not the tag

    async def test_custom_image_on_first_optin_denied_without_approval(self):
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='isolated', image='img:1')
        self.assertEqual(self.saved, {})

    async def test_concurrent_change_across_await_rejected(self):
        from ordo_mentium import isolation

        def resolve(image):
            self.current = {'mode': 'isolated', 'image': 'other:1'}  # concurrent writer
            return image

        patcher = mock.patch.object(isolation, 'resolve_image', resolve)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(ValueError, 'changed during'):
            await server.subagent_execution(mock.Mock(), mode='isolated', image='img:0')
        self.assertEqual(self.saved, {})

    async def test_downgrade_and_image_swap_denied_via_mcp(self):
        self.current = {'mode': 'isolated', 'image': 'img:1',
                        'isolated_resources': {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512}}
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='native')
        with self.assertRaisesRegex(ValueError, 'cannot be weakened via MCP'):
            await server.subagent_execution(mock.Mock(), mode='isolated', image='img:2')
        self.assertEqual(self.saved, {})

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    async def test_signed_approval_allows_exact_downgrade(self):
        private, public_raw = make_keypair()
        self.current = {'mode': 'isolated', 'image': 'img:1'}
        candidate = {'mode': 'native', 'image': 'img:1'}
        expiry = int(time.time()) + 600
        approval = {'expires_at': expiry,
                    'signature': sign(private, str(self.root), 'execution', self.current, candidate, expiry)}
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            policy = await server.subagent_execution(mock.Mock(), mode='native', approval=approval)
            self.assertEqual(policy, candidate)

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    async def test_signed_approval_allows_custom_image_under_project_key(self):
        private, public_raw = make_keypair()
        candidate = {'mode': 'isolated', 'image': 'img:1',
                     'isolated_resources': {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512}}
        expiry = int(time.time()) + 600
        approval = {'expires_at': expiry,
                    'signature': sign(private, 'project-key-abc', 'execution',
                                      dict(self.current), candidate, expiry)}
        wrong_project = {'expires_at': expiry,
                         'signature': sign(private, str(self.root), 'execution',
                                           dict(self.current), candidate, expiry)}
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}), \
                mock.patch.object(server, 'PROJECT_KEY', 'project-key-abc'):
            with self.assertRaises(ValueError):  # path-bound signature is not the canonical key
                await server.subagent_execution(mock.Mock(), mode='isolated', image='img:1',
                                              approval=wrong_project)
            policy = await server.subagent_execution(mock.Mock(), mode='isolated', image='img:1',
                                                   approval=approval)
            self.assertEqual(policy, candidate)


class HumanCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.runs = base / 'runs'  # outside the project, like real runtime runs
        self.runs.mkdir()
        save_project_policy(self.runs / 'privacy.json', STRICT)
        patchers = [mock.patch.object(cli_module, '_project_identity',
                                      return_value=(self.root, 'project-key-abc', self.runs)),
                    mock.patch.object(host, 'strict_key', return_value=KEY)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _args(self, **overrides):
        values = {'policy_command': 'privacy', 'repository': self.root, 'mode': 'standard',
                  'routes': None, 'clear_routes': False, 'confirm_strict': False,
                  'clear_confirmation': False, 'approval_file': None, 'image': None}
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_human_cli_can_relax_in_ordinary_local_mode(self):
        self.assertEqual(cli_module.policy(self._args()), 0)
        stored = load_project_policy(self.runs / 'privacy.json')
        self.assertEqual(stored['mode'], 'standard')
        self.assertTrue(stored['strict_account_confirmed'])  # omitted fields preserved

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_protected_cli_requires_signed_approval(self):
        _, public_raw = make_keypair()
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            with self.assertRaises(ValueError):
                cli_module.policy(self._args())
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy(STRICT))

    def test_cli_acquires_promote_locks_and_active_release(self):
        from ordo_mentium import installation
        calls = []

        def fake_lock(path):
            calls.append(('lock', Path(path).name))
            return contextlib.nullcontext()

        with mock.patch.object(installation, 'SOURCE', False), \
                mock.patch.object(installation, 'require_active_release',
                                  lambda: calls.append(('release',))), \
                mock.patch.object(server, 'lock_file', fake_lock):
            self.assertEqual(cli_module.policy(self._args()), 0)
        self.assertEqual(calls, [('lock', 'setup.lock'), ('release',), ('lock', 'active.lock')])

    @staticmethod
    def _valid_subagent(**overrides):
        return {'status': 'running', 'backend': 'live', 'supervisor': 'owner',
                'usage': [], **overrides}

    def _valid_supervisor(self, **overrides):
        state = {'owner': 'owner', 'checkout': str(self.root), 'branch': 'refs/heads/codex/x',
                 'destination': str(self.root), 'destination_branch': 'refs/heads/main',
                 'base': 'abc', 'head': 'abc', 'pending': None, 'integrated': []}
        return {**state, **overrides}

    def test_cli_refuses_unfinished_work(self):
        subagent = self.runs / 'subagent1'
        subagent.mkdir()
        for record in (self._valid_subagent(),
                       self._valid_subagent(status='needs_attention'),
                       self._valid_subagent(status='succeeded', export_pending=True)):
            (subagent / 'status.json').write_text(json.dumps(record), encoding='utf-8')
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, 'Finish or cancel'):
                cli_module.policy(self._args())
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy(STRICT))

    def test_cli_refuses_malformed_subagent_records(self):
        # Raw-JSON parsing used to proceed past records that parsed but were
        # incomplete/non-object; state_store validation must fail closed.
        subagent = self.runs / 'subagent1'
        subagent.mkdir()
        payloads = ['not json', '', '[]', 'null', '"running"',
                    '{"status": "running"}', '{"status": "succeeded"}',
                    json.dumps(self._valid_subagent(usage='bad')),
                    json.dumps(self._valid_subagent(backend=''))]
        for payload in payloads:
            (subagent / 'status.json').write_text(payload, encoding='utf-8')
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, 'unreadable'):
                cli_module.policy(self._args())
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy(STRICT))

    def test_cli_refuses_corrupt_or_pending_supervisor_records(self):
        pending = {'subagent_id': 'subagent1', 'base': 'abc', 'sha256': 'x', 'status': 'staged'}
        (self.runs / 'supervisor.json').write_text(
            json.dumps(self._valid_supervisor(pending=pending)), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Finish the pending supervisor'):
            cli_module.policy(self._args())
        self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy(STRICT))
        payloads = ['not json', '', '[]', '{}', '{"pending": {"subagent_id": "w1"}}',
                    json.dumps(self._valid_supervisor(owner='')),
                    json.dumps(self._valid_supervisor(integrated=[{'x': 1}]))]
        for payload in payloads:
            (self.runs / 'supervisor.json').write_text(payload, encoding='utf-8')
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, 'unreadable'):
                cli_module.policy(self._args())
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy(STRICT))

    def test_cli_allows_valid_finished_work(self):
        subagent = self.runs / 'subagent1'
        subagent.mkdir()
        (subagent / 'status.json').write_text(
            json.dumps(self._valid_subagent(status='succeeded')), encoding='utf-8')
        (self.runs / 'supervisor.json').write_text(
            json.dumps(self._valid_supervisor()), encoding='utf-8')
        self.assertEqual(cli_module.policy(self._args()), 0)
        self.assertEqual(load_project_policy(self.runs / 'privacy.json')['mode'], 'standard')

    def test_cli_refuses_corrupt_policy_files_without_overwriting(self):
        (self.runs / 'privacy.json').write_text('not json', encoding='utf-8')
        with self.assertRaises(ValueError):
            cli_module.policy(self._args())
        self.assertEqual((self.runs / 'privacy.json').read_text(encoding='utf-8'), 'not json')
        (self.runs / 'privacy.json').unlink()
        save_project_policy(self.runs / 'privacy.json', STRICT)
        (self.runs / 'execution.json').write_text('[]', encoding='utf-8')
        with self.assertRaises(ValueError):
            cli_module.policy(self._args(policy_command='execution', mode='isolated'))
        self.assertEqual((self.runs / 'execution.json').read_text(encoding='utf-8'), '[]')

    def test_cli_execution_pins_validated_image_id(self):
        from ordo_mentium import isolation
        resolved = 'sha256:' + 'b' * 64
        with mock.patch.object(isolation, 'resolve_image', lambda image: resolved):
            result = cli_module.policy(self._args(policy_command='execution', mode='isolated',
                                                  image='custom:tag'))
        self.assertEqual(result, 0)
        stored = json.loads((self.runs / 'execution.json').read_text(encoding='utf-8'))
        # Same persisted shape as MCP subagent_execution: resolved ID plus
        # complete normalized isolated_resources (defaults filled).
        self.assertEqual(stored, {'mode': 'isolated', 'image': resolved,
                                  'isolated_resources': dict(isolation.DEFAULT_RESOURCES)})

    def test_cli_execution_normalizes_existing_partial_resources(self):
        from ordo_mentium import isolation
        (self.runs / 'execution.json').write_text(json.dumps(
            {'mode': 'isolated', 'image': 'img:0', 'isolated_resources': {'cpu': 1}}), encoding='utf-8')
        bad = (self.runs / 'execution.json').read_text(encoding='utf-8')
        (self.runs / 'execution.json').write_text(json.dumps(
            {'mode': 'isolated', 'image': 'img:0', 'isolated_resources': {'cpu': 999}}), encoding='utf-8')
        with mock.patch.object(isolation, 'resolve_image', lambda image: image), \
                self.assertRaises(ValueError):
            cli_module.policy(self._args(policy_command='execution', mode='isolated'))
        (self.runs / 'execution.json').write_text(bad, encoding='utf-8')
        with mock.patch.object(isolation, 'resolve_image', lambda image: image):
            self.assertEqual(cli_module.policy(
                self._args(policy_command='execution', mode='isolated')), 0)
        stored = json.loads((self.runs / 'execution.json').read_text(encoding='utf-8'))
        self.assertEqual(stored['isolated_resources'],
                         {**dict(isolation.DEFAULT_RESOURCES), 'cpu': 1.0})

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_cli_privacy_signed_approval_binds_normalized_candidate(self):
        private, public_raw = make_keypair()
        current = normalize_policy(STRICT)
        candidate = normalize_policy({**STRICT, 'mode': 'standard'})
        expiry = int(time.time()) + 600
        approval_file = self.runs / 'approval.json'

        def write_approval(new):
            approval_file.write_text(json.dumps(
                {'expires_at': expiry,
                 'signature': sign(private, 'project-key-abc', 'privacy', current, new, expiry)}),
                encoding='utf-8')

        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            write_approval(current)  # signature for a different new state
            with self.assertRaises(ValueError):
                cli_module.policy(self._args(approval_file=approval_file))
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), current)
            write_approval(candidate)
            self.assertEqual(cli_module.policy(self._args(approval_file=approval_file)), 0)
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), candidate)

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_cli_execution_signed_approval_binds_mcp_normalized_candidate(self):
        from ordo_mentium import isolation
        private, public_raw = make_keypair()
        current = {'mode': 'native', 'image': isolation.IMAGE}
        candidate = {'mode': 'isolated', 'image': 'img:1',
                     'isolated_resources': dict(isolation.DEFAULT_RESOURCES)}
        expiry = int(time.time()) + 600
        approval_file = self.runs / 'approval.json'

        def write_approval(new):
            approval_file.write_text(json.dumps(
                {'expires_at': expiry,
                 'signature': sign(private, 'project-key-abc', 'execution', current, new, expiry)}),
                encoding='utf-8')

        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}), \
                mock.patch.object(isolation, 'resolve_image', lambda image: image):
            write_approval({'mode': 'isolated', 'image': 'img:1'})  # pre-normalization shape
            with self.assertRaises(ValueError):
                cli_module.policy(self._args(policy_command='execution', mode='isolated',
                                             image='img:1', approval_file=approval_file))
            self.assertFalse((self.runs / 'execution.json').exists())
            write_approval(candidate)
            self.assertEqual(cli_module.policy(
                self._args(policy_command='execution', mode='isolated', image='img:1',
                           approval_file=approval_file)), 0)
            stored = json.loads((self.runs / 'execution.json').read_text(encoding='utf-8'))
            self.assertEqual(stored, candidate)


class PromoteApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve() / 'repo'
        self.repo.mkdir()
        for argv in (['init', '-q'], ['config', 'user.email', 't@example.invalid'],
                     ['config', 'user.name', 'T']):
            git(self.repo, *argv)
        (self.repo / 'a.txt').write_text('a\n', encoding='utf-8')
        git(self.repo, 'add', 'a.txt')
        git(self.repo, 'commit', '-qm', 'init')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        branch = git(self.repo, 'symbolic-ref', 'HEAD')
        self.state = {'owner': 'owner', 'checkout': str(self.repo), 'branch': branch,
                      'destination': str(self.repo), 'destination_branch': branch,
                      'base': self.head, 'head': self.head, 'pending': None,
                      'integrated': [{'commit': self.head}], 'promoted': None}
        self.file = self.repo.parent / 'supervisor.json'

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_protected_promotion_requires_exact_signature(self):
        private, public_raw = make_keypair()
        expiry = int(time.time()) + 600
        approval = {'expires_at': expiry,
                    'signature': sign(private, project_module.identify(self.repo)[1], 'promote',
                                      self.head, self.head, expiry)}
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            with self.assertRaises(ValueError):
                integration.promote(self.file, dict(self.state), self.head, self.head)
            result = integration.promote(self.file, dict(self.state), self.head, self.head,
                                         approval=approval)
            self.assertEqual(result['commit'], self.head)

    def test_ordinary_local_promotion_unchanged(self):
        # Pop only the approval keys; clearing PATH breaks real Git on Windows.
        with mock.patch.dict(os.environ) as env:
            env.pop(PUBLIC_KEY_ENV, None)
            env.pop(PUBLIC_KEY_FILE_ENV, None)
            env.pop(LEGACY_PUBLIC_KEY_ENV, None)
            env.pop(LEGACY_PUBLIC_KEY_FILE_ENV, None)
            result = integration.promote(self.file, dict(self.state), self.head, self.head)
            self.assertEqual(result['commit'], self.head)


class UntrustedLabelTests(unittest.TestCase):
    def test_public_labels_subagent_output_without_breaking_shape(self):
        run = SimpleNamespace(subagent_id='w1', project_run=False, running=False, verifying=False,
                              verification_job=None,
                              state={'status': 'ready_for_review', 'summary': 'subagent said hi'})
        result = server.public(run)
        self.assertTrue(result['untrusted'])
        self.assertEqual(result['trust'], 'untrusted_subagent_output')
        self.assertEqual(result['summary'], 'subagent said hi')
        self.assertEqual(result['status'], 'ready_for_review')


if __name__ == '__main__':
    unittest.main()
