"""Project-scoped MCP server for supervised OpenCode subagents."""
import argparse
import asyncio
import copy
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
import time
import uuid
from importlib.metadata import version, PackageNotFoundError

from ordo_mentium.host import lock, strict_key
from ordo_mentium.acp import ACPProcessExited, OpenCode, RUNTIME
from ordo_mentium.installation import SOURCE, HOME, require_active_release
from ordo_mentium.fixture import (CLICK_CHECK, CLICK_EDIT, CLICK_TEST, check_click_verifier,
                                   checkout, checkout_click, git, verify)
from ordo_mentium.fixture_script import scripted_answer
from ordo_mentium.live_gateway import (BUDGET_EXHAUSTED, LiveGateway, call_limits, catalog,
                                        endpoint_limits, generation_costs, model_settings, read_usage, write_usage,
                                        route_privacy)
from ordo_mentium.privacy import (load_project_policy, save_project_policy, merge_policy, normalize_policy,
                                  patch_policy, policy_relaxations)
from ordo_mentium.approvals import require_approval
from ordo_mentium.skills import resolve_skill_guidance
from ordo_mentium.telemetry import token_accounting, combine_token_accounting
from ordo_mentium import integration, isolation_floor, project as git_project, state_store
from ordo_mentium.recovery import (REPLAY_BLOCKED_ATTENTION, REPLAY_BLOCKED_REASON,
                                    publish_saved_agent_outcome as _publish_saved_agent_outcome)
from ordo_mentium.async_work import AsyncGate, drain_to_thread
from ordo_mentium.startup import admitted_startup, startup_gate
from ordo_mentium.provider import MODEL, ScriptedProvider, config
from ordo_mentium.verification import SUPERVISION_SECONDS, Verification, read_only_report
from ordo_mentium.reporting import (WAIT_DELTA_FIELDS, accounting_deltas, accounting_snapshot,
                                    compact_subagent, observed_status, spending_milestone)


if SOURCE:
    dependency_root = RUNTIME / 'python'
    sys.path[:0] = [str(dependency_root / name) for name in ('', 'win32', 'win32/lib', 'pywin32_system32')]
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel


app = FastMCP('Ordo Mentium', instructions=(
    'While Ordo Mentium is connected or in use, begin every user-facing assistant message with the exact first line Ordo Mentium Active. '
    'Use project_status to discover the opted-in repository. Read subagent_protocol before substantive work and after context loss. '
    'Conserve Codex usage without lowering quality. Delegate investigation, implementation, tests and review to approved Ordo Mentium subagents early. Never spawn native subagents. '
    'Own decisions, documentation, integration and independent verification. Use subagent_models to present model and route options. '
    'Confirm the first model selection with the user. Decide each subagent launch yourself within agreed limits. '
    'Use as many subagents as distinct assignments justify. Reassess as findings arrive and redirect or cancel when useful. '
    'Watch subagent spend during bounded waits. Notify near and at each $5 milestone. '
    'Use subagent_costs before adding subagents or spending on rework. Costs can settle after Stop on any route. '
    'Flag unusual spend and unresolved charges. '
    'Report the subagent total separately. Attach subagent worktrees when available. '
    'Start supervisor_start before delegating edits. Review and independently verify candidates before accepting them. '
    'Use subagent_wait_group to wait for actionable events and verification together; use subagent_review_window before extended local review. '
    'Set and adjust request, time, input byte and output token allowances yourself based on task needs, progress and spend. '
    'Use subagent_extend as needed without asking the user to tune allowances. '
    'Pass explicitly selected portable SKILL.md files via skill_files or adapted rules via skill_guidance. '
    'Verify the staged integration independently and commit it in the supervisor worktree. '
    'Promote an exact local commit only after user approval. Remote push requires separate user instructions. '
    'Give each subagent a stable task-based name. Use it in updates through completion. Before launch or resume, announce the name, model, provider route, effort and assignment. '
    'Report its result, whether it can resume, and cancellation or termination reasons when known. '
    'Use subagent_list after reconnecting.'))
RUNS = RUNTIME / 'runs'
PROJECT_ROOT = None
PROJECT_KEY = None  # canonical project.identify(root)[1]; set once in main, not per-request


def approval_project_id():
    """Canonical approval binding ID, identical across linked worktrees of a project.

    Uses the key captured at startup (no repeated git on the hot path); falls
    back to the root path only when no key was captured (e.g. unit tests).
    """
    return PROJECT_KEY if PROJECT_KEY else str(PROJECT_ROOT)
active = {}
integration_check = None
reconciliation_tasks = {}
reconciliation_attempts = {}
RECONCILIATION_INTERVAL = 10
RECONCILIATION_BATCH_SIZE = 8
WAIT_SECONDS = 120
DEFAULT_WAIT_SECONDS = 20
REVIEW_SECONDS = 600
group_observations = {}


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


def frozen_guidance(directory):
    """Read a run's frozen skill guidance, honouring the pre-rename filename.

    New runs freeze ``subagent-guidance.md``; v1.2.7 runs froze the same text
    as ``worker-guidance.md``, so resume falls back to that name only when
    the new file is absent. Any other failure (an unreadable or undecodable
    file, or a symlink at either name) propagates instead of silently
    falling back or following the link.
    """
    def read(name):
        path = Path(directory) / name
        if path.is_symlink():
            raise ValueError(f'Frozen guidance {name} must be a regular file, not a symlink')
        return path.read_text(encoding='utf-8')

    try:
        return read('subagent-guidance.md')
    except FileNotFoundError as error:
        try:
            return read('worker-guidance.md')
        except FileNotFoundError:
            raise error


def lock_file(path):
    stream = path.open('a+b')
    try:
        lock(stream)
    except OSError:
        stream.close()
        raise ValueError('Another Ordo Mentium process owns the running pilot') from None
    return stream


def supervisor(ctx):
    meta = ctx.request_context.meta
    fields = (meta.model_extra or {}) if meta else {}
    thread = fields.get('threadId')
    owner = thread if isinstance(thread, str) and thread else None
    if owner and project.owner == owner:
        renew_supervision(owner)
    return owner


def renew_supervision(owner, seconds=SUPERVISION_SECONDS):
    """Renew only live, unexpired work belonging to this supervisor."""
    now = time.monotonic()
    until = now + seconds
    for run in active.values():
        if run.state.get('supervisor') != owner:
            continue
        if run.running and run.state.get('reason') is None and run.lease_until >= now:
            run.lease_until = max(run.lease_until, until)
        job = run.verification_job
        if job and run.verifying and job.reason is None and job.lease_until >= now:
            job.lease_until = max(job.lease_until, until)
    job = integration_check
    if project.owner == owner and job and not job.task.done() and job.reason is None and job.lease_until >= now:
        job.lease_until = max(job.lease_until, until)


class Project:
    """Share this repository's lock among subagents owned by one supervising chat."""

    def __init__(self):
        self.stream = None
        self.owner = None
        self.claims = 0

    def acquire(self, owner):
        if (RUNS / 'transfer-journal.json').is_file():
            raise ValueError('A recovery transfer/restart journal is present; resume it with '
                             'ordo-mentium recover before any MCP ownership write')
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
dispatch_gate = AsyncGate()


def _run_snapshot(run):
    """A thread-owned copy of a run so subagent threads never mutate live state."""
    snapshot = copy.copy(run)
    snapshot.state = copy.deepcopy(run.state)
    return snapshot


async def _candidate_async(run, changed_out=None):
    """Compute a candidate fingerprint in a thread under the dispatch gate."""
    async with dispatch_gate:
        snapshot = _run_snapshot(run)
        snapshot._review_paths = changed_out
        return await drain_to_thread(snapshot.candidate)


async def _subagent_fingerprint(run):
    return (await _candidate_async(run))[1]


