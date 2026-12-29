"""Container-side transport. All host interaction passes through framed stdin/stdout."""
import base64
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path('/workspace')
PROFILE = Path('/profile')
LOCK = threading.Lock()
MAX_FRAME = 32 * 1024 * 1024
SNAPSHOT_LIMIT = 1024 * 1024 * 1024
FILE_LIMIT = 100_000
DIRECTORY_LIMIT = 10_000
ENTRY_LIMIT = FILE_LIMIT + DIRECTORY_LIMIT
MAX_PATH_DEPTH = 32
MAX_PATH_LENGTH = 1024
MAX_REQUEST_BYTES = (MAX_FRAME - 64 * 1024) * 3 // 4
MAX_HANDLERS = 8
MAX_PENDING_REQUESTS = 16
MAX_QUEUE_FRAMES = 32
SOCKET_TIMEOUT = 30
PROTECTED = {'.git', '.codex', '.agents', '.aws'}
_CHUNK = 64 * 1024


def validate_request_bytes(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_REQUEST_BYTES:
        raise ValueError(f'Isolated relay request_bytes must be an integer between 1 and {MAX_REQUEST_BYTES}')
    return value


def validate_guest_path(name):
    if not isinstance(name, str) or not name or len(name) > MAX_PATH_LENGTH \
            or len(name.encode('utf-8', errors='surrogatepass')) > MAX_PATH_LENGTH:
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    path = PurePosixPath(name)
    if str(path) != name or path.is_absolute() or len(path.parts) > MAX_PATH_DEPTH or any(
        not part or part in ('.', '..') or part.casefold() in PROTECTED
        or part.rstrip(' .') != part or re.search(r'[<>:"\\|?*~\[\]\x00-\x1f]', part)
        or re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', part, re.I)
        for part in path.parts
    ):
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    return path


def write_bounded(stream, output, limit):
    written = 0
    while data := stream.read(_CHUNK):
        written += len(data)
        if written > limit:
            raise ValueError('Isolated transport input exceeds its allowance')
        output.write(data)
    return written


def send(kind, **fields):
    line = (json.dumps({'kind': kind, **fields}) + '\n').encode()
    if len(line) > MAX_FRAME:
        raise ValueError('Transport frame exceeds allowance')
    with LOCK:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


def read_frame():
    line = sys.stdin.buffer.readline(MAX_FRAME + 1)
    if len(line) > MAX_FRAME:
        raise ValueError('Transport frame exceeds allowance')
    return json.loads(line) if line else None


def seed(revision):
    with tempfile.TemporaryDirectory() as temp:
        bundle = Path(temp) / 'source.bundle'
        with bundle.open('wb') as stream:
            write_bounded(sys.stdin.buffer, stream, SNAPSHOT_LIMIT)
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--no-checkout',
                        str(bundle), str(ROOT)], check=True, stdout=sys.stderr)
        subprocess.run(['git', '-C', str(ROOT), '-c', 'core.hooksPath=/dev/null',
                        'checkout', '--detach', revision], check=True, stdout=sys.stderr)
        subprocess.run(['git', '-C', str(ROOT), 'remote', 'remove', 'origin'], check=True)


def export():
    entries = 0
    directories = 0
    files = 0
    total = 0
    seen = {}
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|', format=tarfile.PAX_FORMAT) as archive:
        pending = [ROOT]
        while pending:
            current = pending.pop()
            children = sorted(os.scandir(current), key=lambda child: child.name)
            subdirectories = []
            for child in children:
                entries += 1
                if entries > ENTRY_LIMIT:
                    raise ValueError('Isolated snapshot exceeds its transport allowance')
                path = Path(child.path)
                rel = path.relative_to(ROOT)
                name = rel.as_posix()
                if name == '.git':
                    continue
                validate_guest_path(name)
                prior = seen.setdefault(name.casefold(), name)
                if prior != name:
                    raise ValueError(f'Case-colliding isolated path: {name}')
                st = child.stat(follow_symlinks=False)
                if child.is_symlink():
                    raise ValueError(f'Snapshot contains a link: {name}')
                if child.is_dir(follow_symlinks=False):
                    directories += 1
                    if directories > DIRECTORY_LIMIT:
                        raise ValueError('Isolated snapshot exceeds its transport allowance')
                    subdirectories.append(path)
                    archive.add(path, arcname=name, recursive=False)
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError(f'Snapshot contains a non-regular or multiply-linked file: {name}')
                files += 1
                if files > FILE_LIMIT or total + st.st_size > SNAPSHOT_LIMIT:
                    raise ValueError('Isolated snapshot exceeds its transport allowance')
                total += st.st_size
                archive.add(path, arcname=name, recursive=False)
            pending.extend(reversed(subdirectories))


