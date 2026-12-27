"""Opt-in Linux execution through a local Docker engine and a closed stdio relay."""
import asyncio
import base64
from collections.abc import Mapping
from contextlib import suppress
import hashlib
import http.client
import json
import math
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

from worker_bridge.acp import OpenCode, child_env, tool_cache_env
from worker_bridge.fixture import git
from worker_bridge.host_tools import docker_executable
from worker_bridge.project import disposable_artifact


IMAGE = 'worker-bridge-isolated:2.4.5-verifier1'
DEFAULT_IMAGE = IMAGE
ASSETS = Path(__file__).with_name('isolation_assets')
FRAME_LIMIT = 32 * 1024 * 1024
SNAPSHOT_LIMIT = 1024 * 1024 * 1024
FILE_LIMIT = 100_000
DIRECTORY_LIMIT = 10_000
ENTRY_LIMIT = FILE_LIMIT + DIRECTORY_LIMIT
MAX_PATH_DEPTH = 32
MAX_PATH_LENGTH = 1024
MAX_CONCURRENT_RELAYS = 8
PROTECTED = {'.git', '.codex', '.agents', '.aws'}
# Effective resource keys are exactly: cpu, memory_mb, tmpfs_mb.
DEFAULT_RESOURCES = {'cpu': 2.0, 'memory_mb': 2048, 'tmpfs_mb': 512}
_RESOURCE_RANGES = {'cpu': (0.05, 16.0), 'memory_mb': (128, 16384), 'tmpfs_mb': (16, 4096)}
# Leave room for base64 expansion (4/3) plus JSON framing inside FRAME_LIMIT.
REQUEST_BYTES_LIMIT = (FRAME_LIMIT - 64 * 1024) * 3 // 4
DEFAULT_REQUEST_BYTES = REQUEST_BYTES_LIMIT
_BACKGROUND_TASKS = set()
_CHUNK = 64 * 1024
GUEST_CACHE_DIR = '/tmp/worker-bridge-cache'


def normalize_resources(resources=None):
    """Return validated effective resources with keys cpu/memory_mb/tmpfs_mb."""
    if resources is None:
        return dict(DEFAULT_RESOURCES)
    if not isinstance(resources, Mapping):
        raise ValueError('Isolated resources must be a mapping with cpu, memory_mb and tmpfs_mb')
    unknown = set(resources) - set(DEFAULT_RESOURCES)
    if unknown:
        raise ValueError(f'Unknown isolated resource option(s): {", ".join(sorted(map(str, unknown)))}')
    merged = {**DEFAULT_RESOURCES, **dict(resources)}
    cpu = merged['cpu']
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) \
            or not _RESOURCE_RANGES['cpu'][0] <= cpu <= _RESOURCE_RANGES['cpu'][1]:
        raise ValueError('Isolated cpu resource must be a finite number between 0.05 and 16')
    merged['cpu'] = float(cpu)
    for key in ('memory_mb', 'tmpfs_mb'):
        value = merged[key]
        low, high = _RESOURCE_RANGES[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f'Isolated {key} resource must be an integer between {low} and {high}')
    return merged


validate_resources = normalize_resources


def validate_request_bytes(request_bytes=None):
    """Effective decoded relay request bound; None selects the safe default."""
    if request_bytes is None:
        return DEFAULT_REQUEST_BYTES
    if isinstance(request_bytes, bool) or not isinstance(request_bytes, int) \
            or not 1 <= request_bytes <= REQUEST_BYTES_LIMIT:
        raise ValueError(f'Isolated relay request_bytes must be an integer between 1 and {REQUEST_BYTES_LIMIT}')
    return request_bytes


async def _track(task):
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def _run_sync(func, *args, on_abandon=None):
    """Offload sync work; on cancellation the thread finishes before on_abandon."""
    task = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def _finish():
            try:
                await task
            except BaseException:
                pass
            if on_abandon is not None:
                with suppress(Exception):
                    await asyncio.to_thread(on_abandon)
        await _track(asyncio.ensure_future(_finish()))
        raise
    except BaseException:
        if on_abandon is not None:
            with suppress(Exception):
                await asyncio.to_thread(on_abandon)
        raise


