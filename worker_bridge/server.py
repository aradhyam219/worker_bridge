"""Project-scoped MCP server for supervised OpenCode workers."""
import argparse
import asyncio
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import json
import msvcrt
from pathlib import Path
import sys
import time
import uuid
from importlib.metadata import version, PackageNotFoundError

from worker_bridge.acp import OpenCode, RUNTIME
from worker_bridge.installation import SOURCE, HOME, require_active_release
from worker_bridge.fixture import (CLICK_CHECK, CLICK_EDIT, CLICK_TEST, check_click_verifier,
                                   checkout, checkout_click, git, verify)
from worker_bridge.fixture_script import scripted_answer
from worker_bridge.live_gateway import (BUDGET_EXHAUSTED, LiveGateway, call_limits, catalog,
                                        endpoint_limits, generation_costs, model_settings, read_usage, write_usage)
from worker_bridge import integration, project as git_project
from worker_bridge.provider import MODEL, ScriptedProvider, config
from worker_bridge.verification import SUPERVISION_SECONDS, Verification


if SOURCE:
    dependency_root = RUNTIME / 'python'
    sys.path[:0] = [str(dependency_root / name) for name in ('', 'win32', 'win32/lib', 'pywin32_system32')]
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel


app = FastMCP('OpenRouter workers', instructions=(
    'While Worker Bridge is connected or in use, begin every user-facing assistant message with the exact first line Worker Bridge Active. '
    'Use project_status to discover the opted-in repository. Read worker_protocol before first delegation or integration. Use worker_models to present model and route options. '
    'Confirm the first model selection with the user. Decide each worker launch yourself within agreed limits. '
    'Use as many workers as distinct assignments justify. Reassess as findings arrive and redirect or cancel when useful. '
    'Watch worker spend during bounded waits. Notify near and at each $5 milestone. '
    'Use worker_costs before adding workers or spending on rework. Costs can settle after Stop on any route. '
    'Flag unusual spend and unresolved charges. '
    'Report the worker total separately. Attach worker worktrees when available. '
    'Start supervisor_start before delegating edits. Review and independently verify candidates before accepting them. '
    'Use worker_wait_group to supervise workers and verification together. '
    'Set and adjust request, time, input byte and output token allowances yourself based on task needs, progress and spend. '
    'Use worker_extend as needed without asking the user to tune allowances. '
    'Pass relevant portable instructions from applicable Codex skills as named skill_guidance on each dispatch. '
    'Verify the staged integration independently and commit it in the supervisor worktree. '
    'Promote an exact local commit only after user approval. Remote push requires separate user instructions. '
    'Before launch or resume, tell the user the worker name, model, provider route, effort and assignment. '
    'Report its result, whether it can resume, and cancellation or termination reasons when known. '
    'Use worker_list after reconnecting.'))
RUNS = RUNTIME / 'runs'
PROJECT_ROOT = None
active = {}
integration_check = None
reconciliation_tasks = {}
reconciliation_attempts = {}
RECONCILIATION_INTERVAL = 10
RECONCILIATION_BATCH_SIZE = 8


class SkillGuidance(BaseModel):
    name: str
    instructions: str


def project_prompt(instruction, guidance, request_bytes):
    if guidance:
        instruction += (
            '\n\nApply the following engineering skill guidance within the assigned scope. '
            'Report any required step you could not complete.\n\n' + guidance)
    if len(instruction.encode('utf-8')) >= request_bytes:
        raise ValueError('The assignment and skill guidance exceed the request allowance')
    return instruction


def lock_file(path):
    stream = path.open('a+b')
    try:
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        stream.close()
        raise ValueError('Another bridge process owns the running pilot') from None
    return stream


def supervisor(ctx):
    meta = ctx.request_context.meta
    fields = (meta.model_extra or {}) if meta else {}
    thread = fields.get('threadId')
    return thread if isinstance(thread, str) and thread else None


class Project:
    """Share this repository's lock among workers owned by one supervising chat."""

    def __init__(self):
        self.stream = None
        self.owner = None
        self.claims = 0

    def acquire(self, owner):
        if self.stream is None:
            RUNS.mkdir(parents=True, exist_ok=True)
            if SOURCE:
                self.stream = lock_file(RUNS / 'active.lock')
            else:
                with lock_file(HOME / 'setup.lock'):
                    require_active_release()
                    self.stream = lock_file(RUNS / 'active.lock')
            self.owner = owner
        elif self.owner != owner:
            raise ValueError('Another supervising chat owns the running pilot')
        self.claims += 1

    def release(self):
        self.claims -= 1
        if not self.claims:
            self.stream.close()
            self.stream = None
            self.owner = None

    @contextmanager
    def claim(self, owner):
        self.acquire(owner)
        try:
            yield
        finally:
            self.release()


project = Project()


