"""Local OpenRouter credential broker with bounded request counts and usage logging."""
import argparse
import email.utils
import hashlib
import hmac
import http.client
from datetime import datetime, timezone
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ordo_mentium import state_store
from ordo_mentium.broker_payload import PayloadRejected, validate_chat_payload
from ordo_mentium.provider import MODEL
from ordo_mentium.privacy import (assert_route_privacy, normalize_policy,
                                   provider_policy, route_retention)
from ordo_mentium.telemetry import prompt_diagnostics
from ordo_mentium.host import pilot_key


ORIGIN = 'https://openrouter.ai/api/v1'
REQUEST_LIMIT = 20
BUDGET_EXHAUSTED = 'Subagent inference request limit reached'
REQUEST_TOO_LARGE = 'Subagent request exceeds its byte allowance'

# Catalog GETs retry at most once. Broker POSTs get one reconnect only
# on a proven pre-send failure; ambiguous failures are never replayed.
CATALOG_TOTAL_TIMEOUT = 10.0
POST_TOTAL_TIMEOUT = 45.0
CATALOG_RETRY_BACKOFF = 0.5
CATALOG_MAX_RETRY_DELAY = 5.0
TRANSIENT_HTTP_STATUSES = frozenset((429, 502, 503, 504))
_RESERVED_MODEL_PREFIX = 'opencode/'
_RESERVED_ROUTE_PREFIX = 'opencode-'


def _reject_reserved_namespace(model, route):
    if (isinstance(model, str) and model.startswith(_RESERVED_MODEL_PREFIX)) or \
            (isinstance(route, str) and route.startswith(_RESERVED_ROUTE_PREFIX)):
        raise ValueError('Reserved opencode/ model and opencode- route namespaces are not accepted')


def _validate_model_route(model, route):
    _reject_reserved_namespace(model, route)
    if not isinstance(model, str) or not re.fullmatch(r'[a-z0-9_.-]+/[a-z0-9_.-]+', model) \
            or 'batch' in model.split('-'):
        raise ValueError('Expected a standard online OpenRouter model ID')
    if not isinstance(route, str) or not re.fullmatch(r'[a-z0-9_.-]+(?:/[a-z0-9_.-]+)?', route) \
            or 'batch' in re.split(r'[-/]', route):
        raise ValueError('Expected a standard online OpenRouter provider route')


def _openrouter_packet(packet, generation=None):
    """Keep the first generation ID and any usage, including on error packets."""
    if not isinstance(packet, dict):
        raise ValueError('completion packet is not an object')
    packet_id = packet.get('id')
    if packet_id is not None:
        if not isinstance(packet_id, str) or not packet_id.strip():
            raise ValueError('completion packet has an invalid generation id')
        if generation is not None and packet_id != generation:
            raise ValueError('completion packet changed generation id')
        generation = packet_id
    usage = packet.get('usage')
    ok = packet.get('error') is None
    if usage is not None and not isinstance(usage, dict):
        usage = None
        ok = False
    return generation, usage, packet.get('provider'), ok


def _is_transient_connection_error(error):
    """True only for transient network failures, never permanent ones.

    Real urllib openers wrap connection failures as URLError with the
    underlying exception as ``reason``. Certificate/other SSL errors and
    DNS failures (gaierror) are permanent here, not transient; a bare
    ConnectionError/TimeoutError/SSLEOFError (e.g. RemoteDisconnected,
    a ConnectionResetError) is transient.
    """
    if isinstance(error, urllib.error.URLError):
        return isinstance(error.reason,
                          (ConnectionError, TimeoutError, ssl.SSLEOFError))
    return isinstance(error, (ConnectionError, TimeoutError, ssl.SSLEOFError))


def _is_proven_pre_send_failure(error):
    """True only for URLError wrapping ConnectionRefusedError or gaierror
    EAI_AGAIN (both pre-send); everything else fails closed."""
    if isinstance(error, urllib.error.HTTPError) \
            or not isinstance(error, urllib.error.URLError):
        return False
    reason = getattr(error, 'reason', None)
    if isinstance(reason, ConnectionRefusedError):
        return True
    return (isinstance(reason, socket.gaierror)
            and getattr(reason, 'errno', None) is not None
            and reason.errno == getattr(socket, 'EAI_AGAIN', None))


