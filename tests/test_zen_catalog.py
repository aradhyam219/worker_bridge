"""Compact fail-closed tests for worker_bridge.zen (real catalog fixture)."""
import copy
import io
import json
import math
import tomllib
import unittest
import urllib.error
import urllib.request
from unittest import mock

from worker_bridge import zen
from worker_bridge.privacy import normalize_policy


BIG, DEEPSEEK, MUSE = zen.MODELS

# Exact public DeepSeek catalog document (descriptive metadata included).
REAL_TOML = """
schema = 2
base_model = "deepseek/deepseek-v4.1-flash-1214"
family = "deepseek-flash-free"
name = "DeepSeek V4.1 Flash 1214 Free"
[capabilities]
tools = { supported = true, choice = ["auto", "none", "required", "tool"] }
reasoning = { supported = true, toggle = true, effort = ["low", "high", "max"] }
structured_output = true
system_updates = true
[limit]
context = 200_000
output = 32_000
[api.chat-completions]
base_url = "https://opencode.ai/inference/openai/v1"
compatibility = { reasoning_field = "reasoning_content" }
[cost.text.input]
price = 0
cache = { read = 0 }
[cost.text.output]
price = 0
"""


class FakeOpener:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def serve(toml_text):
    return FakeOpener(io.BytesIO(toml_text.encode()))


def good_policy(**kw):
    return {'mode': 'standard', 'allowed_routes': None, 'zen_models': list(zen.MODELS),
            'blocked_models': [], **kw}


class SelectionTests(unittest.TestCase):
    def select(self, model=BIG, route=zen.ROUTE, policy=None):
        with mock.patch.object(zen, 'normalize_policy',
                               return_value=good_policy() if policy is None else policy):
            return zen.validate_selection(model, route, {})

    def test_constants_and_exact_pairs(self):
        self.assertEqual(zen.ROUTE, 'opencode-zen')
        self.assertEqual(zen.BASE_URL, 'https://opencode.ai/inference/openai/v1')
        for model in zen.MODELS:
            self.select(model)

    def test_rejections(self):
        cases = [
            ('big-pickle', zen.ROUTE, None), (BIG, 'meta', None),
            (BIG, zen.ROUTE, good_policy(mode='strict_zdr')),
            (BIG, zen.ROUTE, good_policy(zen_models=[])),
            (BIG, zen.ROUTE, good_policy(zen_models=['big-pickle'])),
            (BIG, zen.ROUTE, good_policy(allowed_routes=['meta'])),
            (BIG, zen.ROUTE, good_policy(blocked_models=[BIG])),
        ]
        for model, route, policy in cases:
            with self.subTest(model=model, route=route, policy=policy):
                with self.assertRaises(ValueError):
                    self.select(model, route, policy)
        self.select(policy=good_policy(allowed_routes=[zen.ROUTE]))
        with self.assertRaises(ValueError):  # real policy lacks zen_models yet
            zen.validate_selection(BIG, zen.ROUTE, normalize_policy())


