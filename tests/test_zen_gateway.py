import contextlib
import email.message
import http.client
import inspect
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from worker_bridge import live_gateway as gateway
from worker_bridge import zen

MODEL = 'opencode/big-pickle'
ROUTE = 'opencode-zen'
GOOD_LIMITS = {'context': 128000, 'prompt': 100000, 'completion': 8192}
ENDPOINT = zen.BASE_URL + '/chat/completions'
SECRET = 'SECRET_MARKER_9f27'


def policy(**overrides):
    value = {'mode': 'standard', 'zen_models': [MODEL]}
    value.update(overrides)
    return value


@contextlib.contextmanager
def zen_env(opener=None, limits=None):
    """Mock only the catalog fetch and the opener/pilot-key boundaries."""
    with patch.object(zen, 'endpoint_limits',
                      return_value=dict(GOOD_LIMITS if limits is None else limits)) as ep, \
            patch.object(gateway, 'pilot_key',
                         side_effect=AssertionError('paid key was accessed')) as pilot, \
            patch.object(urllib.request, 'build_opener',
                         return_value=FakeOpener([]) if opener is None else opener):
        yield ep, pilot


class FakeResponse(io.BytesIO):
    def __init__(self, payload, content_type='application/json'):
        raw = payload if isinstance(payload, (bytes, bytearray)) \
            else json.dumps(payload).encode()
        super().__init__(bytes(raw))
        self.status = 200
        self.headers = email.message.Message()
        self.headers['Content-Type'] = content_type


