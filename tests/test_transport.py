import email.message
import io
import json
import socket
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ordo_mentium import live_gateway as gateway

MODEL = 'example/subagent'
ROUTE = 'approved/global'
SECRET = 'SECRET_MARKER_9f27'


class FakeResponse(io.BytesIO):
    """A successful (2xx) response only, mirroring real urllib semantics."""

    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())
        self.status = 200
        self.headers = email.message.Message()
        self.headers['Content-Type'] = 'application/json'


class ExplodingResponse(io.BytesIO):
    """Response returned successfully, then fails while being read."""

    def __init__(self):
        super().__init__(b'{}')
        self.status = 200
        self.headers = email.message.Message()
        self.headers['Content-Type'] = 'application/json'

    def read(self, size=-1):
        raise ConnectionResetError('reset ' + SECRET)


def http_error(code, message='upstream failed'):
    return urllib.error.HTTPError(
        'https://upstream.invalid/x', code, message,
        email.message.Message(), io.BytesIO(b'{}'))


def refused():
    # Genuine urllib shape: URLError wrapping the connect() failure.
    return urllib.error.URLError(ConnectionRefusedError(111, 'Connection refused'))


def eai_again():
    if not hasattr(socket, 'EAI_AGAIN'):
        raise unittest.SkipTest('socket.EAI_AGAIN unavailable on this platform')
    return urllib.error.URLError(
        socket.gaierror(socket.EAI_AGAIN, 'Temporary failure in name resolution'))


def success():
    return FakeResponse({'id': 'gen-test-1', 'choices': []})


class DirectOpener:
    """Fake opener for the reconnect helper (no network)."""

    def __init__(self, outcomes, on_call=None):
        self.outcomes = list(outcomes)
        self.on_call = on_call
        self.calls = []

    def open(self, target, timeout=None):
        self.calls.append(timeout)
        if self.on_call is not None:
            self.on_call(len(self.calls))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ReconnectHelperTests(unittest.TestCase):
    def call(self, opener, **kwargs):
        return gateway._chat_with_single_reconnect(
            opener, 'fixture-key', {'model': MODEL}, **kwargs)

    def test_retries_once_on_connection_refused(self):
        opener = DirectOpener([refused(), success()])
        response = self.call(opener)
        self.assertEqual(response.status, 200)
        self.assertEqual(len(opener.calls), 2)

    def test_retries_once_on_eai_again(self):
        opener = DirectOpener([eai_again(), success()])
        response = self.call(opener)
        self.assertEqual(response.status, 200)
        self.assertEqual(len(opener.calls), 2)

    def test_retries_at_most_once(self):
        opener = DirectOpener([refused(), refused(), success()])
        with self.assertRaises(urllib.error.URLError):
            self.call(opener)
        self.assertEqual(len(opener.calls), 2)

    def test_no_retry_on_unproven_errors(self):
        errors = [
            # Timeouts (wrapped, bare, and the legacy string-reason shape).
            urllib.error.URLError(TimeoutError('timed out')),
            urllib.error.URLError(socket.timeout('timed out')),
            urllib.error.URLError('timed out'),
            TimeoutError('timed out'),
            # Ambiguous disconnects: the request may already be upstream.
            urllib.error.URLError(ConnectionResetError('reset')),
            urllib.error.URLError(BrokenPipeError('broken pipe')),
            urllib.error.URLError(ConnectionAbortedError('aborted')),
            urllib.error.URLError(ConnectionError('connection error')),
            ConnectionResetError('reset'),
            # HTTP errors are responses, never pre-send failures.
            http_error(503), http_error(429), http_error(500),
            # TLS failures.
            urllib.error.URLError(ssl.SSLError('tls')),
            urllib.error.URLError(ssl.SSLCertVerificationError('cert')),
            urllib.error.URLError(ssl.SSLEOFError('eof')),
            urllib.error.URLError(ssl.CertificateError('cert')),
            # Permanent DNS failure is not EAI_AGAIN.
            urllib.error.URLError(socket.gaierror(-2, 'Name or service not known')),
            # Bare proven-shaped errors must not retry unwrapped.
            ConnectionRefusedError(111, 'Connection refused'),
            socket.gaierror(getattr(socket, 'EAI_AGAIN', 11002), 'try again'),
        ]
        for error in errors:
            with self.subTest(error=repr(error)[:70]):
                opener = DirectOpener([error, success()])
                with self.assertRaises(Exception):
                    self.call(opener)
                self.assertEqual(len(opener.calls), 1)

    def test_can_retry_false_declines_reconnect(self):
        opener = DirectOpener([refused(), success()])
        with self.assertRaises(urllib.error.URLError):
            self.call(opener, can_retry=lambda: False)
        self.assertEqual(len(opener.calls), 1)

    def test_overall_timeout_is_shared_across_attempts(self):
        clock = [100.0]

        def on_call(call_number):
            if call_number == 1:
                clock[0] += 2.5

        opener = DirectOpener([refused(), success()], on_call=on_call)
        self.call(opener, monotonic=lambda: clock[0])
        # First call uses upstream()'s 45s default; retry gets the remainder.
        self.assertEqual(opener.calls, [gateway.POST_TOTAL_TIMEOUT, 42.5])

    def test_expired_overall_timeout_declines_reconnect(self):
        clock = [100.0]
        opener = DirectOpener(
            [refused(), success()],
            on_call=lambda _n: clock.__setitem__(0, clock[0] + 46.0))
        with self.assertRaises(urllib.error.URLError) as raised:
            self.call(opener, monotonic=lambda: clock[0])
        self.assertIsInstance(raised.exception.reason, ConnectionRefusedError)
        self.assertEqual(len(opener.calls), 1)

    def test_no_retry_after_response_returned(self):
        opener = DirectOpener([ExplodingResponse(), success()])
        response = self.call(opener)
        with self.assertRaises(ConnectionResetError):
            with response:
                response.read()
        self.assertEqual(len(opener.calls), 1)