class Run:
    def __init__(self, worker_id, directory, state):
        self.directory = directory
        self.cwd = Path(state['checkout']) if 'checkout' in state else directory / 'worktree'
        self.state = state
        self.task = None
        self.worker = None
        self.gateway = None
        self.last_owner = time.monotonic()
        self.worker_id = worker_id
        self.verification_job = None
        self.fixture_verifying = False
        self.deadline = None

    @property
    def verifying(self):
        return self.fixture_verifying or (self.verification_job is not None and not self.verification_job.task.done())

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    @property
    def click_trial(self):
        return self.state.get('target') == 'click'

    @property
    def project_run(self):
        return self.state.get('target') == 'project'

    def save(self):
        temporary = self.directory / 'status.tmp'
        temporary.write_text(json.dumps(self.state, indent=2), encoding='utf-8')
        temporary.replace(self.directory / 'status.json')

    def update(self, event):
        kind = event['sessionUpdate']
        if kind == 'agent_message_chunk':
            self.state['summary'] = (self.state['summary'] + event['content'].get('text', ''))[-4000:]
        elif kind.startswith('tool_call') and event.get('title'):
            self.state['progress'] = f"{event.get('status', 'running')}: {event['title']}"
        elif kind == 'needs_attention':
            self.state['attention'] = event['reason']
        if kind == 'tool_call_update' and event.get('status') in ('completed', 'failed'):
            output = event.get('rawOutput') or {}
            metadata = output.get('metadata') or {}
            if 'exit' in metadata:
                chunks = [block.get('content', {}).get('text', '') for block in event.get('content', [])]
                self.state['worker_test'] = {'exit_code': metadata['exit'], 'output': '\n'.join(chunks)[-4000:]}

    async def execute(self, instruction):
        try:
            if self.state.get('reason') is not None:
                raise asyncio.CancelledError
            async with asyncio.timeout_at(self.prompt_started + self.state.get('timeout_seconds', 160)) as deadline:
                self.deadline = deadline
                await self.prompt(instruction)
        except asyncio.CancelledError:
            self.state.update(status='cancelled', reason=self.state.get('reason') or 'Supervisor cancelled')
            raise
        except TimeoutError:
            self.state.update(status='failed', reason='Worker deadline exceeded')
        except Exception as error:
            reason = str(error)
            if self.state.get('request_exhausted') or self.state.get('request_size_error'):
                self.state.update(status='needs_attention', reason=self.state.get('request_size_error') or BUDGET_EXHAUSTED,
                                  attention='Adjust the allowance or review partial work.')
            elif self.state['backend'] == 'live' and BUDGET_EXHAUSTED in reason:
                self.state.update(status='needs_attention', reason=BUDGET_EXHAUSTED,
                                  attention='Resume the saved worker with a fresh pilot broker')
            else:
                self.state.update(status='failed', reason=(self.state.get('provider_error') or reason)[:600])
        finally:
            self.deadline = None
            self.worker = None
            self.save()

    async def prompt(self, instruction):
        profile = self.directory / 'profile'
        if self.project_run:
            settings = self.state['settings']
            startup = asyncio.create_task(asyncio.to_thread(
                LiveGateway, self.directory / 'usage.json', **settings,
                request_limit=self.state['request_limit'], request_counter=self.directory / 'request-count.txt',
                limits=self.state.get('limits')))
            try:
                gateway = await asyncio.shield(startup)
            except asyncio.CancelledError:
                def close_broker(task):
                    if not task.cancelled() and task.exception() is None:
                        task.result().server.server_close()
                startup.add_done_callback(close_broker)
                raise
            self.gateway = gateway
            gateway.request_limit = self.state['request_limit']
            try:
                with gateway:
                    paths = self.state['edit_paths']
                    limits = paths, [git_project.command_text(argv) for argv in self.state['checks']] if paths else []
                    config(profile, gateway.url, gateway.token, live_model=settings['model'], project_scope=limits,
                           model_limits={key: gateway.limits[value] for key, value in
                                         (('context', 'context'), ('output', 'output_tokens'))})
                    try:
                        await self.supervise(profile, instruction, 'openrouter/' + settings['model'])
                    finally:
                        # OpenCode does not need the loopback token after this process exits.
                        (profile / 'config' / 'opencode' / 'opencode.json').unlink(missing_ok=True)
            finally:
                self.state['request_exhausted'] = gateway.exhausted
                self.state['request_size_error'] = gateway.size_error
                self.state['provider_error'] = gateway.provider_error
                self.gateway = None
            if gateway.exhausted or gateway.size_error:
                self.state.update(status='needs_attention', reason=gateway.size_error or BUDGET_EXHAUSTED,
                                  attention='Adjust the allowance or review partial work.')
            elif gateway.provider_error and self.state['status'] == 'ready_for_review':
                self.state.update(status='failed', reason=gateway.provider_error)
        elif self.state['backend'] == 'live':
            address = RUNTIME / 'live' / 'gateway.json'
            if not address.exists():
                raise ValueError('The local OpenRouter pilot broker is offline')
            endpoint = json.loads(address.read_text(encoding='utf-8'))
            if not endpoint['url'].startswith('http://127.0.0.1:'):
                raise ValueError('Live pilot requires the local broker')
            settings = {field: endpoint[field] for field in ('model', 'route', 'effort')}
            if self.state.get('session'):
                previous = self.state.get('settings', {'model': MODEL, 'route': 'meta', 'effort': 'max'})
                if previous != settings:
                    raise ValueError('Resume with the worker’s original model, route and reasoning effort')
            self.state['settings'] = settings
            limits = {'edit_path': CLICK_EDIT, 'test_command': CLICK_TEST} if self.click_trial else {}
            config(profile, endpoint['url'], endpoint['token'], live_model=settings['model'], **limits)
            await self.supervise(profile, instruction, 'openrouter/' + settings['model'])
        else:
            reply = scripted_answer(len(self.state['usage']), cancellation_probe=self.state['backend'] == 'stop_probe')
            with ScriptedProvider(reply) as fake:
                config(profile, fake.url, 'fake', stop_probe=self.state['backend'] == 'stop_probe')
                await self.supervise(profile, instruction, 'pilot/' + MODEL)

    async def supervise(self, profile, instruction, expected):
        async with OpenCode(profile, self.cwd, self.update) as worker:
            self.worker = worker
            options = await asyncio.wait_for(worker.open(self.state.get('session')), 20)
            model = next(entry['currentValue'] for entry in options['configOptions'] if entry['id'] == 'model')
            if model != expected:
                raise ValueError(f'OpenCode selected {model} instead of {expected}')
            self.state['session'] = worker.session
            self.save()
            pending = asyncio.create_task(worker.prompt(instruction))
            try:
                while not pending.done():
                    if time.monotonic() - self.last_owner > SUPERVISION_SECONDS:
                        self.state['reason'] = self.state.get('reason') or 'Supervisor lease expired'
                        raise asyncio.CancelledError
                    await asyncio.wait({pending}, timeout=0.5)
                result = pending.result()
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
            final = result.get('stopReason')
            if final == 'cancelled':
                status = 'cancelled'
            elif self.state['attention']:
                status = 'needs_attention'
            elif final == 'end_turn' and self.state['backend'] == 'fake' and self.state['worker_test'] is None:
                raise ValueError('The scripted worker returned without test evidence')
            elif final == 'end_turn':
                status = 'ready_for_review'
            else:
                status = 'failed'
            self.state['usage'].append(result.get('usage'))
            self.state.update(status=status, progress=None, reason=None if status == 'ready_for_review' else final)

    def launch(self, instruction, owner):
        if self.running or self.verifying:
            raise ValueError('Wait for this worker or its verification to finish')
        project.acquire(owner)
        self.last_owner = time.monotonic()
        self.prompt_started = asyncio.get_running_loop().time()
        try:
            self.state.update(status='running', summary='', verification=None, reason=None, attention=None,
                              progress=None, worker_test=None, request_exhausted=False,
                              request_size_error=None, provider_error=None)
            self.save()
            self.task = asyncio.create_task(self.execute(instruction))
            self.task.add_done_callback(lambda _: project.release())
        except BaseException:
            project.release()
            raise

    def candidate(self):
        base = self.state['base']
        if self.project_run:
            return git_project.candidate(self.cwd, base, self.state['edit_paths'],
                                         self.state['checks'], self.directory / 'candidate.index')
        if git(self.cwd, 'rev-parse', 'HEAD') != base:
            raise ValueError('Worker base revision changed')
        status = git(self.cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored')
        edit_path = CLICK_EDIT if self.click_trial else 'filter_lines.py'
        allowed = {f' M {edit_path}'}
        if self.click_trial:
            verifier = check_click_verifier(self.cwd)
            allowed.add(f'?? {CLICK_CHECK}')
        if self.state['backend'] == 'stop_probe':
            allowed.update(f'?? {name}' for name in ('parent.pid', 'child.pid', 'heartbeat'))
        invalid = [line for line in status.splitlines() if line not in allowed]
        if invalid:
            raise ValueError('Worker produced out-of-scope files: ' + ', '.join(invalid))
        patch = git(self.cwd, 'diff', '--binary', '--no-ext-diff', '--no-textconv', base, '--')
        source = self.cwd / edit_path
        if source.is_symlink() or not source.is_file():
            raise ValueError('Worker candidate must be a regular source file')
        contents = source.read_bytes()
        if self.click_trial:
            digest = hashlib.sha256(b'\0'.join((base.encode(), contents, patch.encode(), verifier))).hexdigest()
        else:
            digest = hashlib.sha256(contents).hexdigest()
        return patch, digest


def get(worker_id, owner):
    if not isinstance(worker_id, str) or len(worker_id) != 32 or uuid.UUID(worker_id).hex != worker_id:
        raise ValueError('Invalid worker handle')
    cached = active.get(worker_id)
    if cached is None or not (cached.running or cached.verifying):
        directory = RUNS / worker_id
        if not (directory / 'status.json').is_file():
            raise ValueError('No worker with that handle in this project')
        state = json.loads((directory / 'status.json').read_text(encoding='utf-8'))
        if state.get('supervisor') not in (None, owner):
            raise ValueError('This worker belongs to another supervising chat')
        run = Run(worker_id, directory, state)
        if state['status'] == 'running':
            # Holding the project lock proves the former bridge released its job handles.
            run.state.update(status='cancelled', progress=None,
                             reason='Previous bridge exited. Partial work was preserved.')
            run.save()
        if (state.get('verification') or {}).get('status') == 'running':
            state['verification'].update(status='cancelled', passed=False, reason='Previous bridge exited')
            run.save()
        active[worker_id] = run
    elif cached.state.get('supervisor') not in (None, owner):
        raise ValueError('This worker belongs to another supervising chat')
    return active[worker_id]


def worker_accounting(run):
    ledger = run.directory / 'usage.json'
    if run.gateway is not None:
        with run.gateway.lock:
            rows = list(run.gateway.records.values())
            requested = run.gateway.requests
    else:
        requests = run.directory / 'request-count.txt'
        requested = int(requests.read_text()) if requests.is_file() else 0
        rows = read_usage(ledger).values()
    with_usage = sum(bool(row['usage']) and row.get('cost_source') != 'generation' for row in rows)
    charges = {row['generation']: row['usage'].get('cost') for row in rows}
    cost = sum((Decimal(str(value)) for value in charges.values() if value is not None), Decimal(0))
    no_id = max(0, requested - len(charges))
    missing_cost = sum(value is None for value in charges.values())
    return {'requests': requested, 'generations_with_usage': with_usage,
            'requests_without_usage': max(0, requested - with_usage),
            'requests_without_generation_id': no_id, 'unresolved_charges': no_id + missing_cost,
            'reported_cost_usd': float(cost),
            'missing_cost': missing_cost,
            'ledger': str(ledger) if charges else None}


def reconcile_worker_costs(owner, runs):
    task = reconciliation_tasks.get(owner)
    if task is not None and not task.done():
        return
    ledgers = {}
    for run in runs:
        if run.running:
            continue
        ledger = run.directory / 'usage.json'
        for generation, row in read_usage(ledger).items():
            if row['usage'].get('cost') is None:
                ledgers[generation] = (run.worker_id, ledger, row.get('key_fingerprint'))
    now = time.monotonic()
    eligible = [generation for generation in ledgers
                if now - reconciliation_attempts.get(generation, float('-inf')) >= RECONCILIATION_INTERVAL]
    batch = sorted(eligible, key=lambda generation: reconciliation_attempts.get(generation, 0))[
        :RECONCILIATION_BATCH_SIZE]
    if not batch:
        return
    for generation in batch:
        reconciliation_attempts[generation] = now

    async def reconcile():
        try:
            costs = {}
            for fingerprint in {ledgers[generation][2] for generation in batch}:
                group = [generation for generation in batch if ledgers[generation][2] == fingerprint]
                costs.update(await asyncio.to_thread(generation_costs, group, fingerprint))
            if not costs:
                return
            with project.claim(owner):
                by_ledger = {}
                for generation, cost in costs.items():
                    worker_id, ledger, _ = ledgers[generation]
                    run = active.get(worker_id)
                    if run is not None and run.running:
                        continue  # A follow-up may have reopened the ledger while the lookup ran.
                    if ledger not in by_ledger:
                        by_ledger[ledger] = read_usage(ledger)
                    row = by_ledger[ledger].get(generation)
                    if row is not None and row['usage'].get('cost') is None:
                        row['usage']['cost'] = cost
                        row['cost_source'] = 'generation'
                        write_usage(ledger, by_ledger[ledger])
                    reconciliation_attempts.pop(generation, None)
        except (OSError, ValueError) as error:
            print(f'Worker cost reconciliation deferred ({type(error).__name__})', file=sys.stderr)
        finally:
            reconciliation_tasks.pop(owner, None)

    reconciliation_tasks[owner] = asyncio.create_task(reconcile())


def public(run):
    result = {'worker_id': run.worker_id, **{key: value for key, value in run.state.items()
                                            if key not in ('session', 'supervisor', 'assignment')}}
    if run.project_run:
        result['accounting'] = worker_accounting(run)
        if run.verification_job and run.verifying:
            job = run.verification_job
            result['verification'] = {**job.result, 'sha256': job.result['fingerprint']}
    return result


def spending_milestone(cost):
    crossed = int(cost // 5) * 5
    next_milestone = crossed + 5
    return {'reached_through_usd': crossed, 'next_usd': next_milestone,
            'approaching_next': cost >= next_milestone - 1}


def claim_project_work(owner):
    """Keep a project with one supervisor through review, even between worker prompts."""
    supervisor_state = integration.load(RUNS / 'supervisor.json')
    if supervisor_state and not supervisor_state.get('closed') and supervisor_state['owner'] != owner:
        raise ValueError('Another supervising chat has unfinished work in this repository')
    for file in RUNS.glob('*/status.json'):
        state = json.loads(file.read_text(encoding='utf-8'))
        if state['status'] == 'running' and (file.parent.name not in active or not active[file.parent.name].running):
            recovery = Run(file.parent.name, file.parent, state)
            recovery.state.update(status='cancelled', progress=None,
                                  reason='Previous bridge exited. Partial work was preserved.')
            recovery.save()
        elif state['supervisor'] != owner and state['status'] in ('running', 'needs_attention', 'ready_for_review'):
            raise ValueError('Another supervising chat has unfinished work in this repository')


@app.tool()
async def worker_list(ctx: Context) -> dict:
    """Find this chat's running or interrupted pilot workers after a reconnect."""
    owner = supervisor(ctx)
    with project.claim(owner):
        workers = []
        for status_file in RUNS.glob('*/status.json'):
            state = json.loads(status_file.read_text(encoding='utf-8'))
            if state.get('supervisor') == owner and 'supervisor' in state:
                run = get(status_file.parent.name, owner)
                workers.append({'worker_id': run.worker_id, 'status': run.state['status'],
                                'backend': run.state['backend'], 'reason': run.state['reason']})
        return {'workers': workers}


@app.tool()
async def worker_costs(ctx: Context, worker_ids: list[str] | None = None) -> dict:
    """Read OpenRouter spend and $5 milestones, and queue a background lookup for unresolved charges."""
    if PROJECT_ROOT is None:
        raise ValueError('Per-worker costs are available for registered project workers')
    owner = supervisor(ctx)
    all_workers = worker_ids is None
    with project.claim(owner):
        runs = selected_runs(owner, worker_ids)
        workers = []
        for run in runs:
            workers.append({'worker_id': run.worker_id, 'status': run.state['status'],
                            'settings': run.state['settings'], **worker_accounting(run)})
        fields = ('requests', 'generations_with_usage', 'requests_without_usage',
                  'requests_without_generation_id', 'unresolved_charges', 'missing_cost')
        total = {field: sum(row[field] for row in workers) for field in fields}
        cost = sum((Decimal(str(row['reported_cost_usd'])) for row in workers), Decimal(0))
        total['reported_cost_usd'] = float(cost)
        unsettled = [run for run, row in zip(runs, workers) if row['missing_cost'] and not run.running]
        if unsettled:
            reconcile_worker_costs(owner, unsettled)
        return {'scope': 'chat_project' if all_workers else 'selected_workers',
                'total': total, 'milestone': spending_milestone(cost), 'workers': workers}


@app.tool()
async def project_status() -> dict:
    """Show the configured repository and build capabilities."""
    try:
        release = version('worker-bridge')
    except PackageNotFoundError:
        release = 'source'
    return {'repository': str(PROJECT_ROOT) if PROJECT_ROOT else None, 'version': release,
            'worker_limit': None, 'provider': 'OpenRouter', 'scope': 'project' if PROJECT_ROOT else 'pilot'}


@app.tool()
async def worker_protocol() -> str:
    """Read the installed supervision protocol, including worker lifecycle, cost tracking, and integration."""
    return Path(__file__).with_name('protocol.md').read_text(encoding='utf-8')


@app.tool()
async def worker_models(query: str = '', model: str = '') -> dict:
    """List current text tool-calling models, or get a model's standard online routes and prices."""
    if model:
        model_settings(model, 'meta', 'high')
        try:
            rows = (await asyncio.to_thread(catalog, f'/models/{model}/endpoints'))['endpoints']
        except (OSError, ValueError) as error:
            raise ValueError(f'Could not load OpenRouter routes for {model}') from error
        return {'model': model, 'rates': 'USD per token', 'endpoints': [
            {key: row.get(key) for key in ('tag', 'provider_name', 'context_length', 'max_prompt_tokens',
                                          'max_completion_tokens', 'pricing',
                                          'latency_last_30m', 'throughput_last_30m', 'supported_parameters')}
            for row in rows if row.get('service_tier') in (None, 'default')
            and 'tools' in row.get('supported_parameters', [])
            and 'batch' not in (row.get('tag') or '').casefold()]}
    try:
        rows = await asyncio.to_thread(catalog, '/models?supported_parameters=tools')
    except (OSError, ValueError) as error:
        raise ValueError('Could not load the OpenRouter model catalog') from error
    matches = [row for row in rows if query.casefold() in (row['id'] + ' ' + row['name']).casefold()
               and 'batch' not in row['id'].casefold() and 'tools' in row.get('supported_parameters', [])
               and 'text' in row.get('architecture', {}).get('output_modalities', [])]
    return {'rates': 'USD per token', 'matching': len(matches), 'models': [
        {key: row.get(key) for key in ('id', 'name', 'context_length', 'pricing')} for row in matches[:25]]}


@app.tool()
async def worker_start_project(assignment: str, model: str, route: str, ctx: Context,
                               edit_paths: list[str] | None = None, checks: list[list[str]] | None = None,
                               base: str | None = None, effort: str = 'high', request_limit: int = 20,
                               timeout_seconds: int = 300, request_bytes: int | None = None,
                               output_tokens: int | None = None,
                               skill_guidance: list[SkillGuidance] | None = None) -> dict:
    """Delegate in the opted-in repo. Include relevant portable instructions from named Codex skills; empty edit scope is read-only."""
    if PROJECT_ROOT is None:
        raise ValueError('Register the MCP server for a repository first')
    owner = supervisor(ctx)
    if not owner:
        raise ValueError('Project workers require a supervising Codex chat ID')
    if not assignment.strip() or request_limit < 1 or timeout_seconds < 1:
        raise ValueError('Provide an assignment, a positive request allowance and a positive worker deadline')
    paths = git_project.edit_scope(edit_paths or [])
    commands = git_project.check_commands(checks or [])
    if paths and not commands:
        raise ValueError('Editing assignments require independent verification commands')
    skills = {}
    for skill in skill_guidance or []:
        name, rules = skill.name.strip(), skill.instructions.strip()
        if not name or len(name.splitlines()) != 1 or not rules or name in skills:
            raise ValueError('Provide a unique one-line name and nonempty instructions for each worker skill')
        skills[name] = rules
    guidance = '\n\n'.join(f'## {name}\n\n{rules}' for name, rules in skills.items())
    instruction = (
        'Read the applicable AGENTS.md and assignment constraints in this isolated checkout. '
        'Honor the allowed edit paths and verification commands. '
        'Report concrete evidence, commands and results, and any unresolved issue.\n'
        f'Edit paths (empty means read-only): {json.dumps(paths)}\n'
        f'Checks: {json.dumps([git_project.command_text(argv) for argv in commands]) if paths else "supervisor only"}\n'
        + assignment)
    settings = model_settings(model, route, effort)
    try:
        endpoint = await asyncio.to_thread(endpoint_limits, settings)
    except OSError as error:
        raise ValueError(f'Could not load endpoint limits for {model} on {route}') from error
    limits = call_limits(endpoint, effort, request_bytes, output_tokens)
    instruction = project_prompt(instruction, guidance, limits['request_bytes'])
    with project.claim(owner):
        claim_project_work(owner)
        workspace = integration.load(RUNS / 'supervisor.json')
        if workspace and not workspace.get('closed'):
            integration.recover(RUNS / 'supervisor.json', workspace)
            pinned_head = workspace['head']
            if integration.head(workspace) != pinned_head:
                raise ValueError('Supervisor HEAD differs from the recorded revision')
            if base is None:
                base = pinned_head
            else:
                git_project.require_commit(PROJECT_ROOT, base)
                if not integration.ancestor(PROJECT_ROOT, base, pinned_head):
                    raise ValueError('Worker base is outside the supervisor history')
        worker_id = uuid.uuid4().hex
        directory = RUNS / worker_id
        directory.mkdir()
        pinned, checkout_path = git_project.checkout_project(PROJECT_ROOT, worker_id, base)
        if skills:
            (directory / 'worker-guidance.md').write_text(guidance, encoding='utf-8')
        run = Run(worker_id, directory, {'target': 'project', 'base': pinned, 'checkout': str(checkout_path),
                  'edit_paths': paths, 'checks': commands, 'settings': settings, 'backend': 'live',
                  'skills': list(skills),
                  'endpoint_limits': endpoint, 'limits': limits,
                  'limit_overrides': {'request_bytes': request_bytes, 'output_tokens': output_tokens},
                  'workspace': workspace['branch'] if workspace and not workspace.get('closed') else None,
                  'request_limit': request_limit, 'usage': [], 'supervisor': owner,
                  'assignment': assignment, 'timeout_seconds': timeout_seconds})
        active[worker_id] = run
        run.launch(instruction, owner)
        return public(run)


@app.tool()
async def worker_start(assignment: str, ctx: Context, backend: str = 'fake', target: str = 'fixture') -> dict:
    """Start the log-filter fixture, or use target=click with backend=live for the public Click pilot."""
    if PROJECT_ROOT is not None:
        raise ValueError('Use worker_start_project in a registered repository')
    if backend not in ('fake', 'live', 'stop_probe') or not assignment.strip() or len(assignment) > 8000:
        raise ValueError('Provide a bounded assignment and select fake, live, or stop_probe')
    if target not in ('fixture', 'click') or (target == 'click' and backend != 'live'):
        raise ValueError('Select the disposable fixture or the public Click trial with the live backend')
    owner = supervisor(ctx)
    with project.claim(owner):
        worker_id = uuid.uuid4().hex
        directory = RUNS / worker_id
        directory.mkdir()
        prepare = checkout_click if target == 'click' else checkout
        base = prepare(directory / 'worktree')
        run = Run(worker_id, directory, {'base': base, 'backend': backend, 'target': target,
                                         'usage': [], 'supervisor': owner})
        active[worker_id] = run
        if backend == 'stop_probe':
            instruction = 'Edit the disposable fixture, then run python -B hold.py for the Desktop Stop test.'
        elif run.click_trial:
            instruction = (
                f'Work on the pinned public Click checkout. Edit only {CLICK_EDIT}. '
                f'{CLICK_CHECK} is a frozen supervisor verifier. The allowed shell command is `{CLICK_TEST}`. '
                'Give a short handoff with the change, check results, and any remaining ambiguity.\n' + assignment)
        else:
            instruction = ('Work only on filter_lines.py in this disposable repo. '
                           'Read the source and frozen test_filter_lines.py. Run python -B -m unittest -v. '
                           'Keep existing CLI behavior. Do not modify the tests. Report test failures and changes.\n'
                           + assignment)
        run.launch(instruction, owner)
        return public(run)


@app.tool()
async def worker_message(worker_id: str, instruction: str, ctx: Context) -> dict:
    """Send a correction to a saved worker session after its prior prompt ends."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if run.state['backend'] == 'stop_probe':
            raise ValueError('Start a new probe to test interruption again')
        instruction_limit = (run.state.get('limits') or {}).get('request_bytes', 8000)
        if not run.state.get('session') or not instruction.strip() or len(instruction.encode('utf-8')) > instruction_limit:
            raise ValueError('A saved session and bounded instruction are required')
        if run.state['status'] == 'accepted':
            raise ValueError('The candidate has already been accepted')
        if run.project_run:
            claim_project_work(owner)
            scope = 'Keep the same edit scope and verification commands.'
        else:
            command = CLICK_TEST if run.click_trial else 'python -B -m unittest -v'
            scope = f'Keep the same file scope and run {command}.'
        prompt = scope + '\n' + instruction
        if run.project_run:
            guidance = (run.directory / 'worker-guidance.md').read_text(encoding='utf-8') if run.state.get('skills') else ''
            prompt = project_prompt(prompt, guidance, instruction_limit)
        run.launch(prompt, owner)
        return public(run)


@app.tool()
async def worker_extend(worker_id: str, ctx: Context, extra_requests: int = 0,
                        extra_seconds: int = 0, request_bytes: int | None = None,
                        output_tokens: int | None = None) -> dict:
    """Extend the same saved worker. Time extends the active deadline or next prompt. Wire limits apply on its next prompt."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if not run.project_run or run.state['status'] == 'accepted':
            raise ValueError('Only an unaccepted project worker can be extended')
        if extra_requests < 0 or extra_seconds < 0:
            raise ValueError('Extensions cannot reduce request or time allowances')
        if request_bytes is not None or output_tokens is not None:
            if run.running:
                raise ValueError('Change wire allowances between prompts so OpenCode can reload its context limits')
            endpoint = run.state.get('endpoint_limits')
            if endpoint is None:
                endpoint = await asyncio.to_thread(endpoint_limits, run.state['settings'])
            overrides = {**run.state.get('limit_overrides', {}), **{
                key: value for key, value in (('request_bytes', request_bytes), ('output_tokens', output_tokens))
                if value is not None}}
            run.state['limits'] = call_limits(endpoint, run.state['settings']['effort'], **overrides)
            run.state['limit_overrides'] = overrides
            run.state['endpoint_limits'] = endpoint
        run.state['request_limit'] += extra_requests
        run.state['timeout_seconds'] += extra_seconds
        if run.running:
            if run.gateway:
                with run.gateway.lock:
                    run.gateway.request_limit = run.state['request_limit']
                    if run.gateway.requests < run.gateway.request_limit:
                        run.gateway.exhausted = False
            if run.deadline and not run.deadline.expired():
                run.deadline.reschedule(run.prompt_started + run.state['timeout_seconds'])
        run.save()
        return public(run)


def selected_runs(owner, worker_ids):
    if worker_ids is None:
        worker_ids = [file.parent.name for file in RUNS.glob('*/status.json')
                      if integration.load(file).get('supervisor') == owner]
    return [get(worker_id, owner) for worker_id in dict.fromkeys(worker_ids)]


def interrupt(run, reason):
    if run.running:
        if run.state['reason'] is None:
            run.state['reason'] = reason
            run.last_owner = float('-inf')
            if run.deadline is not None:
                run.task.cancel()
    if run.verifying:
        run.verification_job.interrupt(reason)


@app.tool()
async def worker_wait_group(ctx: Context, worker_ids: list[str] | None = None, seconds: int = 10) -> dict:
    """Wait for meaningful progress across this chat's workers and verification jobs; return project spend."""
    owner = supervisor(ctx)
    with project.claim(owner):
        # Renew the whole chat, even when focusing on selected worker results.
        runs = selected_runs(owner, None)
        selected = runs if worker_ids is None else selected_runs(owner, worker_ids)
        job = integration_check if integration_check and not integration_check.task.done() else None
        now = time.monotonic()
        for run in runs:
            if run.running and run.state['reason'] is None:
                run.last_owner = now
            if run.verification_job and run.verifying and run.verification_job.reason is None:
                run.verification_job.last_owner = now
        if job and job.reason is None:
            job.last_owner = now

        def progress():
            return [(run.state['status'], run.state['progress'], run.state['attention'],
                     (run.verification_job.result['status'], len(run.verification_job.result['checks']))
                     if run.verification_job else None)
                    for run in selected] + ([len(job.result['checks']), job.result['status']] if job else [])

        initial = progress()
        pending = any(run.running or run.verifying for run in selected) or job
        try:
            until = now + min(max(seconds, 0), 20)
            while pending and progress() == initial and time.monotonic() < until:
                await asyncio.sleep(min(0.25, max(0, until - time.monotonic())))
        except asyncio.CancelledError:
            for run in runs:
                interrupt(run, 'Supervisor group wait interrupted')
            if job:
                job.interrupt('Supervisor group wait interrupted')
            raise
        costs = await worker_costs(ctx) if PROJECT_ROOT is not None else None
        return {'workers': [public(run) for run in selected], 'costs': costs,
                'integration_verification': job.result if job else None}


@app.tool()
async def worker_wait(worker_id: str, ctx: Context, seconds: int = 10) -> dict:
    """Report progress and renew ownership during a bounded wait, up to 20 seconds."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if run.state['reason'] is None:
            run.last_owner = time.monotonic()
        if run.running:
            try:
                await asyncio.wait({run.task}, timeout=min(max(seconds, 0), 20))
            except asyncio.CancelledError:
                interrupt(run, 'Supervisor wait interrupted')
                raise
        return public(run)


@app.tool()
async def worker_cancel(worker_id: str, ctx: Context) -> dict:
    """Interrupt a worker and close its owned process tree, preserving its checkout."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if run.verification_job and run.verifying:
            run.verification_job.interrupt('Supervisor cancelled verification')
            await asyncio.shield(run.verification_job.task)
            return public(run)
        if run.running:
            interrupt(run, 'Supervisor cancelled')
            await asyncio.shield(asyncio.gather(run.task, return_exceptions=True))
            # A task cancelled before its first instruction never enters execute().
            if run.state['status'] == 'running':
                run.state['status'] = 'cancelled'
                run.save()
        elif run.project_run and run.state['status'] in ('ready_for_review', 'needs_attention'):
            run.state.update(status='cancelled', reason='Supervisor closed the candidate', progress=None)
            run.save()
        return public(run)


def start_verification(run, owner, timeout_seconds):
    if run.running or run.verifying:
        raise ValueError('Wait for the worker or existing verification to finish')
    if timeout_seconds < 1:
        raise ValueError('Set a positive verification deadline')
    _, digest = run.candidate()
    project.acquire(owner)
    try:
        def finished(result):
            try:
                run.state['verification'] = {**result, 'sha256': digest}
                run.save()
            finally:
                project.release()

        run.verification_job = Verification(run.cwd, run.state['checks'], lambda: run.candidate()[1],
                                            digest, run.directory, timeout_seconds, finished)
        run.state['verification'] = {**run.verification_job.result, 'sha256': digest}
        run.save()
    except BaseException:
        if run.verification_job is None:
            project.release()
        raise


@app.tool()
async def worker_verify_start(worker_id: str, ctx: Context, timeout_seconds: int = 120) -> dict:
    """Start independent verification of the current project candidate with a task-sized deadline."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if not run.project_run:
            raise ValueError('Asynchronous verification requires a registered project worker')
        start_verification(run, owner, timeout_seconds)
        return public(run)


@app.tool()
async def worker_verify_wait(worker_id: str, ctx: Context, seconds: int = 10) -> dict:
    """Wait for independent verification for up to 20 seconds. Use worker_cancel to stop the verifier."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        job = run.verification_job
        if job and not job.task.done():
            if job.reason is None:
                job.last_owner = time.monotonic()
            try:
                await asyncio.wait({job.task}, timeout=min(max(seconds, 0), 20))
            except asyncio.CancelledError:
                job.interrupt('Supervisor verification wait interrupted')
                raise
        return public(run)


@app.tool()
async def worker_result(worker_id: str, ctx: Context, verify_candidate: bool = False) -> dict:
    """Retrieve the exact candidate and its evidence; use worker_verify_start for long checks."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        if run.running or run.verifying:
            raise ValueError('Wait for the worker or its verification to finish')
        patch, digest = run.candidate()
        if run.state['verification'] and run.state['verification']['sha256'] != digest:
            run.state['verification'] = None
            if run.state['status'] == 'accepted':
                run.state['status'] = 'ready_for_review'
            run.save()
        if verify_candidate and run.project_run:
            start_verification(run, owner, 120)
            job = run.verification_job
            try:
                while not job.task.done():
                    job.last_owner = time.monotonic()
                    await asyncio.wait({job.task}, timeout=10)
            except asyncio.CancelledError:
                job.interrupt('Supervisor verification request interrupted')
                raise
        elif verify_candidate:
            run.fixture_verifying = True
            try:
                verification = await verify(run.cwd, run.state['base'], click_trial=run.click_trial)
                if run.candidate() != (patch, digest):
                    raise ValueError('Candidate changed during verification')
                run.state['verification'] = {**verification, 'sha256': digest}
                run.save()
            finally:
                run.fixture_verifying = False
        if verify_candidate and run.candidate() != (patch, digest):
            raise ValueError('Candidate changed during verification')
        if run.project_run:
            patch_path = run.directory / f'{digest}.patch'
            patch_path.write_bytes(patch)
            return {**public(run), 'patch': patch.decode('utf-8', errors='replace') if len(patch) <= 18000 else None,
                    'patch_path': str(patch_path), 'sha256': digest,
                    'verification_logs': [row['log'] for row in (run.state['verification'] or {}).get('checks', [])
                                          if 'log' in row]}
        return {**public(run), 'patch': patch, 'sha256': digest, 'checkout': str(run.cwd)}


@app.tool()
async def worker_accept(worker_id: str, sha256: str, ctx: Context) -> dict:
    """Record supervisor acceptance of a reviewed candidate that passed independent verification."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(worker_id, owner)
        verification = run.state['verification'] or {}
        reviewable = run.state['status'] == 'ready_for_review' or (run.project_run and
                     run.state['status'] == 'needs_attention' and run.state['reason'] == BUDGET_EXHAUSTED)
        if (not reviewable or run.running or run.verifying
                or not verification.get('passed') or verification.get('sha256') != sha256
                or run.candidate()[1] != sha256):
            raise ValueError('Candidate is stale, incomplete, or lacks passing verification')
        run.state['status'] = 'accepted'
        run.save()
        return public(run)


def supervisor_state(owner):
    file = RUNS / 'supervisor.json'
    state = integration.load(file)
    if state is None or state.get('closed') or state['owner'] != owner:
        raise ValueError('Start or recover your supervisor worktree first')
    integration.recover(file, state)
    if state['pending'] and (state['pending'].get('verification') or {}).get('status') == 'running':
        if integration_check is not None and not integration_check.task.done():
            state['pending']['verification'] = integration_check.result
        else:
            state['pending']['verification'].update(status='cancelled', reason='Previous bridge exited')
            integration.save(file, state)
    return file, state


@app.tool()
async def supervisor_start(ctx: Context) -> dict:
    """Create or recover this chat's local supervisor worktree. Attach the returned checkout to the chat."""
    owner = supervisor(ctx)
    if PROJECT_ROOT is None or not owner:
        raise ValueError('A registered repository and a supervising Codex chat ID are required')
    with project.claim(owner):
        claim_project_work(owner)
        integration.start(PROJECT_ROOT, RUNS / 'supervisor.json', owner)
        return supervisor_state(owner)[1]


@app.tool()
async def supervisor_integrate(worker_id: str, sha256: str, expected_head: str, ctx: Context,
                               checks: list[list[str]] | None = None) -> dict:
    """Stage an accepted worker candidate against an exact supervisor HEAD. Review the staged diff before checking it."""
    owner = supervisor(ctx)
    with project.claim(owner):
        file, state = supervisor_state(owner)
        run = get(worker_id, owner)
        evidence = run.state.get('verification') or {}
        if (not run.project_run or run.state.get('workspace') not in (None, state['branch'])
                or run.state['status'] != 'accepted' or run.running or run.verifying
                or not evidence.get('passed') or evidence.get('sha256') != sha256):
            raise ValueError('Accept the current verified worker candidate first')
        patch, digest = run.candidate()
        if digest != sha256:
            raise ValueError('The accepted worker candidate has changed')
        commands = run.state['checks'].copy()
        for argv in git_project.check_commands(checks or []):
            if argv not in commands:
                commands.append(argv)
        integration.stage(file, state, run, patch, digest, expected_head, commands)
        return state


@app.tool()
async def supervisor_verify_start(ctx: Context, timeout_seconds: int = 120) -> dict:
    """Independently verify the staged supervisor tree, including any reviewed conflict resolution."""
    global integration_check
    owner = supervisor(ctx)
    if timeout_seconds < 1:
        raise ValueError('Set a positive verification deadline')
    with project.claim(owner):
        file, state = supervisor_state(owner)
        pending = state['pending']
        if pending is None or pending.get('commit') or (integration_check and not integration_check.task.done()):
            raise ValueError('Stage an integration and finish any running verification first')
        digest, _ = integration.fingerprint(state)
        project.acquire(owner)
        try:
            def finished(result):
                try:
                    pending['verification'] = result
                    integration.save(file, state)
                finally:
                    project.release()

            integration_check = Verification(Path(state['checkout']), pending['commands'],
                                             lambda: integration.fingerprint(state)[0],
                                             digest, RUNS, timeout_seconds, finished)
        except BaseException:
            project.release()
            raise
        pending['status'] = 'staged'
        pending['verification'] = integration_check.result
        integration.save(file, state)
        return state


@app.tool()
async def supervisor_verify_cancel(ctx: Context) -> dict:
    """Stop the supervisor verifier and retain its staged changes."""
    owner = supervisor(ctx)
    with project.claim(owner):
        supervisor_state(owner)
        if integration_check and not integration_check.task.done():
            integration_check.interrupt('Supervisor cancelled integration verification')
            await asyncio.shield(integration_check.task)
        return supervisor_state(owner)[1]


@app.tool()
async def supervisor_commit(sha256: str, subject: str, body: str, ctx: Context) -> dict:
    """Commit the verified staged fingerprint on the supervisor branch only."""
    owner = supervisor(ctx)
    with project.claim(owner):
        file, state = supervisor_state(owner)
        integration.commit(file, state, sha256, subject, body)
        return state


@app.tool()
async def supervisor_clear_pending(ctx: Context) -> dict:
    """Clear a pending integration record after checking that the supervisor worktree is clean."""
    owner = supervisor(ctx)
    with project.claim(owner):
        file, state = supervisor_state(owner)
        if integration_check and not integration_check.task.done():
            raise ValueError('Stop verification before clearing the pending integration')
        integration.require_clean(Path(state['checkout']))
        state['pending'] = None
        integration.save(file, state)
        return state


@app.tool()
async def supervisor_close(ctx: Context, retain_unpromoted: bool = False) -> dict:
    """Release this chat's ownership while retaining its branch, worktree and promotion record."""
    owner = supervisor(ctx)
    with project.claim(owner):
        file, state = supervisor_state(owner)
        if state['pending'] or any(run.running or run.verifying or run.state['status'] in (
                'needs_attention', 'ready_for_review') for run in selected_runs(owner, None)):
            raise ValueError('Finish or close pending integrations and worker candidates first')
        integration.require_clean(Path(state['checkout']))
        if state['integrated'] and state.get('promoted') != state['head'] and not retain_unpromoted:
            raise ValueError('Use retain_unpromoted to release the project while keeping its unpromoted branch')
        state['closed'] = True
        integration.save(file, state)
        return state


def main():
    global PROJECT_ROOT, RUNS
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path)
    args = parser.parse_args()
    if args.project is not None:
        PROJECT_ROOT, key = git_project.identify(args.project)
        RUNS = RUNTIME / 'projects' / key / 'runs'
    app.run()


if __name__ == '__main__':
    main()
