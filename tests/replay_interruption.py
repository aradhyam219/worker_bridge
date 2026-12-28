"""Manual probe: interrupted inference must not replay, before or after an MCP restart.

Real OpenCode + MCP against a loopback scripted upstream only (no real
services or credentials). Run directly, e.g. ``python -m tests.replay_interruption``.
Scenario 1 drops the upstream reply before any generation ID; scenario 2
drops a stream after a generation-ID chunk. Both must block replay with
exactly one upstream task (tool-carrying) request. Tool-less background
requests are answered normally and counted in total requests, generation
IDs and costs. Scenario 2 then settles via the scripted ``/generation``
lookup and continues explicitly.
"""
import asyncio
from io import BytesIO
import json
import tomllib
from threading import Event, Lock
from urllib.parse import parse_qs, urlsplit
import uuid
from pathlib import Path

from tests.parallel_recovery import call, connection, rejected
from worker_bridge.acp import RUNTIME
from worker_bridge.fixture import git
from worker_bridge.project import identify
from worker_bridge.provider import ScriptedProvider
from worker_bridge.register import NAME, register

MODEL = 'example/replay-worker'
ROUTE = 'other/us'
STREAM_ID = 'gen-replay-stream'
STREAM_COST = 2.75
DELEGATED_COST = 0.5