def validated_isolated_resources(value):
    """Normalize an optional isolated-resource mapping, rejecting non-object values."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('Isolated resources must be an object of resource limits')
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError('Isolated resource names must be non-empty strings')
        try:
            json.dumps(item)
        except (TypeError, ValueError):
            raise ValueError('Isolated resource values must be JSON values') from None
        result[key] = item
    return result or None


def normalized_isolated_resources(value):
    """Normalize resource limits through the isolation backend (its defaults/coercions apply)."""
    from ordo_mentium.isolation import normalize_resources
    return normalize_resources(validated_isolated_resources(value))


def make_isolated_workspace(directory, image, resources=None, legacy_naming=False):
    """Build an isolated workspace through the authoritative backend API.

    The legacy selection exists only for a precise persisted v1.2.7 run (see
    ``Run.isolated_workspace``); fresh runs keep the exact current call.
    """
    from ordo_mentium.isolation import IsolatedWorkspace
    if legacy_naming:
        return IsolatedWorkspace(directory, image, resources=resources,
                                 legacy_naming=legacy_naming)
    return IsolatedWorkspace(directory, image, resources=resources)


def make_isolated_agent(workspace, profile, broker_url, broker_token, on_update, request_bytes=None):
    """Start an isolated agent, always forwarding the effective request-byte allowance."""
    return workspace.agent(profile, broker_url, broker_token, on_update, request_bytes=request_bytes)


class Run:
    def __init__(self, subagent_id, directory, state):
        self.directory = directory
        self.cwd = Path(state['checkout']) if 'checkout' in state else directory / 'worktree'
        self.state = state
        self.task = None
        self.subagent = None
        self.gateway = None
        self.lease_until = time.monotonic() + SUPERVISION_SECONDS
        self.subagent_id = subagent_id
        self.verification_job = None
        self.fixture_verifying = False
        self.deadline = None
        self._export_task = None
        self._agent_status = None
        self._agent_final = None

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

    @property
    def isolated(self):
        return self.state.get('execution') == 'isolated'

    def isolated_workspace(self):
        image = self.state.get('image')
        if image is None:
            try:
                from ordo_mentium.isolation import IMAGE
                image = IMAGE
            except Exception:
                image = 'ordo-mentium-isolated:2.4.5-verifier1'
        # Old saved runs have no isolated_resources entry; .get() yields the
        # backend default (None) for those.
        # A persisted v1.2.7 checkout sits under worker-<run_id>/ whereas a
        # fresh checkout sits under subagent-<run_id>/.  Only that exact
        # parent for this run selects the previous worker-bridge names (same
        # identity hash, same close() gates); every other run is untouched.
        if self.cwd.parent.name == f'worker-{self.subagent_id}':
            return make_isolated_workspace(self.directory, image,
                                           self.state.get('isolated_resources'),
                                           legacy_naming=True)
        return make_isolated_workspace(self.directory, image,
                                       self.state.get('isolated_resources'))

    def discard_unexported_changes(self, reason=None):
        """Record an explicit discard of unexported guest changes; the guest is gone for good."""
        if self.state.get('discarded_unexported'):
            return self.state.get('discard_evidence') or {}
        now = time.time()
        export_error = self.state.get('export_error')
        evidence = {'export_error': export_error,
                    'export_pending_at_discard': bool(self.state.get('export_pending')),
                    'status_at_discard': self.state.get('status'),
                    'discarded_at': now}
        self.state['discarded_unexported'] = True
        self.state['discard_evidence'] = evidence
        self.state['discarded_at'] = now
        self.state['discard_reason'] = reason or (
            'Unexported isolated changes discarded'
            + (f': {export_error}' if export_error else ''))
        self.state['export_pending'] = False
        self.save()
        return evidence

    def _finish_with_agent_outcome(self):
        """Publish the completed prompt's outcome; False when no prompt completed yet."""
        status = getattr(self, '_agent_status', None)
        if status is None:
            return False
        final = getattr(self, '_agent_final', None)
        self.state.update(status=status, progress=None,
                          reason=None if status == 'ready_for_review'
                          else (final or self.state.get('reason')))
        self.state.pop('agent_outcome', None)
        self._apply_replay_blocked()
        return True

    def _replay_blocked(self):
        return self.project_run and (
            getattr(self.gateway, 'replay_blocked', False) is True
            or self.state.get('replay_blocked') is True)

    def _apply_replay_blocked(self):
        if self._replay_blocked() and self.state.get('status') != 'cancelled':
            self.state['replay_blocked'] = True
            self.state.update(status='needs_attention', reason=REPLAY_BLOCKED_REASON,
                              attention=REPLAY_BLOCKED_ATTENTION)

    def save(self, durable=True):
        # Atomic validated write; durable=False is for hot intermediate progress.
        state_store.save(self.directory / 'status.json', self.state, 'subagent', durable=durable)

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
                self.state['subagent_test'] = {'exit_code': metadata['exit'], 'output': '\n'.join(chunks)[-4000:]}

    async def execute(self, instruction):
        try:
            if self.state.get('reason') is not None:
                raise asyncio.CancelledError
            async with asyncio.timeout_at(self.prompt_started + self.state.get('timeout_seconds', 160)) as deadline:
                self.deadline = deadline
                await self.prompt(instruction)
        except asyncio.CancelledError:
            # A prompt that already completed keeps its outcome even if the
            # export that followed it was interrupted; execute() only loses
            # prompts that were still running when cancellation arrived.
            if not self._finish_with_agent_outcome():
                self.state.update(status='cancelled', reason=self.state.get('reason') or 'Supervisor cancelled')
            raise
        except TimeoutError:
            if not self._finish_with_agent_outcome():
                self.state.update(status='failed', reason='Subagent deadline exceeded')
        except Exception as error:
            reason = str(error)
            if self._finish_with_agent_outcome():
                pass
            elif self.state.get('request_exhausted') or self.state.get('request_size_error'):
                self.state.update(status='needs_attention', reason=self.state.get('request_size_error') or BUDGET_EXHAUSTED,
                                  attention='Adjust the allowance or review partial work.')
            elif self.state['backend'] == 'live' and BUDGET_EXHAUSTED in reason:
                self.state.update(status='needs_attention', reason=BUDGET_EXHAUSTED,
                                  attention='Resume the saved subagent with a fresh pilot broker')
            else:
                self.state.update(status='failed', reason=(self.state.get('provider_error') or reason)[:600])
        finally:
            self.deadline = None
            self.subagent = None
            self._apply_replay_blocked()
            # Active cancellation (normal Stop) of a project prompt: billing
            # still unresolved and no known refusal was copied from the
            # gateway means the in-flight outcome is unknown; block replay
            # until it settles. Settled/no-send billing stays plain cancelled.
            if (self.project_run and self.state.get('status') == 'cancelled'
                    and not self.state.get('provider_error')
                    and subagent_accounting(self, include_tokens=False)['unresolved_charges']):
                self.state['replay_blocked'] = True
            self.state['finished_at'] = time.time()
            self.state['attempts'][-1].update(finished_at=self.state['finished_at'], status=self.state['status'])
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
                self.state['provider_http_status'] = getattr(gateway, 'provider_http_status', None)
                if getattr(gateway, 'replay_blocked', False) is True:
                    self.state['replay_blocked'] = True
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
            endpoint = state_store.load(address, 'gateway')
            if endpoint is None:
                raise ValueError('The local OpenRouter pilot broker is offline')
            if not endpoint['url'].startswith('http://127.0.0.1:'):
                raise ValueError('Live pilot requires the local broker')
            settings = {field: endpoint[field] for field in ('model', 'route', 'effort')}
            if self.state.get('session'):
                previous = self.state.get('settings', {'model': MODEL, 'route': 'meta', 'effort': 'max'})
                if previous != settings:
                    raise ValueError('Resume with the subagent’s original model, route and reasoning effort')
            self.state['settings'] = settings
            limits = {'edit_path': CLICK_EDIT, 'test_command': CLICK_TEST} if self.click_trial else {}
            config(profile, endpoint['url'], endpoint['token'], live_model=settings['model'], **limits)
            await self.supervise(profile, instruction, 'openrouter/' + settings['model'])
        else:
            reply = scripted_answer(len(self.state['usage']), cancellation_probe=self.state['backend'] == 'stop_probe')
            with ScriptedProvider(reply) as fake:
                config(profile, fake.url, 'fake', stop_probe=self.state['backend'] == 'stop_probe')
                await self.supervise(profile, instruction, 'pilot/' + MODEL)

    def _settled_snapshot(self):
        """Only stable, fully priced request IDs can authorize a setup retry."""
        gateway = self.gateway
        if gateway is None or getattr(gateway, 'replay_blocked', False) is True or any(
                self.state.get(field) for field in
                ('request_exhausted', 'request_size_error', 'provider_error')):
            return None
        try:
            with gateway.lock:
                requests = gateway.requests
                records = gateway.records
                if (gateway.exhausted or gateway.size_error or gateway.provider_error
                        or type(requests) is not int or not isinstance(records, dict)
                        or requests != len(records)):
                    return None
                charges = {}
                for generation, row in records.items():
                    cost = row['usage']['cost']
                    if (not isinstance(generation, str) or not generation
                            or generation != row['generation'] or type(cost) not in (int, float)
                            or cost < 0 or not math.isfinite(cost)):
                        return None
                    charges[generation] = cost
                return charges, self.state['settings'].copy()
        except (AttributeError, KeyError, TypeError, OverflowError):
            return None

    def _deadline_passed(self):
        # self.deadline is the asyncio.Timeout armed by execute(), or None.
        return (self.deadline is not None
                and self.deadline.when() <= asyncio.get_running_loop().time())

    def _lease_or_deadline_passed(self):
        return time.monotonic() > self.lease_until or self._deadline_passed()

    def _settings_match_expected(self, expected):
        settings = self.state.get('settings')
        return (isinstance(expected, str) and bool(expected) and isinstance(settings, dict)
                and all(isinstance(settings.get(field), str) and settings.get(field)
                        for field in ('model', 'route', 'effort'))
                and expected == 'openrouter/' + settings['model'])

    def _mismatch_proof_stable(self, baseline, requested_session, expected):
        """Baseline still settled/stable, same session/settings, not expired/cancelled."""
        return (baseline is not None and self.state.get('session') == requested_session
                and not self.state.get('reason')
                and self._settings_match_expected(expected)
                and not self._lease_or_deadline_passed()
                and self._settled_snapshot() == baseline)

    def _save_model_state(self):
        try:
            self.save()
        except Exception:
            pass

    def _model_mismatch_retryable(self, selected, expected, requested_session, baseline):
        """One retry for a big-pickle mismatch on a fresh or resumed live project session.

        Prior settled accounting/data from an earlier prompt does not block
        the retry; the baseline snapshot comparison does the proof.
        """
        if selected != 'opencode/big-pickle':
            return False
        if not isinstance(expected, str) or not expected or expected == selected:
            return False
        if not self.project_run or self.state.get('backend') != 'live':
            return False
        if baseline is None:
            return False
        return self._mismatch_proof_stable(baseline, requested_session, expected)

    def _crash_retryable(self, requested_session, baseline, expected):
        """One pre-prompt retry after a proven ACP process exit, under the
        same settled-accounting/settings/session/deadline/lease proof as
        the model-mismatch retry. Fail closed without a baseline.
        """
        if not self.project_run or self.state.get('backend') != 'live' or baseline is None:
            return False
        return self._mismatch_proof_stable(baseline, requested_session, expected)

    async def supervise(self, profile, instruction, expected):
        session_factory = None
        request_bytes = None

        async def initialize_isolated():
            nonlocal session_factory, request_bytes
            if not self.isolated:
                return
            workspace = self.isolated_workspace()
            if not self.state.get('isolation_initialized'):
                await workspace.initialize(self.cwd)
                self.state['isolation_initialized'] = True
                self.save()
            self.state['export_pending'] = True
            self.state.pop('export_error', None)
            self.save()
            gateway_limits = getattr(self.gateway, 'limits', None) if self.gateway is not None else None
            if isinstance(gateway_limits, dict):
                request_bytes = gateway_limits.get('request_bytes')
            if request_bytes is None:
                request_bytes = (self.state.get('limits') or {}).get('request_bytes')
            session_factory = workspace

        def make_session():
            if self.isolated:
                return make_isolated_agent(session_factory, profile, self.gateway.url, self.gateway.token,
                                           self.update, request_bytes=request_bytes)
            return OpenCode(profile, self.cwd, self.update)

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def validated_session():
            """Yield a subagent whose reported model matches; stop it on exit.

            At most two processes are opened, both with the exact saved
            session (None for a fresh subagent), and the subagent is yielded
            once, after validation and (on a retry) a post-open proof
            recheck. No prompt is sent by this context manager.
            """
            class _RetrySignal(Exception):
                pass

            requested_session = self.state.get('session')
            baseline = (self._settled_snapshot()
                        if self.project_run and self.state.get('backend') == 'live' else None)
            retry_kind = None
            first_selected = None

            def fail_retry():
                """Record the one retry as failed, under its own kind only.

                A crash retry never manufactures a model mismatch; a model
                retry records both its recovery outcome and the mismatch.
                No-op on the first attempt (retry_kind is None).
                """
                if retry_kind == 'crash':
                    self.state['crash_recovery'] = {'count': 1, 'outcome': 'failed'}
                elif retry_kind == 'model':
                    self.state['model_recovery'] = {'count': 1, 'outcome': 'failed'}
                    self.state['model_mismatch'] = True
                else:
                    return
                self._save_model_state()

            for attempt in range(2):
                async with make_session() as subagent:
                    self.subagent = subagent
                    try:
                        try:
                            options = await asyncio.wait_for(subagent.open(requested_session), 20)
                        except ACPProcessExited:
                            # Proven process exit before any prompt was sent:
                            # one retry, only under the same proof as a
                            # model-mismatch retry. Cancellation, timeouts,
                            # ACP/auth errors and malformed data take the
                            # generic branch below and are never retried.
                            if attempt == 0 and self._crash_retryable(
                                    requested_session, baseline, expected):
                                retry_kind = 'crash'
                                self.state['crash_recovery'] = {'count': 1, 'outcome': 'retrying'}
                                self._save_model_state()
                                raise _RetrySignal
                            fail_retry()
                            raise
                        except BaseException:
                            fail_retry()
                            raise
                        entries = options.get('configOptions') if isinstance(options, dict) else None
                        models = [item.get('currentValue') for item in entries
                                  if isinstance(item, dict) and item.get('id') == 'model'
                                  ] if isinstance(entries, list) else []
                        selected = models[0] if len(models) == 1 else None
                        if not isinstance(selected, str) or not selected:
                            self.state['model_mismatch'] = True
                            fail_retry()
                            self._save_model_state()
                            raise ValueError('OpenCode did not report a selected model')
                        if selected != expected:
                            if attempt == 0:
                                first_selected = selected
                            if attempt == 0 and self._model_mismatch_retryable(
                                    selected, expected, requested_session, baseline):
                                retry_kind = 'model'
                                self.state['model_recovery'] = {'count': 1, 'outcome': 'retrying'}
                                self.state['model_mismatch'] = False
                                self.save()
                            else:
                                self.state['model_mismatch'] = True
                                fail_retry()
                                self._save_model_state()
                                raise ValueError(f'OpenCode selected {selected} instead of {expected}')
                        else:
                            if requested_session is not None and (
                                    subagent.session != requested_session
                                    or options.get('sessionId', requested_session) != requested_session):
                                self.state['model_mismatch'] = True
                                fail_retry()
                                self._save_model_state()
                                raise ValueError('OpenCode resumed a different session')
                            if retry_kind is not None:
                                if self._lease_or_deadline_passed():
                                    self.state['reason'] = self.state.get('reason') or 'Supervisor lease expired'
                                    fail_retry()
                                    raise asyncio.CancelledError
                                if not self._mismatch_proof_stable(baseline, requested_session, expected):
                                    fail_retry()
                                    if retry_kind == 'crash':
                                        raise ACPProcessExited(
                                            'OpenCode ACP process exited before prompt')
                                    raise ValueError(
                                        f'OpenCode selected {first_selected} instead of {expected}')
                                if retry_kind == 'crash':
                                    self.state['crash_recovery'] = {'count': 1, 'outcome': 'recovered'}
                                else:
                                    self.state['model_recovery'] = {'count': 1, 'outcome': 'recovered'}
                            self.state['model_mismatch'] = False
                            yield subagent
                            return
                    except _RetrySignal:
                        pass
                    finally:
                        self.subagent = None
                # The mismatched/crashed process has exited; re-prove before a second open.
                if retry_kind is None:
                    break
                if retry_kind == 'crash':
                    if not self._crash_retryable(requested_session, baseline, expected):
                        fail_retry()
                        raise ACPProcessExited('OpenCode ACP process exited before prompt')
                elif not self._mismatch_proof_stable(baseline, requested_session, expected):
                    fail_retry()
                    raise ValueError(f'OpenCode selected {first_selected} instead of {expected}')

        async with admitted_startup(startup_gate(), initialize_isolated, validated_session) as subagent:
            self.state['session'] = subagent.session
            self.save()
            pending = asyncio.create_task(subagent.prompt(instruction))
            result = None
            crash_status = None
            try:
                while not pending.done():
                    if time.monotonic() > self.lease_until:
                        self.state['reason'] = self.state.get('reason') or 'Supervisor lease expired'
                        raise asyncio.CancelledError
                    await asyncio.wait({pending}, timeout=0.5)
                result = pending.result()
            except ACPProcessExited:
                # The prompt was already dispatched: commands may have run
                # and charges may be unsettled or settled. Never replay the
                # prompt here; fall through so isolated partial work is
                # exported below, then surface an actionable outcome. Only
                # a saved session can be continued via subagent_message.
                self.state['crash_recovery'] = {'count': 1, 'outcome': 'post_dispatch_exit',
                                                'replayed': False}
                reason = ('OpenCode process exited during the prompt; partial work was '
                          'preserved and the prompt was not replayed.')
                if self.state.get('session'):
                    self.state.update(reason=reason,
                                      attention='Review the partial work, then continue the saved '
                                                'subagent with subagent_message.')
                    crash_status = 'needs_attention'
                else:
                    self.state.update(reason=reason, attention=None)
                    crash_status = 'failed'
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
            if crash_status is not None:
                status = crash_status
                final = None
            else:
                final = result.get('stopReason')
                if final == 'cancelled':
                    status = 'cancelled'
                elif self.state['attention']:
                    status = 'needs_attention'
                elif final == 'end_turn' and self.state['backend'] == 'fake' and self.state['subagent_test'] is None:
                    raise ValueError('The scripted subagent returned without test evidence')
                elif final == 'end_turn':
                    status = 'ready_for_review'
                else:
                    status = 'failed'
                self.state['usage'].append(result.get('usage'))
        # Hold the agent outcome internally (and as saved evidence) while the
        # export runs: the externally observed status stays 'running' until
        # this prompt task is done, so waiters never see a reviewable status
        # that subagent_result would reject as still running. The outcome is
        # published only after the export settles; export_pending stays set
        # until an export succeeds, keeping the candidate blocked meanwhile.
        self._agent_status = status
        self._agent_final = final
        self.state['agent_outcome'] = status
        # Durable while status stays 'running': a hard kill during export must
        # reload this completed outcome, not fall back to cancelled.
        self.save()
        if self.isolated:
            try:
                await self.export_isolated()
            except asyncio.CancelledError:
                if self.state.get('export_pending') and not self.state.get('export_error'):
                    self.state['export_error'] = 'Isolated export interrupted'
                    self.save()
                raise
            except Exception as error:
                self.state['export_pending'] = True
                self.state['export_error'] = str(error)[:600]
                self.save()
        self._finish_with_agent_outcome()
        self.save()

    async def _run_sync_mirror(self, sync_mirror, snapshot, modes):
        """Run the blocking mirror sync in a subagent thread.

        A cancellation of the awaiting task must not abandon the thread: the
        shielded wait keeps waiting until the write finishes, then re-raises
        the cancellation. Callers (release/close) therefore never proceed
        while a mirror write is still running.
        """
        task = asyncio.ensure_future(asyncio.to_thread(sync_mirror, snapshot, self.cwd, modes))
        cancelled = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancelled = error
                continue
        if cancelled is not None:
            raise cancelled
        return task.result()

    async def _export_isolated_once(self):
        from ordo_mentium.isolation import sync_mirror
        from tempfile import TemporaryDirectory
        try:
            with TemporaryDirectory(dir=self.directory) as temporary:
                snapshot = Path(temporary) / 'candidate'
                modes = await self.isolated_workspace().export(snapshot)
                await self._run_sync_mirror(sync_mirror, snapshot, modes)
        except asyncio.CancelledError:
            if self.state.get('export_pending') and not self.state.get('export_error'):
                self.state['export_error'] = 'Isolated export interrupted'
                self.save()
            raise
        except Exception as error:
            # Keep the guest authoritative and the candidate unreviewable:
            # export_pending stays set with the failure recorded as evidence.
            self.state['export_pending'] = True
            self.state['export_error'] = (str(error) or type(error).__name__)[:600]
            self.save()
            return False
        self.state['export_pending'] = False
        self.state.pop('export_error', None)
        self.save()
        return True

    async def export_isolated(self):
        """Export (or re-export) the guest candidate; False means still pending/discarded."""
        if self.state.get('discarded_unexported'):
            return False
        if not self.state.get('export_pending'):
            return True
        task = getattr(self, '_export_task', None)
        if task is None or task.done():
            task = asyncio.create_task(self._export_isolated_once())
            self._export_task = task
        cancelled = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                # Wait for the in-flight export to settle before propagating,
                # so no caller releases the environment mid-write.
                cancelled = error
                continue
            except Exception:
                break
        if task.done() and getattr(self, '_export_task', None) is task:
            self._export_task = None
        if cancelled is not None:
            raise cancelled
        if task.cancelled():
            return False
        error = task.exception()
        if error is not None:
            self.state['export_pending'] = True
            self.state['export_error'] = (str(error) or type(error).__name__)[:600]
            self.save()
            return False
        return bool(task.result())

    def launch(self, instruction, owner):
        if self.running or self.verifying:
            raise ValueError('Wait for this subagent or its verification to finish')
        if self.state.get('discarded_unexported'):
            raise ValueError('The unexported isolated changes were discarded; start a new subagent')
        if self.state.get('environment_released'):
            raise ValueError('The isolated environment was released; start a new subagent')
        if (self.state.get('replay_blocked') is True
                and subagent_accounting(self, include_tokens=False)['unresolved_charges']):
            raise ValueError('Replay blocked: unresolved charges remain; '
                             'wait for billing to settle before resuming.')
        self._agent_status = None
        self._agent_final = None
        project.acquire(owner)
        self.lease_until = time.monotonic() + SUPERVISION_SECONDS
        self.prompt_started = asyncio.get_running_loop().time()
        try:
            self.state['dispatched_at'] = time.time()
            self.state.setdefault('attempts', []).append({'dispatched_at': self.state['dispatched_at']})
            self.state.pop('finished_at', None)
            # The one-retry allowance is per launch, not permanent across launches.
            self.state.pop('model_recovery', None)
            self.state.pop('provider_http_status', None)
            self.state.pop('model_mismatch', None)
            self.state.pop('crash_recovery', None)
            self.state.pop('replay_blocked', None)
            # A saved outcome belongs to the previous prompt; never let it
            # survive into this prompt's persisted 'running' record.
            self.state.pop('agent_outcome', None)
            self.state.update(status='running', summary='', verification=None, reason=None, attention=None,
                              progress=None, subagent_test=None, request_exhausted=False,
                              request_size_error=None, provider_error=None)
            self.save()
            self.task = asyncio.create_task(self.execute(instruction))
            self.task.add_done_callback(lambda _: project.release())
        except BaseException:
            project.release()
            raise

    def candidate(self):
        if self.state.get('discarded_unexported'):
            raise ValueError('The unexported isolated candidate was discarded and cannot be reviewed')
        if self.isolated and self.state.get('export_pending'):
            raise ValueError('Recover and export the isolated candidate before review')
        base = self.state['base']
        if self.project_run:
            from ordo_mentium.python_checks import verifier_config
            verifier = verifier_config(self.cwd, self.state['checks'],
                                       execution='isolated' if self.isolated else 'native',
                                       image=self.state.get('image') if self.isolated else None)
            return git_project.candidate(self.cwd, base, self.state['edit_paths'],
                                         self.state['checks'], self.directory / 'candidate.index',
                                         verifier=verifier,
                                         changed_out=getattr(self, '_review_paths', None))
        if git(self.cwd, 'rev-parse', 'HEAD') != base:
            raise ValueError('Subagent base revision changed')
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
            raise ValueError('Subagent produced out-of-scope files: ' + ', '.join(invalid))
        patch = git(self.cwd, 'diff', '--binary', '--no-ext-diff', '--no-textconv', base, '--')
        source = self.cwd / edit_path
        if source.is_symlink() or not source.is_file():
            raise ValueError('Subagent candidate must be a regular source file')
        contents = source.read_bytes()
        if self.click_trial:
            digest = hashlib.sha256(b'\0'.join((base.encode(), contents, patch.encode(), verifier))).hexdigest()
        else:
            digest = hashlib.sha256(contents).hexdigest()
        return patch, digest


