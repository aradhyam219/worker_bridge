"""Local OpenRouter credential broker with bounded request counts and usage logging."""
import argparse
import hashlib
from datetime import datetime, timezone
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from worker_bridge.provider import MODEL
from worker_bridge.windows import pilot_key


ORIGIN = 'https://openrouter.ai/api/v1'
REQUEST_LIMIT = 20
BUDGET_EXHAUSTED = 'Worker inference request limit reached'
REQUEST_TOO_LARGE = 'Worker request exceeds its byte allowance'


def model_settings(model, route, effort):
    if not re.fullmatch(r'[a-z0-9_.-]+/[a-z0-9_.-]+', model) or 'batch' in model.split('-'):
        raise ValueError('Expected a standard online OpenRouter model ID')
    if not re.fullmatch(r'[a-z0-9_.-]+(?:/[a-z0-9_.-]+)?', route) or 'batch' in re.split(r'[-/]', route):
        raise ValueError('Expected a standard online OpenRouter provider route')
    if effort not in ('low', 'medium', 'high', 'max'):
        raise ValueError('Select low, medium, high or max reasoning')
    return {'model': model, 'route': route, 'effort': effort}


def catalog(path):
    with urllib.request.build_opener(NoRedirect()).open(ORIGIN + path, timeout=10) as response:
        return json.load(response)['data']


