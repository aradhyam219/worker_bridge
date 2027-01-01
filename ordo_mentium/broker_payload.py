"""Validate subagent chat payloads before any upstream forwarding."""
import math
import re

_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,31}')
_ROLES = {'system', 'user', 'assistant', 'tool', 'developer', 'function'}
_IGNORED = {'models', 'plugins', 'preset', 'web_search_options', 'transforms',
            'route', 'provider', 'reasoning_effort', 'reasoning',
            'service_tier', 'usage'}
_FIELDS = _IGNORED | {
    'model', 'messages', 'tools', 'tool_choice', 'stream', 'stream_options',
    'max_tokens', 'max_completion_tokens', 'temperature', 'top_p', 'top_k',
    'presence_penalty', 'frequency_penalty', 'repetition_penalty', 'seed',
    'stop', 'n', 'logprobs', 'top_logprobs', 'parallel_tool_calls',
    'response_format', 'verbosity', 'prompt_cache_key',
}
_MESSAGE_FIELDS = {'role', 'content', 'name', 'tool_calls', 'tool_call_id',
                   'reasoning', 'reasoning_details'}
_REASONING_PAYLOAD = {'reasoning.text': 'text', 'reasoning.summary': 'summary',
                      'reasoning.encrypted': 'data'}
_REASONING_META = {'id', 'format', 'provider', 'model', 'signature'}


class PayloadRejected(ValueError):
    def __init__(self, field, code, message):
        super().__init__(message)
        self.field = field
        self.code = code


def _path(base, key):
    name = key if isinstance(key, str) and _NAME.fullmatch(key) else '?'
    return f'{base}.{name}'


def _fail(field, code, text):
    raise PayloadRejected(field, code, f'Unsupported {text} at {field}')


def _invalid(field):
    _fail(field, 'invalid_field', 'value')


def _unknown(value, allowed, base, code):
    for key in value:
        if key not in allowed:
            _fail(_path(base, key), code, 'field')


def _text(value, field):
    if not isinstance(value, str):
        _invalid(field)


def _name_text(value, field):
    _text(value, field)
    if not value:
        _invalid(field)