def get(subagent_id, owner):
    if not isinstance(subagent_id, str) or len(subagent_id) != 32 or uuid.UUID(subagent_id).hex != subagent_id:
        raise ValueError('Invalid subagent handle')
    cached = active.get(subagent_id)
    if cached is None or not (cached.running or cached.verifying):
        directory = RUNS / subagent_id
        if not (directory / 'status.json').is_file():
            raise ValueError('No subagent with that handle in this project')
        state = state_store.load(directory / 'status.json', 'subagent')
        if state.get('supervisor') not in (None, owner):
            raise ValueError('This subagent belongs to another supervising chat')
        run = Run(subagent_id, directory, state)
        if state['status'] == 'running':
            # Holding the project lock proves the former ordo released its job handles.
            # A valid saved agent_outcome means the prompt completed and only
            # the export was cut off: publish that outcome (export_pending is
            # preserved untouched) instead of cancelling completed work. A
            # hard kill after dispatch with no saved outcome leaves the
            # outcome unknown: recover as plain cancelled.
            if _publish_saved_agent_outcome(run.state) is None:
                run.state.pop('agent_outcome', None)
                run.state.update(status='cancelled', progress=None,
                                 reason='Previous Ordo Mentium process exited. Partial work was preserved.')
            # The replay guard applies to completed prompts too: persist
            # replay_blocked while billing is unresolved so launch cannot
            # re-send, converting a non-cancelled outcome to needs_attention
            # exactly as in-memory completion does; cancelled stays cancelled.
            if (run.project_run
                    and subagent_accounting(run, include_tokens=False)['unresolved_charges']):
                run.state['replay_blocked'] = True
                run._apply_replay_blocked()
            run.save()
        if (state.get('verification') or {}).get('status') == 'running':
            state['verification'].update(status='cancelled', passed=False, reason='Previous Ordo Mentium process exited')
            run.save()
        active[subagent_id] = run
    elif cached.state.get('supervisor') not in (None, owner):
        raise ValueError('This subagent belongs to another supervising chat')
    return active[subagent_id]


def subagent_accounting(run, include_tokens=True):
    ledger = run.directory / 'usage.json'
    if run.gateway is not None:
        with run.gateway.lock:
            rows = list(run.gateway.records.values())
            requested = run.gateway.requests
    else:
        requested = state_store.load_counter(run.directory / 'request-count.txt')
        rows = read_usage(ledger).values()
    with_usage = sum(bool(row['usage']) and row.get('cost_source') != 'generation' for row in rows)
    charges = {row['generation']: row['usage'].get('cost') for row in rows}
    cost = sum((Decimal(str(value)) for value in charges.values() if value is not None), Decimal(0))
    no_id = max(0, requested - len(charges))
    missing_cost = sum(value is None for value in charges.values())
    result = {'requests': requested, 'generations_with_usage': with_usage,
            'requests_without_usage': max(0, requested - with_usage),
            'requests_without_generation_id': no_id, 'unresolved_charges': no_id + missing_cost,
            'reported_cost_usd': float(cost),
            'missing_cost': missing_cost,
            'ledger': str(ledger) if charges else None}
    if include_tokens:
        result['tokens'] = token_accounting(rows, requested)
    return result


def reconcile_subagent_costs(owner, runs):
    task = reconciliation_tasks.get(owner)
    if task is not None and not task.done():
        return
    ledgers = {}
    for run in runs:
        if run.running:
            continue
        ledger = run.directory / 'usage.json'
        for generation, row in read_usage(ledger).items():
            # Never disclose reserved-prefix foreign request IDs to OpenRouter.
            if str(row.get('route') or '').startswith('opencode-'):
                continue
            if row['usage'].get('cost') is None:
                ledgers[generation] = (run.subagent_id, ledger, row.get('key_fingerprint'))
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
                    subagent_id, ledger, _ = ledgers[generation]
                    run = active.get(subagent_id)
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
            print(f'Subagent cost reconciliation deferred ({type(error).__name__})', file=sys.stderr)
        finally:
            reconciliation_tasks.pop(owner, None)

    reconciliation_tasks[owner] = asyncio.create_task(reconcile())


def public(run):
    result = {'subagent_id': run.subagent_id, **{key: value for key, value in run.state.items()
                                            if key not in ('session', 'supervisor', 'assignment')}}
    result['status'] = observed_status(run)
    # Subagent-generated text (summary, reasons, verification logs, patches) is
    # untrusted data: label it without changing the established field shapes.
    result['untrusted'] = True
    result['trust'] = 'untrusted_subagent_output'
    if run.project_run:
        if 'privacy' in result.get('settings', {}):
            result['settings'] = {**result['settings'], 'privacy': {
                key: value for key, value in result['settings']['privacy'].items()
                if key != 'strict_key_fingerprint'}}
        result['accounting'] = subagent_accounting(run)
        if run.verification_job and run.verifying:
            job = run.verification_job
            result['verification'] = {**job.result, 'sha256': job.result['fingerprint']}
    return result


