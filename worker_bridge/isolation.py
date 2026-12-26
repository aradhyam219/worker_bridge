"""Opt-in Linux execution through a local Docker engine and a closed stdio relay."""
import asyncio
import base64
from contextlib import suppress
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from worker_bridge.acp import OpenCode, child_env
from worker_bridge.fixture import git
from worker_bridge.project import disposable_artifact


IMAGE = 'worker-bridge-isolated:2.4.5'
DEFAULT_IMAGE = IMAGE
ASSETS = Path(__file__).with_name('isolation_assets')
FRAME_LIMIT = 32 * 1024 * 1024
SNAPSHOT_LIMIT = 1024 * 1024 * 1024
FILE_LIMIT = 100_000
PROTECTED = {'.git', '.codex', '.agents', '.aws'}


def docker(*args, timeout=60):
    return subprocess.run(['docker', *args], check=True, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=timeout, env=child_env()).stdout.decode().strip()


def build_image():
    """Explicit setup step; worker launch never downloads or builds an image."""
    return docker('build', '--tag', IMAGE, str(ASSETS), timeout=900)


def approved_image(image):
    if not re.fullmatch(r'(?:(?:sha256:)?[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9._/-]*:[A-Za-z0-9][A-Za-z0-9._-]*)', image):
        raise ValueError('Specify an approved local Docker image tag or image ID')
    try:
        context = json.loads(docker('context', 'inspect'))[0]
        endpoint = context['Endpoints']['docker']['Host']
        if not endpoint.startswith('npipe:') or os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
            raise ValueError('Isolated execution requires the local Windows Docker engine')
        info = json.loads(docker('image', 'inspect', image))[0]
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('Isolated execution requires a running Linux Docker engine and a prepared image') from error
    if info['Os'] != 'linux' or info['Architecture'] != 'amd64':
        raise ValueError('The isolated runner requires a Linux AMD64 image')
    return info['Id']


resolve_image = approved_image


def valid_path(name):
    path = PurePosixPath(name)
    if str(path) != name or not name or any(
        not part or part in ('.', '..') or part.casefold() in PROTECTED
        or part.rstrip(' .') != part or re.search(r'[<>:"\\|?*~\[\]\x00-\x1f]', part)
        or re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', part, re.I)
        for part in path.parts
    ) or path.is_absolute():
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    return path


def manifest(root):
    result = {}
    names = {}
    bytes_seen = 0
    for path in root.rglob('*'):
        rel = path.relative_to(root)
        if rel.parts[0] == '.git':
            continue
        name = rel.as_posix()
        valid_path(name)
        st = path.lstat()
        if path.is_symlink() or getattr(st, 'st_file_attributes', 0) & 1024:
            raise ValueError(f'Snapshot contains a link or reparse point: {name}')
        prior = names.setdefault(name.casefold(), name)
        if prior != name:
            raise ValueError(f'Case-colliding snapshot paths: {prior}, {name}')
        if path.is_dir():
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError(f'Snapshot contains a non-regular or multiply-linked file: {name}')
        bytes_seen += st.st_size
        if bytes_seen > SNAPSHOT_LIMIT or len(result) >= FILE_LIMIT:
            raise ValueError('Isolated snapshot exceeds its transport allowance')
        with path.open('rb') as stream:
            result[name] = hashlib.file_digest(stream, 'sha256').digest()
    return result


def extract_snapshot(source, destination):
    """Extract only ordinary, bounded files into an empty trusted directory."""
    if destination.exists() and (destination.is_symlink() or any(destination.iterdir())):
        raise ValueError('Snapshot destination must be an empty trusted directory')
    destination.mkdir(parents=True, exist_ok=True)
    seen = {}
    modes = {}
    total = 0
    with tarfile.open(source, mode='r:') as archive:
        for member in archive:
            name = member.name.removesuffix('/')
            path = valid_path(name)
            for part in [path, *path.parents[:-1]]:
                actual = part.as_posix()
                if seen.setdefault(actual.casefold(), actual) != actual:
                    raise ValueError(f'Case-colliding isolated path: {actual}')
            if not member.isdir() and not member.isfile():
                raise ValueError(f'Unsupported isolated snapshot entry: {name}')
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if member.size < 0 or total > SNAPSHOT_LIMIT or len(modes) >= FILE_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            if name in modes or target.exists():
                raise ValueError(f'Duplicate isolated snapshot entry: {name}')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as stream, target.open('xb') as output:
                shutil.copyfileobj(stream, output)
            modes[name] = 0o100755 if member.mode & 0o111 else 0o100644
    return modes


