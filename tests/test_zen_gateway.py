import copy
import email.message
import inspect
import io
import json
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from worker_bridge import live_gateway as gateway

MODEL = 'opencode/big-pickle'
ROUTE = 'opencode-zen'
MODELS = ('opencode/big-pickle', 'opencode/deepseek-v4.1-flash-free',
          'opencode/muse-spark-1.3-contributor-free')
ENDPOINT = 'https://opencode.ai/zen/v1/chat/completions'
SECRET = 'SECRET_MARKER_9f27'


def privacy(**overrides):
    value = {'mode': 'standard', 'zen_models': [MODEL], 'blocked_models': []}
    value.update(overrides)
    return value


def fake_normalize(policy=None):
    if policy is None:
        policy = {}
    if not isinstance(policy, dict):
        raise ValueError('Privacy policy must be an object')
    allowed = {'mode', 'allowed_routes', 'strict_account_confirmed',
               'strict_key_fingerprint', 'blocked_models', 'zen_models'}
    if set(policy) - allowed:
        raise ValueError('Unknown privacy policy fields')
    mode = policy.get('mode', 'standard')
    if mode not in ('standard', 'strict_zdr'):
        raise ValueError('Privacy mode must be standard or strict_zdr')
    return {'mode': mode, 'allowed_routes': policy.get('allowed_routes'),
            'strict_account_confirmed': policy.get('strict_account_confirmed', False),
            'strict_key_fingerprint': policy.get('strict_key_fingerprint'),
            'blocked_models': policy.get('blocked_models'),
            'zen_models': policy.get('zen_models')}


def make_zen(limits=None):
    module = types.ModuleType('worker_bridge.zen')
    module.ROUTE = ROUTE
    module.MODELS = MODELS
    module.ENDPOINT = ENDPOINT
    module._limits = dict(limits or {'context': 128000, 'prompt': 100000, 'completion': 8192})
    module.validate_calls = []
    module.endpoint_calls = []
    module.open_calls = []

    def validate_selection(model, route, policy):
        module.validate_calls.append((model, route, copy.deepcopy(policy)))
        if route != ROUTE or model not in MODELS:
            raise ValueError('Expected a free OpenCode Zen model ID')
        if not isinstance(policy, dict):
            raise ValueError('OpenCode Zen model is not approved in local policy')
        if policy.get('mode') == 'strict_zdr':
            raise ValueError('OpenCode Zen does not support strict ZDR')
        if model in (policy.get('blocked_models') or []):
            raise ValueError('The selected model is blocked')
        if model not in (policy.get('zen_models') or []):
            raise ValueError('OpenCode Zen model is not approved in local policy')

    def endpoint_limits(model):
        module.endpoint_calls.append(model)
        if model not in MODELS:
            raise ValueError('Expected a free OpenCode Zen model ID')
        return dict(module._limits)

    def open_completion(opener, body, *, timeout=45):
        module.open_calls.append({'body': copy.deepcopy(body), 'timeout': timeout})
        clean = dict(body)
        for field in ('provider', 'usage', 'models', 'plugins', 'preset',
                      'web_search_options', 'transforms', 'route',
                      'reasoning_effort', 'service_tier'):
            clean.pop(field, None)
        request = urllib.request.Request(
            ENDPOINT, json.dumps(clean).encode(), {'Content-Type': 'application/json'})
        return opener.open(request, timeout=timeout)

    module.validate_selection = validate_selection
    module.endpoint_limits = endpoint_limits
    module.open_completion = open_completion
    return module


class FakeResponse(io.BytesIO):
    def __init__(self, payload, content_type='application/json'):
        if isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raw = json.dumps(payload).encode()
        super().__init__(raw)
        self.status = 200
        self.headers = email.message.Message()
        self.headers['Content-Type'] = content_type


class FakeOpener:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def open(self, target, timeout=None):
        self.requests.append({
            'url': target.full_url,
            'headers': {key.lower(): value for key, value in target.header_items()},
            'body': json.loads(target.data) if target.data else None,
            'timeout': timeout,
        })
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def completion(model=MODEL, usage=None, content='Done', generation='gen-zen-1'):
    return {
        'id': generation, 'model': model, 'provider': 'opencode',
        'usage': usage if usage is not None else {
            'prompt_tokens': 11, 'completion_tokens': 7, 'total_tokens': 18},
        'choices': [{'index': 0, 'finish_reason': 'stop',
                     'message': {'role': 'assistant', 'content': content}}],
    }


def sse_response(packets):
    raw = b''.join(b'data: ' + json.dumps(packet).encode() + b'\n\n' for packet in packets)
    return FakeResponse(raw + b'data: [DONE]\n\n', 'text/event-stream')


