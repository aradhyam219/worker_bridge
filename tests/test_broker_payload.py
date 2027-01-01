import copy
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ordo_mentium import live_gateway as gateway
from ordo_mentium.broker_payload import PayloadRejected, validate_chat_payload
from ordo_mentium.provider import ScriptedProvider

MODEL = 'example/subagent'
ROUTE = 'approved/global'
SECRET = 'SECRET_MARKER_9f27'


def valid_body():
    return {
        'model': MODEL,
        'messages': [
            {'role': 'system', 'content': [
                {'type': 'text', 'text': 'Read https://example.invalid/docs for context.'}]},
            {'role': 'user', 'content': f'See https://example.invalid/a?x={SECRET} as plain text.'},
            {'role': 'assistant', 'content': None, 'reasoning': 'fixture reasoning summary',
             'reasoning_details': [
                 {'type': 'reasoning.text', 'text': 'fixture thinking', 'signature': 'fixture-sig',
                  'id': 'reasoning-1', 'format': 'anthropic-claude-v1', 'index': 0},
                 {'type': 'reasoning.summary', 'summary': 'fixture summary',
                  'id': None, 'format': None, 'index': 1},
                 {'type': 'reasoning.encrypted', 'data': 'fixture-encrypted',
                  'id': 'reasoning-3', 'format': 'openai-responses-v1', 'index': 2}],
             'tool_calls': [{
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

    def test_all_six_roles_accept_valid_text(self):
        for role in ('system', 'user', 'assistant', 'tool', 'developer', 'function'):
            for content in ('plain text', [{'type': 'text', 'text': 'text part'}]):
                with self.subTest(role=role, content_type=type(content).__name__):
                    body = valid_body()
                    message = {'role': role, 'content': content}
                    if role == 'function':
                        message['name'] = 'read'
                    if role == 'tool':
                        message['tool_call_id'] = 'call_1'
                    body['messages'] = [message]
                    self.assertIs(validate_chat_payload(body), body)

    def test_developer_and_function_reject_nested_and_nontext(self):
        # General shapes are already covered for other roles in
        # test_malicious_payloads_refused_without_leaking_values and
        # test_reasoning_details_refused_without_leaking_values.
        cases = [
            ('nested_text_part_field',
             {'content': [{'type': 'text', 'text': 'ok',
                           'image_url': {'url': SECRET}}]},
             'unsupported_content_field', 'messages[0].content[0].image_url'),
            ('nontext_part_type',
             {'content': [{'type': 'image_url', 'image_url': {'url': SECRET}}]},
             'unsupported_content_type', 'messages[0].content[0].type'),
            ('nontext_content', {'content': 42},
             'invalid_field', 'messages[0].content'),
            ('reasoning_details',
             {'reasoning_details': [{'type': 'reasoning.text', 'text': SECRET}]},
             'unsupported_message_field', 'messages[0].reasoning_details'),
        ]
        for role in ('developer', 'function'):
            for name, changes, code, field in cases:
                with self.subTest(role=role, name=name):
                    body = valid_body()
                    message = {'role': role, 'content': 'ok'}
                    if role == 'function':
                        message['name'] = 'read'
                    message.update(changes)
                    body['messages'] = [message]
                    with self.assertRaises(PayloadRejected) as raised:
                        validate_chat_payload(body)
                    error = raised.exception
                    self.assertEqual(error.code, code)
                    self.assertEqual(error.field, field)
                    self.assertNotIn(SECRET, str(error))
                    self.assertNotIn(SECRET, error.field)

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

    def test_assistant_reasoning_null_and_provider_metadata_pass(self):
        body = valid_body()
        body['messages'][2]['reasoning'] = None
        body['messages'][2]['reasoning_details'][0]['provider'] = 'fixture-provider'
        body['messages'][2]['reasoning_details'][0]['signature'] = None
        body['messages'][2]['reasoning_details'][1]['index'] = None
        self.assertIs(validate_chat_payload(body), body)

    def test_reasoning_details_refused_without_leaking_values(self):
        def detail(**changes):
            base = {'type': 'reasoning.text', 'text': 'ok', 'id': 'r1',
                    'format': 'anthropic-claude-v1', 'index': 0, 'signature': 'sig'}
            base.update(changes)
            return base

        cases = [
            ('user_details', lambda b: b['messages'][1].update({'reasoning_details': [detail()]}),
             'unsupported_message_field', 'messages[1].reasoning_details'),
            ('user_reasoning', lambda b: b['messages'][1].update({'reasoning': 'x'}),
             'unsupported_message_field', 'messages[1].reasoning'),
            ('tool_reasoning', lambda b: b['messages'][3].update({'reasoning': 'x'}),
             'unsupported_message_field', 'messages[3].reasoning'),
            ('reasoning_dict', lambda b: b['messages'][2].update(
                {'reasoning': {'fetch': 'https://evil.invalid/' + SECRET}}),
             'invalid_field', 'messages[2].reasoning'),
            ('details_dict', lambda b: b['messages'][2].update(
                {'reasoning_details': {'fetch': SECRET}}),
             'invalid_field', 'messages[2].reasoning_details'),
            ('details_null', lambda b: b['messages'][2].update({'reasoning_details': None}),
             'invalid_field', 'messages[2].reasoning_details'),
            ('detail_string', lambda b: b['messages'][2].update({'reasoning_details': [SECRET]}),
             'invalid_field', 'messages[2].reasoning_details[0]'),
            ('role_array', lambda b: b['messages'][2].update(role=[]),
             'invalid_field', 'messages[2].role'),
            ('detail_type_object', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(type={})]}),
             'unsupported_reasoning_type', 'messages[2].reasoning_details[0].type'),
            ('detail_bad_type', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(type='reasoning.file')]}),
             'unsupported_reasoning_type', 'messages[2].reasoning_details[0].type'),
            ('detail_missing_text', lambda b: b['messages'][2].update(
                {'reasoning_details': [{'type': 'reasoning.text', 'signature': 's'}]}),
             'invalid_field', 'messages[2].reasoning_details[0].text'),
            ('detail_nested_file_text', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(text={'file': {'file_id': SECRET}})]}),
             'invalid_field', 'messages[2].reasoning_details[0].text'),
            ('detail_number_summary', lambda b: b['messages'][2].update(
                {'reasoning_details': [{'type': 'reasoning.summary', 'summary': 42}]}),
             'invalid_field', 'messages[2].reasoning_details[0].summary'),
            ('detail_cross_payload', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(summary='x')]}),
             'unsupported_reasoning_field', 'messages[2].reasoning_details[0].summary'),
            ('detail_extra_fetch', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(fetch={'url': 'https://evil.invalid/' + SECRET})]}),
             'unsupported_reasoning_field', 'messages[2].reasoning_details[0].fetch'),
            ('detail_extra_image', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(image_url={'url': SECRET})]}),
             'unsupported_reasoning_field', 'messages[2].reasoning_details[0].image_url'),
            ('detail_signature_dict', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(signature={'url': SECRET})]}),
             'invalid_field', 'messages[2].reasoning_details[0].signature'),
            ('detail_id_list', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(id=[SECRET])]}),
             'invalid_field', 'messages[2].reasoning_details[0].id'),
            ('detail_index_bool', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(index=True)]}),
             'invalid_field', 'messages[2].reasoning_details[0].index'),
            ('detail_index_negative', lambda b: b['messages'][2].update(
                {'reasoning_details': [detail(index=-1)]}),
             'invalid_field', 'messages[2].reasoning_details[0].index'),
            ('encrypted_missing_data', lambda b: b['messages'][2].update(
                {'reasoning_details': [{'type': 'reasoning.encrypted', 'id': 'r'}]}),
             'invalid_field', 'messages[2].reasoning_details[0].data'),
        ]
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