async def _discard_tree(path):
    """Remove a tree in a thread; if cancelled, removal continues in background."""
    if path is None:
        return
    task = asyncio.ensure_future(asyncio.to_thread(shutil.rmtree, Path(path), ignore_errors=True))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await _track(task)


async def _cleanup_await(awaitable):
    """Await cleanup; cancellation keeps it running in the background."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _track(task)
        return None


def docker(*args, timeout=60):
    env = child_env()
    if args[:1] == ('build',) and os.name == 'posix':
        # BuildKit needs the host's writable state and proxy during installation.
        for name in ('BUILDX_CONFIG', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY',
                     'https_proxy', 'http_proxy', 'no_proxy'):
            if name in os.environ:
                env[name] = os.environ[name]
    return subprocess.run([docker_executable(environ=env), *args], check=True, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=timeout, env=env).stdout.decode().strip()


def build_image():
    """Explicit setup step; worker launch never downloads or builds an image.

    The shared trusted runner lives in the installed package, not in the
    assets directory, so stage a build context containing both before
    building -- the image then carries the exact host runner version.
    """
    options = []
    if os.name == 'posix' and os.environ.get('SSL_CERT_FILE'):
        options = ['--secret', f"id=proxy_ca,src={os.environ['SSL_CERT_FILE']}"]
    with tempfile.TemporaryDirectory(prefix='worker-bridge-image-') as staging:
        context = Path(staging)
        for asset in ASSETS.iterdir():
            if asset.is_file():
                shutil.copyfile(asset, context / asset.name)
        shutil.copyfile(Path(__file__).with_name('python_checks.py'), context / 'python_checks.py')
        return docker('build', *options, '--tag', IMAGE, str(context), timeout=900)


def approved_image(image):
    if not re.fullmatch(r'(?:(?:sha256:)?[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9._/-]*:[A-Za-z0-9][A-Za-z0-9._-]*)', image):
        raise ValueError('Specify an approved local Docker image tag or image ID')
    try:
        context = json.loads(docker('context', 'inspect'))[0]
        endpoint = context['Endpoints']['docker']['Host']
        local = endpoint.startswith('npipe:') if os.name == 'nt' else endpoint.startswith('unix:///')
        if not local or os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
            raise ValueError('Isolated execution requires the local Docker engine')
        info = json.loads(docker('image', 'inspect', image))[0]
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('Isolated execution requires a running Linux Docker engine and a prepared image') from error
    if info['Os'] != 'linux' or info['Architecture'] != 'amd64':
        raise ValueError('The isolated runner requires a Linux AMD64 image')
    return info['Id']


resolve_image = approved_image


def image_verifier_version(image):
    """Freshness label stamped into the image at build time, or None."""
    try:
        info = json.loads(docker('image', 'inspect', image))[0]
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError):
        return None
    labels = (info.get('Config') or {}).get('Labels') or {}
    return labels.get('worker-bridge-verifier')


def valid_path(name):
    if not isinstance(name, str) or len(name) > MAX_PATH_LENGTH \
            or len(name.encode('utf-8', errors='surrogatepass')) > MAX_PATH_LENGTH:
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    path = PurePosixPath(name)
    if len(path.parts) > MAX_PATH_DEPTH:
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    if str(path) != name or not name or any(
        not part or part in ('.', '..') or part.casefold() in PROTECTED
        or part.rstrip(' .') != part or re.search(r'[<>:"\\|?*~\[\]\x00-\x1f]', part)
        or re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', part, re.I)
        for part in path.parts
    ) or path.is_absolute():
        raise ValueError(f'Unsafe isolated snapshot path: {name!r}')
    return path


def manifest(root):
    root = Path(root)
    if not root.is_dir():
        return {}
    result = {}
    names = {}
    bytes_seen = 0
    entries = 0
    directories = 0
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as scan:
                children = sorted(scan, key=lambda child: child.name)
        except FileNotFoundError:
            continue
        subdirectories = []
        for child in children:
            entries += 1
            if entries > ENTRY_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            path = Path(child.path)
            rel = path.relative_to(root)
            name = rel.as_posix()
            if name == '.git':
                continue
            valid_path(name)
            st = path.lstat()
            if child.is_symlink() or getattr(st, 'st_file_attributes', 0) & 1024:
                raise ValueError(f'Snapshot contains a link or reparse point: {name}')
            prior = names.setdefault(name.casefold(), name)
            if prior != name:
                raise ValueError(f'Case-colliding snapshot paths: {prior}, {name}')
            if child.is_dir(follow_symlinks=False):
                directories += 1
                if directories > DIRECTORY_LIMIT:
                    raise ValueError('Isolated snapshot exceeds its transport allowance')
                subdirectories.append(path)
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError(f'Snapshot contains a non-regular or multiply-linked file: {name}')
            if len(result) >= FILE_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            if bytes_seen + st.st_size > SNAPSHOT_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                while chunk := stream.read(_CHUNK):
                    bytes_seen += len(chunk)
                    if bytes_seen > SNAPSHOT_LIMIT:
                        raise ValueError('Isolated snapshot exceeds its transport allowance')
                    digest.update(chunk)
            result[name] = digest.digest()
        pending.extend(reversed(subdirectories))
    return result


def extract_snapshot(source, destination):
    """Extract only ordinary, bounded files into an empty trusted directory."""
    destination = Path(destination)
    if destination.exists() and (destination.is_symlink() or any(destination.iterdir())):
        raise ValueError('Snapshot destination must be an empty trusted directory')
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

    with tarfile.open(source, mode='r:') as archive:
        for member in archive:
            entries += 1
            if entries > ENTRY_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            name = member.name.removesuffix('/')
            path = valid_path(name)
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
                with suppress(OSError):
                    target.unlink(missing_ok=True)
                raise
            if written != member.size:
                with suppress(OSError):
                    target.unlink(missing_ok=True)
                raise ValueError('Isolated snapshot entry is truncated')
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
            if len(modes) >= FILE_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            modes[name] = int(mode, 8)
    return modes


class _CountingReader:
    """Bound bytes actually read from a snapshot file while tarring it."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.limit = limit
        self.count = 0

    def read(self, size=-1):
        data = self.stream.read(size if size and size > 0 else _CHUNK)
        self.count += len(data)
        if self.count > self.limit:
            raise ValueError('Isolated snapshot exceeds its transport allowance')
        return data

    def readable(self):
        return True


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
                raise ValueError(f'Isolated executable-bit changes cannot be represented by this checkout: {name}')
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
    root = Path(root)
    files = manifest(root)
    modes = trusted_modes(root) if (root / '.git').exists() else {}
    total = 0
    with tarfile.open(target, mode='w', format=tarfile.PAX_FORMAT) as archive:
        for name in sorted(files):
            if len(modes) > FILE_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            source = root / name
            st = source.lstat()
            if source.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size < 0:
                raise ValueError(f'Snapshot contains a non-regular or multiply-linked file: {name}')
            if total + st.st_size > SNAPSHOT_LIMIT:
                raise ValueError('Isolated snapshot exceeds its transport allowance')
            total += st.st_size
            info = tarfile.TarInfo(name)
            info.size = st.st_size
            info.mtime = int(st.st_mtime)
            info.mode = modes.get(name, 0o100644) & 0o777
            info.uid = info.gid = 65532
            info.uname = info.gname = ''
            with source.open('rb') as stream:
                archive.addfile(info, _CountingReader(stream, st.st_size))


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


