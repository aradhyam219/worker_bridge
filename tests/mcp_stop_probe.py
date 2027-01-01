"""Verify that cancelling a pending MCP wait stops the actual subagent tree."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import sys

from ordo_mentium.acp import ROOT, RUNTIME
from ordo_mentium.host import process_running


@asynccontextmanager
async def connection(server=None):
    if server is None:
        server = {'command': sys.executable, 'args': ['-m', 'ordo_mentium.server'], 'cwd': str(ROOT)}
    process = await asyncio.create_subprocess_exec(
        server['command'], *server['args'], cwd=server['cwd'], stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={**os.environ, **server.get('env', {})},
    )

    async def send(method, params, request_id=None):
        message = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if request_id is not None:
            message['id'] = request_id
        process.stdin.write((json.dumps(message) + '\n').encode())
        await process.stdin.drain()

    async def receive(request_id):
        async with asyncio.timeout(25):
            while line := await process.stdout.readline():
                message = json.loads(line)
                if message.get('id') == request_id:
                    if 'error' in message:
                        raise RuntimeError(message['error'])
                    return message['result']
            raise RuntimeError('The MCP ordo exited before replying')

    try:
        await send('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                 'clientInfo': {'name': 'stop-fixture', 'version': '1'}}, 1)
        await receive(1)
        await send('notifications/initialized', {})
        yield process, send, receive
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 8)
        except TimeoutError:
            process.kill()
            await process.wait()


async def main():
    async with connection() as (_, send, receive):
        await send('tools/call', {'name': 'subagent_start', 'arguments': {
            'assignment': 'Run the cancellation fixture.', 'backend': 'stop_probe'}}, 2)
        result = await receive(2)
        assert not result.get('isError'), result
        subagent = result.get('structuredContent') or json.loads(result['content'][0]['text'])
        run = RUNTIME / 'runs' / subagent['subagent_id']
        checkout = run / 'worktree'
        await send('tools/call', {'name': 'subagent_wait', 'arguments': {
            'subagent_id': subagent['subagent_id'], 'seconds': 20}}, 3)

        async with asyncio.timeout(45):
            while not (checkout / 'heartbeat').exists():
                await asyncio.sleep(0.15)
        # Start a fresh pending wait so the signal cannot target an expired request.
        await send('tools/call', {'name': 'subagent_wait', 'arguments': {
            'subagent_id': subagent['subagent_id'], 'seconds': 20}}, 4)
        pids = [int((checkout / name).read_text()) for name in ('parent.pid', 'child.pid')]
        assert all(process_running(pid) for pid in pids)
        await asyncio.sleep(0.5)
        await send('notifications/cancelled', {'requestId': 4, 'reason': 'Cancellation fixture'})

        async with asyncio.timeout(8):
            while any(process_running(pid) for pid in pids):
                await asyncio.sleep(0.15)
        async with asyncio.timeout(8):
            while True:
                state = json.loads((run / 'status.json').read_text())
                if state['status'] != 'running':
                    break
                await asyncio.sleep(0.15)
        assert state['status'] == 'cancelled', state
        assert state['reason'] == 'Supervisor wait interrupted', state
        heartbeat = (checkout / 'heartbeat').stat().st_size
        await asyncio.sleep(0.5)
        assert (checkout / 'heartbeat').stat().st_size == heartbeat
        print('MCP cancellation stopped the subagent command and its child. Heartbeat stopped.')
if __name__ == '__main__':
    asyncio.run(main())