class CatalogTests(unittest.TestCase):
    def test_real_fixture_limits_and_request(self):
        for model in (BIG, DEEPSEEK):
            with self.subTest(model=model):
                opener = serve(REAL_TOML)
                self.assertEqual(zen.endpoint_limits(model, opener),
                                 {'context': 200000, 'prompt': 200000,
                                  'completion': 32000})
                request, timeout = opener.calls[0]
                self.assertTrue(request.full_url.endswith(
                    '/models/%s.toml' % model.split('/')[1]))
                self.assertEqual((timeout, request.data), (10, None))
                self.assertNotIn('Authorization', request.headers)

    def test_no_caching_and_default_no_redirect_opener(self):
        opener = FakeOpener(io.BytesIO(REAL_TOML.encode()), io.BytesIO(REAL_TOML.encode()))
        zen.endpoint_limits(BIG, opener)
        zen.endpoint_limits(BIG, opener)
        self.assertEqual(len(opener.calls), 2)
        built = []
        fake = serve(REAL_TOML)
        with mock.patch.object(zen.urllib.request, 'build_opener',
                               lambda *h: built.append(h) or fake):
            zen.endpoint_limits(BIG)
        self.assertIsInstance(built[0][0], zen.NoRedirect)
        self.assertIsNone(zen.NoRedirect().redirect_request(None, None, 302, '', {}, ''))

    def test_fetch_failures_and_bad_inputs(self):
        for error in (urllib.error.URLError('down'), OSError('boom'),
                      urllib.error.HTTPError('u', 302, '', {}, None)):
            with self.assertRaises(ValueError):
                zen.endpoint_limits(BIG, FakeOpener(error))
        with self.assertRaises(ValueError):
            zen.endpoint_limits(BIG, serve('schema = [\n'))
        with self.assertRaises(ValueError):
            zen.endpoint_limits(BIG, serve('#' * 65537))
        opener = serve(REAL_TOML)
        with self.assertRaises(ValueError):
            zen.endpoint_limits('big-pickle', opener)
        self.assertEqual(opener.calls, [])

    def test_text_mutations_rejected(self):
        mutations = {
            'deprecated': REAL_TOML.replace('schema = 2', 'schema = 2\ndeprecated = true'),
            'status': REAL_TOML.replace('schema = 2', 'schema = 2\nstatus = "deprecated"'),
            'responses-only': REAL_TOML.replace('api.chat-completions', 'api.responses'),
            'extra protocol': REAL_TOML + '\n[api.responses]\nbase_url = "https://opencode.ai/inference/openai/v1"\n',
            'wrong base_url': REAL_TOML.replace('inference/openai/v1', 'inference/openai/v1/'),
            'api key': REAL_TOML.replace('compatibility =', 'api_key = "x"\ncompatibility ='),
            'nonzero price': REAL_TOML.replace('price = 0', 'price = 1', 1),
            'tools off': REAL_TOML.replace('supported = true', 'supported = false', 1),
            'schema': REAL_TOML.replace('schema = 2', 'schema = 1'),
        }
        for name, text in mutations.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                zen.endpoint_limits(DEEPSEEK, serve(text))

    def test_document_mutations_rejected(self):
        def invalid(mutate):
            doc = tomllib.loads(REAL_TOML)
            mutate(doc)
            with self.assertRaises(ValueError):
                zen._document_limits(doc)

        for mutate in [
                lambda d: d.update(schema='2'),
                lambda d: d['limit'].update(context=True),
                lambda d: d['limit'].update(output=0),
                lambda d: d['limit'].update(tier='free'),
                lambda d: d.update(tier='free'),
                lambda d: d['cost'].update(tiers={}),
                lambda d: d['cost']['text']['input'].update(price=math.inf),
                lambda d: d['cost']['text']['output'].pop('price'),
                lambda d: d['cost']['text']['input'].update(cache={'read': 0, 'write': 1}),
                lambda d: d['cost']['text']['input'].update(cache={'write': 0}),
                lambda d: d['capabilities']['tools'].update(supported=1)]:
            invalid(mutate)
        # Harmless descriptive metadata beyond the real fixture is allowed.
        doc = tomllib.loads(REAL_TOML)
        doc.update(description='anything', release_date='2025-01-01')
        doc['capabilities'].update(future_capability={'x': 1})
        self.assertEqual(zen._document_limits(doc)['context'], 200000)


class CompletionTests(unittest.TestCase):
    def body(self, **kw):
        return {'model': BIG, 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}],
                'provider': {}, 'usage': {}, 'reasoning': {}, **kw}

    def test_exact_api_bare_id_stripping_no_key(self):
        sentinel, original = object(), self.body()
        snapshot = copy.deepcopy(original)
        opener = FakeOpener(sentinel)
        self.assertIs(zen.open_completion(opener, original), sentinel)
        request, timeout = opener.calls[0]
        sent = json.loads(request.data)
        self.assertEqual(request.full_url, zen.BASE_URL + '/chat/completions')
        self.assertEqual((sent['model'], timeout), ('big-pickle', 45))
        self.assertEqual(sent['stream_options'], {'include_usage': True})
        for field in ('provider', 'usage', 'reasoning'):
            self.assertNotIn(field, sent)
        self.assertNotIn('Authorization', request.headers)
        self.assertEqual(original, snapshot)

    def test_completion_user_agent_descriptive_no_secrets(self):
        opener = FakeOpener(object())
        zen.open_completion(opener, self.body())
        request, _ = opener.calls[0]
        self.assertEqual(request.get_header('User-agent'),
                         'WorkerBridge (+https://github.com/aradhyam219/worker_bridge)')
        self.assertEqual({k.lower() for k in request.headers},
                         {'content-type', 'user-agent'})
        self.assertNotIn('Authorization', request.headers)

    def test_usage_forced_and_invalid_inputs(self):
        opener = FakeOpener(object())
        zen.open_completion(opener, self.body(stream_options={'include_usage': False}))
        sent = json.loads(opener.calls[0][0].data)
        self.assertTrue(sent['stream_options']['include_usage'])
        for body, kw in [(self.body(model='big-pickle'), {}), (self.body(model=None), {}),
                         (['x'], {}), (self.body(stream_options=True), {}),
                         (self.body(temperature=math.inf), {}),
                         (self.body(), {'timeout': 0})]:
            opener = FakeOpener(object())
            with self.assertRaises(ValueError):
                zen.open_completion(opener, body, **kw)
            self.assertEqual(opener.calls, [])


if __name__ == '__main__':
    unittest.main()