def endpoint_limits(settings):
    data = catalog(f"/models/{settings['model']}/endpoints")
    rows = [row for row in data['endpoints'] if row.get('tag') == settings['route']
            and row.get('service_tier') in (None, 'default')
            and 'tools' in row.get('supported_parameters', [])]
    if not rows:
        raise ValueError('The selected route is not a listed online tool-calling endpoint')
    contexts = [row.get('context_length') for row in rows]
    if any(type(value) is not int or value < 2 for value in contexts):
        raise ValueError('The selected endpoint has no usable context length')
    context = min(contexts)
    prompt = min(row.get('max_prompt_tokens') or context for row in rows)
    completion = min(row.get('max_completion_tokens') or max(1, context // 4) for row in rows)
    return {'context': context, 'prompt': min(prompt, context - 1),
            'completion': min(completion, context - 1)}


def call_limits(endpoint, effort, request_bytes=None, output_tokens=None):
    context = endpoint['context']
    default_output = {'low': 4096, 'medium': 8192, 'high': 16384, 'max': 32768}[effort]
    output = min(default_output, endpoint['completion'], max(1, context // 4)) if output_tokens is None else output_tokens
    if not 1 <= output <= endpoint['completion']:
        raise ValueError(f"Output allowance must be 1 to {endpoint['completion']} tokens for this route")
    prompt = min(endpoint['prompt'], context - output)
    # JSON includes tool declarations, escaped text and message framing. The byte
    # guard bounds transport memory. The endpoint applies its own tokenizer.
    transport_limit = max(65536, 16 * prompt)
    byte_limit = transport_limit if request_bytes is None else request_bytes
    if not 1 <= byte_limit <= transport_limit:
        raise ValueError(f'Request byte allowance must be 1 to {transport_limit} for this route and output allowance')
    return {'request_bytes': byte_limit, 'output_tokens': output,
            'prompt_tokens': prompt, 'context': min(context, prompt + output)}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def upstream(opener, key, path, body=None, *, timeout=45):
    headers = {'Authorization': 'Bearer ' + key}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers['Content-Type'] = 'application/json'
    return opener.open(urllib.request.Request(ORIGIN + path, payload, headers), timeout=timeout)


def read_usage(evidence):
    if not evidence.is_file():
        return {}
    return {row['generation']: row for row in json.loads(evidence.read_text(encoding='utf-8'))}


def key_metadata(key, opener=None):
    opener = opener or urllib.request.build_opener(NoRedirect())
    with upstream(opener, key, '/key') as response:
        data = json.load(response)['data']
    return {field: data.get(field) for field in ('limit', 'limit_reset', 'limit_remaining', 'usage')}


def write_usage(evidence, records):
    staged = evidence.with_suffix('.tmp')
    staged.write_text(json.dumps(list(records.values()), indent=2), encoding='utf-8')
    staged.replace(evidence)


def generation_costs(generations, fingerprint=None):
    """Query billing metadata only. Leave unsettled or unrecognizable IDs pending."""
    try:
        key = pilot_key()
    except (OSError, ValueError):
        return {}
    if fingerprint is not None and hashlib.sha256(key.encode()).hexdigest() != fingerprint:
        return {}
    opener = urllib.request.build_opener(NoRedirect())
    costs = {}
    for generation in generations:
        if re.fullmatch(r'gen-[a-zA-Z0-9-]{1,124}', generation) is None:
            continue
        query = urllib.parse.urlencode({'id': generation})
        try:
            with upstream(opener, key, '/generation?' + query, timeout=3) as response:
                data = json.load(response)['data']
            cost = data.get('total_cost')
            if data.get('id') == generation and type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
                costs[generation] = cost
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (401, 403, 429):
                break
        except (OSError, ValueError, KeyError, AttributeError):
            continue
    return costs


class LiveGateway:
    def __init__(self, evidence: Path, model: str, route: str, effort: str, *,
                 request_limit=REQUEST_LIMIT, request_counter=None, pilot_key_cap=None, limits=None):
        if pilot_key_cap is not None and (not math.isfinite(pilot_key_cap) or pilot_key_cap <= 0):
            raise ValueError('The pilot key cap must be a positive USD amount')
        key = pilot_key()
        opener = urllib.request.build_opener(NoRedirect())

        def budget():
            return key_metadata(key, opener)

        self.budget = budget
        initial = budget()
        remaining = initial['limit_remaining']
        if remaining is not None and remaining <= 0:
            raise ValueError('The OpenRouter key has reached its spending limit')
        if pilot_key_cap is not None and (
                initial['limit'] is None or initial['limit'] > pilot_key_cap
                or initial['limit_reset'] is not None or remaining is None):
            raise ValueError(f'This pilot requires an OpenRouter lifetime key cap of at most ${pilot_key_cap:g}')

        self.initial = initial
        self.requests = int(request_counter.read_text()) if request_counter and request_counter.exists() else 0
        self.token = secrets.token_urlsafe(24)
        self.records = read_usage(evidence)
        self.key_fingerprint = hashlib.sha256(key.encode()).hexdigest()
        if any(row.get('key_fingerprint') not in (None, self.key_fingerprint) and row['usage'].get('cost') is None
               for row in self.records.values()):
            raise ValueError('A previous credential has unresolved charges. Reconcile them before resuming this worker.')
        self.lock = threading.Lock()
        self.closed = False
        self.exhausted = False
        self.size_error = None
        self.provider_error = None
        self.request_limit = request_limit
        self.limits = limits or {'request_bytes': 300_000, 'output_tokens': 8192, 'context': 1048576}
        parent = self

        def record(generation, usage, provider, request_bytes, output_tokens):
            if generation:
                with parent.lock:
                    if parent.closed:
                        return
                    existing = parent.records.get(generation)
                    if existing is not None and not usage:
                        return
                    row = existing or {'generation': generation, 'model': model, 'route': route,
                                       'effort': effort, 'time': datetime.now(timezone.utc).isoformat(),
                                       'request_bytes': request_bytes, 'max_output_tokens': output_tokens, 'usage': {},
                                       'key_fingerprint': parent.key_fingerprint}
                    row['provider'] = provider or row.get('provider')
                    row['usage'].update(usage or {})
                    parent.records[generation] = row
                    write_usage(evidence, parent.records)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def authorized(self):
                return secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + parent.token)

            def reply(self, status, body):
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                if self.authorized() and self.path in ('/v1/models', '/v1/models/user'):
                    self.reply(200, {'object': 'list', 'data': [{'id': model, 'object': 'model',
                        'context_length': parent.limits['context'], 'supported_parameters': ['tools', 'reasoning']}]})
                else:
                    self.reply(404, {'error': {'message': 'Pilot endpoint unavailable'}})

            def do_POST(self):
                if not self.authorized() or self.path != '/v1/chat/completions':
                    self.reply(403, {'error': {'message': 'Pilot endpoint unavailable'}})
                    return
                try:
                    length = int(self.headers.get('Content-Length', 0))
                except ValueError:
                    length = 0
                limits = parent.limits
                if not 0 < length <= limits['request_bytes']:
                    parent.size_error = f'{REQUEST_TOO_LARGE} ({length} > {limits["request_bytes"]} bytes)'
                    self.reply(413, {'error': {'message': parent.size_error}})
                    return
                try:
                    body = json.loads(self.rfile.read(length))
                except (UnicodeError, ValueError):
                    self.reply(400, {'error': {'message': 'Expected a JSON completion request'}})
                    return
                if not isinstance(body, dict):
                    self.reply(400, {'error': {'message': 'Expected a JSON completion object'}})
                    return
                if body.get('model') != model:
                    self.reply(403, {'error': {'message': 'Unexpected model for pilot'}})
                    return
                if body.get('service_tier') not in (None, 'default'):
                    self.reply(403, {'error': {'message': 'Pilot requires standard online requests'}})
                    return
                if body.pop('tool_choice', None) not in (None, 'auto', 'none'):
                    self.reply(400, {'error': {'message': 'Pilot requires automatic tool selection'}})
                    return
                with parent.lock:
                    if parent.closed:
                        self.reply(503, {'error': {'message': 'The local broker is shutting down'}})
                        return
                    if parent.requests >= parent.request_limit:
                        parent.exhausted = True
                        self.reply(400, {'error': {'code': 'pilot_request_limit', 'message': BUDGET_EXHAUSTED}})
                        return
                    parent.size_error = None
                    parent.provider_error = None
                    parent.requests += 1
                    if request_counter is not None:
                        staged = request_counter.with_suffix('.tmp')
                        staged.write_text(str(parent.requests), encoding='ascii')
                        staged.replace(request_counter)
                requested_output = body.get('max_completion_tokens') or body.get('max_tokens')
                output_tokens = limits['output_tokens']
                if type(requested_output) is int and requested_output > 0:
                    output_tokens = min(requested_output, output_tokens)
                for field in ('models', 'plugins', 'transforms', 'route', 'provider', 'reasoning_effort',
                              'max_completion_tokens', 'service_tier'):
                    body.pop(field, None)
                body.update(provider={'only': [route], 'allow_fallbacks': False, 'require_parameters': True},
                            reasoning={'effort': effort}, max_tokens=output_tokens, usage={'include': True})
                try:
                    response = upstream(opener, key, '/chat/completions', body)
                except urllib.error.HTTPError as error:
                    parent.provider_error = f'OpenRouter rejected the worker request (HTTP {error.code})'
                    self.reply(error.code, {'error': {'message': parent.provider_error}})
                    return
                except OSError:
                    parent.provider_error = 'OpenRouter connection failed'
                    self.reply(502, {'error': {'message': parent.provider_error}})
                    return
                with response:
                    content_type = response.headers.get_content_type()
                    self.send_response(response.status)
                    self.send_header('Content-Type', content_type)
                    self.end_headers()
                    if content_type == 'text/event-stream':
                        generation = None
                        serving_provider = None
                        for line in response:
                            if line.startswith(b'data: {'):
                                packet = json.loads(line[6:])
                                response_id = packet.get('id') or generation
                                serving_provider = packet.get('provider') or serving_provider
                                usage = packet.get('usage')
                                if response_id != generation or usage:
                                    record(response_id, usage, serving_provider, length, output_tokens)
                                generation = response_id
                            self.wfile.write(line)
                            self.wfile.flush()
                    else:
                        packet = json.load(response)
                        record(packet.get('id'), packet.get('usage'), packet.get('provider'), length, output_tokens)
                        self.wfile.write(json.dumps(packet).encode())

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True).start()
        return self

    def __exit__(self, *_):
        with self.lock:
            self.closed = True
        self.server.shutdown()
        self.server.server_close()


def main():
    from worker_bridge.acp import RUNTIME
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['check', 'serve'])
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--route', default='meta')
    parser.add_argument('--effort', choices=['low', 'medium', 'high', 'max'], default='max')
    parser.add_argument('--pilot-key-cap', type=float, metavar='USD',
                        help='Require a provider-side lifetime cap at or below this amount for the paid pilot')
    args = parser.parse_args()
    try:
        model_settings(args.model, args.route, args.effort)
    except ValueError as error:
        parser.error(str(error))
    directory = RUNTIME / 'live'
    directory.mkdir(parents=True, exist_ok=True)
    try:
        gateway = LiveGateway(directory / 'usage.json', args.model, args.route, args.effort,
                              pilot_key_cap=args.pilot_key_cap)
    except urllib.error.HTTPError as error:
        parser.exit(1, f'OpenRouter key validation failed (HTTP {error.code}).\n')
    except ValueError as error:
        parser.error(str(error))
    print('Verified OpenRouter pilot budget:', json.dumps(gateway.initial), flush=True)
    if args.operation == 'check':
        gateway.server.server_close()
        return
    state = directory / 'gateway.json'
    stop = directory / 'stop'
    stop.unlink(missing_ok=True)
    with gateway:
        state.write_text(json.dumps({'url': gateway.url, 'token': gateway.token,
                                     'model': args.model, 'route': args.route, 'effort': args.effort}),
                         encoding='utf-8')
        try:
            for _ in range(480):
                if stop.exists():
                    break
                time.sleep(1)
            print('Final OpenRouter pilot budget:', json.dumps(gateway.budget()), flush=True)
        finally:
            state.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