class ReservedNamespaceTests(unittest.TestCase):
    def test_reserved_namespaces_rejected_without_lookup_or_paid_dispatch(self):
        cases = [
            ('opencode/example', ROUTE),
            (MODEL, 'opencode-legacy'),
            ('opencode/example', 'opencode-legacy'),
        ]
        for model, route in cases:
            with self.subTest(model=model, route=route):
                with patch.object(gateway, 'catalog') as catalog_mock, \
                        patch.object(gateway, 'pilot_key') as key_mock, \
                        patch.object(gateway, 'upstream') as upstream_mock:
                    with self.assertRaises(ValueError):
                        gateway.model_settings(model, route, 'high')
                    with self.assertRaises(ValueError):
                        gateway.enforce_route_policy(model, route)
                    with self.assertRaises(ValueError):
                        gateway.endpoint_limits({'model': model, 'route': route})
                    with self.assertRaises(ValueError):
                        gateway.LiveGateway(Path('unused-usage.json'), model, route, 'high')
                    with self.assertRaises(ValueError):
                        gateway.route_privacy(model, [{'tag': route}])
                    catalog_mock.assert_not_called()
                    key_mock.assert_not_called()
                    upstream_mock.assert_not_called()

    def test_invalid_saved_ids_rejected_before_lookups_or_credentials(self):
        cases = [
            ('example/subagent-batch', ROUTE),
            ('example/subagent:batch', ROUTE),
            ('example/subagent:online', ROUTE),
            ('example/subagent/batch', ROUTE),
            ('EXAMPLE/subagent', ROUTE),
            ('subagent', ROUTE),
            (None, ROUTE),
            (MODEL, 'approved/batch'),
            (MODEL, 'approved/subagent-batch'),
            (MODEL, 'approved/global:batch'),
            (MODEL, 'approved/global:online'),
            (MODEL, 'approved/global/extra'),
            (MODEL, 'APPROVED/global'),
            (MODEL, ''),
            (MODEL, None),
        ]
        for model, route in cases:
            with self.subTest(model=model, route=route):
                with patch.object(gateway, 'catalog') as catalog_mock, \
                        patch.object(gateway, 'pilot_key') as key_mock, \
                        patch.object(gateway, 'upstream') as upstream_mock:
                    with self.assertRaises(ValueError):
                        gateway.model_settings(model, route, 'high')
                    with self.assertRaises(ValueError):
                        gateway.enforce_route_policy(model, route)
                    with self.assertRaises(ValueError):
                        gateway.endpoint_limits({'model': model, 'route': route})
                    with self.assertRaises(ValueError):
                        gateway.LiveGateway(Path('unused-usage.json'), model, route, 'high')
                    catalog_mock.assert_not_called()
                    key_mock.assert_not_called()
                    upstream_mock.assert_not_called()

    def test_openrouter_settings_use_real_policy(self):
        settings = gateway.model_settings(
            'example/subagent', 'meta', 'high',
            privacy={'blocked_models': ['other/model']})
        self.assertEqual(settings['model'], 'example/subagent')
        self.assertEqual(settings['privacy']['blocked_models'], ['other/model'])

    def test_blocked_paid_model_cannot_dispatch(self):
        blocked = {'blocked_models': [MODEL]}
        with patch.object(gateway, 'catalog') as catalog_mock, \
                patch.object(gateway, 'pilot_key') as key_mock, \
                patch.object(gateway, 'upstream') as upstream_mock:
            with self.assertRaises(ValueError):
                gateway.model_settings(MODEL, ROUTE, 'high', privacy=blocked)
            with self.assertRaises(ValueError):
                gateway.enforce_route_policy(MODEL, ROUTE, blocked)
            with self.assertRaises(ValueError):
                gateway.endpoint_limits(
                    {'model': MODEL, 'route': ROUTE, 'privacy': blocked})
            with self.assertRaises(ValueError):
                gateway.LiveGateway(Path('unused-usage.json'), MODEL, ROUTE, 'high',
                                    privacy=blocked)
            catalog_mock.assert_not_called()
            key_mock.assert_not_called()
            upstream_mock.assert_not_called()


