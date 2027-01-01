import copy
import email.message
import email.utils
import io
import json
import socket
import ssl
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ordo_mentium import live_gateway as gateway

MODEL = 'example/subagent'
ROUTE = 'approved/global'
SECRET = 'SECRET_MARKER_9f27'
NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


class FakeResponse(io.BytesIO):
    """A successful (2xx) response only, mirroring real urllib semantics:
    non-2xx responses are raised as HTTPError, never returned."""

    def __init__(self, payload, content_type='application/json'):
        raw = payload if isinstance(payload, (bytes, bytearray)) \
            else json.dumps(payload).encode()
        super().__init__(bytes(raw))
        self.status = 200
        self.headers = email.message.Message()
        self.headers['Content-Type'] = content_type


def http_error(code, retry_after=None, message='upstream failed'):
    headers = email.message.Message()
    if retry_after is not None:
        headers['Retry-After'] = retry_after
    return urllib.error.HTTPError(
        'https://upstream.invalid/x', code, message, headers, io.BytesIO(b'{}'))


def success_data():
    return FakeResponse({'data': [{'tag': 'approved/global'}]})


class FakeOpener:
    def __init__(self, outcomes, on_call=None):
        self.outcomes = list(outcomes)
        self.calls = []
        self.on_call = on_call

    def open(self, target, timeout=None):
        url = target.full_url if hasattr(target, 'full_url') else str(target)
        self.calls.append({'url': url, 'timeout': timeout})
        if self.on_call is not None:
            self.on_call()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay

    def advance(self, seconds):
        self.now += seconds


def header_value(headers, name):
    return headers.get(name) if headers else None


