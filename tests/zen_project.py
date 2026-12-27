"""Offline OpenCode → MCP broker → anonymous Zen wire contract."""
import asyncio
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

from tests.parallel_recovery import call, connection
from worker_bridge.fixture import git
from worker_bridge.fixture_script import tool_call
from worker_bridge.provider import ScriptedProvider
from worker_bridge.register import NAME, register

MODEL = 'opencode/big-pickle'
CATALOG = b'''
schema = 2
name = "Big Pickle"
[capabilities]
tools = { supported = true }
structured_output = true
temperature = true
[limit]
context = 200000
input = 160000
output = 32000
[api.chat-completions]
base_url = "https://opencode.ai/inference/openai/v1"
compatibility = { reasoning_field = "reasoning_content" }
[cost.text.input]
price = 0
cache = { read = 0, write = 0 }
[cost.text.output]
price = 0
'''

# Substitute the network boundary alone. A paid fallback or forwarded
# credential must fail the test even if the worker eventually succeeds.
BOOTSTRAP = """
import io, os, urllib.request
from worker_bridge import server, live_gateway
os.environ.pop('OPENROUTER_API_KEY', None)
def no_key():
    raise AssertionError('paid credential accessed')
live_gateway.pilot_key = no_key
original = urllib.request.OpenerDirector.open
def local(self, req, *args, **kwargs):
    url = req if isinstance(req, str) else req.full_url
    if url == 'https://raw.githubusercontent.com/anomalyco/models.dev/dev/providers/opencode/models/big-pickle.toml':
        return io.BytesIO(catalog)
    assert url == 'https://opencode.ai/inference/openai/v1/chat/completions', url
    assert not req.has_header('Authorization')
    req.full_url = target + '/chat/completions'
    return original(self, req, *args, **kwargs)
urllib.request.OpenerDirector.open = local
server.main()
"""


async def main():
    with tempfile.TemporaryDirectory() as temp:
        repo = Path(temp) / 'repo'
        repo.mkdir()
        (repo / 'app.py').write_text('VALUE = 1\n')
        (repo / 'verify.py').write_text('from app import VALUE\nassert VALUE == 2\n')
        git(repo, 'init', '-q')
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Fixture')
        entry = tomllib.loads(register(repo).read_text())['mcp_servers'][NAME]
        subprocess.run([sys.executable, '-m', 'worker_bridge.cli', 'policy', 'privacy', str(repo),
                        '--zen-models', MODEL, '--accept-zen-retention', '--routes', 'opencode-zen'], check=True)
        steps = iter([tool_call('edit', path='app.py', oldString='VALUE = 1', newString='VALUE = 2'),
                      {'role': 'assistant', 'content': 'Done.'}])
        with ScriptedProvider(lambda body: next(steps) if body.get('tools') else
                              {'role': 'assistant', 'content': 'Fixture'}) as fake:
            code = f'catalog={CATALOG!r}\ntarget={fake.url!r}\n' + BOOTSTRAP
            entry['args'][:2] = ['-c', code]
            async with connection(entry) as client:
                seq = iter(range(2, 100))

                async def invoke(name, **kw):
                    error, result = await call(client, name, next(seq), **kw)
                    assert not error, result
                    return result

                assert (await invoke('worker_models', model=MODEL))['endpoints'][0]['tag'] == 'opencode-zen'
                await invoke('supervisor_start')
                for model, route in [('meta/muse-ember-1.1', 'google-vertex/global'),
                                     ('opencode/deepseek-v4.1-flash-free', 'opencode-zen')]:
                    denied, reason = await call(client, 'worker_start_project', next(seq),
                                                assignment='Should be denied', model=model, route=route)
                    assert denied and 'approved' in str(reason), reason
                row = await invoke('worker_start_project', assignment='Change VALUE to 2.',
                                   model=MODEL, route='opencode-zen', edit_paths=['app.py'],
                                   checks=[['python', '-B', 'verify.py']], request_limit=6)
                worker = row['worker_id']
                try:
                    while row['status'] == 'running':
                        row = await invoke('worker_wait', worker_id=worker, seconds=10)
                    assert row['status'] == 'ready_for_review', row.get('reason')
                    result = await invoke('worker_result', worker_id=worker, verify_candidate=True)
                    assert result['verification']['passed'] and '+VALUE = 2' in result['patch']
                    assert row['accounting']['reported_cost_usd'] == 0
                    assert row['accounting']['requests'] == len(fake.requests) > 0
                    assert all(r['model'] == 'big-pickle' and 'provider' not in r for r in fake.requests)
                finally:
                    await invoke('worker_cancel', worker_id=worker)
                    await invoke('supervisor_close', retain_unpromoted=True)
    print('Anonymous Zen broker, tool continuation, verification and zero cost passed.')


if __name__ == '__main__':
    asyncio.run(main())