class GatewayOpener:
    """Fake upstream opener used inside LiveGateway (no network)."""

    def __init__(self, outcomes, on_chat=None):
        self.outcomes = list(outcomes)
        self.on_chat = on_chat
        self.chat_calls = []

    def open(self, target, timeout=None):
        url = target.full_url if hasattr(target, 'full_url') else str(target)
        if url.endswith('/key'):
            return FakeResponse({'data': {
                'limit': None, 'limit_reset': None,
                'limit_remaining': None, 'usage': 0}})
        if '/chat/completions' in url:
            self.chat_calls.append({'body': json.loads(target.data),
                                    'timeout': timeout})
            if self.on_chat is not None:
                self.on_chat(len(self.chat_calls))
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


class BrokerReconnectTests(unittest.TestCase):
    def make_broker(self, directory, outcomes, on_chat=None):
        opener = GatewayOpener(outcomes, on_chat=on_chat)
        evidence = Path(directory) / 'usage.json'
        with patch.object(gateway, 'pilot_key', return_value='fixture-key-' + SECRET), \
                patch.object(gateway, 'enforce_route_policy',
                             return_value={'only': [ROUTE], 'data_collection': 'deny'}), \
                patch.object(gateway.urllib.request, 'build_opener', return_value=opener):
            broker = gateway.LiveGateway(evidence, MODEL, ROUTE, 'high')
        return broker, opener

    def post(self, broker):
        request = urllib.request.Request(
            broker.url + '/chat/completions', json.dumps(valid_body()).encode(),
            {'Authorization': 'Bearer ' + broker.token,
             'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            raw = error.read().decode()
            code = error.code
            error.close()
            return code, json.loads(raw)

    def test_refused_then_success_charges_allowance_and_ledger_once(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [refused(), chat_success()])
            with broker:
                status, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 1)
                # Identical payload replayed (provider pinning unchanged).
                self.assertEqual(opener.chat_calls[0]['body'],
                                 opener.chat_calls[1]['body'])
                self.assertEqual(opener.chat_calls[0]['body']['provider'],
                                 {'only': [ROUTE], 'data_collection': 'deny'})
                # Overall timeout shared: second attempt gets no more
                # than the first and never more than the 45s budget.
                first, second = (c['timeout'] for c in opener.chat_calls)
                self.assertLessEqual(first, gateway.POST_TOTAL_TIMEOUT)
                self.assertLessEqual(second, first)
                self.assertGreater(second, 0)
                # Ledger recorded exactly once, from the successful attempt.
                self.assertEqual(list(broker.records), ['gen-test-1'])
                self.assertEqual(
                    broker.records['gen-test-1']['usage']['total_tokens'], 5)

    def test_eai_again_then_success(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [eai_again(), chat_success()])
            with broker:
                status, _ = self.post(broker)
                self.assertEqual(status, 200)
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 1)

    def test_refused_twice_is_502_without_ledger_record(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(
                directory, [refused(), refused(), chat_success()])
            with broker:
                status, body = self.post(broker)
                self.assertEqual(status, 502)
                self.assertNotIn(SECRET, json.dumps(body))
                self.assertEqual(len(opener.chat_calls), 2)
                self.assertEqual(broker.requests, 1)
                self.assertEqual(broker.records, {})

    def test_timeout_and_reset_are_never_replayed(self):
        for error in (urllib.error.URLError(TimeoutError('timed out ' + SECRET)),
                      urllib.error.URLError(ConnectionResetError('reset ' + SECRET))):
            with self.subTest(error=repr(error)[:60]):
                with tempfile.TemporaryDirectory() as directory:
                    broker, opener = self.make_broker(directory, [error, chat_success()])
                    with broker:
                        status, body = self.post(broker)
                        self.assertEqual(status, 502)
                        self.assertNotIn(SECRET, json.dumps(body))
                        self.assertEqual(len(opener.chat_calls), 1)
                        self.assertEqual(broker.requests, 1)
                        self.assertEqual(broker.records, {})

    def test_http_error_is_never_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(directory, [http_error(503), chat_success()])
            with broker:
                status, _ = self.post(broker)
                self.assertEqual(status, 503)
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)
                self.assertEqual(broker.records, {})

    def test_no_reconnect_once_closed(self):
        holder = {}

        def close_on_first_call(call_number):
            if call_number == 1:
                holder['broker'].closed = True

        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(
                directory, [refused(), chat_success()], on_chat=close_on_first_call)
            holder['broker'] = broker
            with broker:
                status, _ = self.post(broker)
                self.assertEqual(status, 502)
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)

    def test_no_reconnect_during_cooldown(self):
        holder = {}

        def cooldown_on_first_call(call_number):
            if call_number == 1:
                import time
                holder['broker'].retry_after_until = time.monotonic() + 30

        with tempfile.TemporaryDirectory() as directory:
            broker, opener = self.make_broker(
                directory, [refused(), chat_success()], on_chat=cooldown_on_first_call)
            holder['broker'] = broker
            with broker:
                status, _ = self.post(broker)
                self.assertEqual(status, 502)
                self.assertEqual(len(opener.chat_calls), 1)
                self.assertEqual(broker.requests, 1)


if __name__ == '__main__':
    unittest.main()
