"""Exercise the project MCP tools from a fresh Codex App Server."""
import argparse
import asyncio
import json
import shutil

from ordo_mentium.acp import ROOT, RUNTIME


async def main(action):
    data = (RUNTIME / 'codex-probe').as_posix()
    process = await asyncio.create_subprocess_exec(shutil.which('codex'), 'app-server',
        '-c', 'sqlite_home=' + json.dumps(data), '-c', 'log_dir=' + json.dumps(data), cwd=ROOT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        limit=4 * 1024 * 1024)
    request_id = 0

    async def request(method, params, notify=False):
        nonlocal request_id
        request_id += 1
        envelope = {'method': method, 'params': params}
        if not notify:
            envelope['id'] = request_id
        process.stdin.write((json.dumps(envelope) + '\n').encode())
        await process.stdin.drain()
        if not notify:
            while line := await asyncio.wait_for(process.stdout.readline(), 20):
                message = json.loads(line)
                if message.get('id') == request_id and 'method' not in message:
                    if 'error' in message:
                        raise RuntimeError(message['error'])
                    return message['result']
            raise RuntimeError('Codex App Server exited early')

    try:
        await request('initialize', {'clientInfo': {'name': 'ordo_mentium_pilot', 'version': '0.1.0'},
                                     'capabilities': {'experimentalApi': True}})
        await request('initialized', {}, notify=True)
        result = await request('thread/start', {'cwd': str(ROOT), 'ephemeral': True})
        chat_id = result['thread']['id']
        result = await request('mcpServerStatus/list', {'threadId': chat_id, 'serverName': 'ordo_mentium'})
        server = next(row for row in result['data'] if row['name'] == 'ordo_mentium')
        assert {'subagent_start', 'subagent_message', 'subagent_wait', 'subagent_result', 'subagent_accept'} <= set(server['tools'])
        print('Codex App Server loaded the project MCP tools', flush=True)

        async def call(tool, **arguments):
            reply = await request('mcpServer/tool/call', {'threadId': chat_id, 'server': 'ordo_mentium',
                'tool': tool, 'arguments': arguments})
            if reply.get('isError'):
                raise RuntimeError(reply['content'][0]['text'])
            return reply.get('structuredContent') or json.loads(reply['content'][0]['text'])

        click_trial = action == 'click'
        if click_trial:
            assert 'target' in server['tools']['subagent_start']['inputSchema']['properties']
            initial = await call('subagent_start', target='click', backend='live', assignment=(
                'Fix the invalid-value error hint for Click options with show_envvar=True and no '
                'explicit envvar. Omit the misleading env var None hint. Preserve explicit envvar '
                'hints when enabled and hide them when disabled. Run the frozen check and report.'))
            subagent_id = initial['subagent_id']
            print(f'Subagent handle: {subagent_id}', flush=True)
        elif action == 'start':
            initial = await call('subagent_start', assignment=(
                'Implement only --ignore-case. Use Unicode casefolding and preserve the original lines. '
                'Run the frozen tests and report any remaining failures.'))
            subagent_id = initial['subagent_id']
            print(f'Subagent handle: {subagent_id}', flush=True)
        else:
            subagent_id = action[0]
            if len(action) == 2:
                verdict = await call('subagent_accept', subagent_id=subagent_id, sha256=action[1])
                assert verdict['status'] == 'accepted', verdict
                print('Supervisor accepted the independently verified patch.', flush=True)
                return
            await call('subagent_message', subagent_id=subagent_id, instruction=(
                'Add --invert-match. Combine it with --ignore-case, preserve original lines and '
                'keep ordinary case-sensitive filtering. Run the frozen tests again.'))

        while True:
            state = await call('subagent_wait', subagent_id=subagent_id, seconds=10)
            if state['status'] != 'running':
                assert state['status'] == 'ready_for_review', state
                break
            if state.get('progress'):
                print(state['progress'], flush=True)
        candidate = await call('subagent_result', subagent_id=subagent_id, verify_candidate=True)
        print(json.dumps({key: candidate[key] for key in (
            'subagent_id', 'patch', 'checkout', 'subagent_test', 'verification', 'sha256')}, indent=2), flush=True)
        if click_trial:
            assert candidate['verification']['passed'] and candidate['subagent_test']['exit_code'] == 0
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            process.kill()
            await process.wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--follow-up', nargs=1, metavar='SUBAGENT')
    mode.add_argument('--accept', nargs=2, metavar=('SUBAGENT', 'DIGEST'))
    mode.add_argument('--click', action='store_true', help='use the separately authorized live Click pilot')
    args = parser.parse_args()
    asyncio.run(main(args.follow_up or args.accept or ('click' if args.click else 'start')))