def _number(value, field, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _invalid(field)
    if low is not None and value < low or high is not None and value > high:
        _invalid(field)


def _int(value, field, low=None, high=None):
    if isinstance(value, bool) or type(value) is not int:
        _invalid(field)
    if low is not None and value < low or high is not None and value > high:
        _invalid(field)


def _content(value, field):
    if value is None or isinstance(value, str):
        return
    if not isinstance(value, list):
        _invalid(field)
    for index, part in enumerate(value):
        at = f'{field}[{index}]'
        if not isinstance(part, dict):
            _invalid(at)
        if part.get('type') != 'text':
            _fail(f'{at}.type', 'unsupported_content_type', 'content type')
        _unknown(part, {'type', 'text'}, at, 'unsupported_content_field')
        if 'text' not in part:
            _invalid(f'{at}.text')
        _text(part['text'], f'{at}.text')


def _tool_call(value, field):
    if not isinstance(value, dict):
        _invalid(field)
    _unknown(value, {'id', 'type', 'function', 'index'}, field, 'unsupported_tool_field')
    if value.get('type') != 'function':
        _fail(f'{field}.type', 'unsupported_tool_type', 'tool type')
    _name_text(value.get('id'), f'{field}.id')
    if 'index' in value:
        _int(value['index'], f'{field}.index', 0)
    function = value.get('function')
    at = f'{field}.function'
    if not isinstance(function, dict):
        _invalid(at)
    _unknown(function, {'name', 'arguments'}, at, 'unsupported_tool_field')
    _name_text(function.get('name'), f'{at}.name')
    _text(function.get('arguments'), f'{at}.arguments')


def _reasoning_details(value, field):
    if not isinstance(value, list):
        _invalid(field)
    for index, detail in enumerate(value):
        at = f'{field}[{index}]'
        if not isinstance(detail, dict):
            _invalid(at)
        kind = detail.get('type')
        payload = _REASONING_PAYLOAD.get(kind) if isinstance(kind, str) else None
        if payload is None:
            _fail(f'{at}.type', 'unsupported_reasoning_type', 'reasoning type')
        _unknown(detail, {'type', payload, 'index'} | _REASONING_META,
                 at, 'unsupported_reasoning_field')
        if payload not in detail:
            _invalid(f'{at}.{payload}')
        _text(detail[payload], f'{at}.{payload}')
        for name in _REASONING_META:
            if name in detail and detail[name] is not None:
                _text(detail[name], f'{at}.{name}')
        if detail.get('index') is not None:
            _int(detail['index'], f'{at}.index', 0)


def _messages(value):
    if not isinstance(value, list) or not value:
        _invalid('messages')
    for index, message in enumerate(value):
        at = f'messages[{index}]'
        if not isinstance(message, dict):
            _invalid(at)
        _unknown(message, _MESSAGE_FIELDS, at, 'unsupported_message_field')
        if not isinstance(message.get('role'), str) or message['role'] not in _ROLES:
            _invalid(f'{at}.role')
        if message.get('role') != 'assistant':
            for name in ('reasoning_details', 'reasoning'):
                if name in message:
                    _fail(f'{at}.{name}', 'unsupported_message_field', 'field')
        elif 'reasoning' in message and message['reasoning'] is not None:
            _text(message['reasoning'], f'{at}.reasoning')
        if 'reasoning_details' in message:
            _reasoning_details(message['reasoning_details'], f'{at}.reasoning_details')
        if 'content' not in message and 'tool_calls' not in message:
            _invalid(f'{at}.content')
        if 'content' in message:
            _content(message['content'], f'{at}.content')
        if 'name' in message:
            _text(message['name'], f'{at}.name')
        if 'tool_call_id' in message:
            _text(message['tool_call_id'], f'{at}.tool_call_id')
        calls = message.get('tool_calls')
        if calls is not None:
            if not isinstance(calls, list):
                _invalid(f'{at}.tool_calls')
            for slot, call in enumerate(calls):
                _tool_call(call, f'{at}.tool_calls[{slot}]')


def _tools(value):
    if value is None:
        return
    if not isinstance(value, list):
        _invalid('tools')
    for index, tool in enumerate(value):
        at = f'tools[{index}]'
        if not isinstance(tool, dict):
            _invalid(at)
        if tool.get('type') != 'function':
            _fail(f'{at}.type', 'unsupported_tool_type', 'tool type')
        _unknown(tool, {'type', 'function'}, at, 'unsupported_tool_field')
        function = tool.get('function')
        where = f'{at}.function'
        if not isinstance(function, dict):
            _invalid(where)
        _unknown(function, {'name', 'description', 'parameters', 'strict'},
                 where, 'unsupported_tool_field')
        _name_text(function.get('name'), f'{where}.name')
        if function.get('description') is not None:
            _text(function['description'], f'{where}.description')
        if function.get('strict') is not None and type(function['strict']) is not bool:
            _invalid(f'{where}.strict')
        if function.get('parameters') is not None and not isinstance(function['parameters'], dict):
            _invalid(f'{where}.parameters')


def validate_chat_payload(body):
    if not isinstance(body, dict):
        _invalid('$')
    _unknown(body, _FIELDS, '$', 'unsupported_field')
    _name_text(body.get('model'), 'model')
    _messages(body.get('messages'))
    _tools(body.get('tools'))
    if body.get('tool_choice') not in (None, 'auto', 'none'):
        _fail('tool_choice', 'unsupported_tool_choice', 'tool choice')
    if body.get('stream') is not None and type(body['stream']) is not bool:
        _invalid('stream')
    if body.get('parallel_tool_calls') is not None and type(body['parallel_tool_calls']) is not bool:
        _invalid('parallel_tool_calls')
    if body.get('logprobs') is not None and type(body['logprobs']) is not bool:
        _invalid('logprobs')
    if 'max_tokens' in body and body['max_tokens'] is not None:
        _int(body['max_tokens'], 'max_tokens', 1)
    if 'max_completion_tokens' in body and body['max_completion_tokens'] is not None:
        _int(body['max_completion_tokens'], 'max_completion_tokens', 1)
    if 'temperature' in body and body['temperature'] is not None:
        _number(body['temperature'], 'temperature', 0, 2)
    if 'top_p' in body and body['top_p'] is not None:
        _number(body['top_p'], 'top_p', 0, 1)
    if 'top_k' in body and body['top_k'] is not None:
        _int(body['top_k'], 'top_k', 1)
    for field in ('presence_penalty', 'frequency_penalty', 'repetition_penalty'):
        if field in body and body[field] is not None:
            _number(body[field], field, -2, 2)
    if 'seed' in body and body['seed'] is not None:
        _int(body['seed'], 'seed')
    if 'n' in body and body['n'] is not None and body['n'] != 1:
        _invalid('n')
    if 'top_logprobs' in body and body['top_logprobs'] is not None:
        _int(body['top_logprobs'], 'top_logprobs', 0, 20)
    if 'prompt_cache_key' in body and body['prompt_cache_key'] is not None:
        _text(body['prompt_cache_key'], 'prompt_cache_key')
    if body.get('verbosity') not in (None, 'low', 'medium', 'high'):
        _invalid('verbosity')
    stop = body.get('stop')
    if stop is not None and not isinstance(stop, str):
        if not isinstance(stop, list) or any(not isinstance(item, str) for item in stop):
            _invalid('stop')
    options = body.get('stream_options')
    if options is not None:
        if not isinstance(options, dict):
            _invalid('stream_options')
        _unknown(options, {'include_usage'}, 'stream_options', 'unsupported_field')
        if 'include_usage' in options and type(options['include_usage']) is not bool:
            _invalid('stream_options.include_usage')
    result = body.get('response_format')
    if result is not None:
        if not isinstance(result, dict):
            _invalid('response_format')
        if result.get('type') not in ('text', 'json_object'):
            _fail('response_format.type', 'unsupported_field', 'field')
        _unknown(result, {'type'}, 'response_format', 'unsupported_field')
    return body