def trusted_modes(root):
    modes = {}
    for item in git(root, 'ls-files', '--stage', '-z', raw=True).split(b'\0'):
        if item:
            metadata, name = item.split(b'\t', 1)
            mode, _, stage = metadata.split()
            if stage != b'0' or mode not in (b'100644', b'100755'):
                raise ValueError('Isolated execution currently requires ordinary tracked files and a resolved Git index')
            name = name.decode('utf-8')
            valid_path(name)
            modes[name] = int(mode, 8)
    return modes


def sync_mirror(snapshot, mirror, modes=None):
    """Refresh a trusted inspection checkout without importing any guest Git metadata."""
    before = manifest(mirror)
    after = manifest(snapshot)
    tracked = trusted_modes(mirror)
    # Git attributes can trigger configured host filters during candidate
    # inspection. Until filter-free export is supported, keep Git execution
    # metadata immutable across the isolation boundary.
    git_metadata = {name for name in before.keys() | after.keys()
                    if PurePosixPath(name).name.casefold() in ('.gitattributes', '.gitmodules')}
    if any(before.get(name) != after.get(name) for name in git_metadata):
        raise ValueError('Isolated workers cannot modify Git attributes or submodule configuration')
    if modes is not None:
        for name, mode in modes.items():
            if mode != tracked.get(name, 0o100644):
                raise ValueError(f'Isolated executable-bit changes cannot be represented by this Windows checkout: {name}')
    for name in sorted(before.keys() - after.keys(), key=lambda name: (-name.count('/'), name)):
        target = mirror / name
        target.unlink()
        for parent in target.parents:
            if parent == mirror:
                break
            if any(parent.iterdir()):
                break
            parent.rmdir()
    for name, digest in after.items():
        if digest != before.get(name):
            target = mirror / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot / name, target)


def snapshot_tar(root, target):
    files = manifest(root)
    modes = trusted_modes(root) if (root / '.git').exists() else {}
    with tarfile.open(target, mode='w', format=tarfile.PAX_FORMAT) as archive:
        for name in sorted(files):
            info = archive.gettarinfo(str(root / name), arcname=name)
            info.mode = modes.get(name, 0o100644) & 0o777
            info.uid = info.gid = 65532
            info.uname = info.gname = ''
            with (root / name).open('rb') as stream:
                archive.addfile(info, stream)


async def remove_container(name):
    try:
        await asyncio.to_thread(docker, 'rm', '-f', name, timeout=15)
    except subprocess.CalledProcessError as error:
        if b'No such container' not in error.stderr:
            raise


async def remove_volume(name):
    try:
        await asyncio.to_thread(docker, 'volume', 'rm', name, timeout=15)
    except subprocess.CalledProcessError as error:
        if b'no such volume' not in error.stderr.lower():
            raise


