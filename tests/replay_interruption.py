"""Manual probe: interrupted inference must not replay, before or after an MCP restart.

Real OpenCode + MCP against a loopback scripted upstream only (no real
services or credentials). Run directly, e.g. ``python -m tests.replay_interruption``.
Scenario 1 drops the upstream reply before any generation ID; scenario 2
drops a stream after a generation-ID chunk. Both must block replay with
exactly one upstream task (tool-carrying) request. Tool-less background
requests are answered normally and counted in total requests, generation
IDs and costs. Scenario 2 then settles via the scripted ``/generation``
lookup and continues explicitly. Scenarios 3 and 4 instead hard-kill
(``process.kill``) only this probe's disposable ordo child while its
task POST is held upstream, before any generation ID and mid-stream after
one. Reopening the same project must recover them as cancelled with
``replay_blocked`` set (unlike the live-ordo ``needs_attention`` above)
and refuse ``subagent_message`` with no new upstream POST while charges are
unknown; the mid-stream generation then settles via the same lookup as
scenario 2. Background requests (however many the client issues) are
allowed to finish and persist priced ledger rows before either kill, so
the only unknown charge is the held task request.
"""
import asyncio
from contextlib import contextmanager
import errno
from io import BytesIO
import json
import tomllib
from threading import Event, Lock
import time
from urllib.parse import parse_qs, urlsplit
import uuid
from pathlib import Path

from tests.parallel_recovery import call, connection, rejected
from ordo_mentium.acp import RUNTIME
from ordo_mentium.fixture import git
from ordo_mentium.host import lock as host_lock
from ordo_mentium.project import identify
from ordo_mentium.provider import ScriptedProvider
from ordo_mentium.register import NAME, register

MODEL = 'example/replay-subagent'
ROUTE = 'other/us'
STREAM_ID = 'gen-replay-stream'
STREAM_COST = 2.75
DELEGATED_COST = 0.5


@contextmanager
def counter_gate(path):
    """Yield True holding the gate lock, or False if contended.

    Only EACCES/EAGAIN from host_lock itself is contention; all other
    failures propagate. The yield is outside the try so exceptions from
    the gated body (the save, or kill/wait) are never mistaken for it.
    """
    with Path(path).open('a+b') as stream:
        stream.seek(0)
        try:
            host_lock(stream)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            acquired = False
        else:
            acquired = True
        yield acquired


def gate_save_counter(gateway, gate_path, *, timeout=15):
    """Gate durable counter writes; the original runs exactly once, under lock."""
    original = gateway.state_store.save_counter

    def gated_save_counter(*args, **kwargs):
        deadline = time.monotonic() + timeout
        while True:
            with counter_gate(gate_path) as acquired:
                if acquired:
                    return original(*args, **kwargs)
            if time.monotonic() >= deadline:
                raise TimeoutError(f'counter gate not acquired within {timeout}s')
            time.sleep(0.02)

    gateway.state_store.save_counter = gated_save_counter
    return gated_save_counter


