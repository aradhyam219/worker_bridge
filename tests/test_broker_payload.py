import copy
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from worker_bridge import live_gateway as gateway
from worker_bridge.broker_payload import PayloadRejected, validate_chat_payload
from worker_bridge.provider import ScriptedProvider

MODEL = 'example/worker'
ROUTE = 'approved/global'
SECRET = 'SECRET_MARKER_9f27'


def valid_body():
    return {
        'model': MODEL,
        'messages': [
            {'role': 'system', 'content': [
                {'type': 'text', 'text': 'Read https://example.invalid/docs for context.'}]},
            {'role': 'user', 'content': f'See https://example.invalid/a?x={SECRET} as plain text.'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': 'call_1', 'type': 'function',
                'function': {'name': 'read', 'arguments': '{"path": "app.py"}'}}]},
            {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'file body'},
            {'role': 'assistant', 'content': 'Done reading https://example.invalid/result.'},
        ],
        'tools': [{'type': 'function', 'function': {
            'name': 'read', 'description': 'Read a file',
            'parameters': {'type': 'object', 'properties': {
                'file': {'type': 'string'}, 'input_audio': {'type': 'string'}},
                           'required': ['file']}, 'strict': True}}],
        'tool_choice': 'auto',
        'stream': True,
        'stream_options': {'include_usage': True},
        'parallel_tool_calls': True,
        'temperature': 0.2,
        'max_completion_tokens': 128,
        'response_format': {'type': 'json_object'},
    }