def extract_bounded(source, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    seen = {}
    modes = {}
    total = 0
    entries = 0
    directory_keys = set()

    def count_directories(prefixes):
        for prefix in prefixes:
            directory_keys.add(prefix.as_posix().casefold())
            if len(directory_keys) > DIRECTORY_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')

    with tarfile.open(fileobj=source, mode='r|') as archive:
        for member in archive:
            entries += 1
            if entries > ENTRY_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            name = member.name.removesuffix('/')
            path = validate_guest_path(name)
            for part in [path, *path.parents[:-1]]:
                actual = part.as_posix()
                if seen.setdefault(actual.casefold(), actual) != actual:
                    raise ValueError(f'Case-colliding isolated path: {actual}')
            if not member.isdir() and not member.isfile():
                raise ValueError(f'Unsupported isolated snapshot entry: {name}')
            target = destination.joinpath(*path.parts)
            prefixes = [PurePosixPath(*path.parts[:index]) for index in range(1, len(path.parts) + 1)]
            if member.isdir():
                count_directories(prefixes)
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    raise ValueError(f'Duplicate isolated snapshot entry: {name}')
                target.mkdir(parents=True, exist_ok=True)
                os.chmod(target, 0o755)
                continue
            count_directories(prefixes[:-1])
            if member.size < 0 or total + member.size > SNAPSHOT_LIMIT or len(modes) >= FILE_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            if name in modes or target.exists() or target.is_symlink():
                raise ValueError(f'Duplicate isolated snapshot entry: {name}')
            target.parent.mkdir(parents=True, exist_ok=True)
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError(f'Unsupported isolated snapshot entry: {name}')
            written = 0
            try:
                with stream, target.open('xb') as output:
                    while chunk := stream.read(_CHUNK):
                        written += len(chunk)
                        if written > member.size:
                            raise ValueError('Isolated snapshot exceeds its transport allowance')
                        total += len(chunk)
                        if total > SNAPSHOT_LIMIT:
                            raise ValueError('Isolated snapshot exceeds its transport allowance')
                        output.write(chunk)
            except BaseException:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            if written != member.size:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ValueError('Isolated snapshot entry is truncated')
            mode = 0o755 if member.mode & 0o111 else 0o644
            os.chmod(target, mode)
            modes[name] = mode
    return modes


def _load_python_checks():
    """Load the runner shipped in the image, never a candidate copy."""
    import importlib.util
    here = Path(__file__).resolve().parent
    for candidate in (here / 'python_checks.py', here.parent / 'python_checks.py',
                      Path('/opt/worker-bridge/python_checks.py')):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location('worker_bridge_python_checks_guest', candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    return None


def _program_name(name):
    """Casefolded basename with only a trailing Windows ``.exe`` removed (never ``Path.stem``: ``py.test``/``py.py`` would collapse to ``py``)."""
    base = re.split(r'[\\/]', str(name))[-1].casefold()
    return base[:-4] if base.endswith('.exe') else base


def _looks_like_test_command(argv):
    """Short conservative hint, used only when no shared runner is present.

    Over-detection only fails closed; it must still spot clustered and
    attached forms (-Bm, -munittest) and launcher selectors.
    """
    if not argv or not argv[0]:
        return False
    program = _program_name(argv[0])
    if program in ('pytest', 'py.test'):
        return True
    launcher = program in ('py', 'pyw')
    if not launcher and not program.startswith('python'):
        return False
    index = 1
    while index < len(argv):
        token = str(argv[index])
        if launcher and (token[1:2].isdigit() or token.casefold().startswith('-v:')):
            index += 1
            continue
        if token == '--check-hash-based-pycs':
            index += 2
            continue
        if token in ('--', '-') or not token.startswith('-'):
            return False
        if token.startswith('--'):
            index += 1
            continue
        consumed_next = False
        for position, option in enumerate(token[1:], 1):
            if option == 'c':
                return False
            if option == 'm':
                name = token[position + 1:] or \
                    (str(argv[index + 1]) if index + 1 < len(argv) else '')
                return name in ('unittest', 'pytest')
            if option in ('W', 'X'):
                consumed_next = position + 1 >= len(token)
                break
        index += 2 if consumed_next else 1
    return False


def _emit_trailer(module, trailer):
    prefix = module.TRAILER_PREFIX if module is not None else 'WORKER_BRIDGE_CHECK_RESULT '
    sys.stdout.write(prefix + json.dumps(trailer) + '\n')
    sys.stdout.flush()


def run_python_check(module, argv, timeout, cwd=None):
    """Run a recognised test command through the shared trusted runner.

    Returns (exit_code, trailer).  The runner is a child process; this
    trusted guest parent emits the trailer (and sets the exit code) only
    after validating the nonce-bound evidence file, so candidate stdout
    printed during the tests cannot forge a later trailer line.
    """
    cwd = Path(cwd or ROOT)
    import secrets
    nonce = secrets.token_hex(16)
    try:
        planned = module.plan(cwd, argv)
    except Exception as error:
        trailer = {'kind': module.classify(argv)['kind'] if module.classify(argv) else 'unknown',
                   'passed': False, 'reason': str(error)[:600]}
        _emit_trailer(module, trailer)
        return 1, trailer
    with tempfile.TemporaryDirectory() as temporary:
        result_path = Path(temporary) / 'result.json'
        config = {'nonce': nonce, 'result_path': str(result_path), 'kind': planned['kind'],
                  'args': planned['args'], 'cwd': planned['cwd'],
                  'import_roots': planned['import_roots'], 'top_names': planned['top_names']}
        spawn = [*planned['interpreter'], '-I', '-B', str(module.TRUSTED_RUNNER)]
        try:
            process = subprocess.Popen(spawn, cwd=cwd, stdin=subprocess.PIPE)
            process.communicate((json.dumps(config) + '\n').encode(), timeout=timeout)
            exit_code = process.returncode
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            trailer = {'kind': planned['kind'], 'passed': False, 'reason': 'Isolated verification timed out'}
            _emit_trailer(module, trailer)
            return 1, trailer
        evidence = None
        try:
            value = json.loads(result_path.read_text(encoding='utf-8'))
            if isinstance(value, dict) and value.get('nonce') == nonce:
                evidence = value
        except (OSError, ValueError):
            pass
    if evidence is None:
        trailer = {'kind': planned['kind'], 'passed': False,
                   'reason': 'Trusted Python test runner produced no valid evidence'}
        _emit_trailer(module, trailer)
        return 1, trailer
    trailer = {key: value for key, value in evidence.items() if key != 'nonce'}
    trailer.setdefault('kind', planned['kind'])
    _emit_trailer(module, trailer)
    return (0 if evidence.get('passed') and exit_code == 0 else 1), trailer


def verifier(argv, timeout):
    extract_bounded(sys.stdin.buffer, ROOT)
    module = _load_python_checks()
    recognised = module.classify(argv) if module is not None else None
    if recognised is not None:
        exit_code, _trailer = run_python_check(module, argv, timeout)
        return exit_code
    if module is None and _looks_like_test_command(argv):
        # An older image without the shared runner cannot prove a test
        # check; fail closed instead of trusting candidate stdout.
        trailer = {'kind': 'unknown', 'passed': False,
                   'reason': 'Isolated image lacks the trusted Python test runner; rebuild the image'}
        _emit_trailer(None, trailer)
        return 1
    result = subprocess.run(argv, cwd=ROOT, stdin=subprocess.DEVNULL, timeout=timeout)
    return result.returncode


class RelayOverloaded(Exception):
    """A pending relay stream was abandoned (queue overflow); never a clean end."""


class _Mailbox:
    """One pending response stream with a reserved slot for control frames.

    The producer (main loop) reports overflow by setting `failed`; the
    consumer polls that flag in `get` and raises `RelayOverloaded`
    promptly instead of waiting for a frame that will never arrive.
    """

    _POLL = 0.05

    def __init__(self, max_frames=MAX_QUEUE_FRAMES):
        self._data_limit = max_frames
        self.queue = queue.Queue(maxsize=max_frames + 1)
        self.failed = threading.Event()

    def put(self, frame):
        if self.failed.is_set():
            return False
        control = isinstance(frame, dict) and ('end' in frame or 'error' in frame or 'status' in frame)
        if not control and self.queue.qsize() >= self._data_limit:
            self.failed.set()
            return False
        try:
            self.queue.put_nowait(frame)
        except queue.Full:
            self.failed.set()
            return False
        return True

    def get(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if self.failed.is_set():
                raise RelayOverloaded('Isolated relay response queue overflow')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            try:
                return self.queue.get(timeout=min(self._POLL, remaining))
            except queue.Empty:
                continue


class PendingRegistry:
    """Atomically bounded set of pending relay mailboxes.

    `admit` checks and registers under one lock, so concurrent handler
    threads cannot overshoot `limit`. `discard` (called from handler
    `finally` on every exit path) releases the permit; a discard naming
    a stale mailbox never releases a newer admission for the same id.
    """

    def __init__(self, limit=MAX_PENDING_REQUESTS, max_frames=MAX_QUEUE_FRAMES):
        self.limit = limit
        self.max_frames = max_frames
        self._lock = threading.Lock()
        self._pending = {}

    def admit(self, request_id):
        with self._lock:
            if request_id in self._pending or len(self._pending) >= self.limit:
                return None
            mailbox = _Mailbox(self.max_frames)
            self._pending[request_id] = mailbox
            return mailbox

    def get(self, request_id):
        with self._lock:
            return self._pending.get(request_id)

    def discard(self, request_id, mailbox=None):
        with self._lock:
            if mailbox is not None and self._pending.get(request_id) is not mailbox:
                return
            self._pending.pop(request_id, None)

    def __len__(self):
        with self._lock:
            return len(self._pending)


class RelayFailed(Exception):
    """Host relay signalled failure, or sent an unusable response frame."""


def _chunk(data):
    return b'%x\r\n' % len(data) + data + b'\r\n'


def _relay_events(mailbox, first_timeout=60, stream_timeout=90):
    """Yield ('headers', status, content_type), ('data', bytes), ('end',).

    Raises RelayFailed on an explicit host error frame or invalid frames;
    RelayOverloaded/queue.Empty propagate from the mailbox. Only an
    explicit host `end` yields ('end',) — callers must terminate the
    HTTP response (zero chunk) only on that event.
    """
    response = mailbox.get(timeout=first_timeout)
    if not isinstance(response, dict) or response.get('end') or response.get('error'):
        raise RelayFailed('Isolated relay ended before response headers')
    status = response.get('status')
    content_type = response.get('content_type')
    if isinstance(status, bool) or not isinstance(status, int) or not isinstance(content_type, str):
        raise RelayFailed('Isolated relay sent invalid response headers')
    yield ('headers', status, content_type)
    while True:
        response = mailbox.get(timeout=stream_timeout)
        if not isinstance(response, dict):
            raise RelayFailed('Isolated relay sent an invalid response frame')
        if response.get('error'):
            raise RelayFailed('Isolated relay upstream failed mid-stream')
        if response.get('end'):
            yield ('end',)
            return
        try:
            data = base64.b64decode(response['body'], validate=True)
        except (KeyError, TypeError, ValueError) as error:
            raise RelayFailed('Isolated relay sent an invalid response body') from error
        yield ('data', data)


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        self.slots = threading.Semaphore(MAX_HANDLERS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\n'
                                b'Content-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self.slots.release()


def agent():
    init = read_frame()
    if not init or init.get('kind') != 'init':
        raise ValueError('Missing initialization')
    request_bytes = validate_request_bytes(init.get('request_bytes'))
    pending = PendingRegistry()
    last = [time.monotonic()]
    token = init['token']

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def _abort(self, started):
            # Fail visibly: an error status before headers, otherwise an
            # abrupt disconnect mid-stream. Never a clean-looking end.
            self.close_connection = True
            if not started:
                try:
                    self.send_error(502)
                except Exception:
                    pass
                return
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass

        def relay(self):
            import secrets
            try:
                # Bound blocked socket reads/writes so a non-reading client
                # cannot pin this handler (and its slots) indefinitely.
                self.connection.settimeout(SOCKET_TIMEOUT)
            except OSError:
                pass
            if self.headers.get('Authorization') != 'Bearer ' + token:
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except (TypeError, ValueError):
                self.send_error(400)
                return
            if not 0 <= length <= request_bytes:
                self.send_error(413)
                return
            body = self.rfile.read(length) if length else b''
            if len(body) != length:
                self.send_error(400)
                return
            request_id = secrets.token_hex(16)
            mailbox = pending.admit(request_id)
            if mailbox is None:
                self.send_error(503)
                return
            started = False
            try:
                send('http', id=request_id, method=self.command, path=self.path,
                     body=base64.b64encode(body).decode('ascii'))
                events = _relay_events(mailbox)
                _, status, content_type = next(events)
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                started = True
                for event in events:
                    if event[0] == 'end':
                        # Only a successful relay end earns the zero chunk.
                        self.wfile.write(b'0\r\n\r\n')
                        self.wfile.flush()
                        return
                    data = event[1]
                    if data:
                        self.wfile.write(_chunk(data))
                        self.wfile.flush()
                self._abort(started)
            except (RelayOverloaded, RelayFailed, queue.Empty):
                self._abort(started)
            except (OSError, ValueError, KeyError, TypeError):
                self._abort(started)
            finally:
                pending.discard(request_id, mailbox)

        do_GET = do_POST = relay

    relay = RelayServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    config = init['config']
    for provider in config['providers'].values():
        provider['settings']['baseURL'] = f'http://127.0.0.1:{relay.server_port}/v1'
        provider['settings']['apiKey'] = token
    settings = PROFILE / 'config/opencode/opencode.json'
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(config), encoding='utf-8')
    process = subprocess.Popen(['opencode', 'acp'], cwd=ROOT, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=sys.stderr)

    def output():
        for line in process.stdout:
            send('acp', message=json.loads(line))
        os._exit(process.wait() or 0)

    def watchdog():
        while True:
            if time.monotonic() - last[0] > 30:
                os._exit(124)
            time.sleep(1)

    threading.Thread(target=output, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    send('ready')
    while frame := read_frame():
        kind = frame['kind']
        if kind == 'heartbeat':
            last[0] = time.monotonic()
        elif kind == 'acp':
            process.stdin.write((json.dumps(frame['message']) + '\n').encode())
            process.stdin.flush()
        elif kind == 'http_response':
            mailbox = pending.get(frame.get('id'))
            if mailbox is not None and not mailbox.put(frame):
                # Overflow: `failed` wakes the handler promptly to abort
                # this response; discard releases its pending permit.
                pending.discard(frame.get('id'), mailbox)
        elif kind == 'stop':
            os._exit(0)
        else:
            raise ValueError('Unexpected host transport message')
    os._exit(0)


if __name__ == '__main__':
    mode = sys.argv[1]
    if mode == 'agent':
        agent()
    elif mode == 'seed':
        signal.alarm(120)
        seed(sys.argv[2])
    elif mode == 'export':
        signal.alarm(120)
        export()
    elif mode == 'verify':
        timeout = int(sys.argv[2])
        signal.alarm(timeout + 5)
        raise SystemExit(verifier(sys.argv[3:], timeout))
    else:
        raise ValueError('Unknown isolation operation')