def _chat_with_single_reconnect(opener, key, body, *, monotonic=None,
                                can_retry=None):
    """POST /chat/completions; retry once on a proven pre-send failure,
    within the same overall POST_TOTAL_TIMEOUT budget."""
    if monotonic is None:
        monotonic = time.monotonic
    started = monotonic()
    try:
        # No timeout kw: relies on upstream()'s identical 45s default,
        # preserving the plain upstream(opener, key, path, body) call.
        return upstream(opener, key, '/chat/completions', body)
    except OSError as error:
        if not _is_proven_pre_send_failure(error):
            raise
        if can_retry is not None and not can_retry():
            raise
        remaining = POST_TOTAL_TIMEOUT - (monotonic() - started)
        if remaining <= 0:
            raise
        return upstream(opener, key, '/chat/completions', body,
                        timeout=remaining)


def parse_retry_after(value, *, now=None):
    """Return delay seconds from a Retry-After value, or None if malformed.

    Accepts delay-seconds and HTTP-date forms. Past dates yield 0.
    ``now`` may be an aware datetime (injected by tests).
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 128:
        return None
    if re.fullmatch(r'\d+', text):
        try:
            seconds = int(text)
        except ValueError:
            return None
        try:
            return float(seconds)
        except OverflowError:
            return float('inf')
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (ValueError, TypeError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if now is None:
        current = datetime.now(timezone.utc)
    else:
        current = now
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
    try:
        delta = (parsed - current).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0.0, delta)


def _retry_after(headers, *, now=None):
    """Return (delay_seconds, normalized_header) for a Retry-After header.

    ``headers`` is the standard HTTP message mapping (``HTTPError.headers``
    or a response headers object), so a plain ``.get`` suffices. The delay
    is ceilinged to whole seconds so callers never retry early, and a
    valid delay is never shortened. Absent, malformed, or non-finite
    values return None.
    """
    if headers is None:
        return None
    delay = parse_retry_after(headers.get('Retry-After'), now=now)
    if delay is None or not math.isfinite(delay):
        return None
    seconds = math.ceil(delay)
    return float(seconds), str(seconds)


def _catalog_retry_delay(error, *, remaining, now=None):
    """Bounded delay before the single catalog retry, or None to decline."""
    if remaining <= 0:
        return None
    if isinstance(error, urllib.error.HTTPError) and error.headers is not None:
        raw = error.headers.get('Retry-After')
        if raw is not None:
            delay = parse_retry_after(raw, now=now)
            # Long or malformed server-requested delays decline the retry
            # rather than falling back to a default backoff. The delay is
            # ceilinged (never shortened) before comparing with the budget.
            if delay is None or not math.isfinite(delay):
                return None
            delay = math.ceil(delay)
            if delay > CATALOG_MAX_RETRY_DELAY or delay > remaining:
                return None
            return float(delay)
    if CATALOG_RETRY_BACKOFF > remaining:
        return None
    return CATALOG_RETRY_BACKOFF


def model_settings(model, route, effort, privacy=None):
    _validate_model_route(model, route)
    if effort not in ('low', 'medium', 'high', 'max'):
        raise ValueError('Select low, medium, high or max reasoning')
    normalized = normalize_policy(privacy)
    if model in (normalized.get('blocked_models') or []):
        raise ValueError(f'The selected model is blocked: {model}')
    provider_policy(route, normalized)
    settings = {'model': model, 'route': route, 'effort': effort}
    if privacy is not None:
        settings['privacy'] = normalized
    return settings


def catalog(path, *, timeout=CATALOG_TOTAL_TIMEOUT, opener_factory=None,
            sleep=None, monotonic=None, now=None):
    """GET a catalog path, retrying once on transient failures only.

    The total wall-clock budget is ``timeout`` seconds across both
    attempts (including any Retry-After / backoff sleep), NoRedirect is
    preserved on every attempt, and permanent errors are not retried.
    """
    if type(timeout) is bool or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Catalog timeout must be a positive number of seconds')
    if opener_factory is None:
        def opener_factory():
            return urllib.request.build_opener(NoRedirect())
    if sleep is None:
        sleep = time.sleep
    if monotonic is None:
        monotonic = time.monotonic
    deadline = monotonic() + float(timeout)
    last_error = None
    for attempt in range(2):
        remaining = deadline - monotonic()
        if remaining <= 0:
            if last_error is not None:
                raise last_error
            raise TimeoutError('Catalog request exceeded its time budget')
        opener = opener_factory()
        try:
            with opener.open(ORIGIN + path, timeout=remaining) as response:
                return json.load(response)['data']
        except OSError as error:
            # HTTPError (non-2xx, per real urllib semantics) is an OSError
            # subclass with a status code; other OSErrors are classified
            # by _is_transient_connection_error.
            last_error = error
            if isinstance(error, urllib.error.HTTPError):
                transient = error.code in TRANSIENT_HTTP_STATUSES
            else:
                transient = _is_transient_connection_error(error)
            if attempt == 0 and transient:
                delay = _catalog_retry_delay(
                    error, remaining=deadline - monotonic(), now=now)
                if delay is not None:
                    if isinstance(error, urllib.error.HTTPError):
                        error.close()
                    if delay > 0:
                        sleep(delay)
                    continue
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            raise
    raise last_error  # pragma: no cover - loop always returns or raises


def route_privacy(model, rows, policy=None):
    """Describe retention eligibility for model selection without sending prompts."""
    _reject_reserved_namespace(model, None)
    rows = list(rows)
    for row in rows:
        _reject_reserved_namespace(None, row['tag'])
    try:
        zdr_rows = catalog('/endpoints/zdr')
        if not isinstance(zdr_rows, list):
            raise ValueError('Unexpected ZDR catalog')
    except (OSError, ValueError, KeyError):
        zdr_rows = None
    result = []
    for row in rows:
        route = row['tag']
        retention = route_retention(model, route, zdr_rows) if zdr_rows is not None else {
            'zdr_eligible': None, 'strict_zdr_eligible': None,
        }
        try:
            assert_route_privacy(model, route, policy, zdr_rows)
            eligible, reason = True, None
        except ValueError as error:
            eligible, reason = False, str(error)
        result.append({**row, **retention, 'privacy_eligible': eligible, 'privacy_reason': reason})
    return result


def enforce_route_policy(model, route, privacy=None):
    _validate_model_route(model, route)
    normalized = normalize_policy(privacy)
    if model in (normalized.get('blocked_models') or []):
        raise ValueError(f'The selected model is blocked: {model}')
    fields = provider_policy(route, normalized)
    if fields.get('zdr'):
        rows = catalog('/endpoints/zdr')
        if not isinstance(rows, list):
            raise ValueError('Could not verify strict ZDR route eligibility')
        assert_route_privacy(model, route, normalized, rows)
    return fields


def endpoint_limits(settings):
    enforce_route_policy(settings['model'], settings['route'], settings.get('privacy'))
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
    # Corrupt/malformed billing records raise a typed, path-identifying error
    # instead of being silently dropped or collapsed.
    rows = state_store.load(evidence, 'usage')
    return {row['generation']: row for row in rows} if rows else {}


def key_metadata(key, opener=None):
    opener = opener or urllib.request.build_opener(NoRedirect())
    with upstream(opener, key, '/key') as response:
        data = json.load(response)['data']
    return {field: data.get(field) for field in ('limit', 'limit_reset', 'limit_remaining', 'usage')}


def write_usage(evidence, records):
    state_store.save(evidence, list(records.values()), 'usage')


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
                 request_limit=REQUEST_LIMIT, request_counter=None, pilot_key_cap=None, limits=None,
                 privacy=None):
        if effort not in ('low', 'medium', 'high', 'max'):
            raise ValueError('Select low, medium, high or max reasoning')
        record_privacy = normalize_policy(privacy)
        pinned_provider = enforce_route_policy(model, route, privacy)
        if pilot_key_cap is not None and (not math.isfinite(pilot_key_cap) or pilot_key_cap <= 0):
            raise ValueError('The pilot key cap must be a positive USD amount')
        key = pilot_key()
        if pinned_provider.get('zdr') and hashlib.sha256(key.encode()).hexdigest() != privacy['strict_key_fingerprint']:
            raise ValueError('OpenRouter credential changed; reconfirm strict account ZDR-only settings')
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
        self.requests = state_store.load_counter(request_counter) if request_counter else 0
        self.token = secrets.token_urlsafe(24)
        self.records = read_usage(evidence)
        self.key_fingerprint = hashlib.sha256(key.encode()).hexdigest()
        diagnostic_key = hmac.digest(key.encode(), b'ordo-mentium-prompt-diagnostics:' +
                                     str(evidence.resolve()).encode(), 'sha256')
        if any(row.get('key_fingerprint') not in (None, self.key_fingerprint) and row['usage'].get('cost') is None
               for row in self.records.values()):
            raise ValueError('A previous credential has unresolved charges. Reconcile them before resuming this subagent.')
        self.lock = threading.Lock()
        # Per-gateway cooldown set from a valid upstream Retry-After on
        # 429/503. Local refusals during cooldown make no outbound call
        # and do not increment the request counter.
        self.retry_after_until = 0.0
        self.retry_after_status = 429
        # Once set, no later completion is sent: an ambiguous outcome
        # cannot be proven not to have reached the upstream provider.
        self.replay_blocked = False
        self.closed = False
        self.exhausted = False
        self.size_error = None
        self.provider_http_status = None
        self.provider_error = None
        self.request_limit = request_limit
        self.limits = limits or {'request_bytes': 300_000, 'output_tokens': 8192, 'context': 1048576}
        parent = self

        def record(generation, usage, provider, request_bytes, output_tokens, diagnostics):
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
                                       'key_fingerprint': parent.key_fingerprint,
                                       'privacy': dict(record_privacy),
                                       'prompt_diagnostics': diagnostics}
                    row['provider'] = provider or row.get('provider')
                    row['usage'].update(usage or {})
                    parent.records[generation] = row
                    write_usage(evidence, parent.records)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def authorized(self):
                return secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + parent.token)

            def reply(self, status, body, headers=None):
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                if headers:
                    for name, value in headers.items():
                        self.send_header(name, value)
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
                blocked_message = 'OpenRouter response interrupted; replay blocked'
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
                try:
                    validate_chat_payload(body)
                except PayloadRejected as error:
                    self.reply(400, {'error': {'code': error.code, 'field': error.field,
                                               'message': str(error)}})
                    return
                if body.get('service_tier') not in (None, 'default'):
                    self.reply(403, {'error': {'message': 'Pilot requires standard online requests'}})
                    return
                if body.pop('tool_choice', None) not in (None, 'auto', 'none'):
                    self.reply(400, {'error': {'message': 'Pilot requires automatic tool selection'}})
                    return
                tools = body.get('tools')
                if tools is not None and (not isinstance(tools, list) or
                                          any(not isinstance(tool, dict) or tool.get('type') != 'function'
                                              for tool in tools)):
                    self.reply(400, {'error': {'message': 'Subagent requests may use only function tools'}})
                    return
                with parent.lock:
                    if parent.closed:
                        self.reply(503, {'error': {'message': 'The local broker is shutting down'}})
                        return
                    if parent.replay_blocked:
                        parent.provider_error = blocked_message
                        self.reply(400, {'error': {'message': blocked_message}})
                        return
                    cooldown_remaining = parent.retry_after_until - time.monotonic()
                    if cooldown_remaining > 0:
                        # Local refusal during a server-requested delay:
                        # no outbound call and no request-counter charge.
                        status = parent.retry_after_status \
                            if parent.retry_after_status in (429, 503) else 429
                        header = str(math.ceil(cooldown_remaining))
                        parent.provider_http_status = status
                        parent.provider_error = 'OpenRouter requested a delay before retrying'
                        self.reply(status, {'error': {'message': parent.provider_error}},
                                   headers={'Retry-After': header})
                        return
                    if parent.requests >= parent.request_limit:
                        parent.exhausted = True
                        self.reply(400, {'error': {'code': 'pilot_request_limit', 'message': BUDGET_EXHAUSTED}})
                        return
                    parent.size_error = None
                    parent.provider_http_status = None
                    parent.provider_error = None
                    parent.requests += 1
                    if request_counter is not None:
                        state_store.save_counter(request_counter, parent.requests)
                requested_output = body.get('max_completion_tokens') or body.get('max_tokens')
                output_tokens = limits['output_tokens']
                if type(requested_output) is int and requested_output > 0:
                    output_tokens = min(requested_output, output_tokens)
                for field in ('models', 'plugins', 'preset', 'web_search_options', 'transforms', 'route',
                              'provider', 'reasoning_effort',
                              'max_completion_tokens', 'service_tier'):
                    body.pop(field, None)
                body.update(provider=pinned_provider,
                            reasoning={'effort': effort}, max_tokens=output_tokens, usage={'include': True})
                with parent.lock:
                    previous = next(reversed(parent.records.values()), {}).get('prompt_diagnostics')
                diagnostics = prompt_diagnostics(body, diagnostic_key, previous)
                def may_reconnect():
                    with parent.lock:
                        return (not parent.closed and not parent.replay_blocked
                                and parent.retry_after_until - time.monotonic() <= 0)

                def failure(message, status=None, *, ambiguous=False):
                    # Concurrent replies cannot clear an earlier interruption;
                    # an ambiguous outcome keeps the generic blocked reason.
                    with parent.lock:
                        if not parent.replay_blocked:
                            parent.replay_blocked = ambiguous
                            parent.provider_error = (message if not parent.replay_blocked
                                                     else blocked_message)
                            parent.provider_http_status = status
                        return parent.provider_error

                try:
                    response = _chat_with_single_reconnect(
                        opener, key, body, can_retry=may_reconnect)
                except urllib.error.HTTPError as error:
                    # Real urllib raises HTTPError for every non-2xx, so
                    # this is the only path that sees 429/503 responses.
                    message = f'OpenRouter rejected the subagent request (HTTP {error.code})'
                    # Ambiguous proxy 5xx (except explicit 503) may have been
                    # accepted/charged upstream; 4xx rejections are explicit.
                    message = failure(message, error.code, ambiguous=500 <= error.code < 600 and error.code != 503)
                    headers = None
                    if error.code in (429, 503):
                        parts = _retry_after(error.headers)
                        if parts is not None:
                            delay, header = parts
                            headers = {'Retry-After': header}
                            with parent.lock:
                                parent.retry_after_until = time.monotonic() + delay
                                parent.retry_after_status = error.code
                    error.close()
                    self.reply(error.code, {'error': {'message': message}},
                               headers=headers)
                    return
                except (OSError, http.client.HTTPException, ValueError) as error:
                    message = 'OpenRouter connection failed'
                    message = failure(message, ambiguous=not _is_proven_pre_send_failure(error))
                    self.reply(502, {'error': {'message': message}})
                    return
                with response:
                    content_type = response.headers.get_content_type()
                    stream = content_type == 'text/event-stream'
                    downstream_started = False
                    generation = serving_provider = None

                    def observe(packet):
                        nonlocal generation, serving_provider
                        previous = generation
                        generation, usage, provider, ok = _openrouter_packet(packet, previous)
                        serving_provider = provider or serving_provider
                        if generation and (previous is None or usage):
                            record(generation, usage, serving_provider, length, output_tokens, diagnostics)
                        if not ok:
                            raise ValueError('invalid completion')

                    try:
                        if not stream:
                            packet = json.load(response)
                            observe(packet)
                            if not generation:
                                raise ValueError('missing generation ID')
                        downstream_started = True
                        self.send_response(response.status)
                        self.send_header('Content-Type', content_type)
                        self.end_headers()
                        if not stream:
                            self.wfile.write(json.dumps(packet).encode())
                            return

                        # Fail before forwarding an error that could trigger a
                        # client retry. Never wait for EOF after a complete event.
                        for line in response:
                            if line.startswith(b'data:'):
                                payload = line[5:].strip()
                                if payload == b'[DONE]':
                                    if not generation:
                                        raise ValueError('missing generation ID')
                                    self.wfile.write(b'data: [DONE]\n\n')
                                    self.wfile.flush()
                                    return
                                if payload:
                                    observe(json.loads(payload))
                            self.wfile.write(line)
                            self.wfile.flush()
                        raise ValueError('incomplete event stream')
                    except (OSError, ValueError, RecursionError, http.client.HTTPException):
                        failure(blocked_message, ambiguous=True)
                        if not downstream_started:
                            self.reply(502, {'error': {'message': blocked_message}})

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
    from ordo_mentium.acp import RUNTIME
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
        state_store.save(state, {'url': gateway.url, 'token': gateway.token,
                                 'model': args.model, 'route': args.route, 'effort': args.effort},
                         'gateway', durable=False)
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
