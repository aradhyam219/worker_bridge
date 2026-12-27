import asyncio
import json
import os
from pathlib import Path, PurePosixPath
import tempfile

from worker_bridge.host import ManagedProcess
from worker_bridge.installation import ROOT, RUNTIME, EXE


# The broker owns model selection. Keep OpenCode's built-in defaults
# and background catalog refresh out of both native and isolated sessions.
BROKER_ENV = {'OPENCODE_DISABLE_FREE_MODELS': '1', 'OPENCODE_DISABLE_MODELS_FETCH': '1'}


class ACPProcessExited(RuntimeError):
    """ACP stdout reached EOF (or stdin broke) because the process exited.

    Distinct from ACP error responses, malformed data, timeouts and
    cancellation so callers can retry only a proven pre-prompt exit.
    """


def tool_cache_env(cache_root, candidate=None, create=False, posix_paths=False):
    if posix_paths:
        root = PurePosixPath(cache_root)
        if candidate is not None and root.is_relative_to(PurePosixPath(candidate)):
            raise ValueError('Tool cache directory must be outside the candidate checkout')
    else:
        root = Path(cache_root)
        if candidate is not None and root.resolve().is_relative_to(Path(candidate).resolve()):
            raise ValueError('Tool cache directory must be outside the candidate checkout')
    subdirs = {'PIP_CACHE_DIR': 'pip', 'UV_CACHE_DIR': 'uv', 'RUFF_CACHE_DIR': 'ruff',
               'MYPY_CACHE_DIR': 'mypy', 'HATCH_CACHE_DIR': 'hatch',
               'POETRY_CACHE_DIR': 'poetry'}
    temporary = root / 'tmp'
    env = {name: str(root / subdir) for name, subdir in subdirs.items()}
    env.update({
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPYCACHEPREFIX': str(root / 'pycache'),
        'XDG_CACHE_HOME': str(root),
        'COVERAGE_FILE': str(root / 'coverage' / '.coverage'),
        'TEMP': str(temporary), 'TMP': str(temporary), 'TMPDIR': str(temporary),
        'WORKER_BRIDGE_CACHE_DIR': str(root),
    })
    if create:
        for subdir in ('tmp', 'coverage', *subdirs.values()):
            (root / subdir).mkdir(parents=True, exist_ok=True)
    return env