async def main():
    source = RUNTIME / 'project-tests' / ('replay-' + uuid.uuid4().hex[:8])
    source.mkdir(parents=True)
    # Per-probe gate file under runtime, outside the git source.
    gate_path = source.parent / f'{source.name}-counter-gate.lock'
    (source / 'app.py').write_text('VALUE = 1\n')
    git(source, 'init', '-q')
    git(source, 'config', 'user.name', 'Ordo Test')
    git(source, 'config', 'user.email', 'test@example.invalid')
    git(source, 'add', 'app.py')
    git(source, '-c', 'user.name=Ordo Test', '-c', 'user.email=test@example.invalid',
        'commit', '-qm', 'Create replay fixture')
    entry = tomllib.loads(register(source).read_text())['mcp_servers'][NAME]
    project_key = identify(source)[1]

    lock = Lock()
    posts = []
    task_posts = []
    state = {'armed': None}
    before_seen, stream_seen = Event(), Event()
    kill_before_seen, kill_stream_seen = Event(), Event()
    kill_release = Event()
    billing_lookup, billing_release = Event(), Event()

    def answer(_body):
        return {'role': 'assistant', 'content': 'Continued after scripted reconciliation.'}

    def post_counts():
        with lock:
            return len(posts), len(task_posts)

    def ledger_rows(subagent):
        ledger = RUNTIME / 'projects' / project_key / 'runs' / subagent / 'usage.json'
        return json.loads(ledger.read_text(encoding='utf-8')) if ledger.is_file() else []

    def check_ledger(subagent, delegated, stream='absent'):
        rows = ledger_rows(subagent)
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
                if armed in ('before', 'kill-before'):
                    (kill_before_seen if armed == 'kill-before' else before_seen).set()
                    if armed == 'kill-before':
                        kill_release.wait(20)  # held until the test hard-kills Ordo Mentium
                    self.close_connection = True
                    return
                if armed in ('stream', 'kill-stream'):
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    chunk = {'id': STREAM_ID, 'model': body['model'], 'object': 'chat.completion.chunk',
                             'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'Working'},
                                          'finish_reason': None}]}
                    self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                    self.wfile.flush()
                    if armed == 'kill-stream':
                        kill_stream_seen.set()
                        kill_release.wait(20)  # held until the test hard-kills Ordo Mentium
                    else:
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
        bootstrap = ('import runpy, sys; import ordo_mentium.live_gateway as gateway; '
                     f'gateway.ORIGIN = {fake.url.removesuffix("/v1")!r}; '
                     'gateway.pilot_key = lambda: "fixture-key"; '
                     'sys.argv = ["ordo_mentium.server", *sys.argv[1:]]; '
                     'runpy.run_module("ordo_mentium.server", run_name="__main__")')
        # Only the two hard-killed fixture children gate counter writes:
        # prefix installs the wrapper, then the plain bootstrap runs as-is.
        kill_prefix = ('import ordo_mentium.live_gateway as gateway; '
                       'import tests.replay_interruption as replay_probe; '
                       f'replay_probe.gate_save_counter(gateway, {str(gate_path)!r}); ')
        kill_bootstrap = kill_prefix + bootstrap
        tail = entry['args'][entry['args'].index('--project'):]
        entry['args'] = ['-c', bootstrap, *tail]
        kill_entry = {**entry, 'args': ['-c', kill_bootstrap, *tail]}

        index = 1

        async def invoke(client, name, **args):
            nonlocal index
            index += 1
            error, data = await call(client, name, index, **args)
            assert not error, data
            return data

        async def settled(client, subagent):
            async with asyncio.timeout(90):
                while True:
                    status = await invoke(client, 'subagent_wait', subagent_id=subagent, seconds=10)
                    if status['status'] != 'running':
                        return status

        async def costs(client, subagent):
            return (await invoke(client, 'subagent_costs', subagent_ids=[subagent]))['total']

        async def rejected_message(client, subagent, instruction):
            nonlocal index
            index += 1
            return await rejected(client, 'subagent_message', index,
                                  subagent_id=subagent, instruction=instruction)

        async def start_subagent(client, assignment):
            return (await invoke(client, 'subagent_start_project', assignment=assignment,
                                 model=MODEL, route=ROUTE))['subagent_id']

        def ledger_snapshot(subagent):
            # (generation, cost) per durable ledger row; missing ledger -> ();
            # torn read while the gateway writes -> None (keep waiting).
            try:
                rows = ledger_rows(subagent)
            except (OSError, ValueError, KeyError, TypeError):
                return None
            return tuple((row.get('generation'), (row.get('usage') or {}).get('cost'))
                         for row in rows)

        def gateway_requests(subagent):
            path = RUNTIME / 'projects' / project_key / 'runs' / subagent / 'request-count.txt'
            try:
                return int(path.read_text(encoding='ascii').strip())
            except (OSError, ValueError):
                return None

        def background_priced(subagent, baseline, *, streamed):
            # Why: counter == POST delta rules out a forwarded-but-not-yet-
            # appended POST; priced == delta-1 means every background POST
            # (delta minus the one held task POST) has a durable priced row,
            # plus the streamed task row when streamed.
            delta = post_counts()[0] - baseline[0]
            forwarded, snapshot = gateway_requests(subagent), ledger_snapshot(subagent)
            if forwarded != delta or snapshot is None:
                return False
            priced = sum(cost is not None and generation != STREAM_ID
                         for generation, cost in snapshot)
            return priced == delta - 1 and \
                (not streamed or STREAM_ID in {g for g, _ in snapshot})

        async def hard_kill_subagent(armed_mode, seen, assignment, *, streamed=False):
            state['armed'] = armed_mode
            kill_release.clear()
            async with connection(kill_entry) as client:
                process, _, _ = client
                baseline = post_counts()
                subagent = await start_subagent(client, assignment)
                try:
                    assert await asyncio.to_thread(seen.wait, 20), \
                        f'upstream never took the held {armed_mode} task request'
                    # Why gate the final snapshot: a background admission after
                    # an unlocked snapshot but before kill() would increment
                    # the durable counter (or POST) with no priced row. Under
                    # the gate a late admission is blocked in its counter
                    # write, so a matched snapshot + kill is atomic. The 15s
                    # bound stays below the handler's 20s hold.
                    async with asyncio.timeout(15):
                        while True:
                            with counter_gate(gate_path) as acquired:
                                if acquired and background_priced(
                                        subagent, baseline, streamed=streamed):
                                    process.kill()
                                    async with asyncio.timeout(10):
                                        await process.wait()
                                    break
                            await asyncio.sleep(0.1)
                finally:
                    kill_release.set()
                # Freeze the delta: an upstream handler accepted before the
                # kill may still append (bounded two-sample stability).
                now = post_counts()
                async with asyncio.timeout(10):
                    while True:
                        await asyncio.sleep(0.25)
                        if post_counts() == now:
                            break
                        now = post_counts()
            delta = now[0] - baseline[0]
            background = delta - (now[1] - baseline[1])
            # Only invariant: exactly one task POST (background count varies).
            assert now[1] - baseline[1] == 1, (baseline, now)
            return subagent, delta, background

        async def assert_hard_kill_blocked(subagent, delta, background, *, streamed):
            async with connection(entry) as client:
                assert (await invoke(client, 'project_status'))['repository'] == str(source)
                status = await invoke(client, 'subagent_wait', subagent_id=subagent, seconds=0)
                # Recovery contract after a hard kill: cancelled, with the
                # replay block preserved (scenarios 1-2 stay needs_attention).
                assert status['status'] == 'cancelled' and status.get('replay_blocked') is True, status
                total = await costs(client, subagent)
                assert total['requests'] == delta, total
                if streamed:
                    assert total['requests_without_generation_id'] == 0 and total['missing_cost'] == 1, total
                else:
                    assert total['requests_without_generation_id'] == 1 and total['missing_cost'] == 0, total
                assert total['unresolved_charges'] == 1, total
                assert total['generations_with_usage'] == background, total
                assert total['reported_cost_usd'] == DELEGATED_COST * background, total
                check_ledger(subagent, background, stream=None if streamed else 'absent')
                if streamed:
                    assert await asyncio.to_thread(billing_lookup.wait, 10), \
                        'cost lookup never reached upstream'
                before_counts = post_counts()
                error = await rejected_message(client, subagent, 'Continue after the hard kill.')
                assert 'unresolved charges' in error, error
                assert post_counts() == before_counts, (before_counts, post_counts())
                phase = 'during stream' if streamed else 'before ID'
                print(f'Hard kill {phase}: reopened subagent stays blocked, with no new request.', flush=True)
                if not streamed:
                    return
                billing_release.set()
                async with asyncio.timeout(60):
                    while True:
                        total = await costs(client, subagent)
                        if not total['unresolved_charges']:
                            break
                        await asyncio.sleep(0.2)
                assert total['missing_cost'] == 0 and total['requests'] == delta, total
                assert total['reported_cost_usd'] == STREAM_COST + DELEGATED_COST * background, total
                check_ledger(subagent, background, stream=STREAM_COST)
                print('Scripted cost reconciliation settled the hard-killed streamed generation.', flush=True)

        # Scenario 1: interrupted before any generation ID.
        state['armed'] = 'before'
        async with connection(entry) as client:
            assert (await invoke(client, 'project_status'))['repository'] == str(source)
            baseline = post_counts()
            before_subagent = await start_subagent(client, 'Replay probe before ID: report VALUE.')
            assert await asyncio.to_thread(before_seen.wait, 20), 'upstream never took the task request'
            blocked = await settled(client, before_subagent)
            assert blocked['status'] == 'needs_attention' and blocked.get('replay_blocked') is True, blocked
            # Background POSTs are answered normally and counted in all totals.
            now = post_counts()
            delta_total, delta_task = now[0] - baseline[0], now[1] - baseline[1]
            background = delta_total - delta_task
            assert delta_task == 1 and now[1] == 1, (baseline, now)
            total = await costs(client, before_subagent)
            assert total['requests'] == delta_total, total
            assert total['requests_without_generation_id'] == 1 and total['missing_cost'] == 0, total
            assert total['unresolved_charges'] == 1, total
            assert total['generations_with_usage'] == background, total
            assert total['reported_cost_usd'] == DELEGATED_COST * background, total
            check_ledger(before_subagent, background)
            print('Before-ID interruption blocked replay after exactly one upstream task request.', flush=True)

        # MCP restart: the block and the unresolved (ID-less) charge survive.
        async with connection(entry) as client:
            status = await invoke(client, 'subagent_wait', subagent_id=before_subagent, seconds=0)
            assert status['status'] == 'needs_attention' and status.get('replay_blocked') is True, status
            before_counts = post_counts()
            error = await rejected_message(client, before_subagent, 'Continue after the interruption.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            print('After MCP restart the ID-less interruption is still blocked, with no new request.', flush=True)

            # Scenario 2: interrupted during streaming, after a generation ID.
            state['armed'] = 'stream'
            baseline = post_counts()
            stream_subagent = await start_subagent(client, 'Replay probe during stream: report VALUE.')
            assert await asyncio.to_thread(stream_seen.wait, 20), 'upstream never streamed'
            blocked = await settled(client, stream_subagent)
            assert blocked['status'] == 'needs_attention' and blocked.get('replay_blocked') is True, blocked
            now = post_counts()
            stream_delta_total = now[0] - baseline[0]
            stream_background = stream_delta_total - (now[1] - baseline[1])
            assert now[1] - baseline[1] == 1 and now[1] == 2, (baseline, now)
            total = await costs(client, stream_subagent)
            assert total['requests'] == stream_delta_total, total
            assert total['requests_without_generation_id'] == 0 and total['missing_cost'] == 1, total
            assert total['unresolved_charges'] == 1, total
            assert total['generations_with_usage'] == stream_background, total
            assert total['reported_cost_usd'] == DELEGATED_COST * stream_background, total
            check_ledger(stream_subagent, stream_background, stream=None)
            before_counts = post_counts()
            error = await rejected_message(client, stream_subagent, 'Continue after the interruption.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            print('Streamed interruption blocked replay after exactly one upstream task request.', flush=True)

        # MCP restart again: still blocked; only now release the scripted cost lookup.
        async with connection(entry) as client:
            total = await costs(client, stream_subagent)  # queues the background /generation lookup
            assert total['unresolved_charges'] == 1 and total['requests'] == stream_delta_total, total
            assert await asyncio.to_thread(billing_lookup.wait, 10), 'cost lookup never reached upstream'
            before_counts = post_counts()
            error = await rejected_message(client, stream_subagent, 'Continue before costs settle.')
            assert 'unresolved charges' in error, error
            assert post_counts() == before_counts, (before_counts, post_counts())
            billing_release.set()
            async with asyncio.timeout(60):
                while True:
                    total = await costs(client, stream_subagent)
                    if not total['unresolved_charges']:
                        break
                    await asyncio.sleep(0.2)
            assert total['missing_cost'] == 0 and total['requests'] == stream_delta_total, total
            assert total['reported_cost_usd'] == STREAM_COST + DELEGATED_COST * stream_background, total
            check_ledger(stream_subagent, stream_background, stream=STREAM_COST)
            print('Scripted cost reconciliation settled the streamed generation.', flush=True)

            # Explicit continuation is now allowed and makes exactly one new upstream task request.
            baseline = post_counts()
            await invoke(client, 'subagent_message', subagent_id=stream_subagent,
                         instruction='Continue explicitly after reconciliation and report VALUE.')
            continued = await settled(client, stream_subagent)
            assert continued['status'] == 'ready_for_review', continued
            now = post_counts()
            cont_delta_total = now[0] - baseline[0]
            assert now[1] - baseline[1] == 1 and now[1] == 3, (baseline, now)
            cont_delegated = cont_delta_total
            total = await costs(client, stream_subagent)
            assert total['requests'] == stream_delta_total + cont_delta_total, total
            assert not total['unresolved_charges'] and total['missing_cost'] == 0, total
            assert total['reported_cost_usd'] == (STREAM_COST
                                                  + DELEGATED_COST * (stream_background + cont_delegated)), total
            check_ledger(stream_subagent, stream_background + cont_delegated, stream=STREAM_COST)
            before_total = await costs(client, before_subagent)
            assert before_total['unresolved_charges'] == 1, before_total
            assert before_total['requests'] == delta_total, before_total
            assert before_total['requests_without_generation_id'] == 1, before_total
            assert before_total['reported_cost_usd'] == DELEGATED_COST * background, before_total
            print('Explicit continuation after reconciliation made exactly one upstream task request.', flush=True)

        # Scenarios 3-4: hard-kill only this probe's disposable ordo child
        # while its task POST is held upstream (before any generation ID /
        # mid-stream after one), then reopen the same project.
        kill_before_subagent, kill_before_delta, kill_before_background = await hard_kill_subagent(
            'kill-before', kill_before_seen, 'Hard-kill probe before ID: report VALUE.')
        await assert_hard_kill_blocked(kill_before_subagent, kill_before_delta, kill_before_background,
                                       streamed=False)

        billing_lookup.clear()
        billing_release.clear()
        kill_stream_subagent, kill_stream_delta, kill_stream_background = await hard_kill_subagent(
            'kill-stream', kill_stream_seen, 'Hard-kill probe during stream: report VALUE.',
            streamed=True)
        await assert_hard_kill_blocked(kill_stream_subagent, kill_stream_delta, kill_stream_background,
                                       streamed=True)
    print('Verified replay interruption before ID, during streaming, and after hard-killing Ordo Mentium '
          'during held upstream POSTs, with no duplicate upstream request.', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