class IsolatedWorkspace:
    """An independently stored Git checkout and saved OpenCode profile per worker."""

    def __init__(self, directory, image=IMAGE):
        self.directory = Path(directory).resolve()
        self.image = image
        identity = hashlib.sha256(os.fsencode(str(self.directory))).hexdigest()[:32]
        self.volume = f'worker-bridge-{identity}-workspace'
        self.profile_volume = f'worker-bridge-{identity}-profile'
        self.actor_name = f'worker-bridge-{identity}-agent'
        self.active = None

    async def prepare(self):
        self.image = await asyncio.to_thread(approved_image, self.image)

    async def require_stopped(self):
        running = await asyncio.to_thread(docker, 'ps', '-q', '--filter', f'name=^/?{self.actor_name}$')
        if running:
            raise ValueError('An isolated worker process is still active; wait for watchdog cleanup')

    async def command(self, name, volume, *args, profile=False, stdin=None, stdout=None, stderr=None):
        command = ['docker', 'run', '--rm', '--name', name, '--network', 'none',
                   '--platform', 'linux/amd64',
                   '--read-only', '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt',
                   'no-new-privileges', '--pids-limit', '256', '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777',
                   '--tmpfs', '/home/worker:rw,nosuid,nodev,uid=65532,gid=65532',
                   '--mount', f'type=volume,source={volume},target=/workspace']
        if profile:
            command += ['--mount', f'type=volume,source={self.profile_volume},target=/profile']
        if stdin is not None and stdin != subprocess.DEVNULL:
            command += ['-i']
        command += ['--entrypoint', 'python', self.image, '-B', '/opt/worker-bridge/guest.py', *args]
        return await asyncio.create_subprocess_exec(*command, stdin=stdin, stdout=stdout, stderr=stderr,
                                                    limit=FRAME_LIMIT, env=child_env())

    async def initialize(self, trusted_base):
        await self.prepare()
        await self.require_stopped()
        trusted_base = Path(trusted_base)
        tracked = trusted_modes(trusted_base)
        if manifest(trusted_base).keys() != tracked.keys():
            raise ValueError('Isolated worker base must be a clean tracked snapshot')
        # A prior interrupted setup may have left partial private volumes.
        # Reinitialization only happens before the first agent session.
        await remove_volume(self.volume)
        await remove_volume(self.profile_volume)
        revision = git(trusted_base, 'rev-parse', 'HEAD')
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            bundle = Path(temp) / 'base.bundle'
            git(trusted_base, 'bundle', 'create', str(bundle), 'HEAD')
            name = 'worker-bridge-seed-' + uuid.uuid4().hex
            try:
                with bundle.open('rb') as stream:
                    process = await self.command(name, self.volume, 'seed', revision, stdin=stream,
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    _, errors = await asyncio.wait_for(process.communicate(), 125)
                if process.returncode:
                    raise ValueError('Failed to seed isolated checkout: ' + errors.decode(errors='replace')[-1000:])
            finally:
                await remove_container(name)

    async def export(self, destination):
        if self.active:
            raise ValueError('Stop isolated worker execution before exporting its candidate')
        await self.prepare()
        await self.require_stopped()
        return await self._export(self.volume, Path(destination))

    async def _export(self, volume, destination):
        name = 'worker-bridge-export-' + uuid.uuid4().hex
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            archive = Path(temp) / 'snapshot.tar'
            try:
                process = await self.command(name, volume, 'export', stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL)
                written = 0
                async with asyncio.timeout(125):
                    with archive.open('wb') as stream:
                        while data := await process.stdout.read(65536):
                            written += len(data)
                            if written > SNAPSHOT_LIMIT + FILE_LIMIT * 4096:
                                raise ValueError('Isolated tar stream exceeds its transport allowance')
                            stream.write(data)
                    if await process.wait():
                        raise ValueError('Isolated snapshot export failed')
                return extract_snapshot(archive, destination)
            finally:
                await remove_container(name)

    def agent(self, profile, broker_url, broker_token, on_update=lambda event: None):
        return IsolatedAgent(self, profile, broker_url, broker_token, on_update)

    async def verify(self, snapshot, argv, timeout, log):
        await self.prepare()
        snapshot = Path(snapshot)
        original = manifest(snapshot)
        volume = 'worker-bridge-verify-' + uuid.uuid4().hex
        name = volume + '-run'
        timeout = int(timeout if timeout is not None else 24 * 60 * 60)
        if timeout < 1:
            raise ValueError('Isolated verification timeout must be positive')
        expected_modes = trusted_modes(snapshot) if (snapshot / '.git').exists() else {}
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            archive = Path(temp) / 'verify.tar'
            snapshot_tar(snapshot, archive)
            try:
                with archive.open('rb') as source, Path(log).open('wb') as output:
                    process = await self.command(name, volume, 'verify', str(timeout), *argv,
                                                 stdin=source, stdout=output, stderr=subprocess.STDOUT)
                    await asyncio.wait_for(process.wait(), timeout + 10)
                exported = Path(temp) / 'export'
                modes = await self._export(volume, exported)
                after = manifest(exported)
                if any(after.get(key) != value or modes.get(key) != expected_modes.get(key, 0o100644)
                       for key, value in original.items()):
                    raise ValueError('Isolated verification modified candidate source files')
                if after.keys() - original.keys():
                    additions = after.keys() - original.keys()
                    if any(not disposable_artifact(exported, key) for key in additions):
                        raise ValueError('Isolated verification produced unexpected files')
                return {'passed': process.returncode == 0, 'exit_code': process.returncode, 'output': str(log)}
            finally:
                await remove_container(name)
                await remove_volume(volume)

    async def close(self):
        if self.active:
            raise ValueError('Stop isolated execution before closing workspace')
        await self.require_stopped()
        for volume in (self.volume, self.profile_volume):
            await remove_volume(volume)


class IsolatedAgent(OpenCode):
    """Run the same ACP protocol inside a container. Relay only this worker's broker."""

    def __init__(self, workspace, profile, broker_url, token, on_update):
        super().__init__(profile, PurePosixPath('/workspace'), on_update)
        endpoint = urlsplit(broker_url)
        if (endpoint.scheme, endpoint.hostname, endpoint.path) != ('http', '127.0.0.1', '/v1') or not endpoint.port:
            raise ValueError('Isolated relay requires a fixed local broker endpoint')
        self.workspace = workspace
        self.port = endpoint.port
        self.token = token
        self.name = workspace.actor_name
        self.connections = set()
        self.connection_lock = threading.Lock()
        self.http_tasks = set()
        self.write_lock = asyncio.Lock()
        self.stopped = False

    async def __aenter__(self):
        await self.workspace.prepare()
        await self.workspace.require_stopped()
        if self.workspace.active:
            raise ValueError('Isolated worker already has an active process')
        self.workspace.active = self.name
        self.transport = None
        self.reader = self.relay_reader = self.heartbeat = None
        try:
            self.transport = await self.workspace.command(self.name, self.workspace.volume, 'agent', profile=True,
                                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                          stderr=subprocess.DEVNULL)
            self.process = SimpleNamespace(stdout=asyncio.StreamReader(limit=FRAME_LIMIT))
            self.ready = asyncio.Event()
            self.reader = asyncio.create_task(super().read())
            self.relay_reader = asyncio.create_task(self.read_transport())
            self.heartbeat = asyncio.create_task(self.heartbeats())
            config = json.loads((self.profile / 'config/opencode/opencode.json').read_text(encoding='utf-8'))
            await self.frame({'kind': 'init', 'config': config, 'token': self.token,
                              'request_bytes': (FRAME_LIMIT - 1024) * 3 // 4})
            await asyncio.wait_for(self.ready.wait(), 20)
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *_):
        self.stopped = True
        if self.transport is not None and self.transport.stdin:
            self.transport.stdin.close()
        with self.connection_lock:
            for connection in self.connections:
                connection.close()
        tasks = [task for task in (self.heartbeat, self.relay_reader, self.reader, *self.http_tasks) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self.transport is not None:
                try:
                    await asyncio.wait_for(self.transport.wait(), 3)
                except TimeoutError:
                    await remove_container(self.name)
                    await asyncio.wait_for(self.transport.wait(), 10)
        finally:
            await remove_container(self.name)
            self.workspace.active = None

    async def frame(self, data):
        line = (json.dumps(data, separators=(',', ':')) + '\n').encode()
        if len(line) > FRAME_LIMIT:
            raise ValueError('Isolated transport frame exceeds allowance')
        async with self.write_lock:
            self.transport.stdin.write(line)
            await self.transport.stdin.drain()

    async def send(self, message):
        await self.frame({'kind': 'acp', 'message': {'jsonrpc': '2.0', **message}})

    async def heartbeats(self):
        while True:
            await asyncio.sleep(5)
            await self.frame({'kind': 'heartbeat'})

    async def read_transport(self):
        try:
            while line := await self.transport.stdout.readline():
                event = json.loads(line)
                kind = event['kind']
                if kind == 'acp':
                    self.process.stdout.feed_data((json.dumps(event['message']) + '\n').encode())
                elif kind == 'ready':
                    self.ready.set()
                elif kind == 'http':
                    task = asyncio.create_task(asyncio.to_thread(self.relay, event, asyncio.get_running_loop()))
                    self.http_tasks.add(task)
                    task.add_done_callback(self.http_tasks.discard)
                else:
                    raise ValueError('Unexpected isolated transport event')
        finally:
            self.process.stdout.feed_eof()

    def relay(self, event, loop):
        request_id = event.get('id')
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
            return

        def send(**fields):
            if self.stopped:
                raise ConnectionError('Isolated relay stopped')
            asyncio.run_coroutine_threadsafe(self.frame({'kind': 'http_response', 'id': request_id, **fields}), loop).result(timeout=20)

        connection = None
        started = False
        try:
            method, path = event['method'], event['path']
            if (method, path) not in {('GET', '/v1/models'), ('GET', '/v1/models/user'),
                                      ('POST', '/v1/chat/completions')}:
                send(status=403, content_type='application/json')
                started = True
                return
            body = base64.b64decode(event['body'], validate=True)
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
            with self.connection_lock:
                if self.stopped:
                    return
                self.connections.add(connection)
            connection.request(method, path, body=body if method == 'POST' else None,
                               headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
            reply = connection.getresponse()
            content_type = reply.getheader('Content-Type', 'application/json')
            send(status=reply.status, content_type=content_type)
            started = True
            read = reply.readline if 'text/event-stream' in content_type else reply.read
            while data := read(16384):
                send(body=base64.b64encode(data).decode('ascii'))
        except Exception:
            if not started:
                with suppress(Exception):
                    send(status=502, content_type='application/json')
        finally:
            if connection:
                connection.close()
                with self.connection_lock:
                    self.connections.discard(connection)
            with suppress(Exception):
                send(end=True)
