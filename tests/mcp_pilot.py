"""Drive the registered project MCP tools over stdio as the supervising client."""
import argparse
import asyncio
import json
import sys

from ordo_mentium.acp import ROOT, RUNTIME

dependencies = RUNTIME / 'python'
sys.path[:0] = [str(dependencies / part) for part in ('', 'win32', 'win32/lib', 'pywin32_system32')]
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def pilot(backend, resume=None, accept=None):
    entry = {'command': sys.executable, 'args': ['-m', 'ordo_mentium.server'], 'cwd': str(ROOT)}
    parameters = StdioServerParameters(command=entry['command'], args=entry['args'], cwd=entry['cwd'])
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert {'subagent_start', 'subagent_wait', 'subagent_message', 'subagent_cancel',
                    'subagent_result', 'subagent_accept'} <= tools
            print('Project MCP tools discovered over stdio', flush=True)

            async def call(name, **args):
                result = await asyncio.wait_for(client.call_tool(name, args), 42)
                if result.isError:
                    raise ValueError(result.content[0].text)
                return result.structuredContent or json.loads(result.content[0].text)

            async def wait(subagent_id):
                previous = None
                while True:
                    state = await call('subagent_wait', subagent_id=subagent_id, seconds=10)
                    update = state.get('progress')
                    if update and update != previous:
                        print(update, flush=True)
                        previous = update
                    if state['status'] != 'running':
                        print('Subagent:', state['status'], state.get('reason'), state.get('summary'), flush=True)
                        assert state['status'] == 'ready_for_review', state
                        return

            if accept:
                subagent_id, digest = accept
                state = await call('subagent_accept', subagent_id=subagent_id, sha256=digest)
                print('Supervisor accepted independently verified candidate:', state['status'])
                return
            if resume:
                subagent_id = resume
            else:
                job = await call('subagent_start', backend=backend, assignment=(
                    'For this first turn implement only --ignore-case using Unicode casefold on both the '
                    'needle and the text. Preserve original output text. Leave --invert-match behavior for '
                    'my follow-up, even though you will see tests for it. Read, edit, and run the tests.'))
                subagent_id = job['subagent_id']
                print('Subagent handle:', subagent_id, flush=True)
                await wait(subagent_id)
            first = await call('subagent_result', subagent_id=subagent_id, verify_candidate=True)
            assert 'casefold' in first['patch'] and not first['verification']['passed'], first
            if backend == 'fake':
                assert first['subagent_test']['exit_code'] == 1, first
            print('First patch and independent negative check:', json.dumps(first['patch']), flush=True)
            await call('subagent_message', subagent_id=subagent_id, instruction=(
                'Implement --invert-match and make it compose with --ignore-case. Keep original text, '
                'leave tests untouched, and run them again.'))
            await wait(subagent_id)
            final = await call('subagent_result', subagent_id=subagent_id, verify_candidate=True)
            print(json.dumps(final, indent=2, ensure_ascii=True), flush=True)
            assert final['verification']['passed'], final
            if backend == 'fake':
                assert final['subagent_test']['exit_code'] == 0, final


if __name__ == '__main__':
    sys.stdout.reconfigure(errors='backslashreplace')
    parser = argparse.ArgumentParser()
    parser.add_argument('backend', choices=['fake', 'live'])
    parser.add_argument('--resume')
    parser.add_argument('--accept', nargs=2, metavar=('SUBAGENT', 'DIGEST'))
    args = parser.parse_args()
    asyncio.run(pilot(args.backend, args.resume, args.accept))