class ValidatorTests(unittest.TestCase):
    def test_valid_text_and_tool_flow(self):
        body = valid_body()
        self.assertIs(validate_chat_payload(body), body)

    def test_ignored_routing_fields_pass_for_gateway_stripping(self):
        body = valid_body()
        body.update({'provider': {'only': ['other']}, 'preset': SECRET,
                     'web_search_options': {'search_context_size': 'high'},
                     'plugins': [{'id': 'web-search'}], 'service_tier': 'default'})
        self.assertIs(validate_chat_payload(body), body)

    def test_malicious_payloads_refused_without_leaking_values(self):
        cases = []

        def add(name, mutate, code, field):
            cases.append((name, mutate, code, field))

        add('top_level_fetch', lambda b: b.update({'fetch': {'url': 'https://evil.invalid/' + SECRET}}),
            'unsupported_field', '$.fetch')
        add('top_level_audio', lambda b: b.update({'audio': {'voice': SECRET}}),
            'unsupported_field', '$.audio')
        add('top_level_modalities', lambda b: b.update({'modalities': ['image']}),
            'unsupported_field', '$.modalities')
        add('top_level_prediction', lambda b: b.update({'prediction': {'content': SECRET}}),
            'unsupported_field', '$.prediction')
        add('message_extra_key', lambda b: b['messages'][1].update({'image_url': {'url': SECRET}}),
            'unsupported_message_field', 'messages[1].image_url')
        add('image_url_part_external', lambda b: b['messages'][1].update(
            {'content': [{'type': 'image_url', 'image_url': {'url': 'https://evil.invalid/' + SECRET}}]}),
            'unsupported_content_type', 'messages[1].content[0].type')
        add('image_url_part_data', lambda b: b['messages'][1].update(
            {'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + SECRET}}]}),
            'unsupported_content_type', 'messages[1].content[0].type')
        add('file_part', lambda b: b['messages'][1].update(
            {'content': [{'type': 'file', 'file': {'file_id': SECRET}}]}),
            'unsupported_content_type', 'messages[1].content[0].type')
        add('input_audio_part', lambda b: b['messages'][1].update(
            {'content': [{'type': 'input_audio', 'input_audio': {'data': SECRET, 'format': 'wav'}}]}),
            'unsupported_content_type', 'messages[1].content[0].type')
        add('refusal_part', lambda b: b['messages'][1].update(
            {'content': [{'type': 'refusal', 'refusal': SECRET}]}),
            'unsupported_content_type', 'messages[1].content[0].type')
        add('text_part_extra_key', lambda b: b['messages'][1].update(
            {'content': [{'type': 'text', 'text': 'ok', 'image_url': {'url': SECRET}}]}),
            'unsupported_content_field', 'messages[1].content[0].image_url')
        add('text_part_nested_value', lambda b: b['messages'][1].update(
            {'content': [{'type': 'text', 'text': {'url': SECRET}}]}),
            'invalid_field', 'messages[1].content[0].text')
        add('content_number', lambda b: b['messages'][1].update({'content': 42}),
            'invalid_field', 'messages[1].content')
        add('tool_call_type', lambda b: b['messages'][2]['tool_calls'][0].update({'type': 'web_search'}),
            'unsupported_tool_type', 'messages[2].tool_calls[0].type')
        add('tool_call_arguments_object', lambda b: b['messages'][2]['tool_calls'][0]['function'].update(
            {'arguments': {'url': SECRET}}),
            'invalid_field', 'messages[2].tool_calls[0].function.arguments')
        add('tool_call_extra_key', lambda b: b['messages'][2]['tool_calls'][0]['function'].update(
            {'url': SECRET}),
            'unsupported_tool_field', 'messages[2].tool_calls[0].function.url')
        add('tool_type_web_search', lambda b: b.update(
            {'tools': [{'type': 'web_search', 'options': {'url': SECRET}}]}),
            'unsupported_tool_type', 'tools[0].type')
        add('tool_function_extra_key', lambda b: b['tools'][0]['function'].update({'fetch': SECRET}),
            'unsupported_tool_field', 'tools[0].function.fetch')
        add('forced_tool_choice', lambda b: b.update(
            {'tool_choice': {'type': 'function', 'function': {'name': SECRET}}}),
            'unsupported_tool_choice', 'tool_choice')
        add('json_schema_response', lambda b: b.update(
            {'response_format': {'type': 'json_schema', 'json_schema': {'schema': SECRET}}}),
            'unsupported_field', 'response_format.type')
        add('bool_max_tokens', lambda b: b.update({'max_tokens': True}),
            'invalid_field', 'max_tokens')
        add('stream_options_extra', lambda b: b.update(
            {'stream_options': {'include_usage': True, 'fetch': SECRET}}),
            'unsupported_field', 'stream_options.fetch')

        for name, mutate, code, field in cases:
            with self.subTest(name=name):
                body = valid_body()
                mutate(body)
                with self.assertRaises(PayloadRejected) as raised:
                    validate_chat_payload(body)
                error = raised.exception
                self.assertEqual(error.code, code)
                self.assertEqual(error.field, field)
                self.assertNotIn(SECRET, str(error))
                self.assertNotIn(SECRET, error.field)
                self.assertNotIn('evil.invalid', str(error))

    def test_textual_urls_and_schema_property_names_pass(self):
        body = valid_body()
        body['messages'][1]['content'] = 'data:image/png is only words here https://example.invalid/x.png'
        self.assertIs(validate_chat_payload(body), body)


class GatewayForwardingTests(unittest.TestCase):
    def post(self, broker, payload):
        request = urllib.request.Request(
            broker.url + '/chat/completions', json.dumps(payload).encode(),
            {'Authorization': 'Bearer ' + broker.token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())

    def test_refused_before_forwarding_and_valid_payload_forwarded(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / 'usage.json'
            with ScriptedProvider(lambda _: {'role': 'assistant', 'content': 'Done'}, cost=.001) as fake:
                original = fake.server.RequestHandlerClass

                class Handler(original):
                    def do_GET(self):
                        if self.path == '/key':
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(json.dumps({'data': {
                                'limit': None, 'limit_reset': None, 'limit_remaining': None,
                                'usage': 0}}).encode())
                        else:
                            super().do_GET()

                fake.server.RequestHandlerClass = Handler
                with patch.object(gateway, 'ORIGIN', fake.url.removesuffix('/v1')), \
                        patch.object(gateway, 'pilot_key', return_value='fixture-key'):
                    with gateway.LiveGateway(evidence, MODEL, ROUTE, 'high') as broker:
                        blocked = valid_body()
                        blocked['messages'] = [{'role': 'user', 'content': [
                            {'type': 'image_url',
                             'image_url': {'url': 'https://evil.invalid/' + SECRET}}]}]
                        del blocked['tools']
                        with self.assertRaises(urllib.error.HTTPError) as raised:
                            self.post(broker, blocked)
                        detail = raised.exception.read().decode()
                        raised.exception.close()
                        self.assertEqual(raised.exception.code, 400)
                        self.assertEqual(json.loads(detail)['error']['code'],
                                         'unsupported_content_type')
                        self.assertEqual(json.loads(detail)['error']['field'],
                                         'messages[0].content[0].type')
                        self.assertNotIn(SECRET, detail)
                        self.assertNotIn('evil.invalid', detail)
                        self.assertEqual(fake.requests, [])
                        self.assertEqual(broker.requests, 0)

                        payload = valid_body()
                        payload['provider'] = {'only': ['other'], 'data_collection': 'allow'}
                        payload['preset'] = SECRET
                        payload['web_search_options'] = {'search_context_size': 'high'}
                        payload['plugins'] = [{'id': 'web-search'}]
                        payload.pop('tool_choice')
                        payload['stream'] = False
                        result = self.post(broker, payload)
                        self.assertEqual(result['choices'][0]['message']['content'], 'Done')
                        self.assertEqual(len(fake.requests), 1)
                        forwarded = fake.requests[0]
                        self.assertEqual(forwarded['provider']['only'], [ROUTE])
                        self.assertEqual(forwarded['provider']['data_collection'], 'deny')
                        self.assertEqual(forwarded['reasoning'], {'effort': 'high'})
                        self.assertEqual(forwarded['usage'], {'include': True})
                        self.assertEqual(forwarded['max_tokens'], 128)
                        self.assertNotIn('preset', forwarded)
                        self.assertNotIn('web_search_options', forwarded)
                        self.assertNotIn('plugins', forwarded)
                        self.assertNotIn(SECRET, json.dumps(forwarded['provider']))
                        self.assertIn('https://example.invalid/a?x=' + SECRET,
                                      json.dumps(forwarded['messages']))
                        self.assertEqual(broker.requests, 1)

                        blocked = valid_body()
                        blocked['fetch'] = {'url': 'https://evil.invalid/' + SECRET}
                        with self.assertRaises(urllib.error.HTTPError) as raised:
                            self.post(broker, blocked)
                        detail = raised.exception.read().decode()
                        raised.exception.close()
                        self.assertEqual(raised.exception.code, 400)
                        self.assertEqual(json.loads(detail)['error']['code'], 'unsupported_field')
                        self.assertNotIn(SECRET, detail)
                        self.assertEqual(len(fake.requests), 1)
                        self.assertEqual(broker.requests, 1)


if __name__ == '__main__':
    unittest.main()
