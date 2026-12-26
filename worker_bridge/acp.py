import asyncio
import json
import os
from pathlib import Path

from worker_bridge.windows import ProcessJob
from worker_bridge.installation import ROOT, RUNTIME, EXE


def child_env():
    names = ('PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT',
             'USERPROFILE', 'USERNAME', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA',
             'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'TEMP', 'TMP')
    return {**{name: os.environ[name] for name in names if name in os.environ},
            'PYTHONDONTWRITEBYTECODE': '1'}


class OpenCode:
    def __init__(self, profile, cwd, on_update=lambda event: None):
        self.profile = profile
        self.cwd = cwd
        self.on_update = on_update
        self.pending = {}
        self.next_id = 0
        self.session = None

    async def __aenter__(self):
        env = child_env()
        env.update({f'XDG_{name.upper()}_HOME': str(self.profile / name)
                    for name in ('cache', 'config', 'data', 'state')})
        env.update(OPENCODE_DISABLE_PROJECT_CONFIG='1', OPENCODE_DISABLE_CLAUDE_CODE='1')
        self.job = ProcessJob()
        try:
            self.process = await asyncio.create_subprocess_exec(
                str(EXE), 'acp', cwd=self.cwd, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
            try:
                self.job.attach(self.process.pid)
            except OSError:
                if self.process.returncode is None:
                    self.process.kill()
                    await self.process.wait()
                raise
        except BaseException:
            self.job.close()
            raise
        self.reader = asyncio.create_task(self.read())
        return self

    async def __aexit__(self, *_):
        self.job.close()
        await asyncio.wait_for(self.process.wait(), 10)
        await self.reader

    async def send(self, message):
        self.process.stdin.write((json.dumps({'jsonrpc': '2.0', **message}) + '\n').encode())
        await self.process.stdin.drain()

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
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError('OpenCode ACP connection closed'))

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