def _seed_bundle(trusted_base, bundle):
    trusted_base = Path(trusted_base)
    tracked = trusted_modes(trusted_base)
    if manifest(trusted_base).keys() != tracked.keys():
        raise ValueError('Isolated worker base must be a clean tracked snapshot')
    git(trusted_base, 'bundle', 'create', str(bundle), 'HEAD')
    return git(trusted_base, 'rev-parse', 'HEAD')


def _prepare_verification(snapshot, archive):
    snapshot = Path(snapshot)
    original = manifest(snapshot)
    expected_modes = trusted_modes(snapshot) if (snapshot / '.git').exists() else {}
    snapshot_tar(snapshot, archive)
    return original, expected_modes


def _check_verification_export(exported, original, expected_modes, modes):
    exported = Path(exported)
    after = manifest(exported)
    if any(after.get(key) != value or modes.get(key) != expected_modes.get(key, 0o100644)
           for key, value in original.items()):
        raise ValueError('Isolated verification modified candidate source files')
    additions = after.keys() - original.keys()
    if any(not disposable_artifact(exported, key) for key in additions):
        raise ValueError('Isolated verification produced unexpected files')


class IsolatedWorkspace:
    """An independently stored Git checkout and saved OpenCode profile per worker."""

    def __init__(self, directory, image=IMAGE, resources=None):
        self.directory = Path(directory).resolve()
        self.image = image
        self.resources = normalize_resources(resources)
        self.isolated_resources = self.resources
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
        resources = normalize_resources(getattr(self, 'resources', None))
        home_tmpfs_mb = max(16, min(128, resources['tmpfs_mb']))
        command = [docker_executable(excluded=(self.directory,)), 'run', '--rm', '--name', name, '--network', 'none',
                   '--platform', 'linux/amd64',
                   '--read-only', '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt',
                   'no-new-privileges', '--pids-limit', '256',
                   '--cpus', '%g' % resources['cpu'],
                   '--memory', f"{resources['memory_mb']}m",
                   '--memory-swap', f"{resources['memory_mb']}m",
                   '--tmpfs', f"/tmp:rw,nosuid,nodev,mode=1777,size={resources['tmpfs_mb']}m",
                   '--tmpfs', f'/home/worker:rw,nosuid,nodev,uid=65532,gid=65532,size={home_tmpfs_mb}m',
                   '--mount', f'type=volume,source={volume},target=/workspace']
        # The cache root lives on the per-container tmpfs.  Passing it as
        # container environment needs no guest image change and leaves the
        # persistent workspace volume outside every tool cache.
        for name, value in tool_cache_env(GUEST_CACHE_DIR, '/workspace', posix_paths=True).items():
            command += ['--env', f'{name}={value}']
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
        temp = Path(tempfile.mkdtemp(dir=self.directory))
        handed_off = False
        try:
            bundle = temp / 'base.bundle'
            revision = await _run_sync(_seed_bundle, trusted_base, bundle,
                                       on_abandon=lambda: shutil.rmtree(temp, ignore_errors=True))
            handed_off = True
            # A prior interrupted setup may have left partial private volumes.
            # Reinitialization only happens before the first agent session.
            await remove_volume(self.volume)
            await remove_volume(self.profile_volume)
            name = 'worker-bridge-seed-' + uuid.uuid4().hex
            try:
                with bundle.open('rb') as stream:
                    process = await self.command(name, self.volume, 'seed', revision, stdin=stream,
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    _, errors = await asyncio.wait_for(process.communicate(), 125)
                if process.returncode:
                    raise ValueError('Failed to seed isolated checkout: ' + errors.decode(errors='replace')[-1000:])
            finally:
                with suppress(Exception):
                    await _cleanup_await(remove_container(name))
        finally:
            if not handed_off:
                # _run_sync already discarded temp on error/cancellation-after-thread.
                pass
            else:
                await _discard_tree(temp)

    async def export(self, destination):
        if self.active:
            raise ValueError('Stop isolated worker execution before exporting its candidate')
        await self.prepare()
        await self.require_stopped()
        return await self._export(self.volume, Path(destination))

    async def _export(self, volume, destination):
        name = 'worker-bridge-export-' + uuid.uuid4().hex
        temp = Path(tempfile.mkdtemp(dir=self.directory))
        archive = temp / 'snapshot.tar'
        extract_started = False
        extract_settled = False
        try:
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
            finally:
                with suppress(Exception):
                    await _cleanup_await(remove_container(name))
            extract_started = True
            result = await _run_sync(extract_snapshot, archive, Path(destination),
                                     on_abandon=lambda: shutil.rmtree(temp, ignore_errors=True))
            extract_settled = True
            return result
        finally:
            if not extract_started or extract_settled:
                await _discard_tree(temp)

    def agent(self, profile, broker_url, broker_token, on_update=lambda event: None, request_bytes=None):
        return IsolatedAgent(self, profile, broker_url, broker_token, on_update, request_bytes=request_bytes)

    async def verify(self, snapshot, argv, timeout, log):
        from worker_bridge.python_checks import (RUNNER_VERSION, classify, parse_trailer_file,
                                                  valid_trailer, verifier_config)
        info = classify(argv)
        await self.prepare()
        snapshot = Path(snapshot)
        if info is not None and await asyncio.to_thread(image_verifier_version, self.image) != RUNNER_VERSION:
            # Fresh image metadata is required for test checks: an outdated
            # guest runner is refused before it runs, so no trailer it (or
            # candidate stdout) prints can ever be trusted.
            reason = 'Isolated image lacks a current trusted-runner label; rebuild the image'
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            Path(log).write_text(reason + '\n', encoding='utf-8')
            return {'passed': False, 'exit_code': 1, 'output': str(log),
                    'check': {'kind': info['kind'], 'passed': False, 'reason': reason},
                    'verifier': verifier_config(snapshot, [argv], execution='isolated', image=self.image)}
        timeout = int(timeout if timeout is not None else 24 * 60 * 60)
        if timeout < 1:
            raise ValueError('Isolated verification timeout must be positive')
        volume = 'worker-bridge-verify-' + uuid.uuid4().hex
        name = volume + '-run'
        temp = Path(tempfile.mkdtemp(dir=self.directory))
        prepared = False
        try:
            archive = temp / 'verify.tar'
            original, expected_modes = await _run_sync(
                _prepare_verification, snapshot, archive,
                on_abandon=lambda: shutil.rmtree(temp, ignore_errors=True))
            prepared = True
            with archive.open('rb') as source, Path(log).open('wb') as output:
                process = await self.command(name, volume, 'verify', str(timeout), *argv,
                                             stdin=source, stdout=output, stderr=subprocess.STDOUT)
                await asyncio.wait_for(process.wait(), timeout + 10)
            exported = temp / 'export'
            modes = await self._export(volume, exported)
            await _run_sync(_check_verification_export, exported, original, expected_modes, modes)
            result = {'passed': process.returncode == 0, 'exit_code': process.returncode,
                      'output': str(log), 'verifier': verifier_config(
                          snapshot, [argv], execution='isolated', image=self.image)}
            if info is not None:
                # The fresh guest runs the same trusted runner and emits a
                # trailer only after it finishes.  Validate a compatible
                # trailer from the bounded log tail; host stdout/exit alone
                # never satisfies a recognised test check in Docker either.
                trailer = parse_trailer_file(log)
                result['check'] = trailer
                result['passed'] = bool(process.returncode == 0 and valid_trailer(trailer, info['kind'])
                                        and trailer.get('passed'))
            else:
                result['check'] = {'kind': 'script', 'passed': process.returncode == 0}
            return result
        finally:
            with suppress(Exception):
                await _cleanup_await(remove_container(name))
            with suppress(Exception):
                await _cleanup_await(remove_volume(volume))
            if prepared:
                await _discard_tree(temp)

    async def close(self):
        if self.active:
            raise ValueError('Stop isolated execution before closing workspace')
        await self.require_stopped()
        for volume in (self.volume, self.profile_volume):
            await remove_volume(volume)


class IsolatedAgent(OpenCode):
    """Run the same ACP protocol inside a container. Relay only this worker's broker."""

    MAX_CONCURRENT_RELAYS = MAX_CONCURRENT_RELAYS

    def __init__(self, workspace, profile, broker_url, token, on_update, request_bytes=None):
        super().__init__(profile, PurePosixPath('/workspace'), on_update)
        endpoint = urlsplit(broker_url)
        if (endpoint.scheme, endpoint.hostname, endpoint.path) != ('http', '127.0.0.1', '/v1') or not endpoint.port:
            raise ValueError('Isolated relay requires a fixed local broker endpoint')
        self.workspace = workspace
        self.port = endpoint.port
        self.token = token
        self.request_bytes = validate_request_bytes(request_bytes)
        self.effective_request_bytes = self.request_bytes
        self.max_concurrent_relays = self.MAX_CONCURRENT_RELAYS
        self.name = workspace.actor_name
        self.connections = set()
        self.connection_lock = threading.Lock()
        self.http_tasks = set()
        self.write_lock = asyncio.Lock()
        self.stopped = False
        self.transport = None
        self.process = None
        self.reader = self.relay_reader = self.heartbeat = None
        self.ready = None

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
                              'request_bytes': self.request_bytes})
            await asyncio.wait_for(self.ready.wait(), 20)
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *_):
        self.stopped = True
        transport = getattr(self, 'transport', None)
        if transport is not None:
            stdin = getattr(transport, 'stdin', None)
            if stdin is not None:
                with suppress(Exception):
                    stdin.close()
        with self.connection_lock:
            connections = list(self.connections)
            self.connections.clear()
        for connection in connections:
            with suppress(Exception):
                connection.close()
        tasks = [task for task in (getattr(self, 'heartbeat', None), getattr(self, 'relay_reader', None),
                                   getattr(self, 'reader', None), *getattr(self, 'http_tasks', ())) if task]
        for task in tasks:
            with suppress(Exception):
                task.cancel()
        if tasks:
            with suppress(Exception):
                await _cleanup_await(asyncio.gather(*tasks, return_exceptions=True))
        try:
            if transport is not None:
                try:
                    await asyncio.wait_for(transport.wait(), 3)
                except TimeoutError:
                    with suppress(Exception):
                        await _cleanup_await(remove_container(self.name))
                    with suppress(Exception):
                        await asyncio.wait_for(transport.wait(), 10)
                except Exception:
                    pass
        finally:
            with suppress(Exception):
                await _cleanup_await(remove_container(self.name))
            self.workspace.active = None

    async def frame(self, data):
        if getattr(self, 'stopped', False):
            raise ConnectionError('Isolated agent stopped')
        line = (json.dumps(data, separators=(',', ':')) + '\n').encode()
        if len(line) > FRAME_LIMIT:
            raise ValueError('Isolated transport frame exceeds allowance')
        async with self.write_lock:
            if getattr(self, 'stopped', False):
                raise ConnectionError('Isolated agent stopped')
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
                if not isinstance(event, dict):
                    raise ValueError('Unexpected isolated transport event')
                kind = event.get('kind')
                if kind == 'acp':
                    self.process.stdout.feed_data((json.dumps(event['message']) + '\n').encode())
                elif kind == 'ready':
                    self.ready.set()
                elif kind == 'http':
                    request_id = event.get('id')
                    if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
                        continue
                    if len(self.http_tasks) >= self.max_concurrent_relays:
                        with suppress(Exception):
                            await self.frame({'kind': 'http_response', 'id': request_id, 'status': 503,
                                              'content_type': 'application/json'})
                            await self.frame({'kind': 'http_response', 'id': request_id, 'end': True})
                        continue
                    task = asyncio.create_task(asyncio.to_thread(self.relay, event, asyncio.get_running_loop()))
                    self.http_tasks.add(task)
                    task.add_done_callback(self.http_tasks.discard)
                else:
                    raise ValueError('Unexpected isolated transport event')
        finally:
            if self.process is not None:
                with suppress(Exception):
                    self.process.stdout.feed_eof()

    def relay(self, event, loop):
        request_id = event.get('id')
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
            return

        def send(**fields):
            if self.stopped:
                raise ConnectionError('Isolated relay stopped')
            try:
                asyncio.run_coroutine_threadsafe(
                    self.frame({'kind': 'http_response', 'id': request_id, **fields}), loop).result(timeout=20)
            except RuntimeError as error:
                raise ConnectionError('Isolated relay loop stopped') from error

        connection = None
        started = False
        failed = False
        try:
            method, path = event['method'], event['path']
            if (method, path) not in {('GET', '/v1/models'), ('GET', '/v1/models/user'),
                                      ('POST', '/v1/chat/completions')}:
                send(status=403, content_type='application/json')
                started = True
                return
            encoded = event['body']
            if not isinstance(encoded, str):
                raise ValueError('Isolated relay body must be base64 text')
            # Reject by encoded length before decoding/forwarding anything.
            if len(encoded) > ((self.request_bytes + 2) // 3) * 4:
                send(status=413, content_type='application/json')
                started = True
                return
            body = base64.b64decode(encoded, validate=True)
            if len(body) > self.request_bytes:
                send(status=413, content_type='application/json')
                started = True
                return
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
            failed = True
            if not started:
                with suppress(Exception):
                    send(status=502, content_type='application/json')
        finally:
            if connection:
                with suppress(Exception):
                    connection.close()
                with self.connection_lock:
                    self.connections.discard(connection)
            with suppress(Exception):
                # Explicit failure frame: an exception mid-stream must never
                # look like a clean end to the guest.
                if failed:
                    send(error=True)
                else:
                    send(end=True)