class GatewayForwardingTests(unittest.TestCase):
    def post(self, broker, payload):
        request = urllib.request.Request(
            broker.url + '/chat/completions', json.dumps(payload).encode(),
            {'Authorization': 'Bearer ' + broker.token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())

    def live_broker(self, answer):
        stack = ExitStack()
        self.addCleanup(stack.close)
        evidence = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'usage.json'
        fake = stack.enter_context(ScriptedProvider(answer, cost=.001))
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
        stack.enter_context(patch.object(gateway, 'ORIGIN', fake.url.removesuffix('/v1')))
        stack.enter_context(patch.object(gateway, 'pilot_key', return_value='fixture-key'))
        broker = stack.enter_context(gateway.LiveGateway(evidence, MODEL, ROUTE, 'high'))
        return broker, fake

    def test_refused_before_forwarding_and_valid_payload_forwarded(self):
        broker, fake = self.live_broker(
            lambda _: {'role': 'assistant', 'content': 'Done'})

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
        self.assertEqual(forwarded['messages'][2]['reasoning_details'],
                         payload['messages'][2]['reasoning_details'])
        self.assertEqual(forwarded['messages'][2]['reasoning'],
                         payload['messages'][2]['reasoning'])
        self.assertEqual(forwarded['messages'][2]['tool_calls'],
                         payload['messages'][2]['tool_calls'])
        self.assertEqual(forwarded['messages'][3],
                         payload['messages'][3])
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

    def test_tool_continuation_round_trip_and_mutation_refused_before_upstream(self):
        reasoning_details = copy.deepcopy(valid_body()['messages'][2]['reasoning_details'])

        def answer(body):
            if any(message.get('role') == 'tool' for message in body['messages']):
                return {'role': 'assistant', 'content': 'Done after tool'}
            return {'role': 'assistant', 'content': None,
                    'reasoning_details': copy.deepcopy(reasoning_details),
                    'tool_calls': [{'id': 'call_42', 'type': 'function',
                                    'function': {'name': 'read',
                                                 'arguments': '{"path": "app.py"}'}}]}

        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / 'usage.json'
            with ScriptedProvider(answer, cost=.001) as fake:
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
                        first = valid_body()
                        first['messages'] = [{'role': 'user', 'content': 'Read app.py'}]
                        first['stream'] = False
                        result = self.post(broker, first)
                        message = result['choices'][0]['message']
                        self.assertEqual(message['tool_calls'][0]['id'], 'call_42')
                        self.assertEqual(message['reasoning_details'], reasoning_details)
                        self.assertEqual(len(fake.requests), 1)
                        self.assertEqual(fake.requests[0]['messages'],
                                         [{'role': 'user', 'content': 'Read app.py'}])

                        continuation = copy.deepcopy(first)
                        continuation['messages'] = [
                            {'role': 'user', 'content': 'Read app.py'},
                            {'role': 'assistant', 'content': message.get('content'),
                             'reasoning_details': copy.deepcopy(message['reasoning_details']),
                             'tool_calls': copy.deepcopy(message['tool_calls'])},
                            {'role': 'tool', 'tool_call_id': 'call_42',
                             'content': 'file body'}]

                        mutated = copy.deepcopy(continuation)
                        mutated['messages'][1]['reasoning_details'][0]['fetch'] = {
                            'url': 'https://evil.invalid/' + SECRET}
                        with self.assertRaises(urllib.error.HTTPError) as raised:
                            self.post(broker, mutated)
                        detail = raised.exception.read().decode()
                        raised.exception.close()
                        self.assertEqual(raised.exception.code, 400)
                        self.assertEqual(json.loads(detail)['error']['code'],
                                         'unsupported_reasoning_field')
                        self.assertEqual(json.loads(detail)['error']['field'],
                                         'messages[1].reasoning_details[0].fetch')
                        self.assertNotIn(SECRET, detail)
                        self.assertNotIn('evil.invalid', detail)
                        self.assertEqual(len(fake.requests), 1)
                        self.assertEqual(broker.requests, 1)

                        result = self.post(broker, continuation)
                        self.assertEqual(result['choices'][0]['message']['content'],
                                         'Done after tool')
                        self.assertEqual(len(fake.requests), 2)
                        forwarded = fake.requests[1]
                        self.assertEqual(forwarded['messages'][1]['reasoning_details'],
                                         reasoning_details)
                        self.assertEqual(forwarded['messages'][1]['tool_calls'],
                                         message['tool_calls'])
                        self.assertEqual(forwarded['messages'][2],
                                         continuation['messages'][2])
                        self.assertEqual(broker.requests, 2)

    def test_developer_and_function_roles_forwarded_and_refused_before_upstream(self):
        broker, fake = self.live_broker(
            lambda _: {'role': 'assistant', 'content': 'Done'})
        refused = [
            ('developer', {'role': 'developer', 'content': [
                {'type': 'text', 'text': 'ok', 'image_url': {'url': SECRET}}]},
             'unsupported_content_field', 'messages[0].content[0].image_url'),
            ('function', {'role': 'function', 'name': 'read', 'content': 42},
             'invalid_field', 'messages[0].content'),
        ]
        for role, message, code, field in refused:
            with self.subTest(role=role, field=field):
                payload = {'model': MODEL, 'messages': [message], 'stream': False}
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    self.post(broker, payload)
                detail = raised.exception.read().decode()
                raised.exception.close()
                self.assertEqual(raised.exception.code, 400)
                error = json.loads(detail)['error']
                self.assertEqual(error['code'], code)
                self.assertEqual(error['field'], field)
                self.assertNotIn(SECRET, detail)
                self.assertEqual(fake.requests, [])
                self.assertEqual(broker.requests, 0)

        for role in ('developer', 'function'):
            with self.subTest(role=role, name='valid_text_forwarded'):
                message = {'role': role, 'content': 'valid text'}
                if role == 'function':
                    message['name'] = 'read'
                payload = {'model': MODEL, 'messages': [message], 'stream': False}
                result = self.post(broker, payload)
                self.assertEqual(result['choices'][0]['message']['content'], 'Done')
                self.assertEqual(fake.requests[-1]['messages'], [message])
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(broker.requests, 2)


if __name__ == '__main__':
    unittest.main()
