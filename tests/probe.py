import asyncio
import json
import uuid

from ordo_mentium.acp import OpenCode, RUNTIME
from ordo_mentium.fixture import checkout, verify
from ordo_mentium.fixture_script import steps, tool_call
from ordo_mentium.provider import ScriptedProvider, config


def finish():
    return {'role': 'assistant', 'content': 'Done.'}


async def main():
    run = RUNTIME / 'runs' / ('probe-' + uuid.uuid4().hex[:8])
    cwd = run / 'worktree'
    profile = run / 'profile'
    run.mkdir(parents=True)
    base = checkout(cwd)
    actions = iter([
        *steps(0),
        finish(),
        *steps(1),
        finish(),
        tool_call('shell', command='python -B hold.py', description='Run the cancellation fixture'),
    ])
    results = []

    def answer(body):
        if not body.get('tools'):
            return finish()
        return next(actions, finish())

    def update(event):
        if event['sessionUpdate'].startswith('tool_call') or event['sessionUpdate'] == 'needs_attention':
            results.append(event)

    with ScriptedProvider(answer) as fake:
        config(profile, fake.url, 'fake', stop_probe=True)
        async with OpenCode(profile, cwd, update) as subagent:
            await asyncio.wait_for(subagent.open(), 20)
            assert (await asyncio.wait_for(subagent.prompt('Implement ignore case and run tests'), 30))['stopReason'] == 'end_turn'
            assert b'needle.casefold()' in (cwd / 'filter_lines.py').read_bytes(), results
            assert not (await verify(cwd, base))['passed']
            print('First edit and independent negative check passed', flush=True)
            session = subagent.session
            assert (await asyncio.wait_for(subagent.prompt('Implement invert match and rerun the tests'), 30))['stopReason'] == 'end_turn'
            assert subagent.session == session
            check = await verify(cwd, base)
            assert check['passed'], (check, results)
            assert any('Ran 4 tests' in json.dumps(event) and r'\nOK' in json.dumps(event) for event in results), results
            print('Same-session correction and subagent + independent tests passed', flush=True)
            prompt = asyncio.create_task(subagent.prompt('Run the harmless cancellation fixture'))
            try:
                for _ in range(260):
                    if (cwd / 'heartbeat').exists():
                        break
                    await asyncio.sleep(0.15)
                else:
                    raise AssertionError(f'Cancellation fixture never started: {results[-5:]}')
                await subagent.cancel()
                assert (await asyncio.wait_for(prompt, 8))['stopReason'] == 'cancelled'
            finally:
                if not prompt.done():
                    prompt.cancel()
                    await asyncio.gather(prompt, return_exceptions=True)
        pids = [int((cwd / name).read_text()) for name in ('parent.pid', 'child.pid')]
        from ordo_mentium.host import process_running
        for _ in range(30):
            if not any(process_running(pid) for pid in pids):
                break
            await asyncio.sleep(0.2)
        else:
            raise AssertionError('A fixture process survived ACP cancellation and job close')
        heartbeat = (cwd / 'heartbeat').stat().st_size
        await asyncio.sleep(0.5)
        assert heartbeat == (cwd / 'heartbeat').stat().st_size
        print('Cancelled ACP prompt and verified parent and child exited', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
