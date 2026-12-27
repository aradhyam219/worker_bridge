"""Zen consent / model-block policy regressions (fail-closed, default deny Zen)."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from worker_bridge import cli as cli_module, server
from worker_bridge.approvals import PUBLIC_KEY_ENV, canonical_message
from worker_bridge.privacy import (assert_monotonic_policy, load_project_policy, merge_policy,
                                   normalize_policy, patch_policy, policy_relaxations,
                                   provider_policy, save_project_policy)

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

ZEN_MODELS = ('opencode/big-pickle', 'opencode/deepseek-v4.1-flash-free',
              'opencode/muse-spark-1.3-contributor-free')
BIG_PICKLE, DEEPSEEK, MUSE = ZEN_MODELS
OPENROUTER_MODEL = 'anthropic/claude-sonnet-4.5'
FINGERPRINT = hashlib.sha256(b'fixture-key').hexdigest()
STRICT = {'mode': 'strict_zdr', 'allowed_routes': ['approved/global'],
          'strict_account_confirmed': True, 'strict_key_fingerprint': FINGERPRINT}


@contextlib.contextmanager
def fake_zen(models=ZEN_MODELS):
    """Scoped stand-in for the separately added worker_bridge.zen module."""
    module = types.ModuleType('worker_bridge.zen')
    module.MODELS = models
    with mock.patch.dict(sys.modules, {'worker_bridge.zen': module}):
        yield module


class NormalizePolicyTests(unittest.TestCase):
    def test_old_shape_omits_empty_new_fields(self):
        self.assertEqual(normalize_policy(), {'mode': 'standard', 'allowed_routes': None,
                                              'strict_account_confirmed': False,
                                              'strict_key_fingerprint': None})
        for policy in ({'zen_models': []}, {'blocked_models': []},
                       {'zen_models': None, 'blocked_models': None}):
            with self.subTest(policy=policy):
                normalized = normalize_policy(policy)
                self.assertNotIn('zen_models', normalized)
                self.assertNotIn('blocked_models', normalized)

    def test_empty_and_blocked_do_not_need_zen_module(self):
        # Missing zen module (None entry) must not affect non-Zen policies.
        with mock.patch.dict(sys.modules, {'worker_bridge.zen': None}):
            self.assertNotIn('zen_models', normalize_policy({'zen_models': []}))
            self.assertEqual(normalize_policy({'blocked_models': [OPENROUTER_MODEL]})['blocked_models'],
                             [OPENROUTER_MODEL])

    def test_nonempty_zen_fails_closed_without_zen_module(self):
        with mock.patch.dict(sys.modules, {'worker_bridge.zen': None}):
            with self.assertRaisesRegex(ValueError, 'cannot be verified'):
                normalize_policy({'zen_models': [BIG_PICKLE]})

    def test_zen_models_explicit_sorted_deduped(self):
        with fake_zen():
            normalized = normalize_policy(
                {'zen_models': [MUSE, BIG_PICKLE, MUSE]})
        self.assertEqual(normalized['zen_models'], [BIG_PICKLE, MUSE])

    def test_zen_models_reject_unlisted_and_malformed(self):
        with fake_zen():
            for models in (['opencode/other-free'], ['big-pickle'], ['/big-pickle'],
                           ['opencode/'], [''], [BIG_PICKLE.upper()], [None], [123],
                           'opencode/big-pickle', (BIG_PICKLE,)):
                with self.subTest(models=models), self.assertRaises(ValueError):
                    normalize_policy({'zen_models': models})

    def test_zen_models_must_be_in_zen_module_models(self):
        with fake_zen(models=(BIG_PICKLE,)):
            self.assertEqual(normalize_policy({'zen_models': [BIG_PICKLE]})['zen_models'],
                             [BIG_PICKLE])
            with self.assertRaises(ValueError):
                normalize_policy({'zen_models': [DEEPSEEK]})

    def test_blocked_models_explicit_full_ids_sorted_deduped(self):
        normalized = normalize_policy(
            {'blocked_models': [OPENROUTER_MODEL, BIG_PICKLE, OPENROUTER_MODEL]})
        self.assertEqual(normalized['blocked_models'], [OPENROUTER_MODEL, BIG_PICKLE])
        for models in (['claude-sonnet'], [''], ['/x'], ['x/'], [None], 'a/b'):
            with self.subTest(models=models), self.assertRaises(ValueError):
                normalize_policy({'blocked_models': models})

    def test_unknown_fields_still_rejected_and_modes_preserved(self):
        with self.assertRaises(ValueError):
            normalize_policy({'surprise': True})
        self.assertEqual(normalize_policy(STRICT)['mode'], 'strict_zdr')

    def test_save_load_roundtrip_preserves_old_and_new_shapes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'privacy.json'
            save_project_policy(path, {})
            self.assertEqual(set(json.loads(path.read_text(encoding='utf-8'))),
                             {'mode', 'allowed_routes', 'strict_account_confirmed',
                              'strict_key_fingerprint'})
            with fake_zen():
                save_project_policy(path, {'zen_models': [BIG_PICKLE],
                                           'blocked_models': [OPENROUTER_MODEL]})
                loaded = load_project_policy(path)
            self.assertEqual(loaded['zen_models'], [BIG_PICKLE])
            self.assertEqual(loaded['blocked_models'], [OPENROUTER_MODEL])


class PatchAndRelaxationTests(unittest.TestCase):
    def test_patch_policy_never_adds_zen_consent(self):
        with fake_zen():
            with self.assertRaisesRegex(ValueError, 'cannot be added via MCP'):
                patch_policy({}, {'zen_models': [BIG_PICKLE]})
            current = normalize_policy({'zen_models': [BIG_PICKLE]})
            with self.assertRaisesRegex(ValueError, 'cannot be added via MCP'):
                patch_policy(current, {'zen_models': [BIG_PICKLE, DEEPSEEK]})
            # Re-stating / narrowing / revoking consent is not adding it.
            self.assertEqual(patch_policy(current, {'zen_models': [BIG_PICKLE]}), current)
            self.assertNotIn('zen_models', patch_policy(current, {'zen_models': []}))
            self.assertNotIn('zen_models', patch_policy(current, {'zen_models': None}))

    def test_relaxations_cover_zen_broadening_and_block_relaxation(self):
        with fake_zen():
            base = normalize_policy({'zen_models': [BIG_PICKLE],
                                     'blocked_models': [OPENROUTER_MODEL, BIG_PICKLE]})
            self.assertIn('zen_models', policy_relaxations(base, normalize_policy(
                {'zen_models': [BIG_PICKLE, DEEPSEEK]})))
            self.assertIn('blocked_models', policy_relaxations(base, normalize_policy(
                {'blocked_models': [OPENROUTER_MODEL]})))
            self.assertIn('blocked_models', policy_relaxations(base, normalize_policy({})))
            # Tightening (revoke Zen, add blocks) is not a relaxation.
            tightened = patch_policy(base, {'zen_models': [],
                                            'blocked_models': [OPENROUTER_MODEL, BIG_PICKLE,
                                                               DEEPSEEK]})
            self.assertEqual(policy_relaxations(base, tightened), [])
            with self.assertRaisesRegex(ValueError, 'blocked_models'):
                assert_monotonic_policy(base, patch_policy(base, {'blocked_models': []}))

    def test_patch_can_add_blocks_but_not_unknown_fields(self):
        patched = patch_policy({}, {'blocked_models': [OPENROUTER_MODEL]})
        self.assertEqual(patched['blocked_models'], [OPENROUTER_MODEL])
        with self.assertRaises(ValueError):
            patch_policy({}, {'zen_model': [BIG_PICKLE]})


class MergePolicyTests(unittest.TestCase):
    def test_worker_cannot_broaden_zen_or_remove_blocks(self):
        with fake_zen():
            project = normalize_policy({'zen_models': [BIG_PICKLE],
                                        'blocked_models': [OPENROUTER_MODEL]})
            for worker in ({'zen_models': [BIG_PICKLE, DEEPSEEK]},
                           {'blocked_models': []},
                           {'blocked_models': [DEEPSEEK]}):
                with self.subTest(worker=worker), self.assertRaises(ValueError):
                    merge_policy(project, worker)
            # No project Zen consent: a worker cannot invent any.
            with self.assertRaises(ValueError):
                merge_policy(normalize_policy(), {'zen_models': [BIG_PICKLE]})

    def test_worker_may_narrow_zen_and_add_blocks(self):
        with fake_zen():
            project = normalize_policy({'zen_models': [BIG_PICKLE, DEEPSEEK],
                                        'blocked_models': [OPENROUTER_MODEL]})
            merged = merge_policy(project, {'zen_models': [BIG_PICKLE],
                                            'blocked_models': [OPENROUTER_MODEL, DEEPSEEK]})
            self.assertEqual(merged['zen_models'], [BIG_PICKLE])
            self.assertEqual(merged['blocked_models'], [OPENROUTER_MODEL, DEEPSEEK])
            self.assertEqual(merge_policy(project, None), project)
            self.assertEqual(merge_policy(project, {}), project)

    def test_saved_worker_cannot_bypass_revocation_or_new_block(self):
        with fake_zen():
            saved = normalize_policy({'zen_models': [BIG_PICKLE]})
            # Project revokes Zen consent after the worker was saved.
            with self.assertRaises(ValueError):
                merge_policy(normalize_policy(), saved)
            # Project blocks the saved worker's model after it was saved.
            with self.assertRaises(ValueError):
                merge_policy(normalize_policy({'blocked_models': [BIG_PICKLE]}), saved)
            with self.assertRaises(ValueError):
                merge_policy(normalize_policy({'blocked_models': [OPENROUTER_MODEL]}),
                             normalize_policy({'blocked_models': [BIG_PICKLE]}))


class ProviderPolicyTests(unittest.TestCase):
    def test_provider_policy_keeps_route_allowlist(self):
        with self.assertRaisesRegex(ValueError, 'not approved'):
            provider_policy('opencode-zen', {'allowed_routes': ['approved/global']})
        self.assertEqual(provider_policy('approved/global')['data_collection'], 'deny')
        with fake_zen():
            policy = {'allowed_routes': ['opencode-zen'], 'zen_models': [BIG_PICKLE]}
            self.assertEqual(provider_policy('opencode-zen', policy),
                             {'only': ['opencode-zen'], 'allow_fallbacks': False,
                              'require_parameters': True, 'data_collection': 'deny'})


@unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
class SignedMcpZenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.runs = base / 'runs'
        self.runs.mkdir()
        save_project_policy(self.runs / 'privacy.json', {})
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server, 'PROJECT_ROOT', self.root),
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server.project, 'claim', lambda owner: contextlib.nullcontext()),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'selected_runs', return_value=[]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_signed_approval_cannot_grant_zen_via_mcp(self):
        private = Ed25519PrivateKey.generate()
        public_raw = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        with fake_zen():
            current = normalize_policy()
            candidate = normalize_policy({'zen_models': [BIG_PICKLE]})
            expiry = int(time.time()) + 600
            approval = {'expires_at': expiry, 'signature': private.sign(
                canonical_message(str(self.root), 'privacy', current, candidate, expiry)).hex()}
            with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
                with self.assertRaisesRegex(ValueError, 'cannot be added via MCP'):
                    await server.worker_privacy(
                        mock.Mock(), policy={'zen_models': [BIG_PICKLE]}, approval=approval)
        self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy())


class HumanCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.runs = base / 'runs'
        self.runs.mkdir()
        save_project_policy(self.runs / 'privacy.json', {})
        patcher = mock.patch.object(cli_module, '_project_identity',
                                    return_value=(self.root, 'project-key-abc', self.runs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _args(self, **overrides):
        values = {'policy_command': 'privacy', 'repository': self.root, 'mode': None,
                  'routes': None, 'clear_routes': False, 'confirm_strict': False,
                  'clear_confirmation': False, 'approval_file': None, 'image': None,
                  'zen_models': None, 'accept_zen_retention': False, 'disable_zen': False,
                  'blocked_models': None, 'clear_blocked_models': False}
        values.update(overrides)
        return SimpleNamespace(**values)

    def _run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = cli_module.policy(args)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_zen_models_require_accept_retention(self):
        with fake_zen():
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(ValueError, 'requires --accept-zen-retention'):
                    cli_module.policy(self._args(zen_models=BIG_PICKLE))
        self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy())

    def test_zen_consent_warns_and_saves(self):
        with fake_zen():
            result, stdout, stderr = self._run_cli(self._args(
                zen_models=f'{MUSE}, {BIG_PICKLE}', accept_zen_retention=True))
        self.assertEqual(result, 0)
        self.assertIn('Free · Third-party availability · Data retention may apply', stderr)
        with fake_zen():
            stored = load_project_policy(self.runs / 'privacy.json')
        self.assertEqual(stored['zen_models'], [BIG_PICKLE, MUSE])
        self.assertEqual(json.loads(stdout)['zen_models'], [BIG_PICKLE, MUSE])

    def test_disable_zen_revokes_consent(self):
        with fake_zen():
            self._run_cli(self._args(zen_models=BIG_PICKLE, accept_zen_retention=True))
            result, _, _ = self._run_cli(self._args(disable_zen=True))
            self.assertEqual(result, 0)
            self.assertNotIn('zen_models', load_project_policy(self.runs / 'privacy.json'))

    def test_blocked_models_set_and_clear(self):
        result, _, _ = self._run_cli(self._args(blocked_models=f'{OPENROUTER_MODEL}, {BIG_PICKLE}'))
        self.assertEqual(result, 0)
        self.assertEqual(load_project_policy(self.runs / 'privacy.json')['blocked_models'],
                         [OPENROUTER_MODEL, BIG_PICKLE])
        result, _, _ = self._run_cli(self._args(clear_blocked_models=True))
        self.assertEqual(result, 0)
        self.assertNotIn('blocked_models', load_project_policy(self.runs / 'privacy.json'))

    def test_conflicting_and_accept_only_flags_fail_closed(self):
        for overrides in ({'zen_models': BIG_PICKLE, 'accept_zen_retention': True,
                           'disable_zen': True},
                          {'accept_zen_retention': True},
                          {'blocked_models': OPENROUTER_MODEL, 'clear_blocked_models': True},
                          {'zen_models': ' , ', 'accept_zen_retention': True}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                with contextlib.redirect_stderr(io.StringIO()):
                    cli_module.policy(self._args(**overrides))
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy())

    def test_old_arg_objects_without_zen_fields_still_work(self):
        args = SimpleNamespace(policy_command='privacy', repository=self.root, mode='standard',
                               routes=None, clear_routes=False, confirm_strict=False,
                               clear_confirmation=False, approval_file=None, image=None)
        result, stdout, _ = self._run_cli(args)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(stdout)['mode'], 'standard')

    def test_routes_opencode_zen_free_only_still_supported(self):
        with fake_zen():
            result, _, _ = self._run_cli(self._args(
                routes='opencode-zen', zen_models=BIG_PICKLE, accept_zen_retention=True))
            self.assertEqual(result, 0)
            stored = load_project_policy(self.runs / 'privacy.json')
        self.assertEqual(stored['allowed_routes'], ['opencode-zen'])
        with fake_zen():
            fields = provider_policy('opencode-zen', stored)
        self.assertEqual(fields['only'], ['opencode-zen'])

    def test_argparse_wires_zen_and_block_flags(self):
        captured = {}
        argv = ['worker-bridge', 'policy', 'privacy', str(self.root),
                '--zen-models', BIG_PICKLE, '--accept-zen-retention',
                '--blocked-models', OPENROUTER_MODEL]
        with mock.patch.object(cli_module, 'policy',
                               side_effect=lambda args: captured.update(vars(args)) or 0), \
                mock.patch.object(sys, 'argv', argv):
            self.assertEqual(cli_module.main(), 0)
        self.assertEqual(captured['zen_models'], BIG_PICKLE)
        self.assertTrue(captured['accept_zen_retention'])
        self.assertFalse(captured['disable_zen'])
        self.assertEqual(captured['blocked_models'], OPENROUTER_MODEL)
        self.assertFalse(captured['clear_blocked_models'])

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_protected_cli_requires_approval_for_zen_consent(self):
        from worker_bridge.approvals import PUBLIC_KEY_ENV
        private = Ed25519PrivateKey.generate()
        public_raw = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}), fake_zen():
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(ValueError):
                    cli_module.policy(self._args(zen_models=BIG_PICKLE,
                                                 accept_zen_retention=True))
        self.assertNotIn('zen_models', load_project_policy(self.runs / 'privacy.json'))


if __name__ == '__main__':
    unittest.main()