def child_env(cache_root=None, candidate=None):
    names = ('PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT',
             'USERPROFILE', 'USERNAME', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA',
             'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'TEMP', 'TMP')
    env = {name: os.environ[name] for name in names if name in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    if cache_root is not None:
        env.update(tool_cache_env(cache_root, candidate, create=True))
    return env


class OpenCode:
    def __init__(self, profile, cwd, on_update=lambda event: None):
        self.profile = profile
        self.cwd = cwd
        self.on_update = on_update
        self.pending = {}
        self.next_id = 0
        self.session = None
        self._cache_directory = None

    async def __aenter__(self):
        temporary = tempfile.TemporaryDirectory(prefix='worker-bridge-cache-')
        self._cache_directory = temporary
        try:
            env = child_env(Path(temporary.name) / 'cache', self.cwd)
            if os.name == 'posix':
                env['HOME'] = str(self.profile)
            env.update({f'XDG_{name.upper()}_HOME': str(self.profile / name)
                        for name in ('config', 'data', 'state')})
            env.update(BROKER_ENV, OPENCODE_DISABLE_PROJECT_CONFIG='1', OPENCODE_DISABLE_CLAUDE_CODE='1')
        except BaseException:
            temporary.cleanup()
            self._cache_directory = None
            raise
        self.job = ManagedProcess()
        try:
            self.process = await self.job.start(
                str(EXE), 'acp', cwd=self.cwd, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
                creationflags=0x08000000 if os.name == 'nt' else 0,  # CREATE_NO_WINDOW
            )
        except BaseException:
            self.job.close()
            temporary.cleanup()
            self._cache_directory = None
            raise
        self.reader = asyncio.create_task(self.read())
        return self

    async def __aexit__(self, *_):
        try:
            self.job.close()
            await asyncio.wait_for(self.process.wait(), 10)
            await self.reader
        finally:
            if self._cache_directory is not None:
                self._cache_directory.cleanup()
                self._cache_directory = None

    async def send(self, message):
        # process may be absent/None before __aenter__ (IsolatedAgent also
        # starts with process=None and overrides send()); treat that, like a
        # known returncode, as an exited process rather than crashing here.
        process = getattr(self, 'process', None)
        if process is None or getattr(process, 'returncode', None) is not None:
            raise ACPProcessExited('OpenCode ACP process exited')
        try:
            process.stdin.write((json.dumps({'jsonrpc': '2.0', **message}) + '\n').encode())
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as error:
            raise ACPProcessExited('OpenCode ACP process exited') from error

    async def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        result = asyncio.get_running_loop().create_future()
        self.pending[request_id] = result
        try:
            await self.send({'id': request_id, 'method': method, 'params': params})
            return await result
        finally:
            self.pending.pop(request_id, None)

    async def read(self):
        exited = False
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                method = message.get('method')
                if method == 'session/update':
                    self.on_update(message['params']['update'])
                elif method and 'id' in message:
                    request_id = message['id']
                    if method == 'session/request_permission':
                        self.on_update({'sessionUpdate': 'needs_attention', 'reason': 'Permission required'})
                        await self.send({'id': request_id, 'result': {'outcome': {'outcome': 'cancelled'}}})
                    elif method == 'elicitation/create':
                        self.on_update({'sessionUpdate': 'needs_attention',
                                        'reason': message['params'].get('message', 'Worker question')})
                        await self.send({'id': request_id, 'result': {'action': 'cancel'}})
                    else:
                        await self.send({'id': request_id, 'error': {'code': -32601, 'message': 'Unsupported request'}})
                elif future := self.pending.get(message.get('id')):
                    if not future.done():
                        if 'error' in message:
                            error = message['error']
                            future.set_exception(RuntimeError(f"ACP error {error.get('code')}: {error.get('message')}"))
                        else:
                            future.set_result(message['result'])
            exited = True
        except ACPProcessExited:
            # A send() inside the loop hit the dead process: also a proven
            # exit, so pending requests get the specific exception below.
            exited = True
            raise
        finally:
            for future in self.pending.values():
                if not future.done():
                    # Only a clean EOF (or the dead-process send above)
                    # proves the process exited; any other error escaping
                    # the loop (malformed data, handler failure,
                    # cancellation) keeps the generic error.
                    future.set_exception(
                        ACPProcessExited('OpenCode ACP process exited (EOF)') if exited
                        else RuntimeError('OpenCode ACP connection closed'))

    async def open(self, session=None, mcp_servers=None):
        init = await self.request('initialize', {'protocolVersion': 1,
            'clientCapabilities': {'elicitation': {'form': True}},
            'clientInfo': {'name': 'codex-worker-bridge', 'version': '0.1.0'}})
        if init.get('protocolVersion') != 1:
            raise RuntimeError('OpenCode did not negotiate ACP 1')
        params = {'cwd': str(self.cwd), 'mcpServers': mcp_servers or []}
        if session:
            params['sessionId'] = session
        result = await self.request('session/resume' if session else 'session/new', params)
        self.session = session or result['sessionId']
        return result

    async def prompt(self, instruction):
        # ACP treats slash-prefixed input as a command, so always send plain assignment text.
        return await self.request('session/prompt', {'sessionId': self.session,
            'prompt': [{'type': 'text', 'text': 'Supervisor instruction:\n' + instruction}]})

    async def cancel(self):
        await self.send({'method': 'session/cancel', 'params': {'sessionId': self.session}})
