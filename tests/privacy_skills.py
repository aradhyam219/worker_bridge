"""Unpaid route-policy, broker and portable skill snapshot regressions."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from ordo_mentium import live_gateway as gateway
from ordo_mentium.privacy import (assert_route_privacy, load_project_policy, merge_policy,
                                   normalize_policy, provider_policy, save_project_policy)
from ordo_mentium.provider import ScriptedProvider
from ordo_mentium.skills import resolve_skill_guidance


MODEL = 'example/subagent'
ROUTE = 'approved/global'
FIXTURE_KEY = 'fixture-key'
STRICT = {'mode': 'strict_zdr', 'allowed_routes': [ROUTE], 'strict_account_confirmed': True,
          'strict_key_fingerprint': hashlib.sha256(FIXTURE_KEY.encode()).hexdigest()}
ENDPOINT = {'model_id': MODEL, 'tag': ROUTE, 'supported_parameters': ['tools'], 'context_length': 160_000,
            'max_completion_tokens': 24_000, 'safety_retention': False}


class SkillTests(unittest.TestCase):
    def test_explicit_files_sorted_snapshots_and_inline_compatibility(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            a = root / 'alpha' / 'SKILL.md'
            a.parent.mkdir()
            a.write_text('Original alpha guidance.', encoding='utf-8')
            b = root / 'beta' / 'SKILL.md'
            b.parent.mkdir()
            b.write_text('Beta guidance.', encoding='utf-8')
            inline = [{'name': 'Adapted', 'instructions': 'Translated guidance.'}]
            skills, manifest = resolve_skill_guidance(inline, [str(b), str(a)], roots=[root])
            self.assertEqual(list(skills), ['Adapted', 'alpha', 'beta'])
            self.assertEqual(manifest[1]['sha256'], hashlib.sha256(skills['alpha'].encode()).hexdigest())
            self.assertEqual(manifest[1]['source'], str(a))
            a.write_text('Revised alpha guidance.', encoding='utf-8')
            new_skills, new_manifest = resolve_skill_guidance(inline, [str(a), str(b)], roots=[root])
            self.assertEqual(skills['alpha'], 'Original alpha guidance.')
            self.assertNotEqual(new_manifest[1]['sha256'], manifest[1]['sha256'])
            self.assertEqual(new_skills['alpha'], 'Revised alpha guidance.')
            with self.assertRaisesRegex(ValueError, 'unique'):
                resolve_skill_guidance([{'name': 'ALPHA', 'instructions': 'Duplicate'}],
                                       [str(a)], roots=[root])

    def test_paths_are_explicit_and_confined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            approved = root / 'approved'
            approved.mkdir()
            outside = root / 'SKILL.md'
            outside.write_text('Outside scope.', encoding='utf-8')
            other = approved / 'other.md'
            other.write_text('Different file.', encoding='utf-8')
            for candidate in (outside, other, Path('SKILL.md'), approved / '..' / 'SKILL.md'):
                with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                    resolve_skill_guidance([], [str(candidate)], roots=[approved])
            # Creating symlinks can require Windows Developer Mode; where available
            # the actual link and its resolved target must both be denied.
            link = approved / 'SKILL.md'
            try:
                link.symlink_to(outside)
            except OSError:
                return
            with self.assertRaises(ValueError):
                resolve_skill_guidance([], [str(link)], roots=[approved])


class PrivacyTests(unittest.TestCase):
    def test_standard_denies_collection_and_pins(self):
        self.assertEqual(provider_policy(ROUTE),
                         {'only': [ROUTE], 'allow_fallbacks': False, 'require_parameters': True,
                          'data_collection': 'deny'})
        self.assertNotIn('zdr', provider_policy(ROUTE, {'mode': 'standard'}))

    def test_project_and_subagent_policy_cannot_weaken(self):
        self.assertEqual(merge_policy(STRICT, None), normalize_policy(STRICT))
        with self.assertRaisesRegex(ValueError, 'weaken'):
            merge_policy(STRICT, {'mode': 'standard'})
        with self.assertRaisesRegex(ValueError, 'broaden'):
            merge_policy(STRICT, {'allowed_routes': None})
        with self.assertRaisesRegex(ValueError, 'Confirm'):
            merge_policy({}, STRICT)
        with self.assertRaisesRegex(ValueError, 'approved'):
            provider_policy('other', STRICT)
        with self.assertRaisesRegex(ValueError, 'Confirm'):
            provider_policy(ROUTE, {'mode': 'strict_zdr', 'strict_account_confirmed': True})
        with tempfile.TemporaryDirectory() as directory:
            policy_path = Path(directory) / 'privacy.json'
            self.assertEqual(load_project_policy(policy_path), normalize_policy())
            save_project_policy(policy_path, STRICT)
            self.assertEqual(load_project_policy(policy_path), normalize_policy(STRICT))

    def test_strict_catalog_excludes_safety_and_unknown(self):
        self.assertTrue(assert_route_privacy(MODEL, ROUTE, STRICT, [ENDPOINT])['zdr'])
        for rows in ([], [{**ENDPOINT, 'safety_retention': True}],
                     [{key: value for key, value in ENDPOINT.items() if key != 'safety_retention'}],
                     [ENDPOINT, {**ENDPOINT, 'safety_retention': True}],
                     [{**ENDPOINT, 'model_id': 'other/model'}]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, 'not listed'):
                assert_route_privacy(MODEL, ROUTE, STRICT, rows)

    def test_gateway_pins_privacy_and_records_no_raw_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / 'usage.json'
            with ScriptedProvider(lambda _: {'role': 'assistant', 'content': 'Done'}, cost=.001) as fake:
                original = fake.server.RequestHandlerClass

                class Handler(original):
                    def do_GET(self):
                        if self.path in ('/key', '/endpoints/zdr'):
                            data = [ENDPOINT] if self.path.endswith('/zdr') else {
                                'limit': None, 'limit_reset': None, 'limit_remaining': None, 'usage': 0,
                            }
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(json.dumps({'data': data}).encode())
                        else:
                            super().do_GET()

                fake.server.RequestHandlerClass = Handler
                with patch.object(gateway, 'ORIGIN', fake.url.removesuffix('/v1')), \
                        patch.object(gateway, 'pilot_key', return_value=FIXTURE_KEY):
                    with gateway.LiveGateway(evidence, MODEL, ROUTE, 'high', privacy=STRICT) as broker:
                        for i in range(2):
                            payload = {'model': MODEL, 'messages': [{'role': 'user', 'content': 'private marker'}],
                                       'provider': {'only': ['other'], 'allow_fallbacks': True,
                                                    'data_collection': 'allow', 'zdr': False},
                                       'preset': 'another-route', 'web_search_options': {'search_context_size': 'high'}}
                            if i:
                                payload['messages'].append({'role': 'user', 'content': 'follow up'})
                            request = urllib.request.Request(broker.url + '/chat/completions',
                                                             json.dumps(payload).encode(),
                                                             {'Authorization': 'Bearer ' + broker.token,
                                                              'Content-Type': 'application/json'})
                            with urllib.request.urlopen(request, timeout=5) as response:
                                self.assertEqual(response.status, 200)
                                response.read()
                        request = urllib.request.Request(
                            broker.url + '/chat/completions',
                            json.dumps({'model': MODEL, 'tools': [{'type': 'web_search'}]}).encode(),
                            {'Authorization': 'Bearer ' + broker.token, 'Content-Type': 'application/json'},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as raised:
                            urllib.request.urlopen(request, timeout=5)
                        self.assertEqual(raised.exception.code, 400)
                        raised.exception.close()
                    self.assertEqual(len(fake.requests), 2)
                    for body in fake.requests:
                        self.assertEqual(body['provider'], provider_policy(ROUTE, STRICT))
                        self.assertNotIn('preset', body)
                        self.assertNotIn('web_search_options', body)
                    rows = json.loads(evidence.read_text())
                    self.assertEqual(rows[0]['privacy'], normalize_policy(STRICT))
                    self.assertTrue(rows[1]['prompt_diagnostics']['tools_unchanged'])
                    self.assertEqual(rows[1]['prompt_diagnostics']['shared_prefix_messages_lower_bound'], 1)
                    self.assertNotIn('private marker', evidence.read_text())
                    with patch.object(gateway, 'pilot_key', return_value='rotated-key'), \
                            self.assertRaisesRegex(ValueError, 'credential changed'):
                        gateway.LiveGateway(evidence, MODEL, ROUTE, 'high', privacy=STRICT)

    def test_catalog_summary_and_route_rejection(self):
        rows = [ENDPOINT, {**ENDPOINT, 'tag': 'other'}, {**ENDPOINT, 'tag': 'safety'}]
        with patch.object(gateway, 'catalog', return_value=[
                ENDPOINT, {**ENDPOINT, 'tag': 'safety', 'safety_retention': True}]):
            results = gateway.route_privacy(MODEL, rows, {**STRICT, 'allowed_routes': None})
        self.assertEqual([row['privacy_eligible'] for row in results], [True, False, False])
        self.assertEqual([row['zdr_eligible'] for row in results], [True, False, True])
        with patch.object(gateway, 'catalog', side_effect=OSError('offline')):
            results = gateway.route_privacy(MODEL, rows, STRICT)
        self.assertIsNone(results[0]['strict_zdr_eligible'])
        self.assertFalse(results[0]['privacy_eligible'])


if __name__ == '__main__':
    unittest.main()