class ParseRetryAfterTests(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(gateway.parse_retry_after('7'), 7.0)
        self.assertEqual(gateway.parse_retry_after(' 0 '), 0.0)

    def test_http_date_and_past_date(self):
        future = email.utils.format_datetime(NOW + timedelta(seconds=2), usegmt=True)
        self.assertEqual(gateway.parse_retry_after(future, now=NOW), 2.0)
        past = email.utils.format_datetime(NOW - timedelta(seconds=5), usegmt=True)
        self.assertEqual(gateway.parse_retry_after(past, now=NOW), 0.0)

    def test_malformed(self):
        for value in ('soon', '-1', '1.5', '', 'x' * 200, None, 7):
            with self.subTest(value=value):
                self.assertIsNone(gateway.parse_retry_after(value, now=NOW))

    def test_retry_after_header_ceils_and_never_shortens(self):
        headers = email.message.Message()
        headers['Retry-After'] = '7200'
        self.assertEqual(gateway._retry_after(headers), (7200.0, '7200'))

        # A date 2.5s in the future ceils to 3s, never rounds down to 2s.
        headers = email.message.Message()
        headers['Retry-After'] = email.utils.format_datetime(
            NOW + timedelta(seconds=3), usegmt=True)
        self.assertEqual(
            gateway._retry_after(headers, now=NOW + timedelta(milliseconds=500)),
            (3.0, '3'))

        headers = email.message.Message()
        headers['Retry-After'] = 'not-a-date'
        self.assertIsNone(gateway._retry_after(headers))
        self.assertIsNone(gateway._retry_after(None))


class CatalogRetryTests(unittest.TestCase):
    def run_catalog(self, outcomes, **kwargs):
        opener = FakeOpener(outcomes)
        sleeps = []
        kwargs.setdefault('opener_factory', lambda: opener)
        kwargs.setdefault('sleep', sleeps.append)
        return gateway.catalog('/endpoints/zdr', **kwargs), opener, sleeps

    def test_retry_once_on_503_then_success(self):
        data, opener, sleeps = self.run_catalog(
            [http_error(503), success_data()])
        self.assertEqual(data, [{'tag': 'approved/global'}])
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(sleeps, [gateway.CATALOG_RETRY_BACKOFF])
        self.assertTrue(all(call['timeout'] <= gateway.CATALOG_TOTAL_TIMEOUT
                            for call in opener.calls))

    def test_retry_once_on_connection_error_then_success(self):
        # Real urllib wraps connection failures as URLError(reason).
        for reason in (ConnectionResetError('reset'), TimeoutError('timed out'),
                       ssl.SSLEOFError('eof')):
            with self.subTest(reason=type(reason).__name__):
                data, opener, sleeps = self.run_catalog(
                    [urllib.error.URLError(reason), success_data()])
                self.assertEqual(len(data), 1)
                self.assertEqual(len(opener.calls), 2)
                self.assertEqual(len(sleeps), 1)

    def test_retry_honors_retry_after_seconds(self):
        _, opener, sleeps = self.run_catalog(
            [http_error(429, '2'), success_data()])
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(len(opener.calls), 2)

    def test_retry_honors_retry_after_date(self):
        retry_after = email.utils.format_datetime(
            NOW + timedelta(seconds=3), usegmt=True)
        # Now is 0.5s before NOW, so the true delay is 3.5s and must
        # ceil to 4s rather than retrying early at 3.5s->3s.
        _, opener, sleeps = self.run_catalog(
            [http_error(503, retry_after), success_data()],
            now=NOW - timedelta(milliseconds=500))
        self.assertEqual(sleeps, [4.0])
        self.assertEqual(len(opener.calls), 2)

    def test_no_retry_on_permanent_errors(self):
        errors = [
            http_error(404), http_error(400), http_error(302),
            # Permanent URLError reasons: DNS and certificate/other SSL
            # failures must not be classified as transient.
            urllib.error.URLError(socket.gaierror(-2, 'name not known')),
            urllib.error.URLError(ssl.SSLCertVerificationError(
                'certificate verify failed')),
            urllib.error.URLError(ssl.SSLError('wrong version number')),
        ]
        for error in errors:
            with self.subTest(error=repr(error)[:60]):
                opener = FakeOpener([error, success_data()])
                sleeps = []
                with self.assertRaises(Exception):
                    gateway.catalog('/endpoints/zdr',
                                    opener_factory=lambda: opener,
                                    sleep=sleeps.append)
                self.assertEqual(len(opener.calls), 1)
                self.assertEqual(sleeps, [])

    def test_decline_retry_on_malformed_retry_after(self):
        opener = FakeOpener([http_error(429, 'not-a-date-' + SECRET), success_data()])
        sleeps = []
        with self.assertRaises(urllib.error.HTTPError) as raised:
            gateway.catalog('/endpoints/zdr',
                            opener_factory=lambda: opener, sleep=sleeps.append)
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(sleeps, [])

    def test_decline_retry_on_long_retry_after(self):
        opener = FakeOpener([http_error(503, '3600'), success_data()])
        sleeps = []
        with self.assertRaises(urllib.error.HTTPError):
            gateway.catalog('/endpoints/zdr',
                            opener_factory=lambda: opener, sleep=sleeps.append)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(sleeps, [])

    def test_retry_only_once(self):
        opener = FakeOpener([http_error(502), http_error(503), success_data()])
        sleeps = []
        with self.assertRaises(urllib.error.HTTPError) as raised:
            gateway.catalog('/endpoints/zdr',
                            opener_factory=lambda: opener, sleep=sleeps.append)
        self.assertEqual(raised.exception.code, 503)
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_total_time_budget_bounds_second_attempt(self):
        clock = FakeClock()
        opener = FakeOpener(
            [urllib.error.URLError(ConnectionResetError('reset')), success_data()],
            on_call=lambda: clock.advance(1.0))
        data = gateway.catalog('/endpoints/zdr', timeout=10,
                               opener_factory=lambda: opener,
                               sleep=clock.sleep, monotonic=clock.monotonic)
        self.assertEqual(len(data), 1)
        # 1s consumed by first call + 0.5s backoff leaves 8.5s.
        self.assertAlmostEqual(opener.calls[1]['timeout'], 8.5)

    def test_deadline_declines_retry_that_would_exceed_budget(self):
        clock = FakeClock()
        opener = FakeOpener(
            [urllib.error.URLError(ConnectionResetError('reset')), success_data()],
            on_call=lambda: clock.advance(2.8))
        with self.assertRaises(urllib.error.URLError):
            gateway.catalog('/endpoints/zdr', timeout=3,
                            opener_factory=lambda: opener,
                            sleep=clock.sleep, monotonic=clock.monotonic)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_no_redirect_preserved_on_every_attempt(self):
        opener = FakeOpener([http_error(503), success_data()])
        created = []

        def build_opener(*handlers):
            created.append(handlers)
            return opener

        sleeps = []
        with patch.object(gateway.urllib.request, 'build_opener', build_opener), \
                patch.object(gateway.time, 'sleep', sleeps.append):
            data = gateway.catalog('/endpoints/zdr')
        self.assertEqual(len(data), 1)
        self.assertEqual(len(created), 2)
        for handlers in created:
            self.assertTrue(any(isinstance(h, gateway.NoRedirect) for h in handlers))


class GatewayOpener:
    """Fake upstream opener used inside LiveGateway (no network)."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.chat_calls = []

    def open(self, target, timeout=None):
        url = target.full_url if hasattr(target, 'full_url') else str(target)
        if url.endswith('/key'):
            return FakeResponse({'data': {
                'limit': None, 'limit_reset': None,
                'limit_remaining': None, 'usage': 0}})
        if '/chat/completions' in url:
            self.chat_calls.append(json.loads(target.data))
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        raise AssertionError(url)


def chat_success():
    return FakeResponse({
        'id': 'gen-test-1', 'provider': 'fixture-provider',
        'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
        'choices': [{'index': 0, 'finish_reason': 'stop',
                     'message': {'role': 'assistant', 'content': 'Done'}}]})


def valid_body():
    return {'model': MODEL,
            'messages': [{'role': 'user', 'content': 'hello'}],
            'stream': False}


def sse_chunk(generation, content, **extra):
    packet = {'id': generation, 'provider': 'fixture-provider',
              'choices': [{'index': 0, 'delta': {'content': content}}]}
    packet.update(extra)
    return b'data: ' + json.dumps(packet).encode() + b'\n\n'


def stream_response(raw):
    return FakeResponse(raw, 'text/event-stream')


class BrokerPostTests(unittest.TestCase):
    def make_broker(self, directory, outcomes):
        opener = GatewayOpener(outcomes)
        evidence = Path(directory) / 'usage.json'
        with patch.object(gateway, 'pilot_key', return_value='fixture-key-' + SECRET), \
                patch.object(gateway, 'enforce_route_policy',
                             return_value={'only': [ROUTE], 'data_collection': 'deny'}), \
                patch.object(gateway.urllib.request, 'build_opener', return_value=opener):
            broker = gateway.LiveGateway(evidence, MODEL, ROUTE, 'high')
        return broker, opener

    def _post(self, broker, stream=False):
        """Use raw bytes so an interrupted event stream can be inspected."""
        payload = valid_body()
        payload['stream'] = stream
        request = urllib.request.Request(
            broker.url + '/chat/completions', json.dumps(payload).encode(),
            {'Authorization': 'Bearer ' + broker.token,
             'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            headers = dict(error.headers) if error.headers else {}
            raw = error.read()
            error.close()
            return status, headers, raw

    def post(self, broker):
        status, headers, raw = self._post(broker)
        return status, headers, json.loads(raw)

    def post_raw(self, broker, stream=False):
        status, _, raw = self._post(broker, stream=stream)
        return status, raw

    def assert_replay_blocked(self, broker, opener):
        snapshot = (broker.requests, len(opener.chat_calls),
                    copy.deepcopy(broker.records))
        for _ in range(2):
            status, _, body = self.post(broker)
            self.assertEqual(status, 400)
            self.assertNotIn(SECRET, json.dumps(body))
        self.assertTrue(broker.replay_blocked)
        self.assertEqual(snapshot, (broker.requests, len(opener.chat_calls),
                                     broker.records))

    def test_429_forwards_retry_after_cooldown_and_no_charge_on_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                http_error(429, '30', message='slow down ' + SECRET),
                chat_success()])
            with broker:
                status, headers, body = self.post(broker)
                self.assertEqual(status, 429)
                self.assertEqual(broker.provider_http_status, 429)
                self.assertEqual(header_value(headers, 'Retry-After'), '30')
                self.assertNotIn(SECRET, json.dumps(body))
                self.assertNotIn(SECRET, json.dumps(headers))
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

                status, headers, body = self.post(broker)
                self.assertEqual(status, 429)
                remaining = int(header_value(headers, 'Retry-After'))
                self.assertTrue(29 <= remaining <= 30)
                self.assertNotIn(SECRET, json.dumps(body))
                # Local refusal: no outbound call, no extra charge counted.
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

                broker.retry_after_until = 0.0
                status, _, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 2)
                # Route/provider pinning unchanged by recovery handling.
                self.assertEqual(opener.chat_calls[0]['provider'],
                                 {'only': [ROUTE], 'data_collection': 'deny'})

    def test_503_date_retry_after_is_normalized_to_seconds(self):
        retry_after = email.utils.format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                http_error(503, retry_after, message='busy ' + SECRET),
                chat_success()])
            with broker:
                status, headers, body = self.post(broker)
                self.assertEqual(status, 503)
                forwarded = header_value(headers, 'Retry-After')
                self.assertIsNotNone(forwarded)
                self.assertTrue(28 <= int(forwarded) <= 30)
                self.assertNotIn(SECRET, json.dumps(body))
                self.assertEqual(broker.requests, 1)

                status, headers, _ = self.post(broker)
                self.assertEqual(status, 503)
                self.assertIsNotNone(header_value(headers, 'Retry-After'))
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

    def test_503_without_retry_after_is_not_replayed_and_sets_no_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                http_error(503), chat_success()])
            with broker:
                status, headers, _ = self.post(broker)
                self.assertEqual(status, 503)
                self.assertIsNone(header_value(headers, 'Retry-After'))
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

                status, _, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 2)

    def test_valid_long_retry_after_is_not_shortened(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                http_error(429, '7200'), chat_success()])
            with broker:
                status, headers, _ = self.post(broker)
                self.assertEqual(status, 429)
                self.assertEqual(header_value(headers, 'Retry-After'), '7200')
                self.assertGreater(broker.retry_after_until - time.monotonic(), 7100)
                self.assertEqual(broker.requests, 1)

    def test_ambiguous_post_connection_error_is_never_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                urllib.error.URLError(ConnectionResetError('reset ' + SECRET)),
                chat_success()])
            with broker:
                status, headers, body = self.post(broker)
                self.assertEqual(status, 502)
                self.assertIsNone(header_value(headers, 'Retry-After'))
                self.assertNotIn(SECRET, json.dumps(body))
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

    def test_malformed_retry_after_is_not_forwarded_and_sets_no_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [
                http_error(429, 'whenever-' + SECRET), chat_success()])
            with broker:
                status, headers, body = self.post(broker)
                self.assertEqual(status, 429)
                self.assertIsNone(header_value(headers, 'Retry-After'))
                self.assertNotIn(SECRET, json.dumps(body))
                self.assertNotIn(SECRET, json.dumps(headers))
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

                status, _, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(broker.requests, 2)

    def test_ambiguous_outcomes_block_any_replay(self):
        # One admission, at most one ledger row, and no fabricated cost.
        usage = {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5}
        cases = [
            # name, upstream outcome, stream, expected {generation: usage}
            ('sse_empty', stream_response(b''), True, {}),
            ('sse_partial_no_done',
             stream_response(sse_chunk('gen-ambig-partial', 'Hel')),
             True, {'gen-ambig-partial': {}}),
            ('sse_usage_no_done',
             stream_response(sse_chunk('gen-ambig-usage', 'Hel', usage=usage)),
             True, {'gen-ambig-usage': usage}),
            ('sse_invalid_json', stream_response(b'data: {broken\n\n'),
             True, {}),
            ('sse_error_packet_done',
             stream_response(sse_chunk('gen-ambig-error', 'Hel',
                                       error={'message': 'upstream failed'})
                             + b'data: [DONE]\n\n'),
             True, {'gen-ambig-error': {}}),
            ('sse_changed_id_done',
             stream_response(sse_chunk('gen-ambig-first', 'Hel')
                             + sse_chunk('gen-ambig-second', 'lo')
                             + b'data: [DONE]\n\n'),
             True, {'gen-ambig-first': {}}),
            ('json_truncated',
             FakeResponse(b'{"id": "gen-ambig-trunc", "usage": {"prompt_tokens": 3,'),
             False, {}),
            ('json_invalid', FakeResponse(b'not json ' + SECRET.encode()),
             False, {}),
            ('http_502', http_error(502, message='bad gateway ' + SECRET),
             False, {}),
            ('http_504', http_error(504, message='gateway timeout ' + SECRET),
             False, {}),
            ('reset_before_headers',
             urllib.error.URLError(ConnectionResetError('reset ' + SECRET)),
             False, {}),
            ('timeout_before_headers',
             urllib.error.URLError(TimeoutError('timed out ' + SECRET)),
             False, {}),
        ]
        for name, outcome, stream, expected in cases:
            with self.subTest(name=name), \
                    tempfile.TemporaryDirectory() as directory:
                broker, opener = self.make_broker(directory,
                                                  [outcome, chat_success()])
                with broker:
                    _, raw = self.post_raw(broker, stream=stream)
                    self.assertNotIn(b'[DONE]', raw)
                    self.assertNotIn(b'upstream failed', raw)
                    self.assertNotIn(SECRET.encode(), raw)
                    self.assertEqual(len(opener.chat_calls), 1)
                    self.assertEqual(broker.requests, 1)
                    self.assertEqual(
                        {gen: row['usage'] for gen, row in broker.records.items()},
                        expected)
                    self.assert_replay_blocked(broker, opener)

    def test_complete_sse_done_allows_next_call(self):
        raw = (sse_chunk('gen-sse-ok', 'Hel')
               + sse_chunk('gen-sse-ok', 'lo', usage={
                   'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5})
               + b'data: [DONE]\n\n')
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(
                directory, [stream_response(raw), chat_success()])
            with broker:
                status, body = self.post_raw(broker, stream=True)
                self.assertEqual(status, 200)
                self.assertIn(b'lo', body)
                self.assertIn(b'[DONE]', body)
                self.assertFalse(getattr(broker, 'replay_blocked', False))
                self.assertEqual(
                    broker.records['gen-sse-ok']['usage']['total_tokens'], 5)

                status, _, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 2)


if __name__ == '__main__':
    unittest.main()