def valid_body(stream=False, **overrides):
    body = {'model': MODEL, 'messages': [{'role': 'user', 'content': 'hello'}], 'stream': stream}
    body.update(overrides)
    return body


class ZenGatewayTests(unittest.TestCase):
    def make_broker(self, directory, outcomes, zen=None, limits=None,
                    request_limit=gateway.REQUEST_LIMIT, policy=None):
        zen = zen or make_zen()
        opener = FakeOpener(outcomes)
        pilot = patch.object(gateway, 'pilot_key',
                             side_effect=AssertionError('paid key was accessed'))
        with patch.dict(sys.modules, {'worker_bridge.zen': zen}), pilot as pilot_mock, \
                patch.object(gateway, 'normalize_policy', fake_normalize), \
                patch.object(gateway.urllib.request, 'build_opener', return_value=opener):
            broker = gateway.LiveGateway(
                Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                request_limit=request_limit, limits=limits,
                privacy=privacy() if policy is None else policy)
            pilot_mock.assert_not_called()
            self.assertTrue(zen.endpoint_calls)
        return broker, opener, zen, pilot_mock

    def post(self, broker, payload=None, raw=False):
        request = urllib.request.Request(
            broker.url + '/chat/completions',
            json.dumps(valid_body() if payload is None else payload).encode(),
            {'Authorization': 'Bearer ' + broker.token, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                data = response.read()
                return response.status, data.decode() if raw else json.loads(data)
        except urllib.error.HTTPError as error:
            data = error.read().decode()
            error.close()
            return error.code, data if raw else json.loads(data)

    def test_existing_signatures_preserved(self):
        self.assertEqual(list(inspect.signature(gateway.model_settings).parameters),
                         ['model', 'route', 'effort', 'privacy'])
        self.assertEqual(list(inspect.signature(gateway.enforce_route_policy).parameters),
                         ['model', 'route', 'privacy'])
        self.assertEqual(list(inspect.signature(gateway.endpoint_limits).parameters), ['settings'])
        self.assertEqual(list(inspect.signature(gateway.LiveGateway.__init__).parameters), [
            'self', 'evidence', 'model', 'route', 'effort', 'request_limit',
            'request_counter', 'pilot_key_cap', 'limits', 'privacy'])

    def test_model_settings_pairing_blocked_strict_and_denied(self):
        zen = make_zen()
        with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                patch.object(gateway, 'normalize_policy', fake_normalize):
            settings = gateway.model_settings(MODEL, ROUTE, 'high', privacy=privacy())
            self.assertEqual(settings['privacy']['zen_models'], [MODEL])
            mismatched = [
                (MODEL, 'meta'), ('example/worker', ROUTE),
                ('opencode/unknown-free', ROUTE), ('opencode/big-pickle-extra', ROUTE),
            ]
            for model, route in mismatched:
                with self.subTest(model=model, route=route):
                    with self.assertRaises(ValueError):
                        gateway.model_settings(model, route, 'high', privacy=privacy(zen_models=[model]))
            with self.assertRaises(ValueError):
                gateway.model_settings(MODEL, ROUTE, 'high', privacy=privacy(blocked_models=[MODEL]))
            with self.assertRaises(ValueError):
                gateway.model_settings(
                    'example/worker', 'meta', 'high',
                    privacy={'blocked_models': ['example/worker']})
            strict = privacy(mode='strict_zdr', strict_account_confirmed=True,
                             strict_key_fingerprint='a' * 64)
            with self.assertRaises(ValueError):
                gateway.model_settings(MODEL, ROUTE, 'high', privacy=strict)
            for denied in (None, {'mode': 'standard'}, privacy(zen_models=[]),
                           privacy(zen_models=['opencode/deepseek-v4.1-flash-free'])):
                with self.assertRaises(ValueError):
                    gateway.model_settings(MODEL, ROUTE, 'high', privacy=denied)

    def test_openrouter_settings_do_not_touch_zen(self):
        zen = make_zen()
        with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                patch.object(gateway, 'normalize_policy', fake_normalize), \
                patch.object(gateway, 'provider_policy', return_value={'only': ['meta']}):
            settings = gateway.model_settings(
                'example/worker', 'meta', 'high',
                privacy={'blocked_models': ['other/model']})
            self.assertEqual(settings['model'], 'example/worker')
            self.assertEqual(settings['privacy']['blocked_models'], ['other/model'])
            self.assertEqual(zen.validate_calls, [])

    def test_endpoint_limits_recheck_and_safe_bounds(self):
        zen = make_zen()
        with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                patch.object(gateway, 'normalize_policy', fake_normalize):
            settings = gateway.model_settings(MODEL, ROUTE, 'high', privacy=privacy())
            self.assertEqual(gateway.endpoint_limits(settings),
                             {'context': 128000, 'prompt': 100000, 'completion': 8192})
            self.assertEqual(zen.endpoint_calls, [MODEL])
            with self.assertRaises(ValueError):
                gateway.endpoint_limits({**settings, 'route': 'meta'})
            with self.assertRaises(ValueError):
                gateway.endpoint_limits(
                    {**settings, 'privacy': privacy(blocked_models=[MODEL])})
        for bad in ({'context': 1, 'prompt': 1, 'completion': 1},
                    {'context': 100, 'prompt': 101, 'completion': 1},
                    {'context': 100, 'prompt': 50, 'completion': 0},
                    {'context': '100', 'prompt': 50, 'completion': 10}):
            zen = make_zen(limits=bad)
            with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                    self.assertRaises(ValueError):
                gateway.endpoint_limits({'model': MODEL, 'route': ROUTE, 'effort': 'high',
                                         'privacy': privacy()})

    def test_loopback_json_anonymous_and_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, zen, pilot = self.make_broker(
                directory, [FakeResponse(completion())],
                limits={'request_bytes': 300000, 'output_tokens': 8192, 'context': 128000})
            self.assertEqual(broker.budget(),
                             {'limit': None, 'limit_reset': None, 'limit_remaining': None, 'usage': 0})
            with broker:
                payload = valid_body(
                    provider={'only': ['evil'], 'data_collection': 'allow'},
                    usage={'include': True}, preset=SECRET, plugins=[{'id': 'x'}],
                    service_tier='default')
                status, result = self.post(broker, payload)
            pilot.assert_not_called()
            self.assertEqual(status, 200)
            self.assertEqual(result['model'], MODEL)
            self.assertEqual(result['choices'][0]['message']['content'], 'Done')
            self.assertEqual(len(opener.requests), 1)
            sent = opener.requests[0]
            self.assertEqual(sent['url'], ENDPOINT)
            self.assertNotIn('authorization', sent['headers'])
            self.assertNotIn(SECRET, json.dumps(sent))
            self.assertEqual(sent['body']['model'], MODEL)
            for field in ('provider', 'usage', 'preset', 'plugins', 'service_tier', 'models'):
                self.assertNotIn(field, sent['body'])
            self.assertEqual(sent['body']['reasoning'], {'effort': 'high'})
            self.assertEqual(len(zen.open_calls), 1)
            row = broker.records['gen-zen-1']
            self.assertEqual(row['route'], ROUTE)
            self.assertIsNone(row['key_fingerprint'])
            self.assertEqual(row['usage'], {'prompt_tokens': 11, 'completion_tokens': 7,
                                            'total_tokens': 18, 'cost': 0})

    def test_loopback_sse(self):
        packets = [
            {'id': 'gen-zen-sse', 'model': MODEL, 'object': 'chat.completion.chunk',
             'choices': [{'index': 0, 'delta': {'content': 'Do'}}]},
            {'id': 'gen-zen-sse', 'model': MODEL, 'object': 'chat.completion.chunk',
             'choices': [{'index': 0, 'delta': {'content': 'ne'}}],
             'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5, 'cost': 0}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, _zen, pilot = self.make_broker(directory, [sse_response(packets)])
            with broker:
                status, raw = self.post(broker, valid_body(stream=True), raw=True)
            pilot.assert_not_called()
            self.assertEqual(status, 200)
            self.assertIn('ne', raw)
            self.assertIn('[DONE]', raw)
            self.assertEqual(len(opener.requests), 1)
            self.assertNotIn('authorization', opener.requests[0]['headers'])
            row = broker.records['gen-zen-sse']
            self.assertEqual(row['usage']['total_tokens'], 5)
            self.assertEqual(row['usage']['cost'], 0)
            self.assertIsNone(row['key_fingerprint'])

    def test_refuses_unexpected_model_nonzero_cost_and_malformed(self):
        cases = [
            FakeResponse(completion(model='opencode/deepseek-v4.1-flash-free')),
            FakeResponse(completion(usage={'prompt_tokens': 1, 'completion_tokens': 1,
                                           'total_tokens': 2, 'cost': 0.001})),
            FakeResponse(['not', 'an', 'object']),
            FakeResponse({'id': 'gen-x', 'model': MODEL}),
            sse_response([{'id': 'gen-sse', 'model': 'opencode/other',
                           'choices': [{'delta': {'content': 'x'}}]}]),
            sse_response([{'id': 'gen-sse', 'model': MODEL, 'choices': [],
                           'usage': {'prompt_tokens': 1, 'total_tokens': 1, 'cost': 2}}]),
            sse_response([{'model': MODEL, 'choices': [{'delta': {'content': 'x'}}]}]),
            sse_response([{'id': 'gen-sse', 'choices': [{'delta': {'content': 'x'}}]}]),
            sse_response([
                {'id': 'gen-sse', 'model': MODEL, 'choices': [{'delta': {'content': 'x'}}]},
                {'id': 'gen-other', 'model': MODEL, 'choices': [{'delta': {'content': 'y'}}]}]),
            sse_response([
                {'id': 'gen-sse', 'model': MODEL, 'choices': [{'delta': {'content': 'x'}}]},
                {'id': 'gen-sse', 'model': 'opencode/other', 'choices': [{'delta': {'content': 'y'}}]}]),
        ]
        for outcome in cases:
            with self.subTest(outcome=outcome.getvalue()[:60]):
                with tempfile.TemporaryDirectory() as directory:
                    stream = outcome.headers.get_content_type() == 'text/event-stream'
                    broker, opener, _zen, pilot = self.make_broker(directory, [outcome])
                    with broker:
                        status, result = self.post(broker, valid_body(stream=stream))
                    pilot.assert_not_called()
                    self.assertEqual(status, 502)
                    self.assertEqual(result['error']['message'],
                                     'OpenCode Zen returned a malformed response')
                    self.assertEqual(len(opener.requests), 1)
                    self.assertEqual(broker.records, {})

    def test_no_inference_replay_on_connection_error(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, _zen, _pilot = self.make_broker(
                directory, [urllib.error.URLError(ConnectionRefusedError(111, 'refused')),
                            FakeResponse(completion())])
            with broker:
                status, result = self.post(broker)
            self.assertEqual(status, 502)
            self.assertEqual(result['error']['message'], 'OpenCode Zen connection failed')
            self.assertEqual(len(opener.requests), 1)
            self.assertEqual(broker.records, {})

    def test_request_and_pilot_caps(self):
        with tempfile.TemporaryDirectory() as directory:
            zen = make_zen()
            opener = FakeOpener([])
            with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                    patch.object(gateway, 'normalize_policy', fake_normalize), \
                    patch.object(gateway, 'pilot_key',
                                 side_effect=AssertionError('paid key was accessed')) as pilot, \
                    patch.object(gateway.urllib.request, 'build_opener', return_value=opener):
                with self.assertRaises(ValueError):
                    gateway.LiveGateway(Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                                        pilot_key_cap=1.0, privacy=privacy())
            pilot.assert_not_called()

        with tempfile.TemporaryDirectory() as directory:
            broker, opener, _zen, _pilot = self.make_broker(
                directory, [FakeResponse(completion())], request_limit=1)
            with broker:
                status, _result = self.post(broker)
                self.assertEqual(status, 200)
                status, result = self.post(broker)
            self.assertEqual(status, 400)
            self.assertEqual(result['error']['code'], 'pilot_request_limit')
            self.assertEqual(len(opener.requests), 1)
            self.assertEqual(broker.requests, 1)
            self.assertTrue(broker.exhausted)

    def test_gateway_start_strict_denied_and_unsafe_limits_without_key(self):
        scenarios = []
        scenarios.append(('strict', make_zen(), privacy(
            mode='strict_zdr', strict_account_confirmed=True,
            strict_key_fingerprint='b' * 64)))
        scenarios.append(('denied', make_zen(), {'mode': 'standard'}))
        scenarios.append(('blocked', make_zen(), privacy(blocked_models=[MODEL])))
        scenarios.append(('unsafe', make_zen(
            limits={'context': 10, 'prompt': 11, 'completion': 1}), privacy()))
        for name, zen, policy in scenarios:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                with patch.dict(sys.modules, {'worker_bridge.zen': zen}), \
                        patch.object(gateway, 'normalize_policy', fake_normalize), \
                        patch.object(gateway, 'pilot_key',
                                     side_effect=AssertionError('paid key was accessed')) as pilot, \
                        patch.object(gateway.urllib.request, 'build_opener',
                                     return_value=FakeOpener([])):
                    with self.assertRaises(ValueError):
                        gateway.LiveGateway(Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                                            privacy=policy)
                pilot.assert_not_called()

    def test_cooldown_is_shared_without_key(self):
        headers = email.message.Message()
        headers['Retry-After'] = '30'
        error = urllib.error.HTTPError(ENDPOINT, 429, 'busy', headers, io.BytesIO(b'{}'))
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, _zen, pilot = self.make_broker(directory, [error])
            with broker:
                status, result = self.post(broker)
                self.assertEqual(status, 429)
                self.assertIn('OpenCode Zen rejected', result['error']['message'])
                status, _result = self.post(broker)
            pilot.assert_not_called()
            self.assertEqual(status, 429)
            self.assertEqual(len(opener.requests), 1)


if __name__ == '__main__':
    unittest.main()
