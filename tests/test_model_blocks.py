"""OpenRouter model-block policy regressions (fail-closed)."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ordo_mentium import cli as cli_module, server
from ordo_mentium.approvals import PUBLIC_KEY_ENV, canonical_message
from ordo_mentium.privacy import (assert_monotonic_policy, load_project_policy, merge_policy,
                                   normalize_policy, patch_policy, policy_relaxations,
                                   provider_policy, save_project_policy)

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

OPENROUTER_MODEL = 'anthropic/claude-sonnet-4.5'
OTHER_MODEL = 'openai/gpt-5-mini'
THIRD_MODEL = 'google/gemini-2.5-pro'
FINGERPRINT = hashlib.sha256(b'fixture-key').hexdigest()
STRICT = {'mode': 'strict_zdr', 'allowed_routes': ['approved/global'],
          'strict_account_confirmed': True, 'strict_key_fingerprint': FINGERPRINT}


class NormalizePolicyTests(unittest.TestCase):
    def test_old_shape_omits_empty_block_field(self):
        self.assertEqual(normalize_policy(), {'mode': 'standard', 'allowed_routes': None,
                                              'strict_account_confirmed': False,
                                              'strict_key_fingerprint': None})
        for policy in ({'blocked_models': []}, {'blocked_models': None}):
            with self.subTest(policy=policy):
                self.assertNotIn('blocked_models', normalize_policy(policy))

    def test_blocked_models_explicit_full_ids_sorted_deduped(self):
        normalized = normalize_policy(
            {'blocked_models': [OTHER_MODEL, OPENROUTER_MODEL, OTHER_MODEL]})
        self.assertEqual(normalized['blocked_models'], [OPENROUTER_MODEL, OTHER_MODEL])
        for models in (['claude-sonnet'], [''], ['/x'], ['x/'], [None], [123], 'a/b',
                       (OPENROUTER_MODEL,), [OPENROUTER_MODEL.upper()]):
            with self.subTest(models=models), self.assertRaises(ValueError):
                normalize_policy({'blocked_models': models})

    def test_unknown_fields_rejected_and_strict_mode_preserved(self):
        for policy in ({'surprise': True}, {'consented_models': [OTHER_MODEL]}):
            with self.subTest(policy=policy), self.assertRaisesRegex(
                    ValueError, 'Unknown privacy policy fields'):
                normalize_policy(policy)
        self.assertEqual(normalize_policy(STRICT)['mode'], 'strict_zdr')

    def test_save_load_roundtrip_preserves_old_and_new_shapes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'privacy.json'
            save_project_policy(path, {})
            self.assertEqual(set(json.loads(path.read_text(encoding='utf-8'))),
                             {'mode', 'allowed_routes', 'strict_account_confirmed',
                              'strict_key_fingerprint'})
            save_project_policy(path, {'blocked_models': [OPENROUTER_MODEL]})
            self.assertEqual(load_project_policy(path)['blocked_models'], [OPENROUTER_MODEL])


class PatchAndRelaxationTests(unittest.TestCase):
    def test_patch_can_add_blocks_but_not_unknown_fields(self):
        patched = patch_policy({}, {'blocked_models': [OPENROUTER_MODEL]})
        self.assertEqual(patched['blocked_models'], [OPENROUTER_MODEL])
        with self.assertRaisesRegex(ValueError, 'Unknown privacy policy fields'):
            patch_policy({}, {'surprise': [OPENROUTER_MODEL]})

    def test_relaxations_cover_block_relaxation_only(self):
        base = normalize_policy({'blocked_models': [OPENROUTER_MODEL, OTHER_MODEL]})
        self.assertIn('blocked_models', policy_relaxations(
            base, normalize_policy({'blocked_models': [OPENROUTER_MODEL]})))
        self.assertIn('blocked_models', policy_relaxations(base, normalize_policy({})))
        # Tightening (adding blocks) is not a relaxation.
        tightened = patch_policy(base, {'blocked_models': [OPENROUTER_MODEL, OTHER_MODEL,
                                                           THIRD_MODEL]})
        self.assertEqual(policy_relaxations(base, tightened), [])
        with self.assertRaisesRegex(ValueError, 'blocked_models'):
            assert_monotonic_policy(base, patch_policy(base, {'blocked_models': []}))


class MergePolicyTests(unittest.TestCase):
    def test_subagent_cannot_remove_blocks_or_weaken_strict_zdr(self):
        project = normalize_policy({'blocked_models': [OPENROUTER_MODEL]})
        for subagent in ({'blocked_models': []}, {'blocked_models': [OTHER_MODEL]}):
            with self.subTest(subagent=subagent), self.assertRaises(ValueError):
                merge_policy(project, subagent)
        with self.assertRaises(ValueError):
            merge_policy(normalize_policy(STRICT), {'mode': 'standard'})

    def test_subagent_may_add_blocks(self):
        project = normalize_policy({'blocked_models': [OPENROUTER_MODEL]})
        merged = merge_policy(project, {'blocked_models': [OPENROUTER_MODEL, OTHER_MODEL]})
        self.assertEqual(merged['blocked_models'], [OPENROUTER_MODEL, OTHER_MODEL])
        self.assertEqual(merge_policy(project, None), project)
        self.assertEqual(merge_policy(project, {}), project)

    def test_saved_subagent_cannot_bypass_new_block(self):
        # Saved before the project blocked OTHER_MODEL: its explicit block list
        # does not cover the new project block, so merging must fail closed.
        saved = normalize_policy({'blocked_models': [OPENROUTER_MODEL]})
        with self.assertRaises(ValueError):
            merge_policy(normalize_policy({'blocked_models': [OTHER_MODEL]}), saved)
        with self.assertRaises(ValueError):
            merge_policy(normalize_policy({'blocked_models': [OPENROUTER_MODEL]}),
                         {'blocked_models': []})


class ProviderPolicyTests(unittest.TestCase):
    def test_provider_policy_keeps_route_allowlist(self):
        with self.assertRaisesRegex(ValueError, 'not approved'):
            provider_policy('other/global', {'allowed_routes': ['approved/global']})
        self.assertEqual(provider_policy('approved/global'),
                         {'only': ['approved/global'], 'allow_fallbacks': False,
                          'require_parameters': True, 'data_collection': 'deny'})

    def test_strict_zdr_requires_confirmed_fingerprint(self):
        fields = provider_policy('approved/global', STRICT)
        self.assertEqual(fields, {'only': ['approved/global'], 'allow_fallbacks': False,
                                  'require_parameters': True, 'data_collection': 'deny',
                                  'zdr': True})
        for policy in ({'mode': 'strict_zdr', 'allowed_routes': ['approved/global'],
                        'strict_account_confirmed': True, 'strict_key_fingerprint': None},
                       {'mode': 'strict_zdr', 'allowed_routes': ['approved/global'],
                        'strict_account_confirmed': False, 'strict_key_fingerprint': None}):
            with self.subTest(policy=policy), self.assertRaisesRegex(
                    ValueError, 'Confirm OpenRouter ZDR-only'):
                provider_policy('approved/global', policy)


@unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
class SignedMcpBlockTests(unittest.IsolatedAsyncioTestCase):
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
            mock.patch.object(server, 'PROJECT_KEY', None),
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'integration_check', None),
            mock.patch.object(server.project, 'claim', lambda owner: contextlib.nullcontext()),
            mock.patch.object(server, 'claim_project_work', lambda owner, *, scope_states=None: None),
            mock.patch.object(server, 'selected_runs', return_value=[]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _approval(self, current, candidate):
        private = Ed25519PrivateKey.generate()
        public_raw = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        expiry = int(time.time()) + 600
        approval = {'expires_at': expiry, 'signature': private.sign(
            canonical_message(str(self.root), 'privacy', current, candidate, expiry)).hex()}
        return approval, public_raw.hex()

    async def test_signed_approval_cannot_add_unknown_field_via_mcp(self):
        current = normalize_policy()
        approval, public_hex = self._approval(current, current)
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_hex}):
            with self.assertRaisesRegex(ValueError, 'Unknown privacy policy fields'):
                await server.subagent_privacy(
                    mock.Mock(), policy={'surprise': [OPENROUTER_MODEL]}, approval=approval)
        self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy())

    async def test_signed_approval_can_remove_blocks_via_mcp(self):
        save_project_policy(self.runs / 'privacy.json',
                            {'blocked_models': [OPENROUTER_MODEL]})
        current = load_project_policy(self.runs / 'privacy.json')
        candidate = normalize_policy({})
        approval, public_hex = self._approval(current, candidate)
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_hex}):
            result = await server.subagent_privacy(
                mock.Mock(), policy={'blocked_models': []}, approval=approval)
        self.assertNotIn('blocked_models', result)
        self.assertNotIn('blocked_models', load_project_policy(self.runs / 'privacy.json'))

    async def test_unsigned_mcp_cannot_remove_blocks(self):
        save_project_policy(self.runs / 'privacy.json',
                            {'blocked_models': [OPENROUTER_MODEL]})
        with self.assertRaisesRegex(ValueError, 'blocked_models'):
            await server.subagent_privacy(mock.Mock(), policy={'blocked_models': []})
        self.assertEqual(load_project_policy(self.runs / 'privacy.json')['blocked_models'],
                         [OPENROUTER_MODEL])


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
                  'blocked_models': None, 'clear_blocked_models': False}
        values.update(overrides)
        return SimpleNamespace(**values)

    def _run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = cli_module.policy(args)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_blocked_models_set_and_clear(self):
        result, stdout, _ = self._run_cli(
            self._args(blocked_models=f'{OTHER_MODEL}, {OPENROUTER_MODEL}'))
        self.assertEqual(result, 0)
        expected = [OPENROUTER_MODEL, OTHER_MODEL]
        self.assertEqual(load_project_policy(self.runs / 'privacy.json')['blocked_models'], expected)
        self.assertEqual(json.loads(stdout)['blocked_models'], expected)
        result, _, _ = self._run_cli(self._args(clear_blocked_models=True))
        self.assertEqual(result, 0)
        self.assertNotIn('blocked_models', load_project_policy(self.runs / 'privacy.json'))

    def test_conflicting_and_empty_flags_fail_closed_without_disk_change(self):
        for overrides in ({'blocked_models': OPENROUTER_MODEL, 'clear_blocked_models': True},
                          {'blocked_models': ' , '}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                with contextlib.redirect_stderr(io.StringIO()):
                    cli_module.policy(self._args(**overrides))
            self.assertEqual(load_project_policy(self.runs / 'privacy.json'), normalize_policy())

    def test_unknown_field_on_disk_fails_closed_without_alteration(self):
        path = self.runs / 'privacy.json'
        path.write_text(json.dumps({'mode': 'standard', 'surprise': True}), encoding='utf-8')
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with contextlib.redirect_stderr(io.StringIO()):
                cli_module.policy(self._args(blocked_models=OPENROUTER_MODEL))
        self.assertEqual(path.read_bytes(), before)

    def test_old_arg_objects_without_block_fields_still_work(self):
        args = SimpleNamespace(policy_command='privacy', repository=self.root, mode='standard',
                               routes=None, clear_routes=False, confirm_strict=False,
                               clear_confirmation=False, approval_file=None, image=None)
        result, stdout, _ = self._run_cli(args)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(stdout)['mode'], 'standard')
        self.assertEqual(set(json.loads(stdout)),
                         {'mode', 'allowed_routes', 'strict_account_confirmed'})

    def test_routes_and_blocked_models_together(self):
        result, _, _ = self._run_cli(self._args(
            routes='approved/global', blocked_models=OPENROUTER_MODEL))
        self.assertEqual(result, 0)
        stored = load_project_policy(self.runs / 'privacy.json')
        self.assertEqual(stored['allowed_routes'], ['approved/global'])
        self.assertEqual(stored['blocked_models'], [OPENROUTER_MODEL])
        self.assertEqual(provider_policy('approved/global', stored)['only'], ['approved/global'])

    def test_argparse_wires_block_flags(self):
        captured = {}
        argv = ['ordo-mentium', 'policy', 'privacy', str(self.root),
                '--blocked-models', OPENROUTER_MODEL]
        with mock.patch.object(cli_module, 'policy',
                               side_effect=lambda args: captured.update(vars(args)) or 0), \
                mock.patch.object(sys, 'argv', argv):
            self.assertEqual(cli_module.main(), 0)
        self.assertEqual(captured['blocked_models'], OPENROUTER_MODEL)
        self.assertFalse(captured['clear_blocked_models'])

    @unittest.skipUnless(HAVE_CRYPTO, 'cryptography not installed')
    def test_protected_cli_requires_approval_for_block_change(self):
        private = Ed25519PrivateKey.generate()
        public_raw = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        with mock.patch.dict(os.environ, {PUBLIC_KEY_ENV: public_raw.hex()}):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(ValueError):
                    cli_module.policy(self._args(blocked_models=OPENROUTER_MODEL))
        self.assertNotIn('blocked_models', load_project_policy(self.runs / 'privacy.json'))


if __name__ == '__main__':
    unittest.main()
