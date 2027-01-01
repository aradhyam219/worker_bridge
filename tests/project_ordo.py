"""Exercise project registration and real OpenCode/MCP with a local scripted provider."""
import asyncio
from io import BytesIO
import json
import subprocess
import sys
from threading import Event
import time
import tomllib
from urllib.parse import parse_qs, urlsplit
import uuid
from pathlib import Path

from tests.parallel_recovery import call, connection, fixture_started, rejected, stopped
from ordo_mentium.acp import RUNTIME
from ordo_mentium.fixture import FIXTURE, git
from ordo_mentium.fixture_script import tool_call
from ordo_mentium.project import identify
from ordo_mentium.provider import ScriptedProvider
from ordo_mentium.register import NAME, register


def reject_fixture_backgrounds(gateway):
    """Fixture child only: reject tool-less requests for the abort model before admission."""
    original = gateway.validate_chat_payload

    def gated(body):
        original(body)
        if body.get('model') == 'example/other-subagent' and not body.get('tools'):
            raise gateway.PayloadRejected(
                'tools', 'fixture_task_only',
                'Fixture abort scenario accepts only the tool-carrying task request')

    gateway.validate_chat_payload = gated


async def main():
    source = RUNTIME / 'project-tests' / ('example-' + uuid.uuid4().hex[:8])
    source.mkdir(parents=True)
    (source / 'app.py').write_text('VALUE = 1\n')
    (source / 'verify.py').write_text('from app import VALUE\nassert VALUE in (2, 3)\n')
    (source / 'hold.py').write_bytes((FIXTURE / 'hold.py').read_bytes())
    (source / '.gitignore').write_text('*.pid\nheartbeat\n')
    (source / 'generated').mkdir()
    git(source, 'init', '-q')
    git(source, 'config', 'user.name', 'Ordo Test')
    git(source, 'config', 'user.email', 'test@example.invalid')
    git(source, 'add', 'app.py', 'verify.py', 'hold.py', '.gitignore')
    git(source, '-c', 'user.name=Ordo Test', '-c', 'user.email=test@example.invalid',
        'commit', '-qm', 'Create project fixture', '-m', 'Exercise scoped subagent edits and verification.')
    base = git(source, 'rev-parse', 'HEAD')
    (source / 'app.py').write_text('VALUE = 99\n')
    (source / 'private-local.txt').write_text('untracked')
    registered = register(source)
    assert register(source).read_bytes() == registered.read_bytes()
    entry = tomllib.loads(registered.read_text())['mcp_servers'][NAME]
    actions = iter([
        tool_call('read', path='app.py'),
        tool_call('edit', path='app.py', oldString='VALUE = 1', newString='VALUE = 2'),
        tool_call('write', path='generated/subdir/new_file.txt', content='new file\n'),
        tool_call('shell', command='python -B verify.py', description='Run the frozen check'),
        {'role': 'assistant', 'content': 'Initial edit ready.'},
        tool_call('edit', path='app.py', oldString='VALUE = 2', newString='VALUE = 3'),
        tool_call('shell', command='python -B verify.py', description='Check the correction'),
        {'role': 'assistant', 'content': 'Correction ready.'},
        tool_call('read', path='app.py'),
        {'role': 'assistant', 'content': 'VALUE is 3 at the supervisor commit.'},
    ])

    outstanding = Event()
    release = Event()
    interrupted_stream = Event()
    exercise_interruption = Event()
    billing_lookup = Event()
    release_billing = Event()
    late_id = 'gen-interrupted-subagent'
    task_posts = []
    initial_skill_marker = 'Use the fixture-specific guard: inspect VALUE before writing.'
    updated_skill_marker = 'Use the refreshed guard: report the committed VALUE verbatim.'

    def answer(body):
        if body.get('tools'):
            action = next(actions)
            editing = any(call['function']['name'] == 'edit' for call in action.get('tool_calls', ()))
            if editing and not outstanding.is_set():
                outstanding.set()
                assert release.wait(20), 'Supervisor did not release the blocked fixture request'
            return action
        return {'role': 'assistant', 'content': 'Project probe'}

    with ScriptedProvider(answer, cost=1.25) as fake:
        original = fake.server.RequestHandlerClass

        class Handler(original):
            def do_GET(self):
                if self.path in ('/models/meta/muse-ember/endpoints', '/models/example/other-subagent/endpoints'):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': {'endpoints': [{
                        'tag': 'meta' if 'muse-ember' in self.path else 'other/us',
                        'context_length': 160_000, 'max_prompt_tokens': 120_000,
                        'max_completion_tokens': 24_000, 'supported_parameters': ['tools', 'reasoning'],
                    }]}}).encode())
                elif self.path == '/key':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': {'usage': 0, 'limit': None, 'limit_reset': None,
                                                          'limit_remaining': None}}).encode())
                elif self.path.startswith('/generation?'):
                    assert parse_qs(urlsplit(self.path).query) == {'id': [late_id]}
                    billing_lookup.set()
                    if not release_billing.wait(10):
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'data': {'id': late_id, 'total_cost': 2.75}}).encode())
                else:
                    super().do_GET()

            def do_POST(self):
                if not exercise_interruption.is_set():
                    super().do_POST()
                    return
                body = self.rfile.read(int(self.headers['Content-Length']))
                request = json.loads(body)
                if request.get('tools'):
                    task_posts.append(request.get('model'))
                if request.get('tools') and not interrupted_stream.is_set():
                    assert request['model'] == 'example/other-subagent' and request['provider']['only'] == ['other/us']
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    chunk = {'id': late_id, 'model': request['model'], 'object': 'chat.completion.chunk',
                             'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'Working'},
                                          'finish_reason': None}]}
                    self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                    self.wfile.flush()
                    interrupted_stream.set()
                    release_billing.wait(15)
                else:
                    original_stream = self.rfile
                    try:
                        self.rfile = BytesIO(body)
                        super().do_POST()
                    finally:
                        self.rfile = original_stream

        fake.server.RequestHandlerClass = Handler
        # Swap only the credential reader and upstream of the child process for the fixture.
        # After a snapshot, OpenCode may send a late tool-less title request during
        # cancellation, legitimately adding an unpriced request, so reject tool-less
        # abort-model requests before admission, in this fixture child only.
        bootstrap = ('import runpy, sys; import ordo_mentium.live_gateway as gateway; '
                     'import tests.project_ordo as probe; probe.reject_fixture_backgrounds(gateway); '
                     f'gateway.ORIGIN = {fake.url.removesuffix("/v1")!r}; '
                     'gateway.pilot_key = lambda: "fixture-key"; '
                     'sys.argv = ["ordo_mentium.server", *sys.argv[1:]]; '
                     'runpy.run_module("ordo_mentium.server", run_name="__main__")')
        entry['args'] = ['-c', bootstrap, *entry['args'][entry['args'].index('--project'):]]
        async with connection(entry) as client:
            index = 1

            async def invoke(name, **args):
                nonlocal index
                index += 1
                error, data = await call(client, name, index, **args)
                assert not error, data
                return data

            async def ready(subagent):
                while True:
                    status = await invoke('subagent_wait', subagent_id=subagent, seconds=10)
                    if status['status'] != 'running':
                        assert status['status'] == 'ready_for_review', status
                        return

            assert (await invoke('project_status'))['repository'] == str(source)
            supervisor = await invoke('supervisor_start')
            supervisor_checkout = Path(supervisor['checkout'])
            print('Supervisor worktree:', supervisor_checkout, flush=True)
            assert supervisor['head'] == base and (supervisor_checkout / 'app.py').read_text().strip() == 'VALUE = 1'
            started = await invoke('subagent_start_project', assignment='Change the project and run its verifier.',
                                   model='meta/muse-ember', route='meta', effort='max', request_limit=5,
                                   edit_paths=['app.py', 'generated/'], checks=[['python', '-B', 'verify.py']],
                                   request_bytes=400_000, output_tokens=5120, skill_guidance=[
                                       {'name': 'fixture-guidance', 'instructions': initial_skill_marker},
                                   ])
            assert started['base'] == base and started['limits']['request_bytes'] == 400_000
            assert started['skills'] == ['fixture-guidance']
            subagent = started['subagent_id']
            checkout = Path(started['checkout'])
            print('Registered subagent worktree:', checkout, flush=True)
            assert (checkout / 'app.py').read_text().strip() in ('VALUE = 1', 'VALUE = 2')
            assert identify(checkout)[1] == identify(source)[1]
            assert not (checkout / 'private-local.txt').exists()
            try:
                assert await asyncio.to_thread(outstanding.wait, 15), 'Fixture request did not start'
                group = await invoke('subagent_wait_group', seconds=0)
                waiting = group['subagents'][0]
                assert waiting['status'] == 'running', waiting
                totals = await invoke('subagent_costs', subagent_ids=[subagent, subagent])
                assert len(totals['subagents']) == 1
                assert totals['total']['reported_cost_usd'] > 0 and totals['total']['requests_without_usage'] == 1, totals
                assert waiting['accounting']['reported_cost_usd'] == totals['total']['reported_cost_usd']
                assert group['costs']['total'] == totals['total']
                assert (await invoke('subagent_extend', subagent_id=subagent, extra_requests=1,
                                     extra_seconds=30))['request_limit'] == 6
                # Keep the subagent running until the competing server has started.
                async with connection(entry) as competitor:
                    error = await rejected(competitor, 'subagent_list', 2, owner='another-chat')
                    assert 'Another Ordo Mentium process owns' in error, error
            finally:
                release.set()
            await ready(subagent)
            async with connection(entry) as competitor:
                error = await rejected(competitor, 'subagent_start_project', 2, owner='another-chat',
                                       model='meta/muse-ember', route='meta', assignment='Investigate.')
                assert 'unfinished work' in error, error
            await invoke('subagent_verify_start', subagent_id=subagent, timeout_seconds=180)
            await invoke('subagent_verify_wait', subagent_id=subagent, seconds=10)
            first = await invoke('subagent_result', subagent_id=subagent)
            assert first['verification']['passed'] and 'new file mode' in first['patch'], first
            assert all(row['max_tokens'] == 5120 and row['provider']['only'] == ['meta'] for row in fake.requests)
            assert initial_skill_marker in json.dumps(next(row for row in fake.requests if row.get('tools'))['messages'])
            assert first['accounting']['requests'] == 6, first
            await invoke('subagent_message', subagent_id=subagent, instruction='Change VALUE to 3.')
            while True:
                blocked = await invoke('subagent_wait', subagent_id=subagent, seconds=10)
                if blocked['status'] != 'running':
                    break
            assert blocked['status'] == 'needs_attention', blocked
            assert blocked['accounting']['requests'] == 6
            await invoke('subagent_extend', subagent_id=subagent, extra_requests=12, request_bytes=600_000,
                         output_tokens=9000)
            await invoke('subagent_message', subagent_id=subagent, instruction='Change VALUE to 3 and rerun the check.')
            await ready(subagent)
            second = await invoke('subagent_result', subagent_id=subagent, verify_candidate=True)
            assert second['sha256'] != first['sha256'] and '+VALUE = 3' in second['patch'], second
            assert second['verification']['passed'] and second['accounting']['generations_with_usage'] > 0
            assert initial_skill_marker in json.dumps(fake.requests[-1]['messages'])
            index += 1
            assert 'stale' in await rejected(client, 'subagent_accept', index,
                                             subagent_id=subagent, sha256=first['sha256'])
            assert (await invoke('subagent_accept', subagent_id=subagent, sha256=second['sha256']))['status'] == 'accepted'
            assert (source / 'app.py').read_text().strip() == 'VALUE = 99'
            assert (source / 'private-local.txt').read_text() == 'untracked'
            git(checkout, 'apply', '--check', '--reverse', second['patch_path'])
            staged = await invoke('supervisor_integrate', subagent_id=subagent, sha256=second['sha256'],
                                  expected_head=base)
            assert staged['pending']['status'] == 'staged', staged
            assert git(supervisor_checkout, 'rev-parse', 'HEAD') == base
            # A separate staged candidate with a blocked real child verifies process-tree
            # cancellation and lets the same accepted subagent be integrated again.
            git(supervisor_checkout, 'restore', '--source=HEAD', '--staged', '--worktree', '.')
            await invoke('supervisor_clear_pending')
            await invoke('supervisor_integrate', subagent_id=subagent, sha256=second['sha256'], expected_head=base,
                         checks=[['python', '-B', 'hold.py']])
            await invoke('supervisor_verify_start', timeout_seconds=180)
            pids = await fixture_started(supervisor_checkout)
            stopped_job = await invoke('supervisor_verify_cancel')
            assert stopped_job['pending']['verification']['status'] == 'cancelled', stopped_job
            await stopped(pids)
            for name in ('parent.pid', 'child.pid', 'heartbeat'):
                (supervisor_checkout / name).unlink()
            git(supervisor_checkout, 'restore', '--source=HEAD', '--staged', '--worktree', '.')
            await invoke('supervisor_clear_pending')
            await invoke('supervisor_integrate', subagent_id=subagent, sha256=second['sha256'], expected_head=base,
                         checks=[['git', 'diff', '--cached', '--check'], ['git', 'status', '--short'],
                                 ['git', 'rev-parse', 'HEAD'], ['git', 'diff', '--name-only']])
            await invoke('supervisor_verify_start', timeout_seconds=180)
            while True:
                suite = (await invoke('supervisor_start'))['pending']['verification']
                if suite['status'] != 'running':
                    break
                await invoke('subagent_wait_group', seconds=5)
            assert suite['passed'] and len(suite['checks']) == 5, suite
            (supervisor_checkout / 'app.py').write_text('VALUE = 2\n')
            index += 1
            assert 'Stage the reviewed integration' in await rejected(
                client, 'supervisor_commit', index, sha256=suite['fingerprint'],
                subject='Integrate fixture correction', body='Use the reviewed subagent patch.')
            git(supervisor_checkout, 'restore', '--worktree', 'app.py')
            integrated = await invoke('supervisor_commit', sha256=suite['fingerprint'],
                                      subject='Integrate fixture correction', body='Use the reviewed subagent patch.')
            approved = integrated['head']
            assert git(supervisor_checkout, 'rev-parse', 'HEAD') == approved != base
            assert git(source, 'rev-parse', 'HEAD') == base
            exploration = await invoke('subagent_start_project', assignment='Report the committed VALUE.',
                                       model='meta/muse-ember', route='meta', skill_guidance=[
                                           {'name': 'fixture-guidance', 'instructions': updated_skill_marker},
                                       ])
            subagent = exploration['subagent_id']
            print('Read-only subagent worktree:', exploration['checkout'], flush=True)
            assert exploration['base'] == approved
            assert (Path(exploration['checkout']) / 'app.py').read_text().strip() == 'VALUE = 3'
            await ready(subagent)
            report = await invoke('subagent_result', subagent_id=subagent, verify_candidate=True)
            assert not report['patch'] and 'VALUE is 3' in report['summary'], report
            assert (report['verification']['passed'] and report['verification'].get('integrity_only')
                    and report['verification'].get('label') == 'integrity-only'
                    and not report['verification']['checks']), report['verification']
            assert updated_skill_marker in json.dumps(fake.requests[-1]['messages'])
            assert initial_skill_marker not in json.dumps(fake.requests[-1]['messages'])
            assert (await invoke('subagent_accept', subagent_id=subagent, sha256=report['sha256']))['status'] == 'accepted'
            costs = await invoke('subagent_costs')
            expected = second['accounting']['reported_cost_usd'] + report['accounting']['reported_cost_usd']
            assert costs['total']['reported_cost_usd'] == expected and costs['total']['requests_without_usage'] == 0, costs
            assert costs['milestone']['reached_through_usd'] >= 5, costs
            exercise_interruption.set()
            abort = await invoke('subagent_start_project', assignment='Exercise interrupted request billing.',
                                 model='example/other-subagent', route='other/us')
            aborted = abort['subagent_id']
            print('Interrupted subagent worktree:', abort['checkout'], flush=True)
            try:
                assert await asyncio.to_thread(interrupted_stream.wait, 12)
                async with asyncio.timeout(8):
                    while True:
                        group = await invoke('subagent_wait_group', subagent_ids=[aborted], seconds=0)
                        accounting = group['subagents'][0]['accounting']
                        if accounting['missing_cost'] == 1 and accounting['requests_without_generation_id'] == 0:
                            break
                        await asyncio.sleep(0.1)
                assert accounting['requests_without_generation_id'] == 0
                before = time.monotonic()
                cancelled = await invoke('subagent_cancel', subagent_id=aborted)
                assert cancelled['status'] == 'cancelled' and time.monotonic() - before < 5, cancelled
                assert not billing_lookup.is_set()
                baseline = cancelled['accounting']['reported_cost_usd']
                before = time.monotonic()
                pending = await invoke('subagent_costs', subagent_ids=[aborted])
                assert time.monotonic() - before < 3
                assert pending['total']['requests'] == 1, pending
                assert pending['total']['requests_without_generation_id'] == 0, pending
                assert pending['total']['unresolved_charges'] == 1, pending
                assert pending['total']['reported_cost_usd'] == baseline, pending
                assert baseline == 0, cancelled
                assert await asyncio.to_thread(billing_lookup.wait, 5)
                release_billing.set()
                async with asyncio.timeout(5):
                    while True:
                        settled = await invoke('subagent_costs', subagent_ids=[aborted, aborted])
                        if not settled['total']['unresolved_charges']:
                            break
                        await asyncio.sleep(0.1)
                assert settled['total']['requests'] == 1 and settled['total']['missing_cost'] == 0, settled
                assert settled['total']['requests_without_generation_id'] == 0, settled
                assert settled['total']['reported_cost_usd'] == baseline + 2.75 and len(settled['subagents']) == 1, settled
                assert len(task_posts) == 1, task_posts
            finally:
                release_billing.set()
    promotion = [sys.executable, '-m', 'ordo_mentium.integration', str(source),
                 '--approved-commit', approved, '--expected-destination', base]
    refused = subprocess.run(promotion, text=True, capture_output=True)
    assert refused.returncode == 1 and 'Checkout has local changes' in refused.stderr, refused.stderr
    assert (source / 'app.py').read_text().strip() == 'VALUE = 99'
    assert (source / 'private-local.txt').read_text() == 'untracked'
    git(source, 'restore', 'app.py')
    (source / 'private-local.txt').unlink()
    promoted = subprocess.run(promotion, text=True, capture_output=True)
    assert promoted.returncode == 0, promoted.stderr
    assert git(source, 'rev-parse', 'HEAD') == approved
    assert (source / 'app.py').read_text().strip() == 'VALUE = 3'
    print('Verified project registration, resumed edits, rejected stale acceptance, and kept user files intact.')


if __name__ == '__main__':
    asyncio.run(main())
