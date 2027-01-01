"""Unpaid end-to-end isolated project delegation through the normal MCP surface."""
import asyncio
import json
from pathlib import Path
import tempfile
import tomllib

from tests.parallel_recovery import call, connection
from ordo_mentium.fixture import git
from ordo_mentium.fixture_script import tool_call
from ordo_mentium.provider import ScriptedProvider
from ordo_mentium.register import register, NAME


async def main():
    with tempfile.TemporaryDirectory() as temp:
        repo = Path(temp) / 'repo'
        repo.mkdir()
        (repo / 'app.py').write_text('VALUE = 1\n')
        (repo / 'verify.py').write_text('from app import VALUE\nassert VALUE in (2, 3)\n')
        git(repo, 'init', '-q')
        git(repo, 'config', 'user.name', 'Test')
        git(repo, 'config', 'user.email', 'test@example.invalid')
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '-qm', 'Fixture')
        base = git(repo, 'rev-parse', 'HEAD')
        (repo / 'private.txt').write_text('Private host fixture')
        actions = iter([
            tool_call('edit', path='app.py', oldString='VALUE = 1', newString='VALUE = 2'),
            tool_call('shell', command='python -B verify.py', description='Verify'),
            {'role': 'assistant', 'content': 'Initial edit ready.'},
            tool_call('edit', path='app.py', oldString='VALUE = 2', newString='VALUE = 3'),
            tool_call('shell', command='python -B verify.py', description='Verify correction'),
            {'role': 'assistant', 'content': 'Correction ready.'},
        ])
        with ScriptedProvider(lambda body: next(actions) if body.get('tools') else
                              {'role': 'assistant', 'content': 'Fixture'}, cost=0.01) as fake:
            original = fake.server.RequestHandlerClass
            class Handler(original):
                def do_GET(self):
                    if self.path == '/key':
                        self.reply({'data': {'limit': None, 'usage': 0, 'limit_remaining': None}})
                    elif self.path.endswith('/endpoints'):
                        self.reply({'data': {'endpoints': [{'tag': 'meta', 'context_length': 32000,
                                                           'supported_parameters': ['tools']}]}})
                    else:
                        super().do_GET()
                def reply(self, value):
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps(value).encode())
            fake.server.RequestHandlerClass = Handler
            entry = tomllib.loads(register(repo).read_text())['mcp_servers'][NAME]
            bootstrap = ('import runpy, sys; import ordo_mentium.live_gateway as gateway; '
                         f'gateway.ORIGIN = {fake.url.removesuffix("/v1")!r}; '
                         'gateway.pilot_key = lambda: "fixture-key"; '
                         'sys.argv = ["ordo_mentium.server", *sys.argv[1:]]; '
                         'runpy.run_module("ordo_mentium.server", run_name="__main__")')
            entry['args'] = ['-c', bootstrap, '--project', str(repo)]
            async with connection(entry) as client:
                sequence = 1
                async def invoke(name, **kw):
                    nonlocal sequence
                    sequence += 1
                    error, result = await call(client, name, sequence, **kw)
                    assert not error, result
                    return result
                async def ready(subagent):
                    for _ in range(15):
                        state = await invoke('subagent_wait_group', subagent_ids=[subagent], seconds=5)
                        if state['subagents'][0]['status'] != 'running':
                            assert state['subagents'][0]['status'] == 'ready_for_review', state
                            return
                    raise AssertionError('Subagent did not finish')
                async def verified(subagent):
                    await invoke('subagent_verify_start', subagent_id=subagent)
                    for _ in range(15):
                        state = await invoke('subagent_verify_wait', subagent_id=subagent, seconds=10)
                        verification = state.get('verification') or {}
                        if verification and verification.get('status') != 'running':
                            return verification
                    raise AssertionError(f'Verification did not finish: {verification}')
                async def cleanup(subagent, preserve):
                    for name, arguments in (
                            ('subagent_cancel', {'subagent_id': subagent}),
                            ('subagent_release_environment', {'subagent_id': subagent})):
                        try:
                            await invoke(name, **arguments)
                        except Exception:
                            if not preserve:
                                raise
                await invoke('subagent_execution', mode='isolated')
                await invoke('supervisor_start')
                row = await invoke('subagent_start_project', assignment='Change VALUE to 2 and test.',
                                   model='meta/muse-ember', route='meta', edit_paths=['app.py'],
                                   checks=[['python', '-B', 'verify.py']])
                subagent = row['subagent_id']
                try:
                    await ready(subagent)
                    await verified(subagent)
                    first = await invoke('subagent_result', subagent_id=subagent)
                    assert first['verification']['passed'] and '+VALUE = 2' in first['patch'], first
                    await invoke('subagent_message', subagent_id=subagent, instruction='Change VALUE to 3 and test.')
                    await ready(subagent)
                    await verified(subagent)
                    final = await invoke('subagent_result', subagent_id=subagent)
                    assert final['verification']['passed'] and '+VALUE = 3' in final['patch'], final
                    assert final['sha256'] != first['sha256']
                    await invoke('subagent_accept', subagent_id=subagent, sha256=final['sha256'])
                    await invoke('supervisor_integrate', subagent_id=subagent, sha256=final['sha256'], expected_head=base)
                    await invoke('supervisor_verify_start')
                    for _ in range(15):
                        state = await invoke('supervisor_start')
                        evidence = state['pending']['verification']
                        if evidence['status'] != 'running':
                            break
                        await invoke('subagent_wait_group', seconds=4)
                    assert evidence['passed'], evidence
                    committed = await invoke('supervisor_commit', sha256=evidence['fingerprint'],
                                             subject='Integrate fixture', body='Preserve the reviewed isolated change.')
                    assert committed['head'] != base and git(repo, 'rev-parse', 'HEAD') == base
                    assert (repo / 'app.py').read_text().strip() == 'VALUE = 1'
                    assert (repo / 'private.txt').read_text() == 'Private host fixture'
                except BaseException:
                    # Cleanup errors must not hide the original failure.
                    await cleanup(subagent, preserve=True)
                    raise
                await cleanup(subagent, preserve=False)
                await invoke('supervisor_close', retain_unpromoted=True)
    print('Isolated MCP start, correction, candidate and integration verification, commit and release passed.')


if __name__ == '__main__':
    asyncio.run(main())
