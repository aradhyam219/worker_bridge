"""Container-side transport. All host interaction passes through framed stdin/stdout."""
import base64
import json
import os
from pathlib import Path
import queue
import shutil
import signal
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


def send(kind, **fields):
    with LOCK:
        sys.stdout.write(json.dumps({'kind': kind, **fields}) + '\n')
        sys.stdout.flush()


def read_frame():
    line = sys.stdin.buffer.readline(MAX_FRAME + 1)
    if len(line) > MAX_FRAME:
        raise ValueError('Transport frame exceeds allowance')
    return json.loads(line) if line else None


def seed(revision):
    with tempfile.TemporaryDirectory() as temp:
        bundle = Path(temp) / 'source.bundle'
        with bundle.open('wb') as stream:
            shutil.copyfileobj(sys.stdin.buffer, stream)
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--no-checkout',
                        str(bundle), str(ROOT)], check=True, stdout=sys.stderr)
        subprocess.run(['git', '-C', str(ROOT), '-c', 'core.hooksPath=/dev/null',
                        'checkout', '--detach', revision], check=True, stdout=sys.stderr)
        subprocess.run(['git', '-C', str(ROOT), 'remote', 'remove', 'origin'], check=True)


def export():
    with tarfile.open(fileobj=sys.stdout.buffer, mode='w|', format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(ROOT.iterdir()):
            if path.name != '.git':
                archive.add(path, arcname=path.name, recursive=True)


def verifier(argv, timeout):
    # The host sends only a trusted, locally constructed snapshot. Python 3.11
    # supports the explicit data extraction filter on the pinned patch release.
    with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as archive:
        archive.extractall(ROOT, filter='data')
    result = subprocess.run(argv, cwd=ROOT, stdin=subprocess.DEVNULL, timeout=timeout)
    # The host separately re-exports and compares the mounted source snapshot.
    return result.returncode


def agent():
    init = read_frame()
    if not init or init.get('kind') != 'init':
        raise ValueError('Missing initialization')
    pending = {}
    last = [time.monotonic()]
    token = init['token']

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def relay(self):
            import secrets
            if self.headers.get('Authorization') != 'Bearer ' + token:
                self.send_error(403)
                return
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 <= length <= init['request_bytes']:
                self.send_error(413)
                return
            request_id = secrets.token_hex(16)
            responses = queue.Queue()
            pending[request_id] = responses
            try:
                send('http', id=request_id, method=self.command, path=self.path,
                     body=base64.b64encode(self.rfile.read(length)).decode('ascii'))
                response = responses.get(timeout=60)
                self.send_response(response['status'])
                self.send_header('Content-Type', response['content_type'])
                self.end_headers()
                while True:
                    response = responses.get(timeout=90)
                    if response.get('end'):
                        return
                    self.wfile.write(base64.b64decode(response['body']))
                    self.wfile.flush()
            finally:
                pending.pop(request_id, None)

        do_GET = do_POST = relay

    relay = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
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
            target = pending.get(frame['id'])
            if target is not None:
                target.put(frame)
        elif kind == 'stop':
            os._exit(0)
        else:
            raise ValueError('Unexpected host transport message')
    # PID 1 exits on host pipe loss, killing every remaining namespace process.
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
