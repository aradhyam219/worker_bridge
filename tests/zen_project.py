"""Offline OpenCode → MCP broker → anonymous Zen wire contract."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Lock
import tomllib

from tests.parallel_recovery import call, connection, rejected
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


def zen_entry(temp, fake, *, verify=False):
    """Registered fixture repo wired to the local fake Zen upstream."""
    repo = Path(temp) / 'repo'
    repo.mkdir()
    (repo / 'app.py').write_text('VALUE = 1\n')
    if verify:
        (repo / 'verify.py').write_text('from app import VALUE\nassert VALUE == 2\n')
    git(repo, 'init', '-q')
    git(repo, 'add', '.')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Fixture')
    entry = tomllib.loads(register(repo).read_text())['mcp_servers'][NAME]
    subprocess.run([sys.executable, '-m', 'worker_bridge.cli', 'policy', 'privacy', str(repo),
                    '--zen-models', MODEL, '--accept-zen-retention', '--routes', 'opencode-zen'], check=True)
    entry['args'][:2] = ['-c', f'catalog={CATALOG!r}\ntarget={fake.url!r}\n' + BOOTSTRAP]
    return entry


async def interrupted_replay():
    """A truncated Zen SSE must not be replayed by OpenCode."""
    with tempfile.TemporaryDirectory() as temp:
        lock, task_records, truncated = Lock(), [], Event()

        def task_count():
            with lock:
                return len(task_records)

        with ScriptedProvider(lambda body: {'role': 'assistant', 'content': 'Done.'}) as fake:
            original = fake.server.RequestHandlerClass

            class Handler(original):
                def do_POST(self):
                    raw = self.rfile.read(int(self.headers['Content-Length']))
                    body = json.loads(raw)
                    first_task = False
                    if body.get('tools'):
                        with lock:
                            # Failure messages must not leak prompt bodies.
                            task_records.append({'model': body.get('model'),
                                                 'provider_present': 'provider' in body})
                            first_task = len(task_records) == 1
                    if first_task:
                        # Partial content, no generation ID, then EOF before [DONE]:
                        # ambiguous whether upstream accepted/billed the task.
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.end_headers()
                        chunk = {'model': body['model'], 'object': 'chat.completion.chunk',
                                 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'Working'},
                                              'finish_reason': None}]}
                        self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                        self.wfile.flush()
                        truncated.set()
                        self.close_connection = True
                        return
                    # Tool-less background (and any later task) succeeds normally:
                    # a replay reaching here would make the worker falsely succeed.
                    stream = self.rfile
                    try:
                        self.rfile = BytesIO(raw)
                        super().do_POST()
                    finally:
                        self.rfile = stream

            fake.server.RequestHandlerClass = Handler
            entry = zen_entry(temp, fake)
            seq = iter(range(2, 100))

            async def invoke(client, name, **kw):
                error, result = await call(client, name, next(seq), **kw)
                assert not error, result
                return result

            async def settled(client, worker):
                async with asyncio.timeout(90):
                    while True:
                        row = await invoke(client, 'worker_wait', worker_id=worker, seconds=10)
                        if row['status'] != 'running':
                            return row

            async with connection(entry) as client:
                assert (await invoke(client, 'worker_models', model=MODEL))['endpoints'][0]['tag'] == 'opencode-zen'
                await invoke(client, 'supervisor_start')
                row = await invoke(client, 'worker_start_project',
                                   assignment='Report VALUE from app.py in text only; do not edit or call tools.',
                                   model=MODEL, route='opencode-zen', request_limit=6)
                worker = row['worker_id']
                assert await asyncio.to_thread(truncated.wait, 20), 'upstream never truncated the task stream'
                row = await settled(client, worker)
                assert task_count() == 1, task_records
                assert row['status'] == 'needs_attention' and row.get('replay_blocked') is True, row
                accounting = row['accounting']
                assert accounting['requests_without_generation_id'] >= 1, accounting
                assert accounting['unresolved_charges'] >= 1, accounting
                assert accounting['reported_cost_usd'] == 0, accounting
                assert all(r['model'] == 'big-pickle' and not r['provider_present'] for r in task_records), task_records

            # MCP restart: the durable ID-less block must refuse a fresh prompt locally.
            async with connection(entry) as client:
                row = await invoke(client, 'worker_wait', worker_id=worker, seconds=0)
                assert row['status'] == 'needs_attention' and row.get('replay_blocked') is True, row
                assert row['accounting']['unresolved_charges'] >= 1, row['accounting']
                error = await rejected(client, 'worker_message', next(seq), worker_id=worker,
                                       instruction='Continue after the interruption.')
                assert 'unresolved charges' in error, error
                assert task_count() == 1, task_records
                await invoke(client, 'worker_cancel', worker_id=worker)
                await invoke(client, 'supervisor_close', retain_unpromoted=True)
    print('Interrupted Zen stream blocked replay after exactly one upstream task.')


async def success(cost):
    with tempfile.TemporaryDirectory() as temp:
        steps = iter([tool_call('edit', path='app.py', oldString='VALUE = 1', newString='VALUE = 2'),
                      {'role': 'assistant', 'content': 'Done.'}])
        with ScriptedProvider(lambda body: next(steps) if body.get('tools') else
                              {'role': 'assistant', 'content': 'Fixture'}, cost=cost) as fake:
            entry = zen_entry(temp, fake, verify=True)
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
                    expected_source = 'zen_catalog' if cost is None else 'zen_response'
                    expected_unconfirmed = len(fake.requests) if cost is None else 0
                    ledger_path = row['accounting']['ledger']
                    assert ledger_path, row['accounting']
                    ledger_rows = json.loads(Path(ledger_path).read_text(encoding='utf-8'))
                    assert len(ledger_rows) == len(fake.requests), (ledger_rows, fake.requests)
                    for ledger_row in ledger_rows:
                        assert ledger_row['route'] == 'opencode-zen', ledger_row
                        assert ledger_row['returned_model'] == 'big-pickle', ledger_row
                        assert ledger_row['cost_source'] == expected_source, ledger_row
                        assert ledger_row['usage']['cost'] == 0, ledger_row
                    assert row['accounting']['zen_unconfirmed_costs'] == expected_unconfirmed, row['accounting']
                    totals = await invoke('worker_costs', worker_ids=[worker])
                    assert totals['total']['zen_unconfirmed_costs'] == expected_unconfirmed, totals
                    group = await invoke('worker_wait_group', worker_ids=[worker], seconds=0)
                    assert group['costs']['total']['zen_unconfirmed_costs'] == expected_unconfirmed, group
                finally:
                    await invoke('worker_cancel', worker_id=worker)
                    await invoke('supervisor_close', retain_unpromoted=True)


async def main():
    await success(None)
    await success(0)
    await interrupted_replay()
    print('Anonymous Zen broker, tool continuation, verification and zero cost passed.')


if __name__ == '__main__':
    asyncio.run(main())