async def main():
    source = RUNTIME / 'project-tests' / ('replay-' + uuid.uuid4().hex[:8])
    source.mkdir(parents=True)
    (source / 'app.py').write_text('VALUE = 1\n')
    git(source, 'init', '-q')
    git(source, 'config', 'user.name', 'Bridge Test')
    git(source, 'config', 'user.email', 'test@example.invalid')
    git(source, 'add', 'app.py')
    git(source, '-c', 'user.name=Bridge Test', '-c', 'user.email=test@example.invalid',
        'commit', '-qm', 'Create replay fixture')
    entry = tomllib.loads(register(source).read_text())['mcp_servers'][NAME]
    project_key = identify(source)[1]

    lock = Lock()
    posts = []
    task_posts = []
    state = {'armed': None}
    before_seen, stream_seen = Event(), Event()
    billing_lookup, billing_release = Event(), Event()

    def answer(_body):
        return {'role': 'assistant', 'content': 'Continued after scripted reconciliation.'}

    def post_counts():
        with lock:
            return len(posts), len(task_posts)

    def ledger_rows(worker):
        ledger = RUNTIME / 'projects' / project_key / 'runs' / worker / 'usage.json'
        return json.loads(ledger.read_text(encoding='utf-8')) if ledger.is_file() else []

    def check_ledger(worker, delegated, stream='absent'):
        rows = ledger_rows(worker)
        generations = [row['generation'] for row in rows]
        streamed = [row for row in rows if row['generation'] == STREAM_ID]
        assert len(rows) == delegated + (stream != 'absent'), rows
        assert len(set(generations)) == len(generations), rows
        assert all(row['usage'].get('cost') == DELEGATED_COST
                   for row in rows if row['generation'] != STREAM_ID), rows
        if stream == 'absent':
            assert not streamed, rows
        else:
            assert len(streamed) == 1 and streamed[0]['usage'].get('cost') == stream, rows

    with ScriptedProvider(answer, cost=DELEGATED_COST) as fake:
        original = fake.server.RequestHandlerClass

        class Handler(original):
            def do_GET(self):
                if self.path.startswith('/models/') and self.path.endswith('/endpoints'):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': {'endpoints': [{
                        'tag': ROUTE, 'context_length': 160_000, 'max_prompt_tokens': 120_000,
                        'max_completion_tokens': 24_000, 'supported_parameters': ['tools', 'reasoning'],
                    }]}}).encode())
                elif self.path == '/key':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': {'usage': 0, 'limit': None,
                                                           'limit_reset': None,
                                                           'limit_remaining': None}}).encode())
                elif self.path.startswith('/generation?'):
                    assert parse_qs(urlsplit(self.path).query) == {'id': [STREAM_ID]}
                    billing_lookup.set()
                    try:
                        if not billing_release.wait(20):
                            self.send_error(404)
                            return
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(json.dumps({'data': {'id': STREAM_ID,
                                                               'total_cost': STREAM_COST}}).encode())
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass  # client timed out or MCP restarted (Windows: abort 10053)
                else:
                    super().do_GET()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                with lock:
                    posts.append(body)
                    armed = None
                    if body.get('tools'):
                        # Only tool-carrying POSTs arm the interruption.
                        task_posts.append(body)
                        armed, state['armed'] = state['armed'], None
                if armed == 'before':
                    before_seen.set()
                    self.close_connection = True
                    return
                if armed == 'stream':
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    chunk = {'id': STREAM_ID, 'model': body['model'], 'object': 'chat.completion.chunk',
                             'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'Working'},
                                          'finish_reason': None}]}
                    self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                    self.wfile.flush()
                    stream_seen.set()
                    self.close_connection = True
                    return
                original_stream = self.rfile
                try:
                    self.rfile = BytesIO(json.dumps(body).encode())
                    super().do_POST()
                finally:
                    self.rfile = original_stream

        fake.server.RequestHandlerClass = Handler
        # Swap only the credential reader and upstream of the child process for the fixture.
        bootstrap = ('import runpy, sys; import worker_bridge.live_gateway as gateway; '
                     f'gateway.ORIGIN = {fake.url.removesuffix("/v1")!r}; '
                     'gateway.pilot_key = lambda: "fixture-key"; '
                     'sys.argv = ["worker_bridge.server", *sys.argv[1:]]; '
                     'runpy.run_module("worker_bridge.server", run_name="__main__")')
        entry['args'] = ['-c', bootstrap, *entry['args'][entry['args'].index('--project'):]]

        index = 1

        async def invoke(client, name, **args):
            nonlocal index
            index += 1
            error, data = await call(client, name, index, **args)
            assert not error, data
            return data

        async def settled(client, worker):
            async with asyncio.timeout(90):
                while True:
                    status = await invoke(client, 'worker_wait', worker_id=worker, seconds=10)
                    if status['status'] != 'running':
                        return status

        async def costs(client, worker):
            return (await invoke(client, 'worker_costs', worker_ids=[worker]))['total']

        async def rejected_message(client, worker, instruction):
            nonlocal index
            index += 1
            return await rejected(client, 'worker_message', index,
                                  worker_id=worker, instruction=instruction)

        async def start_worker(client, assignment):
            return (await invoke(client, 'worker_start_project', assignment=assignment,
                                 model=MODEL, route=ROUTE))['worker_id']

        # Scenario 1: interrupted before any generation ID.
        state['armed'] = 'before'
        async with connection(entry) as client:
            assert (await invoke(client, 'project_status'))['repository'] == str(source)
            baseline = post_counts()
            before_worker = await start_worker(client, 'Replay probe before ID: report VALUE.')
            assert await asyncio.to_thread(before_seen.wait, 20), 'upstream never took the task request'
            blocked = await settled(client, before_worker)
            assert blocked['status'] == 'needs_attention' and blocked.get('replay_blocked') is True, blocked
            # Background POSTs are answered normally and counted in all totals.
            now = post_counts()
            delta_total, delta_task = now[0] - baseline[0], now[1] - baseline[1]
            background = delta_total - delta_task
            assert delta_task == 1 and now[1] == 1, (baseline, now)
            total = await costs(client, before_worker)
            assert total['requests'] == delta_total, total
            assert total['requests_without_generation_id'] == 1 and total['missing_cost'] == 0, total
            assert total['unresolved_charges'] == 1, total
            assert total['generations_with_usage'] == background, total
            assert total['reported_cost_usd'] == DELEGATED_COST * background, total
            check_ledger(before_worker, background)
            print('Before-ID interruption blocked replay after exactly one upstream task request.', flush=True)

        # MCP restart: the block and the unresolved (ID-less) charge survive.
        async with connection(entry) as client:
            status = await invoke(client, 'worker_wait', worker_id=before_worker, seconds=0)
            assert status['status'] == 'needs_attention' and status.get('replay_blocked') is True, status
            before_counts = post_counts()
            error = await rejected_message(client, before_worker, 'Continue after the interruption.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            print('After MCP restart the ID-less interruption is still blocked, with no new request.', flush=True)

            # Scenario 2: interrupted during streaming, after a generation ID.
            state['armed'] = 'stream'
            baseline = post_counts()
            stream_worker = await start_worker(client, 'Replay probe during stream: report VALUE.')
            assert await asyncio.to_thread(stream_seen.wait, 20), 'upstream never streamed'
            blocked = await settled(client, stream_worker)
            assert blocked['status'] == 'needs_attention' and blocked.get('replay_blocked') is True, blocked
            now = post_counts()
            stream_delta_total = now[0] - baseline[0]
            stream_background = stream_delta_total - (now[1] - baseline[1])
            assert now[1] - baseline[1] == 1 and now[1] == 2, (baseline, now)
            total = await costs(client, stream_worker)
            assert total['requests'] == stream_delta_total, total
            assert total['requests_without_generation_id'] == 0 and total['missing_cost'] == 1, total
            assert total['unresolved_charges'] == 1, total
            assert total['generations_with_usage'] == stream_background, total
            assert total['reported_cost_usd'] == DELEGATED_COST * stream_background, total
            check_ledger(stream_worker, stream_background, stream=None)
            before_counts = post_counts()
            error = await rejected_message(client, stream_worker, 'Continue after the interruption.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            print('Streamed interruption blocked replay after exactly one upstream task request.', flush=True)

        # MCP restart again: still blocked; only now release the scripted cost lookup.
        async with connection(entry) as client:
            total = await costs(client, stream_worker)  # queues the background /generation lookup
            assert total['unresolved_charges'] == 1 and total['requests'] == stream_delta_total, total
            assert await asyncio.to_thread(billing_lookup.wait, 10), 'cost lookup never reached upstream'
            before_counts = post_counts()
            error = await rejected_message(client, stream_worker, 'Continue before costs settle.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            billing_release.set()
            async with asyncio.timeout(60):
                while True:
                    total = await costs(client, stream_worker)
                    if not total['unresolved_charges']:
                        break
                    await asyncio.sleep(0.2)
            assert total['missing_cost'] == 0 and total['requests'] == stream_delta_total, total
            assert total['reported_cost_usd'] == STREAM_COST + DELEGATED_COST * stream_background, total
            check_ledger(stream_worker, stream_background, stream=STREAM_COST)
            print('Scripted cost reconciliation settled the streamed generation.', flush=True)

            # Explicit continuation is now allowed and makes exactly one new upstream task request.
            baseline = post_counts()
            await invoke(client, 'worker_message', worker_id=stream_worker,
                         instruction='Continue explicitly after reconciliation and report VALUE.')
            continued = await settled(client, stream_worker)
            assert continued['status'] == 'ready_for_review', continued
            now = post_counts()
            cont_delta_total = now[0] - baseline[0]
            assert now[1] - baseline[1] == 1 and now[1] == 3, (baseline, now)
            cont_delegated = cont_delta_total
            total = await costs(client, stream_worker)
            assert total['requests'] == stream_delta_total + cont_delta_total, total
            assert not total['unresolved_charges'] and total['missing_cost'] == 0, total
            assert total['reported_cost_usd'] == (STREAM_COST
                                                  + DELEGATED_COST * (stream_background + cont_delegated)), total
            check_ledger(stream_worker, stream_background + cont_delegated, stream=STREAM_COST)
            before_total = await costs(client, before_worker)
            assert before_total['unresolved_charges'] == 1, before_total
            assert before_total['requests'] == delta_total, before_total
            assert before_total['requests_without_generation_id'] == 1, before_total
            assert before_total['reported_cost_usd'] == DELEGATED_COST * background, before_total
            print('Explicit continuation after reconciliation made exactly one upstream task request.', flush=True)
    print('Verified replay interruption before ID and during streaming, with no duplicate upstream request.', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
