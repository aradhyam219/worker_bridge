"""Mocked hardening checks for isolated execution; no Docker is required."""
import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import io
import shutil
from pathlib import Path
from types import SimpleNamespace
import queue
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from ordo_mentium import isolation as iso


def load_guest():
    path = Path(iso.ASSETS) / 'guest.py'
    spec = importlib.util.spec_from_file_location('isolation_guest', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guest = load_guest()


def tar_bytes(entries):
    """entries: iterable of (name, data|None-for-dir, mode)"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for name, data, *rest in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)
            else:
                info.size = len(data)
                info.mode = rest[0] if rest else 0o644
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_defaults_and_custom(self):
        workspace = iso.IsolatedWorkspace(self.root)
        self.assertEqual(workspace.resources, {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512})
        self.assertIs(workspace.isolated_resources, workspace.resources)
        custom = iso.IsolatedWorkspace(self.root, resources={'cpu': 1, 'memory_mb': 512, 'tmpfs_mb': 64})
        self.assertEqual(custom.resources, {'cpu': 1.0, 'memory_mb': 512, 'tmpfs_mb': 64})
        self.assertEqual(iso.normalize_resources(None), iso.DEFAULT_RESOURCES)
        partial = iso.normalize_resources({'memory_mb': 1024})
        self.assertEqual(partial, {'cpu': 2.0, 'memory_mb': 1024, 'tmpfs_mb': 512})

    def test_invalid_resources(self):
        bad = [
            {'unknown': 1}, {'cpus': 2}, {'cpu': 0}, {'cpu': -1}, {'cpu': 17}, {'cpu': '2'},
            {'cpu': True}, {'cpu': float('nan')}, {'cpu': float('inf')},
            {'memory_mb': 0}, {'memory_mb': 127}, {'memory_mb': 16385}, {'memory_mb': 512.5},
            {'memory_mb': '512'}, {'memory_mb': True},
            {'tmpfs_mb': 0}, {'tmpfs_mb': 15}, {'tmpfs_mb': 4097}, {'tmpfs_mb': 64.0},
        ]
        for resources in bad:
            with self.subTest(resources=resources):
                with self.assertRaises(ValueError):
                    iso.IsolatedWorkspace(self.root, resources=resources)
        for resources in (512, 'cpu=2', [('cpu', 1)]):
            with self.subTest(resources=resources):
                with self.assertRaises(ValueError):
                    iso.normalize_resources(resources)

    def test_invalid_request_bytes(self):
        workspace = iso.IsolatedWorkspace(self.root)
        for value in (0, -1, iso.REQUEST_BYTES_LIMIT + 1, 1.5, '100', True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    workspace.agent(self.root, 'http://127.0.0.1:9/v1', 'tok', request_bytes=value)
        agent = workspace.agent(self.root, 'http://127.0.0.1:9/v1', 'tok')
        self.assertEqual(agent.request_bytes, iso.DEFAULT_REQUEST_BYTES)
        agent = workspace.agent(self.root, 'http://127.0.0.1:9/v1', 'tok', request_bytes=999)
        self.assertEqual(agent.request_bytes, 999)
        self.assertEqual(agent.effective_request_bytes, 999)


class DockerCommandTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, workspace):
        proc = SimpleNamespace()
        with mock.patch.object(iso, 'docker_executable', return_value='docker'), \
             mock.patch.object(iso.asyncio, 'create_subprocess_exec', new=mock.AsyncMock(return_value=proc)) as create:
            result = await workspace.command('name', workspace.volume, 'agent', profile=True)
        self.assertIs(result, proc)
        return list(create.await_args.args)

    async def test_default_limits_on_command(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            args = await self.capture(workspace)
            def value(flag):
                return args[args.index(flag) + 1]
            self.assertEqual(value('--network'), 'none')
            self.assertEqual(value('--pids-limit'), '256')
            self.assertEqual(value('--cpus'), '2')
            self.assertEqual(value('--memory'), '2048m')
            self.assertEqual(value('--memory-swap'), '2048m')
            tmpfs = [args[i + 1] for i, arg in enumerate(args) if arg == '--tmpfs']
            self.assertTrue(any(item.startswith('/tmp:') and 'size=512m' in item for item in tmpfs), tmpfs)
            self.assertTrue(any(item.startswith('/home/subagent:') and 'size=' in item for item in tmpfs), tmpfs)

    async def test_custom_limits_on_command(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp, resources={'cpu': 0.5, 'memory_mb': 768, 'tmpfs_mb': 128})
            args = await self.capture(workspace)
            self.assertEqual(args[args.index('--cpus') + 1], '0.5')
            self.assertEqual(args[args.index('--memory') + 1], '768m')
            self.assertEqual(args[args.index('--memory-swap') + 1], '768m')
            self.assertTrue(any('size=128m' in arg for arg in args))


class TransportBoundTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def extract(self, data, name='out'):
        source = self.root / 'in.tar'
        source.write_bytes(data)
        return iso.extract_snapshot(source, self.root / name)

    def test_valid_extract(self):
        modes = self.extract(tar_bytes([('dir', None), ('dir/a.txt', b'hello', 0o755), ('b.txt', b'x')]))
        self.assertEqual((self.root / 'out/dir/a.txt').read_bytes(), b'hello')
        self.assertEqual(modes['dir/a.txt'], 0o100755)
        self.assertEqual(modes['b.txt'], 0o100644)

    def test_hostile_depth_and_length(self):
        deep = '/'.join(['d'] * (iso.MAX_PATH_DEPTH + 1)) + '/f.txt'
        with self.assertRaises(ValueError):
            self.extract(tar_bytes([(deep, b'x')]), 'deep')
        with mock.patch.object(iso, 'MAX_PATH_LENGTH', 10):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a-very-long-name.txt', b'x')]), 'long')

    def test_hostile_directory_and_entry_counts(self):
        with mock.patch.object(iso, 'DIRECTORY_LIMIT', 2):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a', None), ('b', None), ('c', None)]), 'dirs')
        with mock.patch.object(iso, 'DIRECTORY_LIMIT', 100), mock.patch.object(iso, 'ENTRY_LIMIT', 2):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a', None), ('a', None), ('a', None)]), 'dupdirs')
        # Implicit parent directories count too.
        with mock.patch.object(iso, 'DIRECTORY_LIMIT', 1):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a/b/c.txt', b'x')]), 'implicit')

    def test_file_and_byte_bounds(self):
        with mock.patch.object(iso, 'FILE_LIMIT', 1):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a.txt', b'x'), ('b.txt', b'y')]), 'files')
        with mock.patch.object(iso, 'SNAPSHOT_LIMIT', 3):
            with self.assertRaises(ValueError):
                self.extract(tar_bytes([('a.txt', b'1234')]), 'bytes')

    def test_traversal_and_link_rejected(self):
        with self.assertRaises(ValueError):
            self.extract(tar_bytes([('../escape', b'x')]), 'escape')
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w') as archive:
            info = tarfile.TarInfo('link')
            info.type = tarfile.SYMTYPE
            info.linkname = '../target'
            archive.addfile(info)
        with self.assertRaises(ValueError):
            self.extract(buffer.getvalue(), 'linkout')

    def test_manifest_bounds_and_hash(self):
        root = self.root / 'src'
        (root / 'a').mkdir(parents=True)
        (root / 'a' / 'f.txt').write_bytes(b'hello')
        (root / 'top.txt').write_bytes(b'x')
        result = iso.manifest(root)
        self.assertEqual(result['a/f.txt'], hashlib.sha256(b'hello').digest())
        with mock.patch.object(iso, 'DIRECTORY_LIMIT', 0):
            with self.assertRaises(ValueError):
                iso.manifest(root)
        with mock.patch.object(iso, 'SNAPSHOT_LIMIT', 3):
            with self.assertRaises(ValueError):
                iso.manifest(root)
        with mock.patch.object(iso, 'MAX_PATH_DEPTH', 1):
            with self.assertRaises(ValueError):
                iso.manifest(root)

    def test_snapshot_tar_bounded(self):
        root = self.root / 'src2'
        root.mkdir()
        (root / 'big.txt').write_bytes(b'12345')
        target = self.root / 'out.tar'
        with mock.patch.object(iso, 'SNAPSHOT_LIMIT', 3):
            with self.assertRaises(ValueError):
                iso.snapshot_tar(root, target)
        iso.snapshot_tar(root, target)
        with tarfile.open(target) as archive:
            self.assertEqual(archive.extractfile('big.txt').read(), b'12345')


class GuestBoundTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_guest_path_and_request_bytes(self):
        self.assertEqual(guest.validate_guest_path('a/b.txt').parts, ('a', 'b.txt'))
        for name in ('../x', 'a/' * 40 + 'f', '.git/config'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    guest.validate_guest_path(name)
        for value in (0, -1, guest.MAX_REQUEST_BYTES + 1, '10', True):
            with self.assertRaises(ValueError):
                guest.validate_request_bytes(value)
        # Host and guest must agree on the effective default bound.
        self.assertEqual(iso.DEFAULT_REQUEST_BYTES, guest.MAX_REQUEST_BYTES)
        self.assertEqual(guest.validate_request_bytes(iso.DEFAULT_REQUEST_BYTES), iso.DEFAULT_REQUEST_BYTES)
        self.assertEqual(iso.validate_request_bytes(guest.MAX_REQUEST_BYTES), guest.MAX_REQUEST_BYTES)

    def test_guest_bounded_extraction(self):
        source = io.BytesIO(tar_bytes([('a.txt', b'hello', 0o644)]))
        modes = guest.extract_bounded(source, self.root / 'ok')
        self.assertEqual((self.root / 'ok/a.txt').read_bytes(), b'hello')
        self.assertEqual(modes['a.txt'], 0o644)
        deep = '/'.join(['d'] * (guest.MAX_PATH_DEPTH + 1)) + '/f'
        with self.assertRaises(ValueError):
            guest.extract_bounded(io.BytesIO(tar_bytes([(deep, b'x')])), self.root / 'deep')
        with mock.patch.object(guest, 'DIRECTORY_LIMIT', 1):
            with self.assertRaises(ValueError):
                guest.extract_bounded(io.BytesIO(tar_bytes([('a', None), ('b', None)])), self.root / 'many')
        with mock.patch.object(guest, 'SNAPSHOT_LIMIT', 2):
            with self.assertRaises(ValueError):
                guest.extract_bounded(io.BytesIO(tar_bytes([('a.txt', b'123')])), self.root / 'big')

    def test_guest_server_rejects_when_handlers_full(self):
        class Handler(guest.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

        server = guest.RelayServer(('127.0.0.1', 0), Handler)
        try:
            for _ in range(guest.MAX_HANDLERS):
                self.assertTrue(server.slots.acquire(blocking=False))

            class FakeSocket:
                def __init__(self):
                    self.sent = b''
                    self.closed = False

                def sendall(self, data):
                    self.sent += data

                def close(self):
                    self.closed = True

            fake = FakeSocket()
            server.process_request(fake, ('127.0.0.1', 1234))
            self.assertTrue(fake.sent.startswith(b'HTTP/1.1 503'))
            self.assertTrue(fake.closed)
        finally:
            server.server_close()

    def test_guest_pending_admission_is_atomic_and_released(self):
        registry = guest.PendingRegistry(limit=5, max_frames=2)
        admitted = []
        barrier = threading.Barrier(20)

        def try_admit(index):
            barrier.wait(timeout=5)
            mailbox = registry.admit(f'req-{index}')
            if mailbox is not None:
                admitted.append((f'req-{index}', mailbox))

        threads = [threading.Thread(target=try_admit, args=(index,)) for index in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(admitted), 5)
        self.assertEqual(len(registry), 5)
        self.assertIsNone(registry.admit(admitted[0][0]))
        # A discard naming a stale mailbox must not release a live permit.
        registry.discard(admitted[0][0], guest._Mailbox(1))
        self.assertEqual(len(registry), 5)
        self.assertIs(registry.get(admitted[0][0]), admitted[0][1])
        # Correct discard releases the permit for a new admission.
        registry.discard(admitted[0][0], admitted[0][1])
        self.assertEqual(len(registry), 4)
        self.assertIsNotNone(registry.admit('req-new'))
        self.assertEqual(len(registry), 5)

    def test_guest_mailbox_overflow_fails_promptly_and_releases_permit(self):
        registry = guest.PendingRegistry(limit=1, max_frames=2)
        mailbox = registry.admit('req-overflow')
        self.assertTrue(mailbox.put({'body': 'MQ=='}))
        self.assertTrue(mailbox.put({'body': 'Mg=='}))
        # Queue is full: the next data frame must fail the stream, not be
        # silently dropped behind a handler waiting out its 90s timeout.
        self.assertFalse(mailbox.put({'body': 'Mw=='}))
        self.assertTrue(mailbox.failed.is_set())
        self.assertFalse(mailbox.put({'end': True}))
        started = time.monotonic()
        with self.assertRaises(guest.RelayOverloaded):
            mailbox.get(timeout=5)
        self.assertLess(time.monotonic() - started, 2)
        registry.discard('req-overflow', mailbox)
        self.assertEqual(len(registry), 0)
        self.assertIsNotNone(registry.admit('req-after'))

    def test_guest_mailbox_timeout_releases_permit(self):
        registry = guest.PendingRegistry(limit=1, max_frames=2)
        mailbox = registry.admit('req-timeout')
        started = time.monotonic()
        try:
            with self.assertRaises(queue.Empty):
                mailbox.get(timeout=0.2)
        finally:
            registry.discard('req-timeout', mailbox)
        self.assertGreaterEqual(time.monotonic() - started, 0.15)
        self.assertEqual(len(registry), 0)
        self.assertIsNotNone(registry.admit('req-after-timeout'))

    def test_guest_mailbox_clean_end_within_bounds(self):
        registry = guest.PendingRegistry(limit=1, max_frames=2)
        mailbox = registry.admit('req-clean')
        self.assertTrue(mailbox.put({'status': 200, 'content_type': 'text/event-stream'}))
        self.assertEqual(mailbox.get(timeout=1)['status'], 200)
        self.assertTrue(mailbox.put({'body': 'MQ=='}))
        self.assertTrue(mailbox.put({'body': 'Mg=='}))
        # The reserved control slot lets a clean end complete a full queue.
        self.assertTrue(mailbox.put({'end': True}))
        self.assertEqual(mailbox.get(timeout=1)['body'], 'MQ==')
        self.assertEqual(mailbox.get(timeout=1)['body'], 'Mg==')
        self.assertTrue(mailbox.get(timeout=1)['end'])
        registry.discard('req-clean', mailbox)
        self.assertEqual(len(registry), 0)

    def test_guest_relay_events_successful_end_and_chunk_framing(self):
        registry = guest.PendingRegistry(limit=1, max_frames=4)
        mailbox = registry.admit('req-events')
        mailbox.put({'status': 200, 'content_type': 'text/event-stream'})
        mailbox.put({'body': base64.b64encode(b'hello').decode()})
        mailbox.put({'end': True})
        events = list(guest._relay_events(mailbox, first_timeout=1, stream_timeout=1))
        self.assertEqual(events, [('headers', 200, 'text/event-stream'), ('data', b'hello'), ('end',)])
        self.assertEqual(guest._chunk(b'hello'), b'5\r\nhello\r\n')
        self.assertEqual(guest._chunk(b''), b'0\r\n\r\n')

    def test_guest_relay_events_midstream_error_has_no_end(self):
        registry = guest.PendingRegistry(limit=1, max_frames=4)
        mailbox = registry.admit('req-events-fail')
        mailbox.put({'status': 200, 'content_type': 'application/json'})
        mailbox.put({'body': base64.b64encode(b'partial').decode()})
        mailbox.put({'error': True})
        events = []
        with self.assertRaises(guest.RelayFailed):
            for event in guest._relay_events(mailbox, first_timeout=1, stream_timeout=1):
                events.append(event)
        self.assertEqual(events, [('headers', 200, 'application/json'), ('data', b'partial')])
        self.assertNotIn(('end',), events)

    def test_guest_relay_events_rejects_before_headers(self):
        for frames_in in ({'error': True}, {'end': True}, {'status': '200', 'content_type': 'x'}, {'status': 200}):
            with self.subTest(frames_in=frames_in):
                registry = guest.PendingRegistry(limit=1, max_frames=4)
                mailbox = registry.admit('req-bad-headers')
                mailbox.put(frames_in)
                with self.assertRaises(guest.RelayFailed):
                    next(guest._relay_events(mailbox, first_timeout=1, stream_timeout=1))


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def make_agent(self, root, request_bytes=4):
        workspace = iso.IsolatedWorkspace(root)
        agent = workspace.agent(root, 'http://127.0.0.1:9/v1', 'tok', request_bytes=request_bytes)
        frames = []

        async def fake_frame(data):
            frames.append(data)

        agent.frame = fake_frame
        return agent, frames

    async def test_oversize_decoded_never_forwarded(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp, request_bytes=4)
            connection = mock.Mock(side_effect=AssertionError('broker must not be contacted'))
            event = {'id': 'a' * 32, 'method': 'POST', 'path': '/v1/chat/completions',
                     'body': base64.b64encode(b'12345').decode()}
            with mock.patch.object(iso.http.client, 'HTTPConnection', connection):
                await asyncio.to_thread(agent.relay, event, asyncio.get_running_loop())
            connection.assert_not_called()
            self.assertEqual(frames[0]['status'], 413)
            self.assertTrue(frames[-1].get('end'))

    async def test_oversize_encoded_rejected_before_decode(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp, request_bytes=4)
            connection = mock.Mock(side_effect=AssertionError('broker must not be contacted'))
            event = {'id': 'b' * 32, 'method': 'POST', 'path': '/v1/chat/completions',
                     'body': '!' * 100}
            with mock.patch.object(iso.http.client, 'HTTPConnection', connection):
                await asyncio.to_thread(agent.relay, event, asyncio.get_running_loop())
            connection.assert_not_called()
            self.assertEqual(frames[0]['status'], 413)

    async def test_valid_relay_forwards_decoded_body(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp, request_bytes=16)
            reply = mock.Mock()
            reply.status = 200
            reply.getheader.return_value = 'application/json'
            reply.read.side_effect = [b'ok', b'']
            conn = mock.Mock()
            conn.getresponse.return_value = reply
            event = {'id': 'c' * 32, 'method': 'POST', 'path': '/v1/chat/completions',
                     'body': base64.b64encode(b'ping').decode()}
            with mock.patch.object(iso.http.client, 'HTTPConnection', return_value=conn):
                await asyncio.to_thread(agent.relay, event, asyncio.get_running_loop())
            conn.request.assert_called_once()
            self.assertEqual(conn.request.call_args[1]['body'], b'ping')
            self.assertEqual(frames[0]['status'], 200)
            self.assertEqual(base64.b64decode(frames[1]['body']), b'ok')
            self.assertTrue(frames[-1].get('end'))
            self.assertFalse(any(frame.get('error') for frame in frames))

    async def test_relay_midstream_failure_sends_error_not_end(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp, request_bytes=16)
            reply = mock.Mock()
            reply.status = 200
            reply.getheader.return_value = 'application/json'
            reply.read.side_effect = [b'ok', RuntimeError('upstream died')]
            conn = mock.Mock()
            conn.getresponse.return_value = reply
            event = {'id': 'f' * 32, 'method': 'POST', 'path': '/v1/chat/completions',
                     'body': base64.b64encode(b'ping').decode()}
            with mock.patch.object(iso.http.client, 'HTTPConnection', return_value=conn):
                await asyncio.to_thread(agent.relay, event, asyncio.get_running_loop())
            self.assertEqual(frames[0]['status'], 200)
            self.assertEqual(base64.b64decode(frames[1]['body']), b'ok')
            self.assertTrue(frames[-1].get('error'))
            self.assertFalse(any(frame.get('end') for frame in frames))

    async def test_relay_failure_before_headers_sends_502_then_error(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp, request_bytes=16)
            conn = mock.Mock()
            conn.getresponse.side_effect = RuntimeError('upstream unavailable')
            event = {'id': '0' * 32, 'method': 'POST', 'path': '/v1/chat/completions',
                     'body': base64.b64encode(b'ping').decode()}
            with mock.patch.object(iso.http.client, 'HTTPConnection', return_value=conn):
                await asyncio.to_thread(agent.relay, event, asyncio.get_running_loop())
            self.assertEqual(frames[0]['status'], 502)
            self.assertTrue(frames[-1].get('error'))
            self.assertFalse(any(frame.get('end') for frame in frames))

    async def test_backpressure_rejects_when_relays_full(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp)
            agent.max_concurrent_relays = 1
            agent.process = SimpleNamespace(stdout=asyncio.StreamReader(limit=iso.FRAME_LIMIT))
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            agent.transport = SimpleNamespace(stdout=stdout)
            relay_calls = []
            agent.relay = lambda event, loop: relay_calls.append(event)
            dummy = asyncio.create_task(asyncio.sleep(60))
            agent.http_tasks.add(dummy)
            stdout.feed_data(b'{"kind":"http","id":"' + b'd' * 32 + b'","method":"GET","path":"/v1/models","body":""}\n')
            stdout.feed_eof()
            try:
                await asyncio.wait_for(agent.read_transport(), 5)
            finally:
                dummy.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dummy
            self.assertEqual(relay_calls, [])
            self.assertEqual(frames[0]['status'], 503)
            self.assertTrue(frames[-1].get('end'))

    async def test_relay_task_spawned_under_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            agent, frames = self.make_agent(temp)
            agent.max_concurrent_relays = 2
            agent.process = SimpleNamespace(stdout=asyncio.StreamReader(limit=iso.FRAME_LIMIT))
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            agent.transport = SimpleNamespace(stdout=stdout)
            relay_calls = []
            agent.relay = lambda event, loop: relay_calls.append(event['id'])
            stdout.feed_data(b'{"kind":"http","id":"' + b'e' * 32 + b'","method":"GET","path":"/v1/models","body":""}\n')
            stdout.feed_eof()
            await asyncio.wait_for(agent.read_transport(), 5)
            if agent.http_tasks:
                await asyncio.gather(*list(agent.http_tasks))
            self.assertEqual(relay_calls, ['e' * 32])

    async def test_init_frame_uses_effective_request_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profile = root / 'profile'
            (profile / 'config/opencode').mkdir(parents=True)
            (profile / 'config/opencode/opencode.json').write_text('{}')
            workspace = iso.IsolatedWorkspace(root)
            agent = workspace.agent(profile, 'http://127.0.0.1:9/v1', 'tok', request_bytes=999)
            frames = []

            async def fake_frame(data):
                frames.append(data)

            agent.frame = fake_frame
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            stdout.feed_data(b'{"kind":"ready"}\n')
            stdin = mock.Mock()
            stdin.close = mock.Mock()
            transport = SimpleNamespace(stdout=stdout, stdin=stdin, wait=mock.AsyncMock(return_value=0))
            workspace.prepare = mock.AsyncMock()
            workspace.require_stopped = mock.AsyncMock()
            workspace.command = mock.AsyncMock(return_value=transport)
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                async with agent:
                    pass
            self.assertEqual(frames[0]['request_bytes'], 999)
            self.assertIsNone(workspace.active)


class OffloadLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_sync_success(self):
        self.assertEqual(await iso._run_sync(lambda value: value + 1, 41), 42)

    async def test_cancelled_thread_keeps_temp_until_finished(self):
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp) / 'tree'
            tree.mkdir()
            (tree / 'f.txt').write_text('x')
            started = threading.Event()
            release = threading.Event()

            def slow():
                started.set()
                release.wait(5)
                return 'done'

            async def run():
                return await iso._run_sync(slow, on_abandon=lambda: shutil.rmtree(tree, ignore_errors=True))

            task = asyncio.create_task(run())
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(tree.exists(), 'temp tree deleted while subagent thread still running')
            release.set()
            for _ in range(200):
                if not tree.exists():
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(tree.exists())

    async def test_export_offloads_extraction_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = iso.IsolatedWorkspace(temp)
            data = tar_bytes([('a.txt', b'hello')])
            stdout = asyncio.StreamReader(limit=iso.FRAME_LIMIT)
            stdout.feed_data(data)
            stdout.feed_eof()
            process = SimpleNamespace(stdout=stdout, wait=mock.AsyncMock(return_value=0))
            workspace.command = mock.AsyncMock(return_value=process)
            destination = Path(temp) / 'out'
            with mock.patch.object(iso, 'remove_container', new=mock.AsyncMock()):
                modes = await workspace._export(workspace.volume, destination)
            self.assertEqual((destination / 'a.txt').read_bytes(), b'hello')
            self.assertEqual(modes['a.txt'], 0o100644)
            leftovers = [path.name for path in Path(temp).iterdir() if path.name != 'out']
            self.assertEqual(leftovers, [])


if __name__ == '__main__':
    unittest.main()