def claim_project_work(owner, *, scope_states=None):
    """Keep a project with one supervisor through review, even between subagent prompts.

    Returns the supervisor state loaded here (or None). When ``scope_states``
    is a list, snapshots of the subagent states already read by this claim are
    appended to it, so dispatch-scope warnings reuse this scan instead of
    reading every subagent record a second time.
    """
    supervisor_state = integration.load(RUNS / 'supervisor.json')
    # Only an open supervisor session defines the current ownership generation.
    # A missing/closed supervisor has no current generation to compare against,
    # so historical subagents from earlier sessions cannot poison this claim.
    open_supervisor = supervisor_state if supervisor_state and not supervisor_state.get('closed') else None
    if open_supervisor and open_supervisor.get('owner') != owner:
        raise ValueError('Another supervising chat has unfinished work in this repository')
    current_generation = open_supervisor.get('ownership_generation') if open_supervisor else None
    for file in sorted(RUNS.glob('*/status.json')):
        # Fail closed with the path identified: ownership/accounting must be
        # known before any unsafe write; damaged records are never skipped.
        state = state_store.load(file, 'subagent')
        unfinished = state['status'] in ('running', 'needs_attention', 'ready_for_review')
        live_run = active.get(file.parent.name)
        if state['status'] == 'running' and (live_run is None or not live_run.running):
            # Holding the project lock proves no live ordo owns this record:
            # a persisted 'running' is interrupted, not active. Publish a
            # valid saved agent_outcome (the prompt completed; only export
            # was cut off) or cancel it explicitly -- evidence in the record
            # is preserved either way -- unless its verification is still
            # marked running, its isolated candidate is unexported, or its
            # billing is unsettled. Those checks run first and still refuse
            # takeover, leaving the record untouched for recovery/diagnosis.
            verification = state.get('verification') or {}
            if isinstance(verification, dict) and verification.get('status') == 'running':
                raise ValueError(f"Subagent {file.parent.name} has verification still marked running; "
                                 'refusing takeover of an interrupted subagent until it is resolved')
            if state.get('export_pending') and not state.get('discarded_unexported'):
                raise ValueError(f"Subagent {file.parent.name} has an unexported isolated candidate; "
                                 'refusing takeover of an interrupted subagent until it is exported')
            interrupted = Run(file.parent.name, file.parent, state)
            if subagent_accounting(interrupted, include_tokens=False)['unresolved_charges']:
                raise ValueError(f"Subagent {file.parent.name} has unsettled billing; "
                                 'refusing takeover of an interrupted subagent until charges settle')
            if _publish_saved_agent_outcome(interrupted.state) is None:
                interrupted.state.pop('agent_outcome', None)
                interrupted.state.update(status='cancelled', progress=None,
                                         reason='Previous Ordo Mentium process exited. Partial work was preserved.')
            interrupted.save()
            # Publishing may have recovered a reviewable record
            # (ready_for_review/needs_attention) from persisted 'running':
            # recompute unfinished so the ownership/generation guards below
            # still apply to it. A recovered cancelled/failed record is
            # terminal, not unfinished, and keeps the plain semantics above.
            unfinished = state['status'] in ('running', 'needs_attention', 'ready_for_review')
        if state['supervisor'] != owner and unfinished:
            raise ValueError('Another supervising chat has unfinished work in this repository')
        elif (unfinished and open_supervisor is not None and state.get('supervisor') == owner
              and current_generation is not None
              and state.get('ownership_generation') is not None
              and state['ownership_generation'] != current_generation):
            # Stale-generation rejection is limited to unfinished subagents of
            # the current open session; terminal historical subagents are
            # evidence only and must not block future sessions forever.
            raise ValueError('Stale ownership generation: this subagent was transferred to a new '
                             'supervising chat; the previous owner cannot write to it')
        if scope_states is not None:
            scope_states.append((file.parent.name, git_project.scope_candidate(state)))
    return supervisor_state


@app.tool()
async def subagent_list(ctx: Context) -> dict:
    """Find this chat's running or interrupted pilot subagents after a reconnect."""
    owner = supervisor(ctx)
    with project.claim(owner):
        subagents = []
        for status_file in sorted(RUNS.glob('*/status.json')):
            # Read-only listing stays available with a damaged record: it is
            # reported (not skipped, not silently rolled back) alongside healthy subagents.
            diagnostic = state_store.diagnose(status_file, 'subagent')
            if not diagnostic['ok']:
                subagents.append({'subagent_id': status_file.parent.name, 'status': 'damaged',
                                'error': diagnostic['error'],
                                'diagnostics': diagnostic})
                continue
            state = state_store.load(status_file, 'subagent')
            if state.get('supervisor') == owner and 'supervisor' in state:
                run = get(status_file.parent.name, owner)
                subagents.append({'subagent_id': run.subagent_id, 'status': observed_status(run),
                                'backend': run.state['backend'], 'reason': run.state['reason']})
        return {'subagents': subagents}


@app.tool()
async def subagent_costs(ctx: Context, subagent_ids: list[str] | None = None) -> dict:
    """Read OpenRouter spend and $5 milestones, and queue a background lookup for unresolved charges."""
    if PROJECT_ROOT is None:
        raise ValueError('Per-subagent costs are available for registered project subagents')
    owner = supervisor(ctx)
    all_subagents = subagent_ids is None
    with project.claim(owner):
        runs = selected_runs(owner, subagent_ids)
        subagents = []
        for run in runs:
            settings = run.state['settings']
            if 'privacy' in settings:
                settings = {**settings, 'privacy': {key: value for key, value in settings['privacy'].items()
                                                     if key != 'strict_key_fingerprint'}}
            subagents.append({'subagent_id': run.subagent_id, 'status': observed_status(run),
                            'settings': settings, **subagent_accounting(run)})
        fields = ('requests', 'generations_with_usage', 'requests_without_usage',
                  'requests_without_generation_id', 'unresolved_charges', 'missing_cost')
        total = {field: sum(row[field] for row in subagents) for field in fields}
        cost = sum((Decimal(str(row['reported_cost_usd'])) for row in subagents), Decimal(0))
        total['reported_cost_usd'] = float(cost)
        total['tokens'] = combine_token_accounting(row['tokens'] for row in subagents)
        unsettled = [run for run, row in zip(runs, subagents) if row['missing_cost'] and not run.running]
        if unsettled:
            reconcile_subagent_costs(owner, unsettled)
        return {'scope': 'chat_project' if all_subagents else 'selected_subagents',
                'total': total, 'milestone': spending_milestone(cost), 'subagents': subagents}


@app.tool()
async def project_status() -> dict:
    """Show the configured repository and build capabilities."""
    try:
        release = version('ordo-mentium')
    except PackageNotFoundError:
        release = 'source'
    return {'repository': str(PROJECT_ROOT) if PROJECT_ROOT else None, 'version': release,
            'subagent_limit': None, 'provider': 'OpenRouter', 'scope': 'project' if PROJECT_ROOT else 'pilot',
            'execution': load_execution_policy()['mode'] if PROJECT_ROOT else 'native'}


@app.tool()
async def subagent_protocol() -> str:
    """Read the installed supervision protocol, including subagent lifecycle, cost tracking, and integration."""
    return Path(__file__).with_name('protocol.md').read_text(encoding='utf-8')


def execution_relaxations(current, candidate, current_image=None):
    """Execution weakenings MCP may never make alone (see subagent_execution).

    ``current_image`` is the validated (resolved) ID of the currently
    configured image, so selecting that same image -- including via its
    default tag -- is not a change, while any different custom image is,
    even on first opt-in from native.
    """
    relaxations = []
    if current.get('mode') == 'isolated' and candidate.get('mode') != 'isolated':
        relaxations.append('downgrade from isolated to native')
    configured = current_image if current_image is not None else current.get('image')
    if candidate.get('mode') == 'isolated' and candidate.get('image') != configured:
        relaxations.append('selecting a different (custom) isolated image')
    return relaxations


@app.tool()
async def subagent_execution(ctx: Context, mode: str | None = None, image: str | None = None,
                           isolated_resources: dict | None = None, approval: dict | None = None) -> dict:
    """Inspect or configure project execution. Use isolated for untrusted code; changes require user authorization.

    Monotonic over MCP: tightening (native -> isolated with the currently
    configured image, including its default resolved ID) is allowed, but
    downgrading isolated -> native, or selecting any different custom image
    (even on first opt-in), requires a signed out-of-band approval
    (protected deployments) or the human-only local policy CLI. The stored
    image is the validated image ID, never a mutable tag.
    A model-supplied boolean is never proof of approval."""
    owner = supervisor(ctx)
    if PROJECT_ROOT is None or not owner:
        raise ValueError('Register a project first')
    with project.claim(owner):
        if mode is None:
            if image is not None or isolated_resources is not None:
                raise ValueError('Select the execution mode when changing the image or isolated resources')
            return load_execution_policy()
        if mode not in ('native', 'isolated'):
            raise ValueError('Select native or isolated execution')
        claim_project_work(owner)
        if any(run.running or run.verifying for run in selected_runs(owner, None)):
            raise ValueError('Finish or cancel active work before changing execution')
        if integration_check and not integration_check.task.done():
            raise ValueError('Finish the integration verification first')
        current = load_execution_policy()
        current_image = current['image']
        if mode == 'isolated':
            from ordo_mentium.isolation import resolve_image
            # Pin validated image IDs, not mutable tags. Resolve the current
            # image too so re-selecting it (e.g. the default tag) is recognized
            # as the same image; only a genuinely different image is a change.
            image = await asyncio.to_thread(resolve_image, image or current['image'])
            if image != current['image']:
                current_image = await asyncio.to_thread(resolve_image, current['image'])
        elif image is not None:
            raise ValueError('An image is only available for isolated execution')
        elif isolated_resources is not None:
            raise ValueError('Isolated resources are only available for isolated execution')
        policy = {'mode': mode, 'image': image or current['image']}
        if mode == 'isolated':
            raw_resources = (isolated_resources if isolated_resources is not None
                             else current.get('isolated_resources'))
            # Normalize at configuration time too (None yields backend defaults).
            policy['isolated_resources'] = normalized_isolated_resources(raw_resources)
        # Recheck across the awaits above: another (lost-MCP/restarted) writer
        # may have changed policy or started work while image resolution ran.
        if load_execution_policy() != current:
            raise ValueError('Execution policy changed during this update; retry with the current policy')
        if any(run.running or run.verifying for run in selected_runs(owner, None)):
            raise ValueError('Finish or cancel active work before changing execution')
        if integration_check and not integration_check.task.done():
            raise ValueError('Finish the integration verification first')
        relaxations = execution_relaxations(current, policy, current_image=current_image)
        if relaxations:
            # Raises unless a valid Ed25519 approval binds this exact change;
            # ordinary local mode has no pinned key, so this always refuses.
            try:
                require_approval(approval_project_id(), 'execution', current, policy, approval,
                                 project_root=PROJECT_ROOT, runs_dir=RUNS)
            except ValueError as error:
                raise ValueError('Execution cannot be weakened via MCP (%s): %s'
                                 % (', '.join(relaxations), error)) from error
        integration.save(RUNS / 'execution.json', policy)
        return policy


def load_execution_policy():
    from ordo_mentium.isolation import IMAGE
    return integration.load(RUNS / 'execution.json') or {
        'mode': 'native', 'image': IMAGE}


def open_supervisor_state():
    """The current open supervisor session state (one read), or None.

    Closed/missing sessions have no floor; project policy controls them.
    Callers that already loaded this state pass it directly instead.
    """
    state = integration.load(RUNS / 'supervisor.json')
    return state if state and not state.get('closed') else None