class InterruptedSSEResponse(FakeResponse):
    """SSE response whose transport fails mid-read (IncompleteRead)."""

    def readline(self, size=-1):
        raise http.client.IncompleteRead(b'')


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
    def make_broker(self, directory, outcomes, limits=None, request_limit=gateway.REQUEST_LIMIT):
        opener = FakeOpener(outcomes)
        with zen_env(opener) as (endpoint_mock, pilot):
            broker = gateway.LiveGateway(
                Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                request_limit=request_limit, limits=limits, privacy=policy())
            pilot.assert_not_called()
            endpoint_mock.assert_called_once_with(MODEL)
        return broker, opener, pilot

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
        settings = gateway.model_settings(MODEL, ROUTE, 'high', privacy=policy())
        self.assertEqual(settings['privacy']['zen_models'], [MODEL])
        for model, route in [(MODEL, 'meta'), ('example/worker', ROUTE),
                             ('opencode/unknown-free', ROUTE),
                             ('opencode/big-pickle-extra', ROUTE)]:
            with self.subTest(model=model, route=route):
                with self.assertRaises(ValueError):
                    gateway.model_settings(model, route, 'high',
                                           privacy=policy(zen_models=[model]))
        with self.assertRaises(ValueError):
            gateway.model_settings(MODEL, ROUTE, 'high', privacy=policy(blocked_models=[MODEL]))
        with self.assertRaises(ValueError):
            gateway.model_settings('example/worker', 'meta', 'high',
                                   privacy={'blocked_models': ['example/worker']})
        strict = policy(mode='strict_zdr', strict_account_confirmed=True,
                        strict_key_fingerprint='a' * 64)
        with self.assertRaises(ValueError):
            gateway.model_settings(MODEL, ROUTE, 'high', privacy=strict)
        for denied in (None, {'mode': 'standard'}, policy(zen_models=[]),
                       policy(zen_models=['opencode/deepseek-v4.1-flash-free'])):
            with self.assertRaises(ValueError):
                gateway.model_settings(MODEL, ROUTE, 'high', privacy=denied)

    def test_openrouter_settings_use_real_policy(self):
        settings = gateway.model_settings(
            'example/worker', 'meta', 'high',
            privacy={'blocked_models': ['other/model']})
        self.assertEqual(settings['model'], 'example/worker')
        self.assertEqual(settings['privacy']['blocked_models'], ['other/model'])
        self.assertNotIn('zen_models', settings['privacy'])

    def test_endpoint_limits_recheck_and_safe_bounds(self):
        settings = gateway.model_settings(MODEL, ROUTE, 'high', privacy=policy())
        with patch.object(zen, 'endpoint_limits', return_value=dict(GOOD_LIMITS)) as ep:
            self.assertEqual(gateway.endpoint_limits(settings), GOOD_LIMITS)
            ep.assert_called_once_with(MODEL)
            with self.assertRaises(ValueError):
                gateway.endpoint_limits({**settings, 'route': 'meta'})
            with self.assertRaises(ValueError):
                gateway.endpoint_limits(
                    {**settings, 'privacy': policy(blocked_models=[MODEL])})
        for bad in ({'context': 1, 'prompt': 1, 'completion': 1},
                    {'context': 100, 'prompt': 101, 'completion': 1},
                    {'context': 100, 'prompt': 50, 'completion': 0},
                    {'context': '100', 'prompt': 50, 'completion': 10}):
            with self.subTest(bad=bad), \
                    patch.object(zen, 'endpoint_limits', return_value=bad), \
                    self.assertRaises(ValueError):
                gateway.endpoint_limits({'model': MODEL, 'route': ROUTE, 'effort': 'high',
                                         'privacy': policy()})

    def test_loopback_json_anonymous_and_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, pilot = self.make_broker(
                directory, [FakeResponse(completion())],
                limits={'request_bytes': 300000, 'output_tokens': 8192, 'context': 128000})
            self.assertEqual(broker.budget(),
                             {'limit': None, 'limit_reset': None, 'limit_remaining': None, 'usage': 0})
            with broker:
                payload = valid_body(
                    provider={'only': ['evil'], 'data_collection': 'allow'},
                    usage={'include': True}, reasoning={'effort': 'low'},
                    preset=SECRET, plugins=[{'id': 'x'}], service_tier='default')
                status, result = self.post(broker, payload)
            pilot.assert_not_called()
            self.assertEqual(status, 200)
            self.assertEqual(result['model'], MODEL)
            self.assertEqual(result['choices'][0]['message']['content'], 'Done')
            self.assertEqual(len(opener.requests), 1)
            sent = opener.requests[0]
            self.assertEqual(sent['url'], 'https://opencode.ai/inference/openai/v1/chat/completions')
            self.assertEqual(sent['url'], ENDPOINT)
            self.assertEqual(sent['headers'], {
                'content-type': 'application/json',
                'user-agent': 'WorkerBridge (+https://github.com/aradhyam219/worker_bridge)'})
            self.assertNotIn(SECRET, json.dumps(sent))
            # Real zen.open_completion sends the bare ID, stripped extensions.
            self.assertEqual(sent['body']['model'], 'big-pickle')
            for field in ('provider', 'usage', 'reasoning', 'preset', 'plugins',
                          'service_tier', 'models'):
                self.assertNotIn(field, sent['body'])
            self.assertNotIn('stream_options', sent['body'])
            self.assertEqual(sent['body']['max_tokens'], 8192)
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
            broker, opener, pilot = self.make_broker(directory, [sse_response(packets)])
            with broker:
                status, raw = self.post(broker, valid_body(stream=True), raw=True)
            pilot.assert_not_called()
            self.assertEqual(status, 200)
            self.assertIn('ne', raw)
            self.assertIn('[DONE]', raw)
            self.assertEqual(opener.requests[0]['body']['stream_options'], {'include_usage': True})
            self.assertEqual(len(opener.requests), 1)
            self.assertEqual(opener.requests[0]['body']['model'], 'big-pickle')
            self.assertNotIn('authorization', opener.requests[0]['headers'])
            row = broker.records['gen-zen-sse']
            self.assertEqual(row['usage']['total_tokens'], 5)
            self.assertEqual(row['usage']['cost'], 0)
            self.assertIsNone(row['key_fingerprint'])

    def test_zen_cost_source_and_returned_model_persisted(self):
        bare = MODEL.removeprefix('opencode/')
        tokens = {'prompt_tokens': 11, 'completion_tokens': 7, 'total_tokens': 18}

        def json_packet(model=MODEL, generation='gen-zen-src', **extra):
            packet = {'id': generation, 'model': model,
                      'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Done'}}]}
            packet.update(extra)
            return packet

        def sse_packet(model=MODEL, generation='gen-zen-src-sse', content='Do', **extra):
            packet = {'id': generation, 'model': model,
                      'choices': [{'index': 0, 'delta': {'content': content}}]}
            packet.update(extra)
            return packet

        cases = [
            ('json_no_usage_prefixed', FakeResponse(json_packet()), False,
             'gen-zen-src', 'zen_catalog', MODEL, {'cost': 0}),
            ('json_empty_usage', FakeResponse(json_packet(usage={})), False,
             'gen-zen-src', 'zen_catalog', MODEL, {'cost': 0}),
            ('json_token_only_usage', FakeResponse(json_packet(usage=dict(tokens))), False,
             'gen-zen-src', 'zen_catalog', MODEL, {**tokens, 'cost': 0}),
            ('json_top_cost_zero_no_usage', FakeResponse(json_packet(cost=0)), False,
             'gen-zen-src', 'zen_response', MODEL, {'cost': 0}),
            ('json_top_total_cost_zero_no_usage', FakeResponse(json_packet(total_cost=0.0)), False,
             'gen-zen-src', 'zen_response', MODEL, {'cost': 0}),
            ('json_usage_total_cost_zero',
             FakeResponse(json_packet(usage={**tokens, 'total_cost': 0.0})), False,
             'gen-zen-src', 'zen_response', MODEL, {**tokens, 'total_cost': 0, 'cost': 0}),
            ('json_spoofed_provenance_no_evidence',
             FakeResponse(json_packet(cost_source='zen_response', returned_model='evil/model')), False,
             'gen-zen-src', 'zen_catalog', MODEL, {'cost': 0}),
            ('json_spoofed_provenance_inside_usage',
             FakeResponse(json_packet(usage={**tokens, 'cost_source': 'zen_response',
                                             'returned_model': 'evil/model'})), False,
             'gen-zen-src', 'zen_catalog', MODEL, {**tokens, 'cost': 0}),
            ('sse_no_usage_any_chunk', sse_response([
                sse_packet(content='Do'), sse_packet(model=bare, content='ne')]), True,
             'gen-zen-src-sse', 'zen_catalog', MODEL, {'cost': 0}),
            ('sse_mixed_trailer_token_only', sse_response([
                sse_packet(model=bare, content='Do'),
                sse_packet(model=bare, choices=[], usage={'prompt_tokens': 3, 'completion_tokens': 2,
                                                          'total_tokens': 5})]), True,
             'gen-zen-src-sse', 'zen_catalog', bare,
             {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5, 'cost': 0}),
            ('sse_early_explicit_cost_then_token_only', sse_response([
                sse_packet(usage={**tokens, 'cost': 0}),
                sse_packet(content='ne', usage=dict(tokens))]), True,
             'gen-zen-src-sse', 'zen_response', MODEL, {**tokens, 'cost': 0}),
            ('sse_trailer_top_total_cost_only', sse_response([
                sse_packet(content='Do'), sse_packet(choices=[], content='', total_cost=0)]), True,
             'gen-zen-src-sse', 'zen_response', MODEL, {'cost': 0}),
            ('sse_usage_null_chunks', sse_response([
                sse_packet(usage=None, content='Do'), sse_packet(content='ne', usage=None)]), True,
             'gen-zen-src-sse', 'zen_catalog', MODEL, {'cost': 0}),
        ]
        for name, outcome, stream, generation, source, returned, expected_usage in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(directory, [outcome])
                with broker:
                    if stream:
                        status, raw = self.post(broker, valid_body(stream=True), raw=True)
                        self.assertEqual(status, 200, raw)
                        self.assertIn('[DONE]', raw)
                    else:
                        status, _result = self.post(broker)
                        self.assertEqual(status, 200)
                    row = broker.records[generation]
                    self.assertEqual(row['cost_source'], source)
                    self.assertEqual(row['returned_model'], returned)
                    self.assertEqual(row['usage'], expected_usage)
                    self.assertIs(type(row['usage']['cost']), int)
                    persisted = gateway.read_usage(Path(directory) / 'usage.json')[generation]
                    self.assertEqual(persisted['cost_source'], source)
                    self.assertEqual(persisted['returned_model'], returned)
                    self.assertEqual(persisted['usage'], expected_usage)
                    self.assertEqual(len(opener.requests), 1)
                pilot.assert_not_called()

    def test_zen_invalid_cost_model_or_incomplete_never_records(self):
        def json_packet(model=MODEL, generation='gen-zen-bad', **extra):
            packet = {'id': generation, 'model': model,
                      'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Done'}}]}
            packet.update(extra)
            return packet

        def sse_packet(model=MODEL, generation='gen-zen-bad-sse', content='Do', **extra):
            packet = {'id': generation, 'model': model,
                      'choices': [{'index': 0, 'delta': {'content': content}}]}
            packet.update(extra)
            return packet

        cases = [
            ('json_top_cost_nonzero', FakeResponse(json_packet(cost=0.001)), False),
            ('json_top_total_cost_nonzero', FakeResponse(json_packet(total_cost=1)), False),
            ('json_top_cost_string', FakeResponse(json_packet(cost='0')), False),
            ('json_top_cost_bool', FakeResponse(json_packet(cost=True)), False),
            ('json_top_cost_null', FakeResponse(json_packet(cost=None)), False),
            ('json_usage_cost_nonzero',
             FakeResponse(json_packet(usage={'prompt_tokens': 1, 'cost': 2})), False),
            ('json_usage_total_cost_nonzero',
             FakeResponse(json_packet(usage={'prompt_tokens': 1, 'total_cost': 0.5})), False),
            ('json_usage_cost_string',
             FakeResponse(json_packet(usage={'prompt_tokens': 1, 'cost': '0'})), False),
            ('json_usage_cost_bool',
             FakeResponse(json_packet(usage={'prompt_tokens': 1, 'cost': False})), False),
            ('json_usage_not_object', FakeResponse(json_packet(usage=[1, 2])), False),
            ('json_usage_bad_tokens',
             FakeResponse(json_packet(usage={'prompt_tokens': -1, 'total_tokens': 1})), False),
            ('json_model_mismatch_with_usage_and_spoof',
             FakeResponse(json_packet(model='opencode/other', usage={'cost': 0},
                                      cost_source='zen_response', returned_model=MODEL)), False),
            ('sse_later_model_mismatch', sse_response([
                sse_packet(usage={'cost': 0}),
                sse_packet(model='opencode/other', content='ne')]), True),
            ('sse_later_top_cost_nonzero', sse_response([
                sse_packet(usage={'cost': 0}), sse_packet(content='ne', cost=1)]), True),
            ('sse_trailer_usage_nonzero', sse_response([
                sse_packet(),
                sse_packet(choices=[], content='',
                           usage={'prompt_tokens': 1, 'total_tokens': 1, 'cost': 0.1})]), True),
            ('sse_incomplete_after_usage',
             FakeResponse(b'data: ' + json.dumps(sse_packet(usage={'cost': 0})).encode() + b'\n\n',
                          'text/event-stream'), True),
        ]
        for name, outcome, stream in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(directory, [outcome])
                with broker:
                    status, result = self.post(broker, valid_body(stream=stream))
                    self.assertEqual(status, 502)
                    self.assertEqual(result['error']['message'],
                                     'OpenCode Zen returned a malformed response')
                    self.assertTrue(broker.replay_blocked)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(len(opener.requests), 1)
                    self.assertEqual(broker.records, {})
                    self.assertEqual(gateway.read_usage(Path(directory) / 'usage.json'), {})
                pilot.assert_not_called()

    def test_refuses_unexpected_model_nonzero_cost_and_malformed(self):
        cases = [
            FakeResponse(completion(model='opencode/deepseek-v4.1-flash-free')),
            FakeResponse(b'data:{"model":"unapproved"}\n\ndata: [DONE]\n\n', 'text/event-stream'),
            FakeResponse(b'data: ' + json.dumps(completion()).encode() + b'\n\n', 'text/event-stream'),
            FakeResponse(completion(generation='')),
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
                    broker, opener, pilot = self.make_broker(directory, [outcome])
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
            broker, opener, _pilot = self.make_broker(
                directory, [urllib.error.URLError(ConnectionRefusedError(111, 'refused')),
                            FakeResponse(completion())])
            with broker:
                status, result = self.post(broker)
            self.assertEqual(status, 502)
            self.assertEqual(result['error']['message'], 'OpenCode Zen connection failed')
            self.assertEqual(len(opener.requests), 1)
            self.assertEqual(broker.records, {})

    def test_ambiguous_zen_outcomes_block_replay(self):
        valid_packet = {'id': 'gen-zen-interrupted', 'model': MODEL,
                        'choices': [{'delta': {'content': 'x'}}]}
        cases = [
            ('wrong_model',
             FakeResponse(completion(model='opencode/deepseek-v4.1-flash-free')),
             False, 'OpenCode Zen returned a malformed response'),
            ('interrupted_sse_eof',
             FakeResponse(b'data: ' + json.dumps(valid_packet).encode() + b'\n\n',
                          'text/event-stream'),
             True, 'OpenCode Zen returned a malformed response'),
            ('interrupted_sse_read',
             InterruptedSSEResponse(b'', 'text/event-stream'),
             True, 'OpenCode Zen returned a malformed response'),
            ('ambiguous_transport',
             urllib.error.URLError(ConnectionResetError(104, 'reset')),
             False, 'OpenCode Zen connection failed'),
            ('ambiguous_http_502',
             urllib.error.HTTPError(ENDPOINT, 502, 'bad gateway',
                                    email.message.Message(), io.BytesIO(b'{}')),
             False, 'OpenCode Zen rejected the worker request (HTTP 502)'),
        ]
        for name, outcome, stream, expected in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(
                    directory, [outcome, FakeResponse(completion())])
                with broker:
                    status, result = self.post(broker, valid_body(stream=stream))
                    self.assertEqual(status, 502)
                    self.assertEqual(result['error']['message'], expected)
                    self.assertTrue(broker.replay_blocked)
                    self.assertEqual(broker.provider_error, expected)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(len(opener.requests), 1)
                    self.assertEqual(broker.records, {})
                    for _ in range(2):
                        status, result = self.post(broker)
                        self.assertEqual(status, 400)
                        self.assertEqual(result['error']['message'],
                                         'OpenCode Zen response interrupted; replay blocked')
                        self.assertNotIn('OpenRouter', result['error']['message'])
                        self.assertEqual(broker.requests, 1)
                        self.assertEqual(len(opener.requests), 1)
                        self.assertEqual(broker.records, {})
                        self.assertEqual(broker.provider_error, expected)
                pilot.assert_not_called()

    def test_rejects_responses_with_no_valid_choice(self):
        def packet(choices, **extra):
            value = {'id': 'gen-no-choice', 'model': MODEL, 'choices': choices}
            value.update(extra)
            return value

        def message_choice(**part):
            return {'index': 0, 'message': part}

        def delta_choice(**part):
            return {'index': 0, 'delta': part}

        usage = {'prompt_tokens': 1, 'completion_tokens': 0, 'total_tokens': 1, 'cost': 0}
        json_cases = [
            packet([]),
            packet([{}]),
            packet([{'index': 0, 'finish_reason': 'stop'}]),
            packet([{'index': 0, 'message': {'role': 'assistant'}}]),
            packet([{'index': 0, 'message': {}}]),
            packet([{'index': 0, 'delta': {}}]),
            packet(['shape-less']),
            packet([message_choice(content=None)]),
            packet([message_choice(content='')]),
            packet([message_choice(content=123)]),
            packet([message_choice(content=[])]),
            packet([message_choice(content={})]),
            packet([message_choice(refusal=None)]),
            packet([message_choice(refusal='')]),
            packet([message_choice(refusal=123)]),
            packet([message_choice(content=None, tool_calls=None)]),
            packet([message_choice(content=None, tool_calls=[])]),
            packet([message_choice(content=None, tool_calls='call')]),
            packet([message_choice(content=None, tool_calls={})]),
            packet([message_choice(content=None, tool_calls=[{}])]),
            packet([message_choice(content=None, tool_calls=['call'])]),
            packet([message_choice(content=None, tool_calls=[{'index': 0}])]),
            packet([message_choice(content=None,
                                   tool_calls=[{'index': 0, 'function': {}}])]),
            packet([message_choice(content=None, tool_calls=[
                {'index': 0, 'function': {'name': '', 'arguments': ''}}])]),
            packet([message_choice(content=None, function_call=None)]),
            packet([message_choice(content=None, function_call={})]),
            packet([message_choice(content=None, function_call='edit')]),
            packet([message_choice(content=None,
                                   function_call={'name': '', 'arguments': ''})]),
        ]
        sse_cases = [
            [packet([], usage=usage)],
            [packet([{}])],
            [packet([{'index': 0, 'delta': {'role': 'assistant'}}])],
            [packet([{}]), packet([], usage=usage)],
            [packet([delta_choice(content=None)])],
            [packet([delta_choice(content='')])],
            [packet([delta_choice(content=123)])],
            [packet([delta_choice(refusal='')])],
            [packet([delta_choice(tool_calls=[])])],
            [packet([delta_choice(tool_calls='call')])],
            [packet([delta_choice(tool_calls=[{}])])],
            [packet([delta_choice(tool_calls=[{'index': 0}])])],
            [packet([delta_choice(content=None, tool_calls=[{}])])],
            [packet([delta_choice(content='')]), packet([], usage=usage)],
        ]
        cases = [(FakeResponse(case), False) for case in json_cases] + \
                [(sse_response(case), True) for case in sse_cases]
        for outcome, stream in cases:
            with self.subTest(choices=outcome.getvalue()[:80], stream=stream), \
                    tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(
                    directory, [outcome, FakeResponse(completion())])
                with broker:
                    status, result = self.post(broker, valid_body(stream=stream))
                    self.assertEqual(status, 502)
                    self.assertEqual(result['error']['message'],
                                     'OpenCode Zen returned a malformed response')
                    self.assertTrue(broker.replay_blocked)
                    self.assertEqual(broker.records, {})
                    self.assertEqual(len(opener.requests), 1)
                    status, result = self.post(broker)
                    self.assertEqual(status, 400)
                    self.assertEqual(result['error']['message'],
                                     'OpenCode Zen response interrupted; replay blocked')
                    self.assertEqual(len(opener.requests), 1)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(broker.records, {})
                pilot.assert_not_called()

    def test_preserves_valid_deltas_tool_calls_and_usage_trailer(self):
        tool_call = {'id': 'call_1', 'type': 'function',
                     'function': {'name': 'edit', 'arguments': '{}'}}
        json_tool = {**completion(generation='gen-zen-tool'),
                     'choices': [{'index': 0, 'finish_reason': 'tool_calls',
                                  'message': {'role': 'assistant', 'content': None,
                                              'tool_calls': [tool_call]}}]}
        sse_tool_only = sse_response([
            {'id': 'gen-sse-tool', 'model': MODEL,
             'choices': [{'index': 0, 'delta': {'tool_calls': [{**tool_call, 'index': 0}]},
                          'finish_reason': None}]},
        ])
        sse_incremental = sse_response([
            {'id': 'gen-sse-inc', 'model': MODEL,
             'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''},
                          'finish_reason': None}]},
            {'id': 'gen-sse-inc', 'model': MODEL,
             'choices': [{'index': 0, 'delta': {'content': 'Do'}, 'finish_reason': None}]},
            {'id': 'gen-sse-inc', 'model': MODEL,
             'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
            {'id': 'gen-sse-inc', 'model': MODEL, 'choices': [],
             'usage': {'prompt_tokens': 4, 'completion_tokens': 2,
                       'total_tokens': 6, 'cost': 0}},
        ])
        sse_null_content_tool = sse_response([
            {'id': 'gen-sse-null-tool', 'model': MODEL,
             'choices': [{'index': 0,
                          'delta': {'content': None,
                                    'tool_calls': [{'index': 0, 'id': 'call_2',
                                                    'type': 'function',
                                                    'function': {'name': 'edit',
                                                                 'arguments': ''}}]},
                          'finish_reason': None}]},
            {'id': 'gen-sse-null-tool', 'model': MODEL,
             'choices': [{'index': 0,
                          'delta': {'tool_calls': [
                              {'index': 0, 'function': {'arguments': '{}'}}]},
                          'finish_reason': 'tool_calls'}]},
            {'id': 'gen-sse-null-tool', 'model': MODEL, 'choices': [],
             'usage': {'prompt_tokens': 2, 'completion_tokens': 1,
                       'total_tokens': 3, 'cost': 0}},
        ])
        json_function_call = {**completion(generation='gen-zen-func'),
                              'choices': [{'index': 0, 'finish_reason': 'function_call',
                                           'message': {'role': 'assistant', 'content': None,
                                                       'function_call': {
                                                           'name': 'edit',
                                                           'arguments': '{}'}}}]}
        json_refusal = {**completion(generation='gen-zen-refusal'),
                        'choices': [{'index': 0, 'finish_reason': 'stop',
                                     'message': {'role': 'assistant', 'content': None,
                                                 'refusal': 'cannot help'}}]}
        cases = [
            ('json_tool_calls', FakeResponse(json_tool), False, 'gen-zen-tool'),
            ('sse_tool_only', sse_tool_only, True, 'gen-sse-tool'),
            ('sse_incremental_usage_trailer', sse_incremental, True, 'gen-sse-inc'),
            ('sse_null_content_tool_delta', sse_null_content_tool, True, 'gen-sse-null-tool'),
            ('json_function_call', FakeResponse(json_function_call), False, 'gen-zen-func'),
            ('json_refusal', FakeResponse(json_refusal), False, 'gen-zen-refusal'),
        ]
        for name, outcome, stream, generation in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(directory, [outcome])
                with broker:
                    if stream:
                        status, raw = self.post(broker, valid_body(stream=True), raw=True)
                        self.assertEqual(status, 200, raw)
                        self.assertIn('[DONE]', raw)
                    else:
                        status, result = self.post(broker, valid_body(stream=stream))
                        self.assertEqual(status, 200)
                        if generation == 'gen-zen-tool':
                            self.assertEqual(
                                result['choices'][0]['message']['tool_calls'], [tool_call])
                        elif generation == 'gen-zen-func':
                            self.assertEqual(
                                result['choices'][0]['message']['function_call'],
                                {'name': 'edit', 'arguments': '{}'})
                        elif generation == 'gen-zen-refusal':
                            self.assertEqual(
                                result['choices'][0]['message']['refusal'], 'cannot help')
                    self.assertFalse(broker.replay_blocked)
                    self.assertEqual(len(opener.requests), 1)
                    self.assertIn(generation, broker.records)
                    if generation == 'gen-sse-inc':
                        self.assertEqual(broker.records[generation]['usage']['total_tokens'], 6)
                        self.assertEqual(broker.records[generation]['usage']['cost'], 0)
                pilot.assert_not_called()

    def test_usage_persistence_failure_blocks_replay_and_retains_record(self):
        blocked = 'OpenCode Zen response interrupted; replay blocked'
        failures = [
            ('oserror', lambda directory: OSError('evidence disk failed')),
            ('state_write', lambda directory: gateway.state_store.StateWriteError(
                Path(directory) / 'usage.json', 'usage', 'evidence disk failed')),
        ]
        for name, make_error in failures:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(
                    directory, [FakeResponse(completion()), FakeResponse(completion())])
                with broker:
                    with patch.object(gateway, 'write_usage',
                                       side_effect=make_error(directory)):
                        status, result = self.post(broker)
                    self.assertEqual(status, 502)
                    self.assertEqual(result['error']['message'], blocked)
                    self.assertTrue(broker.replay_blocked)
                    self.assertEqual(broker.provider_error, blocked)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(len(opener.requests), 1)
                    row = broker.records['gen-zen-1']
                    self.assertEqual(row['usage'], {'prompt_tokens': 11,
                                                    'completion_tokens': 7,
                                                    'total_tokens': 18, 'cost': 0})
                    self.assertIsNone(row['key_fingerprint'])
                    status, result = self.post(broker)
                    self.assertEqual(status, 400)
                    self.assertEqual(result['error']['message'], blocked)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(len(opener.requests), 1)
                    self.assertIn('gen-zen-1', broker.records)
                    self.assertEqual(broker.provider_error, blocked)
                pilot.assert_not_called()

    def test_downstream_delivery_failure_blocks_replay(self):
        def broken_end_headers(self):
            raise BrokenPipeError('downstream closed')

        with tempfile.TemporaryDirectory() as directory:
            broker, opener, pilot = self.make_broker(
                directory, [FakeResponse(completion()), FakeResponse(completion())])
            with broker:
                # Recording precedes end_headers in the Zen success path, so
                # this scoped patch fails delivery after the record is kept.
                with patch.object(broker.server.RequestHandlerClass,
                                  'end_headers', broken_end_headers):
                    with self.assertRaises(OSError):
                        self.post(broker)
                blocked = 'OpenCode Zen response interrupted; replay blocked'
                self.assertTrue(broker.replay_blocked)
                self.assertEqual(broker.provider_error, blocked)
                self.assertEqual(broker.requests, 1)
                self.assertEqual(len(opener.requests), 1)
                self.assertEqual(broker.records['gen-zen-1']['usage']['total_tokens'], 18)
                self.assertIn('gen-zen-1',
                              gateway.read_usage(Path(directory) / 'usage.json'))
                status, result = self.post(broker)
                self.assertEqual(status, 400)
                self.assertEqual(result['error']['message'], blocked)
                self.assertEqual(len(opener.requests), 1)
                self.assertEqual(broker.requests, 1)
            pilot.assert_not_called()

    def test_proven_pre_send_and_explicit_zen_rejections_do_not_block(self):
        cases = [
            ('proven_pre_send',
             urllib.error.URLError(ConnectionRefusedError(111, 'refused')),
             502, 'OpenCode Zen connection failed'),
            ('explicit_400',
             urllib.error.HTTPError(ENDPOINT, 400, 'bad request',
                                    email.message.Message(), io.BytesIO(b'{}')),
             400, 'OpenCode Zen rejected the worker request (HTTP 400)'),
            ('explicit_503',
             urllib.error.HTTPError(ENDPOINT, 503, 'busy',
                                    email.message.Message(), io.BytesIO(b'{}')),
             503, 'OpenCode Zen rejected the worker request (HTTP 503)'),
        ]
        for name, outcome, first_status, expected in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                broker, opener, pilot = self.make_broker(
                    directory, [outcome, FakeResponse(completion())])
                with broker:
                    status, result = self.post(broker)
                    self.assertEqual(status, first_status)
                    self.assertEqual(result['error']['message'], expected)
                    self.assertFalse(broker.replay_blocked)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(len(opener.requests), 1)
                    status, _result = self.post(broker)
                    self.assertEqual(status, 200)
                    self.assertEqual(broker.requests, 2)
                    self.assertEqual(len(opener.requests), 2)
                    self.assertIn('gen-zen-1', broker.records)
                pilot.assert_not_called()

    def test_request_and_pilot_caps(self):
        with tempfile.TemporaryDirectory() as directory:
            with zen_env() as (_ep, pilot):
                with self.assertRaises(ValueError):
                    gateway.LiveGateway(Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                                        pilot_key_cap=1.0, privacy=policy())
            pilot.assert_not_called()

        with tempfile.TemporaryDirectory() as directory:
            broker, opener, _pilot = self.make_broker(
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
        scenarios = [
            ('strict', policy(mode='strict_zdr', strict_account_confirmed=True,
                              strict_key_fingerprint='b' * 64), None),
            ('denied', {'mode': 'standard'}, None),
            ('blocked', policy(blocked_models=[MODEL]), None),
            ('unsafe', policy(), {'context': 10, 'prompt': 11, 'completion': 1}),
        ]
        for name, pol, limits in scenarios:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                with zen_env(limits=limits) as (_ep, pilot):
                    with self.assertRaises(ValueError):
                        gateway.LiveGateway(Path(directory) / 'usage.json', MODEL, ROUTE, 'high',
                                            privacy=pol)
                pilot.assert_not_called()

    def test_cooldown_is_shared_without_key(self):
        headers = email.message.Message()
        headers['Retry-After'] = '30'
        error = urllib.error.HTTPError(ENDPOINT, 429, 'busy', headers, io.BytesIO(b'{}'))
        with tempfile.TemporaryDirectory() as directory:
            broker, opener, pilot = self.make_broker(directory, [error])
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