@app.tool()
async def subagent_privacy(ctx: Context, policy: dict | None = None, approval: dict | None = None) -> dict:
    """Read or patch the project routing policy. Changes require prior user authorization.

    ``policy`` is a partial patch: omitted fields (including a strict
    confirmation and fingerprint) are preserved, an explicit ``None`` clears
    only ``allowed_routes``. Over MCP the patch may only tighten: weakening
    the mode, broadening/clearing routes, removing or newly self-setting
    ``strict_account_confirmed``, or rebinding the fingerprint requires a
    signed out-of-band approval for the exact old/new policy (protected
    deployments) or the human-only local policy CLI (ordinary local mode)."""
    owner = supervisor(ctx)
    if PROJECT_ROOT is None or not owner:
        raise ValueError('Register a project first')
    file = RUNS / 'privacy.json'
    with project.claim(owner):
        if policy is None:
            result = load_project_policy(file)
        else:
            claim_project_work(owner)
            if any(run.running or run.verifying for run in selected_runs(owner, None)):
                raise ValueError('Finish or cancel active work before changing the privacy policy')
            if integration_check and not integration_check.task.done():
                raise ValueError('Finish the integration verification first')
            if 'strict_key_fingerprint' in policy:
                raise ValueError('Credential fingerprints are assigned by Ordo Mentium')
            current = load_project_policy(file)
            candidate = patch_policy(current, policy)
            if candidate['strict_account_confirmed'] and not candidate['strict_key_fingerprint']:
                # Ordo-assigned only; a newly confirmed account is bound to
                # the locally configured credential before approval checks.
                candidate = {**candidate,
                             'strict_key_fingerprint': hashlib.sha256(strict_key().encode()).hexdigest()}
                candidate = normalize_policy(candidate)
            relaxations = policy_relaxations(current, candidate)
            if relaxations:
                try:
                    require_approval(approval_project_id(), 'privacy', current, candidate, approval,
                                     project_root=PROJECT_ROOT, runs_dir=RUNS)
                except ValueError as error:
                    raise ValueError('Privacy policy cannot be weakened via MCP (%s): %s'
                                     % (', '.join(relaxations), error)) from error
            result = save_project_policy(file, candidate)
        return {key: value for key, value in result.items() if key != 'strict_key_fingerprint'}


@app.tool()
async def subagent_models(query: str = '', model: str = '') -> dict:
    """Search OpenRouter or inspect an exact model."""
    if model.startswith('opencode/'):
        raise ValueError('Reserved opencode/ models are not available via OpenRouter')
    if model:
        model_settings(model, 'meta', 'high')
        try:
            rows = (await asyncio.to_thread(catalog, f'/models/{model}/endpoints'))['endpoints']
            rows = await asyncio.to_thread(route_privacy, model, rows, load_project_policy(RUNS / 'privacy.json'))
        except (OSError, ValueError) as error:
            raise ValueError(f'Could not load OpenRouter routes for {model}') from error
        return {'model': model, 'rates': 'USD per token', 'endpoints': [
            {key: row.get(key) for key in ('tag', 'provider_name', 'context_length', 'max_prompt_tokens',
                                          'max_completion_tokens', 'pricing',
                                          'latency_last_30m', 'throughput_last_30m', 'supported_parameters',
                                          'zdr_eligible', 'strict_zdr_eligible', 'privacy_eligible', 'privacy_reason')}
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
async def subagent_check_scope(ctx: Context, edit_paths: list[str] | None = None) -> dict:
    """Dry-run check for overlap with this chat's unfinished or accepted-but-not-integrated subagents.

    Read-only: creates and modifies no subagent, worktree or state record, and
    never reports another chat's subagents. Integrated, closed-session and
    read-only subagents are ignored. The overlap list is bounded.
    """
    if PROJECT_ROOT is None:
        raise ValueError('Register the MCP server for a repository first')
    owner = supervisor(ctx)
    if not owner:
        raise ValueError('Project subagents require a supervising Codex chat ID')
    paths = git_project.edit_scope(edit_paths or [])

    def scan():
        supervisor_record = integration.load(RUNS / 'supervisor.json')
        candidates = []
        # A closed session is history: ignore its subagents without scanning them.
        # Otherwise this explicit tool reads the current subagent records once,
        # directly (never via get(), which would cancel interrupted subagents).
        if paths and not (supervisor_record and (supervisor_record.get('closed')
                                                  or supervisor_record.get('owner') not in (None, owner))):
            for file in sorted(RUNS.glob('*/status.json')):
                state = state_store.load(file, 'subagent')
                candidates.append((file.parent.name, git_project.scope_candidate(state)))
        return supervisor_record, candidates

    # Read-only disk scan off the event loop.
    supervisor_record, candidates = await drain_to_thread(scan)
    report = git_project.scope_overlap_report(paths, candidates, owner, supervisor_record)
    return {'edit_paths': paths, 'overlap': bool(report['total_overlaps']),
            'overlaps': report['overlaps'], 'total_overlaps': report['total_overlaps'],
            'truncated': report['truncated'], 'warning': report['warning']}


@app.tool()
async def subagent_start_project(assignment: str, model: str, route: str, ctx: Context,
                               edit_paths: list[str] | None = None, checks: list[list[str]] | None = None,
                               base: str | None = None, effort: str = 'high', request_limit: int = 20,
                               timeout_seconds: int = 300, request_bytes: int | None = None,
                               output_tokens: int | None = None,
                               skill_guidance: list[SkillGuidance] | None = None,
                               skill_files: list[str] | None = None, privacy: dict | None = None,
                               execution: str | None = None,
                               isolated_resources: dict | None = None) -> dict:
    """Delegate in the opted-in repo. Include relevant portable instructions from named Codex skills; empty edit scope is read-only."""
    if PROJECT_ROOT is None:
        raise ValueError('Register the MCP server for a repository first')
    owner = supervisor(ctx)
    if not owner:
        raise ValueError('Project subagents require a supervising Codex chat ID')
    if not assignment.strip() or request_limit < 1 or timeout_seconds < 1:
        raise ValueError('Provide an assignment, a positive request allowance and a positive subagent deadline')
    paths = git_project.edit_scope(edit_paths or [])
    commands = git_project.check_commands(checks or [])
    if paths and not commands:
        raise ValueError('Editing assignments require independent verification commands')
    skills, manifest = await drain_to_thread(
        resolve_skill_guidance, skill_guidance, skill_files, PROJECT_ROOT)
    guidance = '\n\n'.join(f'## {name}\n\n{rules}' for name, rules in skills.items())
    instruction = (
        'Read the applicable AGENTS.md and assignment constraints in this isolated checkout. '
        'Honor the allowed edit paths and verification commands. '
        'Report concrete evidence, commands and results, and any unresolved issue.\n'
        f'Edit paths (empty means read-only): {json.dumps(paths)}\n'
        f'Checks: {json.dumps([git_project.command_text(argv) for argv in commands]) if paths else "supervisor only"}\n'
        + assignment)
    effective = merge_policy(load_project_policy(RUNS / 'privacy.json'), privacy)
    settings = model_settings(model, route, effort, privacy=effective)
    try:
        endpoint = await drain_to_thread(endpoint_limits, settings)
    except OSError as error:
        raise ValueError(f'Could not load endpoint limits for {model} on {route}') from error
    limits = call_limits(endpoint, effort, request_bytes, output_tokens)
    instruction = project_prompt(instruction, guidance, limits['request_bytes'])
    with project.claim(owner):
        async with dispatch_gate:
            subagent_id = uuid.uuid4().hex
            directory = RUNS / subagent_id
            destination = git_project.checkout_destination(PROJECT_ROOT, subagent_id)
            launched = False
            checkout_attempted = False
            directory_created = False
            selected_execution = None

            def intake():
                scope_states = []
                claimed_supervisor = claim_project_work(owner, scope_states=scope_states)
                if effective != merge_policy(load_project_policy(RUNS / 'privacy.json'), privacy):
                    raise ValueError('Project privacy policy changed during dispatch; retry with the current policy')
                policy = load_execution_policy()
                selected = execution or policy['mode']
                if selected not in ('native', 'isolated'):
                    raise ValueError('Select native or isolated execution')
                if policy['mode'] == 'isolated' and selected != 'isolated':
                    raise ValueError('This project requires isolated execution')
                if effective['mode'] == 'strict_zdr' and selected != 'isolated':
                    raise ValueError('Strict privacy assignments require isolated execution')
                if isolated_resources is not None and selected != 'isolated':
                    raise ValueError('Isolated resources are only available for isolated execution')
                resources = None
                if selected == 'isolated':
                    raw_resources = (isolated_resources if isolated_resources is not None
                                     else policy.get('isolated_resources'))
                    resources = normalized_isolated_resources(raw_resources)
                # Reuses the states claim_project_work already read above.
                scope_report = git_project.scope_overlap_report(
                    paths, scope_states, owner, claimed_supervisor)
                return policy, selected, resources, scope_report

            def resolve_supervisor(selected_value, image_value, base_value):
                current = integration.load(RUNS / 'supervisor.json')
                resolved = base_value
                if current and not current.get('closed'):
                    integration.recover(RUNS / 'supervisor.json', current)
                    pinned_head = current['head']
                    if integration.head(current) != pinned_head:
                        raise ValueError('Supervisor HEAD drift differs from the recorded revision. '
                                         + integration.RECOVERY_HINT)
                    if resolved is None:
                        resolved = pinned_head
                    else:
                        git_project.require_commit(PROJECT_ROOT, resolved)
                        if not integration.ancestor(PROJECT_ROOT, resolved, pinned_head):
                            raise ValueError('Subagent base is outside the supervisor history')
                isolation_floor.require(current, selected_value, image_value, 'dispatch')
                return current, resolved

            def revalidate(policy, selected_value, image_value):
                if effective != merge_policy(load_project_policy(RUNS / 'privacy.json'), privacy):
                    raise ValueError('Project privacy policy changed during dispatch; retry with the current policy')
                if load_execution_policy() != policy:
                    raise ValueError('Execution policy changed during dispatch; retry with the current policy')
                current, _ = resolve_supervisor(selected_value, image_value, None)
                return current

            def cleanup():
                if checkout_attempted:
                    try:
                        git_project.discard_checkout(
                            PROJECT_ROOT, subagent_id, destination,
                            isolated=selected_execution == 'isolated')
                    except Exception:
                        pass
                if directory_created:
                    shutil.rmtree(directory, ignore_errors=True)

            try:
                (execution_policy, selected_execution, effective_resources,
                 scope_report) = await drain_to_thread(intake)
                image = None
                if selected_execution == 'isolated':
                    from ordo_mentium.isolation import resolve_image
                    image = await drain_to_thread(resolve_image, execution_policy['image'])
                workspace, base = await drain_to_thread(
                    resolve_supervisor, selected_execution, image, base)
                directory.mkdir()
                directory_created = True
                checkout_attempted = True
                pinned, checkout_path = await drain_to_thread(
                    git_project.checkout_project, PROJECT_ROOT, subagent_id, base,
                    isolated=selected_execution == 'isolated')
                workspace = await drain_to_thread(
                    revalidate, execution_policy, selected_execution, image)
                if skills:
                    (directory / 'subagent-guidance.md').write_text(guidance, encoding='utf-8')
                initial_state = {'target': 'project', 'base': pinned, 'checkout': str(checkout_path),
                                 'edit_paths': paths, 'checks': commands, 'settings': settings, 'backend': 'live',
                                 'skills': list(skills), 'skill_manifest': manifest,
                                 'endpoint_limits': endpoint, 'limits': limits,
                                 'limit_overrides': {'request_bytes': request_bytes, 'output_tokens': output_tokens},
                                 'workspace': workspace['branch'] if workspace and not workspace.get('closed') else None,
                                 'request_limit': request_limit, 'usage': [], 'supervisor': owner,
                                 'assignment': assignment, 'timeout_seconds': timeout_seconds,
                                 'execution': selected_execution, 'image': image}
                # Native runs carry no isolated-resource setting, matching old state.
                if selected_execution == 'isolated':
                    initial_state['isolated_resources'] = effective_resources
                run = Run(subagent_id, directory, initial_state)
                active[subagent_id] = run
                run.launch(instruction, owner)
                launched = True
                result = public(run)
                # Advisory only: overlapping dispatch still succeeds exactly
                # as before, with the bounded warning attached.
                if scope_report and scope_report.get('overlaps'):
                    result['scope_warning'] = scope_report
                return result
            except BaseException:
                if not launched:
                    active.pop(subagent_id, None)
                    try:
                        await drain_to_thread(cleanup)
                    except BaseException:
                        pass
                raise


@app.tool()
async def subagent_start(assignment: str, ctx: Context, backend: str = 'fake', target: str = 'fixture') -> dict:
    """Start the log-filter fixture, or use target=click with backend=live for the public Click pilot."""
    if PROJECT_ROOT is not None:
        raise ValueError('Use subagent_start_project in a registered repository')
    if backend not in ('fake', 'live', 'stop_probe') or not assignment.strip() or len(assignment) > 8000:
        raise ValueError('Provide a bounded assignment and select fake, live, or stop_probe')
    if target not in ('fixture', 'click') or (target == 'click' and backend != 'live'):
        raise ValueError('Select the disposable fixture or the public Click trial with the live backend')
    owner = supervisor(ctx)
    with project.claim(owner):
        subagent_id = uuid.uuid4().hex
        directory = RUNS / subagent_id
        directory.mkdir()
        prepare = checkout_click if target == 'click' else checkout
        base = prepare(directory / 'worktree')
        run = Run(subagent_id, directory, {'base': base, 'backend': backend, 'target': target,
                                         'usage': [], 'supervisor': owner})
        active[subagent_id] = run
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
async def subagent_message(subagent_id: str, instruction: str, ctx: Context) -> dict:
    """Send a correction to a saved subagent session after its prior prompt ends."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        if run.state['backend'] == 'stop_probe':
            raise ValueError('Start a new probe to test interruption again')
        instruction_limit = (run.state.get('limits') or {}).get('request_bytes', 8000)
        if not run.state.get('session') or not instruction.strip() or len(instruction.encode('utf-8')) > instruction_limit:
            raise ValueError('A saved session and bounded instruction are required')
        if run.state['status'] == 'accepted':
            raise ValueError('The candidate has already been accepted')
        if run.state.get('discarded_unexported'):
            raise ValueError('The unexported isolated changes were discarded; start a new subagent')
        if run.state.get('environment_released'):
            raise ValueError('The isolated environment was released; start a new subagent')
        if run.project_run:
            current_supervisor = claim_project_work(owner)
            if load_execution_policy()['mode'] == 'isolated' and not run.isolated:
                raise ValueError('The project now requires isolation; start a new isolated subagent')
            # A stale native subagent (started before the pin existed) cannot
            # resume in a pinned open session, even under a native policy.
            # Reuses the supervisor state claim_project_work already loaded.
            isolation_floor.require(current_supervisor,
                                    'isolated' if run.isolated else 'native',
                                    run.state.get('image'), 'resuming a subagent')
            saved = normalize_policy(run.state['settings'].get('privacy'))
            if merge_policy(load_project_policy(RUNS / 'privacy.json'), saved) != saved:
                raise ValueError('The saved subagent no longer satisfies the project privacy policy')
            # An export_pending candidate does not block a correction: the
            # guest workspace is authoritative, so the subagent can fix a
            # rejected export in place and the next prompt re-exports.
            scope = 'Keep the same edit scope and verification commands.'
        else:
            command = CLICK_TEST if run.click_trial else 'python -B -m unittest -v'
            scope = f'Keep the same file scope and run {command}.'
        prompt = scope + '\n' + instruction
        if run.project_run:
            # Replay the frozen guidance for corrections until a compaction-aware
            # experiment establishes that the runtime retains it reliably.
            guidance = frozen_guidance(run.directory) if run.state.get('skills') else ''
            prompt = project_prompt(prompt, guidance, instruction_limit)
        run.launch(prompt, owner)
        return public(run)


@app.tool()
async def subagent_extend(subagent_id: str, ctx: Context, extra_requests: int = 0,
                        extra_seconds: int = 0, request_bytes: int | None = None,
                        output_tokens: int | None = None) -> dict:
    """Extend the same saved subagent. Time extends the active deadline or next prompt. Wire limits apply on its next prompt."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        if run.state.get('discarded_unexported'):
            raise ValueError('The unexported isolated changes were discarded; start a new subagent')
        if not run.project_run or run.state['status'] == 'accepted':
            raise ValueError('Only an unaccepted project subagent can be extended')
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


def selected_runs(owner, subagent_ids):
    if subagent_ids is None:
        subagent_ids = [file.parent.name for file in sorted(RUNS.glob('*/status.json'))
                      if (integration.load(file) or {}).get('supervisor') == owner]
    return [get(subagent_id, owner) for subagent_id in dict.fromkeys(subagent_ids)]


def interrupt(run, reason):
    if run.running:
        if run.state['reason'] is None:
            run.state['reason'] = reason
            run.lease_until = float('-inf')
            if run.deadline is not None:
                run.task.cancel()
    if run.verifying:
        run.verification_job.interrupt(reason)


@app.tool()
async def subagent_review_window(ctx: Context, seconds: int = 180) -> dict:
    """Grant a bounded group supervision lease while reviewing a candidate."""
    owner = supervisor(ctx)
    if not owner or not 1 <= seconds <= REVIEW_SECONDS:
        raise ValueError(f'Choose a review window from 1 to {REVIEW_SECONDS} seconds')
    with project.claim(owner):
        renew_supervision(owner, seconds)
        return {'seconds': seconds, 'running': sum(r.running for r in active.values()
                                                   if r.state.get('supervisor') == owner)}


@app.tool()
async def subagent_wait_group(ctx: Context, subagent_ids: list[str] | None = None,
                            seconds: int = DEFAULT_WAIT_SECONDS, detailed: bool = False) -> dict:
    """Wait for actionable events with a practical default below typical client timeouts.

    Routine compact rows carry small progress and per wait cost and request deltas
    alongside cumulative accounting. An explicit wait may run up to 120 seconds
    within the existing bound. Detailed state is optional on demand.
    """
    owner = supervisor(ctx)
    with project.claim(owner):
        runs = selected_runs(owner, None)
        selected = runs if subagent_ids is None else selected_runs(owner, subagent_ids)
        job = None
        completed_accounts = {}
        # Observe the entire team for costs and attention, even when inspecting selected subagents.
        def snapshot():
            nonlocal job
            job = integration_check if integration_check and getattr(integration_check, 'owner', None) == owner else None
            # New launches can arrive while the same owner is waiting.
            known = {run.subagent_id for run in runs}
            runs.extend(run for run in active.values() if run.state.get('supervisor') == owner
                        and run.subagent_id not in known)
            accounts = {}
            for run in runs:
                if not run.project_run:
                    continue
                ledger = run.directory / 'usage.json'
                stamp = ledger.stat().st_mtime_ns if ledger.is_file() else None
                previous = completed_accounts.get(run.subagent_id)
                if not run.running and previous is not None and previous[0] == stamp:
                    account = previous[1]
                else:
                    account = subagent_accounting(run, include_tokens=False)
                    if not run.running:
                        completed_accounts[run.subagent_id] = (stamp, account)
                    else:
                        completed_accounts.pop(run.subagent_id, None)
                accounts[run.subagent_id] = account
            rows = [compact_subagent(run, accounts.get(run.subagent_id)) for run in runs]
            cost = sum((Decimal(str(row['reported_cost_usd'])) for row in accounts.values()), Decimal(0))
            milestone = spending_milestone(cost)
            states = {row['subagent_id']: (row['status'], row.get('attention'), row.get('reason'),
                       (row.get('verification') or {}).get('status'),
                       row.get('allowance_near', False))
                      for row in rows}
            signal = (states, job.result['status'] if job else None,
                      milestone['reached_through_usd'], milestone['approaching_next'])
            return rows, accounts, signal, cost, milestone

        stored = group_observations.get(owner)
        if isinstance(stored, tuple) and len(stored) == 2 and isinstance(stored[1], dict):
            initial, baseline = stored
        elif stored is None:
            initial = baseline = None
        else:
            initial, baseline = stored, {}
        until = time.monotonic() + min(max(seconds, 0), WAIT_SECONDS)
        try:
            renew_supervision(owner)
            while True:
                rows, accounts, signal, cost, milestone = snapshot()
                if baseline is None:
                    baseline = accounting_snapshot(accounts)
                unsettled = [run for run in runs if run.project_run and not run.running
                             and accounts[run.subagent_id]['missing_cost']]
                if unsettled:
                    reconcile_subagent_costs(owner, unsettled)
                pending = any(run.running or run.verifying for run in runs) or (job and not job.task.done())
                if initial is None:
                    # A first wait may start after completion; report it immediately.
                    selected_now = {run.subagent_id for run in selected}
                    relevant = rows if subagent_ids is None else [row for row in rows
                                                                if row['subagent_id'] in selected_now]
                    if (not pending or milestone['reached_through_usd'] or milestone['approaching_next']
                            or any(row['status'] != 'running' or row.get('attention')
                                   or row.get('allowance_near') for row in relevant)):
                        break
                    initial = signal
                if not pending or signal != initial or time.monotonic() >= until:
                    break
                renew_supervision(owner)
                await asyncio.sleep(min(0.5, max(0, until - time.monotonic())))
        except asyncio.CancelledError:
            for run in list(active.values()):
                if run.state.get('supervisor') != owner:
                    continue
                interrupt(run, 'Supervisor group wait interrupted')
            live_job = integration_check
            if live_job and getattr(live_job, 'owner', None) == owner and not live_job.task.done():
                live_job.interrupt('Supervisor group wait interrupted')
            raise
        deltas, delta_total = accounting_deltas(accounts, baseline)
        for row in rows:
            if row['subagent_id'] in deltas:
                row['delta'] = deltas[row['subagent_id']]
        group_observations[owner] = (signal, accounting_snapshot(accounts, baseline))
        unsettled = [run for run in runs if run.project_run and not run.running
                     and accounts[run.subagent_id]['missing_cost']]
        if unsettled:
            reconcile_subagent_costs(owner, unsettled)
        selected_ids = {run.subagent_id for run in (runs if subagent_ids is None else selected)}
        changed = [row for row in rows if initial is None or
                   signal[0].get(row['subagent_id']) != initial[0].get(row['subagent_id'])]
        fields = ('requests', 'generations_with_usage', 'requests_without_usage',
                  'requests_without_generation_id', 'unresolved_charges', 'missing_cost')
        costs = {'total': {'reported_cost_usd': float(cost),
                           **{field: sum(a[field] for a in accounts.values()) for field in fields},
                           'tokens': combine_token_accounting(subagent_accounting(run)['tokens']
                                                              for run in runs if run.project_run)},
                 'delta': delta_total, 'milestone': milestone} if PROJECT_ROOT is not None else None
        return {'subagents': [public(run) for run in (runs if subagent_ids is None else selected)] if detailed else
                           [row for row in rows if row['subagent_id'] in selected_ids],
                'events': changed, 'costs': costs,
                'integration_verification': (job.result if detailed else
                    {key: job.result.get(key) for key in ('status', 'passed', 'reason')}) if job else None}


@app.tool()
async def subagent_wait(subagent_id: str, ctx: Context, seconds: int = 10) -> dict:
    """Report progress and renew ownership during a bounded wait, up to 20 seconds."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        renew_supervision(owner)
        if run.running:
            try:
                await asyncio.wait({run.task}, timeout=min(max(seconds, 0), 20))
            except asyncio.CancelledError:
                interrupt(run, 'Supervisor wait interrupted')
                raise
        return public(run)


@app.tool()
async def subagent_cancel(subagent_id: str, ctx: Context) -> dict:
    """Interrupt a subagent and close its owned process tree, preserving its checkout."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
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
                run.state['finished_at'] = time.time()
                run.state['attempts'][-1].update(finished_at=run.state['finished_at'], status='cancelled')
                run.save()
        elif run.project_run and run.state['status'] in ('ready_for_review', 'needs_attention'):
            run.state.update(status='cancelled', reason='Supervisor closed the candidate', progress=None)
            run.save()
        if run.isolated and run.state.get('export_pending'):
            try:
                await run.export_isolated()
            except Exception as error:
                if not run.state.get('export_error'):
                    run.state['export_error'] = str(error)[:600]
                    run.save()
        return public(run)


async def release_isolated_environment(run, discard_unexported=False, discard_reason=None):
    """Cleanly release a finished isolated workspace, or discard it explicitly.

    Unexported guest changes are never lost silently: a still-pending export
    blocks release unless the caller passes discard_unexported=True for a
    cancelled or failed subagent, in which case the reason and the export
    failure are recorded before the environment is closed.
    """
    if not run.isolated:
        raise ValueError('Only an isolated subagent has an environment to release')
    if run.running or run.verifying:
        raise ValueError('Wait for the subagent or its verification to finish before releasing its environment')
    if run.state.get('environment_released'):
        return {'subagent_id': run.subagent_id, 'environment_released': True,
                'discarded_unexported': bool(run.state.get('discarded_unexported'))}
    if run.state.get('discarded_unexported'):
        await run.isolated_workspace().close()
        run.state['environment_released'] = True
        run.save()
        return {'subagent_id': run.subagent_id, 'environment_released': True, 'discarded_unexported': True}
    status = run.state.get('status')
    if status not in ('accepted', 'cancelled', 'failed'):
        raise ValueError('Close or accept the isolated subagent before releasing its environment')
    if run.state.get('export_pending'):
        # Joins any in-flight export (including its mirror-sync thread)
        # before anything is closed.
        await run.export_isolated()
    if run.state.get('export_pending'):
        if discard_unexported and status in ('cancelled', 'failed'):
            run.discard_unexported_changes(discard_reason)
        else:
            raise ValueError('The isolated candidate is not exported yet; recover the export or, '
                             'for a cancelled or failed subagent, pass discard_unexported=True to discard it')
    await run.isolated_workspace().close()
    run.state['environment_released'] = True
    run.save()
    return {'subagent_id': run.subagent_id, 'environment_released': True,
            'discarded_unexported': bool(run.state.get('discarded_unexported'))}


@app.tool()
async def subagent_release_environment(subagent_id: str, ctx: Context, discard_unexported: bool = False,
                                     discard_reason: str | None = None) -> dict:
    """Release an accepted, cancelled or failed isolated workspace after preserving its candidate.

    A candidate that could not be exported blocks release unless
    discard_unexported=True is passed for a cancelled or failed subagent; the
    discard reason and export evidence are then recorded and the discarded
    candidate can no longer be reviewed, resumed or accepted.
    """
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        return await release_isolated_environment(run, discard_unexported=discard_unexported,
                                                  discard_reason=discard_reason)


async def _start_verification_async(run, owner, timeout_seconds):
    async with dispatch_gate:
        if run.running or run.verifying:
            raise ValueError('Wait for the subagent or existing verification to finish')
        if timeout_seconds < 1:
            raise ValueError('Set a positive verification deadline')
        snapshot = _run_snapshot(run)
        markers = (snapshot.state.get('status'), snapshot.state.get('base'),
                   tuple(snapshot.state.get('edit_paths') or []),
                   tuple(tuple(row) for row in (snapshot.state.get('checks') or [])),
                   snapshot.state.get('execution'), snapshot.state.get('image'))

        def prepare():
            patch, digest = snapshot.candidate()
            integrity_only = bool(snapshot.project_run and read_only_report(
                snapshot.state.get('edit_paths'), snapshot.state.get('checks'), patch))
            if snapshot.project_run:
                isolation_floor.require(open_supervisor_state(),
                                        'isolated' if snapshot.isolated else 'native',
                                        snapshot.state.get('image'), 'verifying a subagent')
            prepared = {}
            if snapshot.isolated:
                workspace = snapshot.isolated_workspace()

                async def isolated_check(cwd, argv, timeout=None, log=None):
                    return await workspace.verify(cwd, argv, timeout_seconds, log)

                prepared.update(execute_command=isolated_check, execution='isolated', image=workspace.image)
            elif load_execution_policy()['mode'] == 'isolated':
                raise ValueError('This project requires isolated execution; use a new isolated subagent')
            else:
                prepared['execution'] = 'native'
            from ordo_mentium.python_checks import verifier_config
            prepared['verifier'] = verifier_config(
                snapshot.cwd, snapshot.state.get('checks'),
                execution=prepared.get('execution', 'native'), image=prepared.get('image'))
            return patch, digest, integrity_only, prepared

        patch, digest, integrity_only, kwargs = await drain_to_thread(prepare)
        live_markers = (run.state.get('status'), run.state.get('base'),
                        tuple(run.state.get('edit_paths') or []),
                        tuple(tuple(row) for row in (run.state.get('checks') or [])),
                        run.state.get('execution'), run.state.get('image'))
        if live_markers != markers or run.running or run.verifying:
            raise ValueError('Candidate changed before verification')
        project.acquire(owner)
        try:
            def finished(result):
                try:
                    run.state['verification'] = {**result, 'sha256': digest}
                    run.save()
                finally:
                    project.release()

            run.verification_job = Verification(
                run.cwd, list(run.state['checks']), lambda: _subagent_fingerprint(run),
                digest, run.directory, timeout_seconds, finished,
                integrity_only=integrity_only, **kwargs)
            run.state['verification'] = {**run.verification_job.result, 'sha256': digest}
            run.save()
        except BaseException:
            if run.verification_job is None:
                project.release()
            raise


@app.tool()
async def subagent_verify_start(subagent_id: str, ctx: Context, timeout_seconds: int = 120) -> dict:
    """Start independent verification of the current project candidate with a task-sized deadline."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        if not run.project_run:
            raise ValueError('Asynchronous verification requires a registered project subagent')
        if run.isolated and run.state.get('export_pending'):
            await run.export_isolated()
        await _start_verification_async(run, owner, timeout_seconds)
        return public(run)


@app.tool()
async def subagent_verify_wait(subagent_id: str, ctx: Context, seconds: int = 10) -> dict:
    """Wait for independent verification for up to 20 seconds. Use subagent_cancel to stop the verifier."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        job = run.verification_job
        if job and not job.task.done():
            renew_supervision(owner)
            try:
                await asyncio.wait({job.task}, timeout=min(max(seconds, 0), 20))
            except asyncio.CancelledError:
                job.interrupt('Supervisor verification wait interrupted')
                raise
        return public(run)


@app.tool()
async def subagent_result(subagent_id: str, ctx: Context, verify_candidate: bool = False) -> dict:
    """Retrieve the exact candidate and its evidence; use subagent_verify_start for long checks."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        if run.running or run.verifying:
            raise ValueError('Wait for the subagent or its verification to finish')
        if run.isolated and run.state.get('export_pending'):
            await run.export_isolated()
        changed = []
        patch, digest = await _candidate_async(run, changed)
        if run.state['verification'] and run.state['verification']['sha256'] != digest:
            run.state['verification'] = None
            if run.state['status'] == 'accepted':
                run.state['status'] = 'ready_for_review'
            run.save()
        if verify_candidate and run.project_run:
            await _start_verification_async(run, owner, 120)
            job = run.verification_job
            try:
                while not job.task.done():
                    renew_supervision(owner)
                    await asyncio.wait({job.task}, timeout=10)
            except asyncio.CancelledError:
                job.interrupt('Supervisor verification request interrupted')
                raise
        elif verify_candidate:
            run.fixture_verifying = True
            try:
                verification = await verify(run.cwd, run.state['base'], click_trial=run.click_trial)
                if await _candidate_async(run) != (patch, digest):
                    raise ValueError('Candidate changed during verification')
                run.state['verification'] = {**verification, 'sha256': digest}
                run.save()
            finally:
                run.fixture_verifying = False
        if verify_candidate and await _candidate_async(run) != (patch, digest):
            raise ValueError('Candidate changed during verification')
        if run.project_run:
            patch_path = run.directory / f'{digest}.patch'
            patch_path.write_bytes(patch)
            result = {**public(run), 'patch_trust': 'untrusted_subagent_output',
                      'patch': patch.decode('utf-8', errors='replace') if len(patch) <= 18000 else None,
                      'patch_path': str(patch_path), 'sha256': digest,
                      'verification_logs': [row['log'] for row in (run.state['verification'] or {}).get('checks', [])
                                            if 'log' in row]}
            advisory = git_project.test_change_advisory(changed)
            if advisory is not None:
                result['test_changes'] = advisory
            return result
        return {**public(run), 'patch': patch, 'sha256': digest, 'checkout': str(run.cwd)}


@app.tool()
async def subagent_accept(subagent_id: str, sha256: str, ctx: Context) -> dict:
    """Record supervisor acceptance of a reviewed candidate that passed independent verification."""
    owner = supervisor(ctx)
    with project.claim(owner):
        run = get(subagent_id, owner)
        async with dispatch_gate:
            snapshot = _run_snapshot(run)

            def markers(state):
                verification = state.get('verification') or {}
                return (state.get('status'), state.get('base'), state.get('reason'),
                        tuple(state.get('edit_paths') or []),
                        tuple(tuple(row) for row in (state.get('checks') or [])),
                        state.get('execution'), state.get('image'),
                        bool(state.get('discarded_unexported')), bool(state.get('export_pending')),
                        (verification.get('passed'), verification.get('sha256'),
                         verification.get('integrity_only'), verification.get('kind')))

            snapshot_markers = markers(snapshot.state)

            def prepare():
                if snapshot.project_run and load_execution_policy()['mode'] == 'isolated' and not snapshot.isolated:
                    raise ValueError('This project requires an isolated subagent')
                if snapshot.project_run:
                    isolation_floor.require(open_supervisor_state(),
                                            'isolated' if snapshot.isolated else 'native',
                                            snapshot.state.get('image'), 'accepting a subagent')
                if snapshot.state.get('discarded_unexported'):
                    raise ValueError('The unexported isolated candidate was discarded and cannot be accepted')
                if snapshot.isolated and snapshot.state.get('export_pending'):
                    raise ValueError('Recover and export the isolated candidate before acceptance')
                patch, digest = snapshot.candidate()
                verification = snapshot.state.get('verification') or {}
                if verification.get('integrity_only') or verification.get('kind') == 'integrity_only':
                    if not snapshot.project_run or not read_only_report(
                            snapshot.state.get('edit_paths'), snapshot.state.get('checks'), patch):
                        raise ValueError('Integrity-only verification applies only to a read-only report '
                                         'with no patch, no edit paths and no checks')
                reviewable = snapshot.state.get('status') == 'ready_for_review' or (
                    snapshot.project_run and snapshot.state.get('status') == 'needs_attention'
                    and snapshot.state.get('reason') == BUDGET_EXHAUSTED)
                if (not reviewable or snapshot.running or snapshot.verifying
                        or not verification.get('passed') or verification.get('sha256') != sha256
                        or digest != sha256):
                    raise ValueError('Candidate is stale, incomplete, or lacks passing verification')
                return digest

            await drain_to_thread(prepare)
            if markers(run.state) != snapshot_markers or run.running or run.verifying:
                raise ValueError('Candidate is stale, incomplete, or lacks passing verification')
            run.state['status'] = 'accepted'
            run.state['accepted_at'] = time.time()
            run.save()
            return public(run)


def supervisor_state(owner):
    file = RUNS / 'supervisor.json'
    state = integration.load(file)
    if state is None or state.get('closed') or state['owner'] != owner:
        raise ValueError('Start or recover your supervisor worktree first')
    integration.recover(file, state)
    drift = integration.drift_info(state)
    if drift['detected']:
        raise ValueError(f"Supervisor HEAD drift detected: {drift['detail']}. {integration.RECOVERY_HINT}")
    if state['pending'] and (state['pending'].get('verification') or {}).get('status') == 'running':
        if integration_check is not None and not integration_check.task.done():
            state['pending']['verification'] = integration_check.result
        else:
            state['pending']['verification'].update(status='cancelled', reason='Previous Ordo Mentium process exited')
            integration.save(file, state)
    return file, state


@app.tool()
async def supervisor_start(ctx: Context) -> dict:
    """Create or recover this chat's local supervisor worktree. Attach the returned checkout to the chat."""
    owner = supervisor(ctx)
    if PROJECT_ROOT is None or not owner:
        raise ValueError('A registered repository and a supervising Codex chat ID are required')
    with project.claim(owner):
        async with dispatch_gate:
            def work():
                claim_project_work(owner)
                integration.start(PROJECT_ROOT, RUNS / 'supervisor.json', owner)
                return supervisor_state(owner)[1]

            return await drain_to_thread(work)


@app.tool()
async def supervisor_integrate(subagent_id: str, sha256: str, expected_head: str, ctx: Context,
                               checks: list[list[str]] | None = None,
                               auto_revalidate: bool = False) -> dict:
    """Stage an accepted subagent candidate against an exact supervisor HEAD. Review the staged diff before checking it."""
    owner = supervisor(ctx)
    expected_stage = None
    with project.claim(owner):
        async with dispatch_gate:
            run = get(subagent_id, owner)
            snapshot = _run_snapshot(run)
            subagent_base = snapshot.state.get('base')

            def work():
                file, state = supervisor_state(owner)
                evidence = snapshot.state.get('verification') or {}
                isolated = snapshot.state.get('execution') == 'isolated'
                if load_execution_policy()['mode'] == 'isolated' and not isolated:
                    raise ValueError('This project requires an isolated subagent')
                isolation_floor.require(state, 'isolated' if isolated else 'native',
                                        snapshot.state.get('image'), 'integrating a subagent')
                if snapshot.state.get('discarded_unexported'):
                    raise ValueError('The unexported isolated candidate was discarded and cannot be integrated')
                snapshot_task = getattr(snapshot, 'task', None)
                snapshot_running = snapshot_task is not None and not snapshot_task.done()
                snapshot_job = getattr(snapshot, 'verification_job', None)
                snapshot_verifying = bool(getattr(snapshot, 'fixture_verifying', False)) or (
                    snapshot_job is not None and not snapshot_job.task.done())
                if (snapshot.state.get('target') != 'project'
                        or snapshot.state.get('workspace') not in (None, state['branch'])
                        or snapshot.state.get('status') != 'accepted' or snapshot_running
                        or snapshot_verifying or not evidence.get('passed')
                        or evidence.get('sha256') != sha256):
                    raise ValueError('Accept the current verified subagent candidate first')
                patch, digest = snapshot.candidate()
                if digest != sha256:
                    raise ValueError('The accepted subagent candidate has changed')
                commands = snapshot.state['checks'].copy()
                for argv in git_project.check_commands(checks or []):
                    if argv not in commands:
                        commands.append(argv)
                integration.stage(file, state, snapshot, patch, digest, expected_head, commands)
                # Bind the staged fingerprint here, in-thread immediately
                # after staging, so auto-verification can reject any drift.
                bound = None
                staged = state.get('pending') or {}
                if (auto_revalidate and subagent_base != expected_head
                        and staged.get('status') == 'staged' and not staged.get('commit')
                        and staged.get('verification') is None
                        and staged.get('subagent_id') == subagent_id
                        and staged.get('sha256') == digest
                        and staged.get('base') == expected_head):
                    bound = (subagent_id, sha256, expected_head,
                             integration.fingerprint(state))
                return state, bound

            state, bound = await drain_to_thread(work)
            live_evidence = run.state.get('verification') or {}
            pending = state.get('pending') or {}
            if (run.state.get('status') != 'accepted' or live_evidence.get('sha256') != sha256
                    or run.running or run.verifying or state.get('head') != expected_head
                    or pending.get('subagent_id') not in (None, subagent_id)
                    or pending.get('sha256') not in (None, sha256)
                    or pending.get('base') not in (None, expected_head)):
                raise ValueError('Supervisor or candidate revision changed during integration; review the staged revision')
            # Opt-in only, and only for a clean stage atop a changed head:
            # conflicts (needs_resolution) and same-base stages stay manual.
            if (bound is not None and pending.get('status') == 'staged'
                    and not pending.get('commit') and pending.get('verification') is None
                    and pending.get('subagent_id') == subagent_id
                    and pending.get('sha256') == sha256
                    and pending.get('base') == expected_head):
                expected_stage = bound
    if expected_stage is not None:
        # Gate/claim released above; verification re-acquires both and
        # rejects any drift from the bound staged revision.
        return await _start_supervisor_verification(ctx, 120, expected_stage)
    return state


@app.tool()
async def supervisor_verify_start(ctx: Context, timeout_seconds: int = 120) -> dict:
    """Independently verify the staged supervisor tree, including any reviewed conflict resolution."""
    return await _start_supervisor_verification(ctx, timeout_seconds)


async def _start_supervisor_verification(ctx, timeout_seconds, expected_stage=None):
    global integration_check
    owner = supervisor(ctx)
    if timeout_seconds < 1:
        raise ValueError('Set a positive verification deadline')
    if expected_stage is not None and (not isinstance(expected_stage, tuple)
                                       or len(expected_stage) != 4):
        raise ValueError('Staged supervisor revision changed before verification')
    with project.claim(owner):
        async with dispatch_gate:
            def prepare():
                file, prepared_state = supervisor_state(owner)
                pending = prepared_state['pending']
                current = integration_check
                current_task = getattr(current, 'task', None) if current else None
                if pending is None or pending.get('commit') or (
                        current_task is not None and not current_task.done()):
                    raise ValueError('Stage an integration and finish any running verification first')
                if expected_stage is not None and (
                        pending.get('status') != 'staged' or pending.get('verification') is not None
                        or (pending.get('subagent_id'), pending.get('sha256'), pending.get('base'))
                        != expected_stage[:3]):
                    raise ValueError('Staged supervisor revision changed before verification')
                # A native pending candidate on top of this session's isolated
                # integrations must still be verified in isolation with the pin.
                pending_isolated = pending.get('execution') == 'isolated'
                if pending_isolated and not pending.get('image'):
                    raise ValueError('The pending isolated integration has no recorded image; '
                                     'resolve its image explicitly instead of falling back')
                pinned = isolation_floor.pinned_image(prepared_state)
                kwargs = {}
                if pending_isolated or pinned or load_execution_policy()['mode'] == 'isolated':
                    from ordo_mentium.isolation import resolve_image
                    if pending_isolated:
                        image = pending['image']
                    elif pinned:
                        image = pinned
                    else:
                        image = resolve_image(load_execution_policy()['image'])
                    # pinned_image above already fails on contradictory/missing
                    # images in this session; a pending image differing from the
                    # pin is likewise refused by construction there.
                    resources = pending.get('isolated_resources')
                    if resources is None:
                        # A damaged subagent record fails closed here rather than
                        # silently falling back to different resource limits.
                        subagent_state = state_store.load(
                            RUNS / pending['subagent_id'] / 'status.json', 'subagent')
                        resources = subagent_state.get('isolated_resources') if subagent_state else None
                    if resources is None:
                        resources = load_execution_policy().get('isolated_resources')
                    workspace = make_isolated_workspace(RUNS / pending['subagent_id'], image, resources)
                    pending.update(execution='isolated', image=image)

                    async def isolated_check(cwd, argv, timeout=None, log=None):
                        return await workspace.verify(cwd, argv, timeout_seconds, log)

                    kwargs.update(execute_command=isolated_check, execution='isolated', image=image)
                else:
                    kwargs['execution'] = 'native'
                fingerprint_result = integration.fingerprint(prepared_state)
                # Same-result comparison covers commands/tree/dirty drift:
                # the fingerprint binds base, tree, commands and file bytes.
                if expected_stage is not None and fingerprint_result != expected_stage[3]:
                    raise ValueError('Staged supervisor revision changed before verification')
                digest = fingerprint_result[0]
                from ordo_mentium.python_checks import verifier_config
                kwargs['verifier'] = verifier_config(
                    Path(prepared_state['checkout']), pending['commands'],
                    execution=kwargs.get('execution', 'native'), image=kwargs.get('image'))
                markers = (pending.get('subagent_id'), pending.get('sha256'), pending.get('base'),
                           prepared_state.get('head'), digest)
                return file, prepared_state, digest, kwargs, markers

            file, state, digest, kwargs, markers = await drain_to_thread(prepare)
            pending = state['pending']
            live_task = getattr(integration_check, 'task', None) if integration_check else None
            live_markers = (pending.get('subagent_id'), pending.get('sha256'), pending.get('base'),
                            state.get('head'), digest)
            if live_task is not None and not live_task.done():
                raise ValueError('Stage an integration and finish any running verification first')
            if live_markers != markers or (expected_stage is not None and (
                    pending.get('status') != 'staged'
                    or (pending.get('subagent_id'), pending.get('sha256'), pending.get('base'))
                    != expected_stage[:3])):
                raise ValueError('Supervisor revision changed before verification')
            project.acquire(owner)
            try:
                def finished(result):
                    try:
                        pending['verification'] = result
                        integration.save(file, state)
                    finally:
                        project.release()

                async def fingerprint():
                    async with dispatch_gate:
                        return (await drain_to_thread(
                            lambda: integration.fingerprint(state)[0]))

                integration_check = Verification(Path(state['checkout']), pending['commands'],
                                                 fingerprint, digest, RUNS, timeout_seconds,
                                                 finished, **kwargs)
                integration_check.owner = owner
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
        async with dispatch_gate:
            await drain_to_thread(lambda: supervisor_state(owner))
        if integration_check and not integration_check.task.done():
            integration_check.interrupt('Supervisor cancelled integration verification')
            await asyncio.shield(integration_check.task)
        async with dispatch_gate:
            return (await drain_to_thread(lambda: supervisor_state(owner)))[1]


@app.tool()
async def supervisor_commit(sha256: str, subject: str, body: str, ctx: Context) -> dict:
    """Commit the verified staged fingerprint on the supervisor branch only."""
    owner = supervisor(ctx)
    with project.claim(owner):
        async with dispatch_gate:
            def work():
                file, state = supervisor_state(owner)
                before_head = state.get('head')
                revision = integration.commit(file, state, sha256, subject, body)
                return state, before_head, revision

            state, before_head, revision = await drain_to_thread(work)
            if state.get('head') not in (before_head, revision):
                raise ValueError('Supervisor revision changed during commit; review the committed revision')
            return state


@app.tool()
async def supervisor_clear_pending(ctx: Context) -> dict:
    """Clear a pending integration record after checking that the supervisor worktree is clean."""
    owner = supervisor(ctx)
    with project.claim(owner):
        async with dispatch_gate:
            def work():
                file, state = supervisor_state(owner)
                current = integration_check
                current_task = getattr(current, 'task', None) if current else None
                if current_task is not None and not current_task.done():
                    raise ValueError('Stop verification before clearing the pending integration')
                integration.require_clean(Path(state['checkout']))
                state['pending'] = None
                integration.save(file, state)
                return state

            return await drain_to_thread(work)


@app.tool()
async def supervisor_close(ctx: Context, retain_unpromoted: bool = False,
                           discard_unexported: bool = False) -> dict:
    """Release this chat's ownership while retaining its branch, worktree and promotion record.

    Isolated environments are released only after a clean export, or after an
    explicit discard_unexported=True for cancelled/failed subagents whose
    export is unrecoverable; unexported changes are never silently lost.
    """
    owner = supervisor(ctx)
    with project.claim(owner):
        def pending_key(state):
            pending = state.get('pending') or {}
            return (state.get('branch'), state.get('checkout'), state.get('head'),
                    state.get('promoted'), pending.get('subagent_id'), pending.get('sha256'),
                    pending.get('base'),
                    tuple((row.get('sha256'), row.get('commit'))
                          for row in (state.get('integrated') or [])))

        def validate(state, runs):
            if state['pending'] or any(run.running or run.verifying or run.state['status'] in (
                    'running', 'needs_attention', 'ready_for_review') for run in runs):
                raise ValueError('Finish or close pending integrations and subagent candidates first')
            integration.require_clean(Path(state['checkout']))
            if state['integrated'] and state.get('promoted') != state['head'] and not retain_unpromoted:
                raise ValueError('Use retain_unpromoted to release the project while keeping its unpromoted branch')

        def releasable_runs(runs):
            return [run for run in runs if run.isolated
                    and not run.state.get('environment_released')
                    and (run.state['status'] in ('accepted', 'cancelled', 'failed')
                         or run.state.get('discarded_unexported'))]

        async with dispatch_gate:
            def prepare():
                file, state = supervisor_state(owner)
                runs = selected_runs(owner, None)
                validate(state, runs)
                return releasable_runs(runs), pending_key(state), tuple(
                    run.subagent_id for run in runs)

            releasable, markers, run_ids = await drain_to_thread(prepare)
        # Exports and environment releases run outside the gate so gated
        # dispatch and verification fingerprints are not blocked behind them.
        # Retry every pending export first so a transient failure gets its
        # chance, then refuse to close while any candidate remains unexported
        # without an explicit discard. Nothing is closed before this check.
        for run in releasable:
            if not run.state.get('discarded_unexported') and run.state.get('export_pending'):
                try:
                    await run.export_isolated()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if not run.state.get('export_error'):
                        run.state['export_error'] = str(error)[:600]
                        run.save()
        blocked = [run for run in releasable if run.state.get('export_pending')
                   and not (discard_unexported and run.state['status'] in ('cancelled', 'failed'))]
        if blocked:
            raise ValueError('Isolated candidates are not exported yet; recover their export or pass '
                             'discard_unexported=True to discard unexported cancelled/failed candidates')
        # Accepted/cancelled/failed guest sessions can no longer supply useful
        # work. Preserve their reviewed host candidates and release volumes;
        # release_isolated_environment records any explicit discard first.
        for run in releasable:
            await release_isolated_environment(run, discard_unexported=discard_unexported)
        async with dispatch_gate:
            def finish():
                file, state = supervisor_state(owner)
                runs = selected_runs(owner, None)
                if pending_key(state) != markers or tuple(run.subagent_id for run in runs) != run_ids:
                    raise ValueError('Supervisor revision changed during close; retry closing the supervisor')
                validate(state, runs)
                if any(run.state.get('export_pending') and not run.state.get('discarded_unexported')
                       for run in releasable):
                    raise ValueError('Isolated candidates are not exported yet; recover their export or pass '
                                     'discard_unexported=True to discard unexported cancelled/failed candidates')
                state['closed'] = True
                integration.save(file, state)
                return state

            return await drain_to_thread(finish)


def main():
    global PROJECT_ROOT, PROJECT_KEY, RUNS
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path)
    args = parser.parse_args()
    if args.project is not None:
        PROJECT_ROOT, PROJECT_KEY = git_project.identify(args.project)
        RUNS = RUNTIME / 'projects' / PROJECT_KEY / 'runs'
        # Pin a configured approval key durably at startup (once), so dropping
        # the environment variable in a later process cannot shed protection.
        from ordo_mentium.approvals import load_pinned_public_key
        load_pinned_public_key(PROJECT_ROOT, runs_dir=RUNS)
    app.run()


if __name__ == '__main__':
    main()
