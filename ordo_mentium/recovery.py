"""Explicit, locked recovery: read-only diagnosis, owner transfer, archive-restart.

A transfer/restart writes a validated journal under the project lock, updates
subagent records, flips/closes the supervisor record, then removes the journal.
While any journal file is present, normal MCP ownership writes are blocked
(server.Project.acquire) until the journaled operation is resumed here.
v1.2.7 journals naming the list ``workers`` are normalized to ``subagents``
on read (conflicting forms fail closed); supervisor/subagent legacy fields
are normalized by state_store at their own read boundaries.  Reads never
rewrite files.
Drifted supervisor HEADs are never adopted or trusted: archive-restart keeps
the old branch, checkout, dirty and pending work untouched and reports the
exact retained branch/checkout/SHA.
"""
import argparse
import copy
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from ordo_mentium import integration, project
from ordo_mentium.fixture import git
from ordo_mentium.host import lock
from ordo_mentium.installation import HOME, RUNTIME, SOURCE, require_active_release

JOURNAL_NAME = 'transfer-journal.json'
UNFINISHED = ('running', 'needs_attention', 'ready_for_review')
AGENT_OUTCOMES = frozenset(('ready_for_review', 'needs_attention', 'failed', 'cancelled'))
REPLAY_BLOCKED_REASON = 'Inference interrupted. Check billing before resuming.'
REPLAY_BLOCKED_ATTENTION = 'Review partial work and billing before resuming.'
RECOVER_HINT = ('Run: ordo-mentium recover <project> status, then archive-restart to preserve '
                'the drifted branch/checkout and start fresh. The drifted revision is never '
                'trusted automatically.')
_SUBAGENT_ID = re.compile(r'[0-9a-f]{32}')
_SHA = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
_BRANCH = re.compile(r'refs/heads/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+')


class RecoveryError(ValueError):
    def __init__(self, message, blockers=None):
        super().__init__(message)
        self.blockers = list(blockers or [])


@contextmanager
def locked_runs(runs):
    runs = Path(runs)
    runs.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        if not SOURCE:
            stack.enter_context(_lock_file(HOME / 'setup.lock'))
            require_active_release()
        stack.enter_context(_lock_file(runs / 'active.lock'))
        yield runs


@contextmanager
def _lock_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open('a+b')
    try:
        lock(stream)
    except OSError:
        stream.close()
        raise ValueError('Another Ordo Mentium process owns the running pilot') from None
    try:
        yield stream
    finally:
        stream.close()


def _safe_load(file):
    if not file.is_file():
        return None, None
    try:
        return integration.load(file), None
    except Exception as error:
        return None, f'{type(error).__name__}: {error}'


def _valid_subagent_id(value):
    return isinstance(value, str) and _SUBAGENT_ID.fullmatch(value) is not None


def _validate_journal(raw):
    """Strict shape check; a journal is never trusted beyond these fields."""
    if not isinstance(raw, dict):
        return None, 'transfer journal is not an object'
    kind = raw.get('kind')
    if kind not in ('transfer', 'archive-restart'):
        return None, f'transfer journal kind {kind!r} is not recognized'
    if 'workers' in raw:
        # v1.2.7 journals named the transferred-subagent list ``workers``.
        # Normalize on read (in memory only; the journal file is untouched
        # until a journaled operation explicitly rewrites/removes it).
        # Both forms present must agree, otherwise fail closed.
        if 'subagents' in raw and raw['subagents'] != raw['workers']:
            return None, 'transfer journal has conflicting workers and subagents fields'
        raw = dict(raw)
        raw['subagents'] = raw.pop('workers')
    for field in ('from', 'to'):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            return None, f'transfer journal field {field!r} must be a nonempty owner id'
    if kind == 'transfer' and raw['from'] == raw['to']:
        return None, 'transfer journal from/to owners are identical'
    generation = raw.get('generation')
    if type(generation) is not int or generation < 1:
        return None, 'transfer journal generation must be a positive integer'
    subagents = raw.get('subagents')
    if not isinstance(subagents, list) or not all(_valid_subagent_id(w) for w in subagents) \
            or len(set(subagents)) != len(subagents):
        return None, 'transfer journal subagents must be unique 32-hex subagent ids'
    if 'started_at' in raw and not isinstance(raw['started_at'], (int, float)):
        return None, 'transfer journal started_at must be numeric'
    if kind == 'archive-restart':
        branch = raw.get('branch')
        if not isinstance(branch, str) or not _BRANCH.fullmatch(branch) \
                or '..' in branch.split('/'):
            return None, 'transfer journal branch is not a safe refs/heads/ name'
    for field in ('retained_head',):
        if field in raw and raw[field] is not None and not _SHA.fullmatch(str(raw[field])):
            return None, f'transfer journal {field} must be a full commit SHA'
    return raw, None


def _billing(directory):
    """(missing_cost, requests_without_generation, damaged_error)."""
    usage, error = _safe_load(directory / 'usage.json')
    if error:
        return 0, 0, error
    if usage is None:
        rows = []
    elif isinstance(usage, dict):
        rows = list(usage.values())
    elif isinstance(usage, list):
        rows = usage
    else:
        return 0, 0, f'usage ledger is {type(usage).__name__}, expected a list of rows'
    missing = 0
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get('usage'), dict) and 'cost' in row['usage']:
            if row['usage']['cost'] is None:
                missing += 1
        else:
            missing += 1
    requested = 0
    count_file = directory / 'request-count.txt'
    if count_file.is_file():
        try:
            requested = int(count_file.read_text(encoding='utf-8').strip() or 0)
        except (OSError, ValueError) as exc:
            return missing, 0, f'request-count.txt unreadable: {exc}'
    return missing, max(0, requested - len(rows)), None


def _records(runs):
    runs = Path(runs)
    supervisor, sup_error = _safe_load(runs / 'supervisor.json')
    damaged = []
    if sup_error:
        damaged.append({'file': str(runs / 'supervisor.json'), 'error': sup_error})
    elif supervisor is not None and not isinstance(supervisor, dict):
        damaged.append({'file': str(runs / 'supervisor.json'),
                        'error': 'supervisor record is not an object'})
        supervisor = None
    subagents = []
    if runs.is_dir():
        for file in sorted(runs.glob('*/status.json')):
            state, error = _safe_load(file)
            row = {'subagent_id': file.parent.name, 'file': str(file), 'directory': file.parent}
            if error:
                row.update(state=None, error=error)
                damaged.append({'file': str(file), 'error': error})
            elif not isinstance(state, dict) or 'status' not in state:
                row.update(state=None, error='subagent record is not an object with a status')
                damaged.append({'file': str(file), 'error': row['error']})
            else:
                row.update(state=state, error=None)
            subagents.append(row)
    raw_journal, journal_error = _safe_load(runs / JOURNAL_NAME)
    journal = None
    if raw_journal is not None:
        journal, invalid = _validate_journal(raw_journal)
        if invalid:
            journal_error = invalid
            damaged.append({'file': str(runs / JOURNAL_NAME), 'error': invalid})
    elif journal_error:
        damaged.append({'file': str(runs / JOURNAL_NAME), 'error': journal_error})
    return supervisor, subagents, damaged, journal, journal_error


def _drift(supervisor):
    if not supervisor or supervisor.get('closed'):
        return None
    recorded = supervisor.get('head')
    info = {'detected': False, 'recorded_head': recorded, 'actual_head': None, 'detail': None}
    try:
        actual = integration.head(supervisor)
    except Exception as error:
        info.update(detected=True, detail=f'cannot read supervisor checkout HEAD/branch: {error}')
        return info
    info['actual_head'] = actual
    if actual != recorded:
        info.update(detected=True,
                    detail=f'supervisor HEAD {actual} differs from recorded head {recorded}')
    return info


def _retained(supervisor):
    """Exact branch/checkout/SHA to preserve, read from the checkout itself."""
    checkout = supervisor.get('checkout')
    actual_head = recorded_branch = None
    branch = supervisor.get('branch')
    if checkout and Path(checkout).is_dir():
        try:
            actual_head = git(checkout, 'rev-parse', 'HEAD')
        except Exception:
            actual_head = None
        try:
            recorded_branch = git(checkout, 'symbolic-ref', 'HEAD')
        except Exception:
            recorded_branch = None
    return {'retained_branch': recorded_branch or branch,
            'retained_checkout': str(checkout) if checkout else None,
            'retained_head': actual_head or supervisor.get('head'),
            'recorded_head': supervisor.get('head')}


def _supervisor_view(supervisor):
    if not supervisor:
        return None
    pending = supervisor.get('pending') or {}
    return {
        'owner': supervisor.get('owner'), 'branch': supervisor.get('branch'),
        'checkout': supervisor.get('checkout'), 'destination': supervisor.get('destination'),
        'destination_branch': supervisor.get('destination_branch'),
        'recorded_head': supervisor.get('head'), 'closed': bool(supervisor.get('closed')),
        'ownership_generation': supervisor.get('ownership_generation', 0),
        'pending_status': pending.get('status') if isinstance(pending, dict) else None,
        'pending_subagent_id': pending.get('subagent_id') if isinstance(pending, dict) else None,
        'integrated_count': len(supervisor.get('integrated') or []),
        'promoted': supervisor.get('promoted'),
    }


def _in_current_session(state, supervisor, from_owner):
    """Relevant = owned by ``from_owner`` in the current supervisor session.

    Subagents predating ownership generations (no generation stamped) belong to
    the session that created them; a stamped subagent from an older generation
    is historical evidence from a closed session -- transfers must not move
    it and it must not block the current session.  Without a supervisor
    record, ownership by supervisor id alone is the only available test.
    """
    if from_owner is None or state.get('supervisor') != from_owner:
        return from_owner is None
    if supervisor is None:
        return True
    generation = state.get('ownership_generation')
    if generation is None:
        return True
    try:
        return int(generation) == int(supervisor.get('ownership_generation') or 0)
    except (TypeError, ValueError):
        return False


def publish_saved_agent_outcome(state):
    """Publish a persisted completed-prompt outcome left by a hard kill in export.

    Returns the published status, or None when no valid outcome is saved.
    Preserves the saved reason/attention (ready_for_review clears reason, as
    in-memory completion does) and applies a saved replay_blocked flag.
    Callers that can prove unresolved charges set the flag and re-apply the
    replay guard themselves.
    """
    outcome = state.get('agent_outcome')
    if not isinstance(outcome, str) or outcome not in AGENT_OUTCOMES:
        return None
    state.pop('agent_outcome', None)
    state.update(status=outcome, progress=None,
                 reason=None if outcome == 'ready_for_review' else state.get('reason'))
    if state.get('replay_blocked') is True and outcome != 'cancelled':
        state.update(status='needs_attention', reason=REPLAY_BLOCKED_REASON,
                     attention=REPLAY_BLOCKED_ATTENTION)
    return outcome


def _cancel_interrupted(state):
    """Settle a persisted-'running' subagent interrupted by a crash.

    Callers hold the project lock, so no live ordo owns the record, and
    have already refused takeover while verification is running, an isolated
    candidate is unexported, or billing is unsettled.  A valid saved
    agent_outcome means the prompt completed and only the export was cut
    off: publish that outcome (preserving saved reason/attention, applying
    a saved replay_blocked flag) instead of cancelling completed work.
    Without one the outcome is unknown and the subagent is explicitly
    cancelled.  All other evidence (summary, usage, attempts, checkout) is
    left untouched.  Returns True when the record changed.
    """
    if state.get('status') != 'running':
        return False
    if publish_saved_agent_outcome(state) is not None:
        return True
    state.pop('agent_outcome', None)
    state.update(status='cancelled', progress=None, replay_blocked=True,
                 reason='Previous Ordo Mentium process exited. Partial work was preserved.',
                 interrupted_at=time.time())
    return True


def _blockers(supervisor, subagents, from_owner, *, drift=None, allow_drift=False,
              allow_pending=False, journal_error=None, only=None):
    blockers = []
    if journal_error:
        blockers.append(f'invalid transfer journal (preserved, not applied): {journal_error}')
    if supervisor is not None:
        for key in ('owner', 'branch', 'checkout', 'head'):
            if key not in supervisor:
                blockers.append(f'damaged supervisor record: missing {key!r}')
    for row in subagents:
        wid = row['subagent_id']
        if row['state'] is None:
            blockers.append(f'damaged subagent record {wid}: {row["error"]} (preserved, not overwritten)')
            continue
        relevant = wid in only if only is not None else \
            _in_current_session(row['state'], supervisor, from_owner)
        if not relevant:
            continue
        state = row['state']
        # A persisted 'running' under the project lock is an interrupted
        # subagent, not a live one: it no longer blocks takeover forever.  The
        # journaled transfer/archive-restart cancels it explicitly via
        # _cancel_interrupted.  Still-running verification, an unexported
        # candidate and unsettled billing below do block.
        verification = state.get('verification') or {}
        if isinstance(verification, dict) and verification.get('status') == 'running':
            blockers.append(f'subagent {wid} verification is still running')
        if state.get('export_pending') and not state.get('discarded_unexported'):
            blockers.append(f'subagent {wid} has an unexported isolated candidate (export_pending)')
        missing, no_generation, bill_error = _billing(row['directory'])
        if bill_error:
            blockers.append(f'subagent {wid} billing record damaged/unreadable: {bill_error}')
        elif missing or no_generation:
            blockers.append(
                f'subagent {wid} has uncertain billing ({missing} missing cost, '
                f'{no_generation} requests without a generation id)')
    if supervisor and not supervisor.get('closed'):
        if drift is None:
            drift = _drift(supervisor)
        if drift and drift['detected'] and not allow_drift:
            blockers.append(f'supervisor HEAD drift: {drift["detail"]}')
        pending = supervisor.get('pending') or {}
        if isinstance(pending, dict) and pending.get('status') == 'applying' and not allow_pending:
            blockers.append('supervisor integration is mid-apply (pending status "applying")')
        pver = pending.get('verification') or {} if isinstance(pending, dict) else {}
        if isinstance(pver, dict) and pver.get('status') == 'running':
            blockers.append('supervisor integration verification is still running')
    return blockers


def diagnose(runs, project_root=None):
    """Read-only status report.  Writes nothing and never repairs records."""
    runs = Path(runs)
    supervisor, subagents, damaged, journal, journal_error = _records(runs)
    drift = _drift(supervisor)
    subagent_views = []
    for row in subagents:
        state = row['state'] or {}
        missing, no_generation, bill_error = _billing(row['directory'])
        if bill_error:
            damaged.append({'file': str(row['directory'] / 'usage.json'), 'error': bill_error})
        verification = state.get('verification') or {}
        subagent_views.append({
            'subagent_id': row['subagent_id'], 'status': state.get('status'),
            'supervisor': state.get('supervisor'),
            'ownership_generation': state.get('ownership_generation'),
            'export_pending': bool(state.get('export_pending')) and not state.get('discarded_unexported'),
            'discarded_unexported': bool(state.get('discarded_unexported')),
            'verification_status': verification.get('status') if isinstance(verification, dict) else None,
            'missing_cost': missing, 'requests_without_generation_id': no_generation,
            'unresolved_charges': missing + no_generation,
            'damaged': bool(row['error']),
        })
    blockers = _blockers(supervisor, subagents, (supervisor or {}).get('owner'),
                         drift=drift, journal_error=journal_error)
    present = (runs / JOURNAL_NAME).is_file()
    if present and journal is not None:
        blockers.append('an interrupted transfer/restart journal is present; resume it '
                        'before any new transfer or MCP ownership write')
    return {
        'project': str(project_root) if project_root else None,
        'runs': str(runs),
        'supervisor': _supervisor_view(supervisor),
        'drift': drift,
        'retained': _retained(supervisor) if supervisor and not supervisor.get('closed') else None,
        'subagents': subagent_views,
        'unfinished_subagents': [w['subagent_id'] for w in subagent_views if w['status'] in UNFINISHED],
        'interrupted_subagents': [w['subagent_id'] for w in subagent_views if w['status'] == 'running'],
        'damaged': damaged,
        'transfer_journal': journal,
        'journal_error': journal_error,
        'transfer_in_progress': present,
        'blockers': blockers,
    }


def _relevant_ids(subagents, from_owner, only=None, supervisor=None):
    return [row['subagent_id'] for row in subagents if row['state'] and _valid_subagent_id(row['subagent_id'])
            and (row['subagent_id'] in only if only is not None
                 else _in_current_session(row['state'], supervisor, from_owner))]


def _check_journal_subagents(runs, subagents, journal):
    by_id = {row['subagent_id']: row for row in subagents}
    for wid in journal['subagents']:
        row = by_id.get(wid)
        if row is None or row['state'] is None:
            raise RecoveryError(f'journaled subagent {wid} is missing or damaged; refusing replay')
        if row['state'].get('supervisor') not in (journal['from'], journal['to']):
            raise RecoveryError(
                f'journaled subagent {wid} now belongs to {row["state"].get("supervisor")!r}, '
                'outside the journaled transfer; refusing replay')


def _check_transferred_journal_subagents(subagents, journal):
    """Fresh-start state only exists after journaled subagents were saved transferred."""
    by_id = {row['subagent_id']: row for row in subagents}
    for wid in journal['subagents']:
        row = by_id.get(wid)
        if row is None or row['state'] is None:
            raise RecoveryError(f'journaled subagent {wid} is missing or damaged; refusing replay')
        if row['state'].get('supervisor') != journal['to'] \
                or row['state'].get('ownership_generation') != journal['generation']:
            raise RecoveryError(
                f'journaled subagent {wid} was not saved to owner {journal["to"]!r} generation '
                f'{journal["generation"]} before fresh start; refusing repair')


def _finalize_archive_restart(runs, state, *, from_owner, to_owner, generation, retained):
    """Stamp generation/history on a fresh supervisor and persist if changed.

    Shared by the normal path (state just returned by integration.start) and
    journal resume after a crash before that save (the _records snapshot,
    current under the project lock). Conflicting history fails closed.
    """
    current_generation = state.get('ownership_generation')
    if current_generation is not None and (type(current_generation) is not int
                                           or current_generation not in (0, generation)):
        raise RecoveryError(
            f'archive-restart supervisor generation {current_generation!r} does not match '
            f'journal generation {generation}; refusing repair')
    history = state.get('owner_history', [])
    if not isinstance(history, list) or not all(isinstance(row, dict) for row in history):
        raise RecoveryError('archive-restart supervisor owner_history is damaged; refusing repair')
    entry = {'owner': from_owner, 'to_owner': to_owner, 'generation': generation,
             'at': time.time(), 'via': 'archive-restart',
             'previous_branch': retained.get('retained_branch'),
             'previous_head': retained.get('retained_head') or retained.get('recorded_head')}
    fields = ('owner', 'to_owner', 'generation', 'via', 'previous_branch', 'previous_head')
    found = False
    for row in history:
        if row.get('generation') != generation and row.get('via') != 'archive-restart':
            continue
        if any(row.get(field) != entry[field] for field in fields):
            raise RecoveryError(
                'archive-restart supervisor owner_history conflicts with the journaled '
                'restart; refusing repair')
        found = True
    changed = current_generation != generation
    state['ownership_generation'] = generation
    if not found:
        history.append(entry)
        changed = True
    state['owner_history'] = history
    if changed:
        integration.save(Path(runs) / 'supervisor.json', state)
    return state


def _slug(branch):
    return re.sub(r'[^A-Za-z0-9_-]', '-', str(branch).rsplit('/', 1)[-1]).strip('.-') or 'supervisor'


def _archive_prior(runs, supervisor):
    archive = Path(runs) / 'supervisor-history' / \
        f"{_slug(supervisor.get('branch', 'supervisor'))}-g{int(supervisor.get('ownership_generation', 0))}.json"
    integration.save(archive, copy.deepcopy(supervisor))
    return archive


def _apply_transfer(runs, *, from_owner, to_owner, generation, subagent_ids, supervisor_present):
    runs = Path(runs)
    for wid in subagent_ids:
        if not _valid_subagent_id(wid) or (runs / wid).resolve().parent != runs.resolve():
            raise RecoveryError(f'refusing to apply transfer to unsafe subagent id {wid!r}')
    if supervisor_present:
        current, error = _safe_load(runs / 'supervisor.json')
        if error or not isinstance(current, dict):
            raise RecoveryError(f'supervisor record unreadable during transfer: {error}')
        _archive_prior(runs, current)
    for wid in subagent_ids:
        file = runs / wid / 'status.json'
        state, error = _safe_load(file)
        if error or not isinstance(state, dict):
            raise RecoveryError(f'subagent {wid} record unreadable during transfer: {error}')
        if state.get('supervisor') == to_owner and state.get('ownership_generation') == generation \
                and state.get('status') != 'running':
            continue
        _cancel_interrupted(state)
        state['supervisor'] = to_owner
        state['ownership_generation'] = generation
        integration.save(file, state)
    if supervisor_present:
        state, error = _safe_load(runs / 'supervisor.json')
        if error or not isinstance(state, dict):
            raise RecoveryError(f'supervisor record unreadable during transfer: {error}')
        if state.get('owner') != to_owner:
            history = state.setdefault('owner_history', [])
            entry = {'owner': from_owner, 'to_owner': to_owner, 'generation': generation,
                     'at': time.time()}
            if entry not in history:
                history.append(entry)
            state['owner'] = to_owner
            state['ownership_generation'] = generation
            integration.save(runs / 'supervisor.json', state)
    journal = runs / JOURNAL_NAME
    if journal.is_file():
        journal.unlink()


def transfer(runs, new_owner, *, expect_owner=None):
    """Explicit owner transfer under the caller's project lock.  Caller holds the lock."""
    runs = Path(runs)
    if not isinstance(new_owner, str) or not new_owner.strip():
        raise RecoveryError('A new owner (supervising chat ID) is required')
    new_owner = new_owner.strip()
    supervisor, subagents, damaged, journal, journal_error = _records(runs)
    if journal_error:
        raise RecoveryError(f'Owner transfer refused: invalid transfer journal: {journal_error}',
                            [journal_error])
    if journal:
        if journal['kind'] != 'transfer':
            raise RecoveryError('An interrupted archive-restart is pending; resume that first')
        if journal['to'] != new_owner:
            raise RecoveryError('An interrupted owner transfer to a different owner is pending; '
                                'resume it to the journaled owner first')
        if expect_owner is not None and expect_owner != journal['from']:
            raise RecoveryError(f'stale expected owner {expect_owner!r}')
        _check_journal_subagents(runs, subagents, journal)
        from_owner, generation = journal['from'], journal['generation']
        subagent_ids = list(journal['subagents'])
        if supervisor and supervisor.get('owner') not in (from_owner, new_owner):
            raise RecoveryError('Supervisor owner changed outside the journaled transfer')
        blockers = _blockers(supervisor, subagents, from_owner, only=set(subagent_ids))
    else:
        if supervisor:
            if expect_owner is not None and supervisor.get('owner') != expect_owner:
                raise RecoveryError(
                    f'stale expected owner {expect_owner!r}: current supervisor owner is '
                    f'{supervisor.get("owner")!r}; refusing transfer')
            from_owner = expect_owner or supervisor.get('owner')
            generation = int(supervisor.get('ownership_generation', 0)) + 1
            if from_owner == new_owner and not supervisor.get('closed'):
                raise RecoveryError('New owner is already the current supervisor owner')
        else:
            owners = {row['state'].get('supervisor') for row in subagents if row['state']}
            owners.discard(None)
            if expect_owner is None:
                if len(owners) != 1:
                    raise RecoveryError('No supervisor record and subagent ownership is ambiguous; '
                                        'pass expect_owner explicitly')
                from_owner = owners.pop()
            elif expect_owner not in owners:
                raise RecoveryError(f'stale expected owner {expect_owner!r}: no subagent belongs to it')
            else:
                from_owner = expect_owner
            generation = 1 + max([int(row['state'].get('ownership_generation') or 0)
                                  for row in subagents if row['state']] or [0])
        subagent_ids = _relevant_ids(subagents, from_owner, supervisor=supervisor)
        if not supervisor and not subagent_ids:
            raise RecoveryError('Nothing to transfer: no supervisor record and no owned subagents')
        blockers = _blockers(supervisor, subagents, from_owner)
    if blockers:
        raise RecoveryError('Owner transfer refused: ' + '; '.join(blockers), blockers)
    if not journal:
        integration.save(runs / JOURNAL_NAME, {
            'kind': 'transfer', 'from': from_owner, 'to': new_owner,
            'generation': generation, 'subagents': subagent_ids, 'started_at': time.time()})
    _apply_transfer(runs, from_owner=from_owner, to_owner=new_owner, generation=generation,
                    subagent_ids=subagent_ids, supervisor_present=bool(supervisor))
    return {'from_owner': from_owner, 'to_owner': new_owner, 'generation': generation,
            'transferred_subagents': subagent_ids,
            'supervisor': _supervisor_view(_records(runs)[0])}


def archive_restart(runs, project_root=None, *, new_owner=None, expect_owner=None):
    """Preserve the old branch/checkout/work (dirty and pending included, untouched),
    then start a fresh session from the destination HEAD.  Returns the exact
    retained branch, checkout path and SHA."""
    runs = Path(runs)
    supervisor, subagents, damaged, journal, journal_error = _records(runs)
    if journal_error:
        raise RecoveryError(f'Archive-restart refused: invalid transfer journal: {journal_error}',
                            [journal_error])
    if journal and journal['kind'] == 'archive-restart':
        if new_owner and new_owner != journal['to']:
            raise RecoveryError('An interrupted archive-restart is pending for a different owner')
        if expect_owner is not None and expect_owner != journal['from']:
            raise RecoveryError(f'stale expected owner {expect_owner!r}')
        if supervisor and not supervisor.get('closed') and supervisor.get('branch') != journal['branch']:
            # Crash after integration.start: subagents were already saved
            # transferred before the fresh start, so only validate the resumed
            # snapshot (current under the lock) and finalize it before unlink.
            retained = {'retained_branch': journal.get('retained_branch') or journal['branch'],
                        'retained_checkout': journal.get('retained_checkout'),
                        'retained_head': journal.get('retained_head'),
                        'recorded_head': journal.get('recorded_head')}
            if supervisor.get('owner') != journal['to']:
                raise RecoveryError(
                    f'Journaled archive-restart resumed supervisor belongs to '
                    f'{supervisor.get("owner")!r}, not journaled owner {journal["to"]!r}; refusing repair')
            _check_transferred_journal_subagents(subagents, journal)
            state = _finalize_archive_restart(
                runs, supervisor, from_owner=journal['from'], to_owner=journal['to'],
                generation=journal['generation'], retained=retained)
            (runs / JOURNAL_NAME).unlink(missing_ok=True)
            return {**retained, 'archived_branch': retained['retained_branch'],
                    'archived_head': retained['retained_head'],
                    'from_owner': journal['from'], 'to_owner': journal['to'],
                    'generation': journal['generation'], 'resumed': True,
                    'supervisor': _supervisor_view(state)}
        if not supervisor:
            raise RecoveryError('Journaled archive-restart but the supervisor record is unreadable')
        _check_journal_subagents(runs, subagents, journal)
        old, from_owner = supervisor, journal['from']
        to_owner, generation = journal['to'], journal['generation']
        subagent_ids = list(journal['subagents'])
        blockers = _blockers(supervisor, subagents, from_owner, allow_drift=True,
                             allow_pending=True, only=set(subagent_ids))
        if blockers:
            raise RecoveryError('Archive-restart refused: ' + '; '.join(blockers), blockers)
        retained = {'retained_branch': journal.get('retained_branch') or supervisor.get('branch'),
                    'retained_checkout': journal.get('retained_checkout') or supervisor.get('checkout'),
                    'retained_head': journal.get('retained_head') or supervisor.get('head'),
                    'recorded_head': journal.get('recorded_head') or supervisor.get('head')}
    elif journal:
        raise RecoveryError('Finish the journaled transfer first')
    else:
        if not supervisor:
            raise RecoveryError('No supervisor record to archive')
        if expect_owner is not None and supervisor.get('owner') != expect_owner:
            raise RecoveryError(f'stale expected owner {expect_owner!r}')
        if not supervisor.get('checkout') or not Path(supervisor['checkout']).is_dir():
            raise RecoveryError('Supervisor checkout is missing; cannot preserve the retained work')
        old = supervisor
        from_owner = supervisor.get('owner')
        generation = int(supervisor.get('ownership_generation', 0)) + 1
        to_owner = new_owner or from_owner
        subagent_ids = _relevant_ids(subagents, from_owner, supervisor=supervisor)
        blockers = _blockers(supervisor, subagents, from_owner, allow_drift=True, allow_pending=True)
        if blockers:
            raise RecoveryError('Archive-restart refused: ' + '; '.join(blockers), blockers)
        retained = _retained(old)
        integration.save(runs / JOURNAL_NAME, {
            'kind': 'archive-restart', 'from': from_owner, 'to': to_owner,
            'generation': generation, 'branch': old.get('branch'), 'subagents': subagent_ids,
            'started_at': time.time(), **retained})
    destination = Path(project_root or old.get('destination') or '')
    if not destination.is_dir():
        raise RecoveryError(f'destination checkout is missing: {destination}')
    closed = copy.deepcopy(old)
    closed.update(closed=True, **retained)
    archive = _archive_prior(runs, closed)
    integration.save(runs / 'supervisor.json', closed)
    for wid in subagent_ids:
        file = runs / wid / 'status.json'
        state, error = _safe_load(file)
        if error or not isinstance(state, dict) or not _valid_subagent_id(wid):
            raise RecoveryError(f'subagent {wid} unreadable during archive-restart: {error}')
        if state.get('supervisor') != to_owner or state.get('ownership_generation') != generation \
                or state.get('status') == 'running':
            _cancel_interrupted(state)
            state['supervisor'] = to_owner
            state['ownership_generation'] = generation
            integration.save(file, state)
    state = integration.start(destination, runs / 'supervisor.json', to_owner)
    state = _finalize_archive_restart(
        runs, state, from_owner=from_owner, to_owner=to_owner,
        generation=generation, retained=retained)
    (runs / JOURNAL_NAME).unlink(missing_ok=True)
    return {**retained, 'archived_branch': retained['retained_branch'],
            'archived_head': retained['retained_head'], 'archive_file': str(archive),
            'from_owner': from_owner, 'to_owner': to_owner, 'generation': generation,
            'supervisor': _supervisor_view(state)}


def main(argv=None, *, runs_dir=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = ('status', 'diagnose', 'report', 'transfer', 'transfer-owner',
                'archive-restart', 'restart', 'archive')
    if argv and argv[0] in commands and len(argv) > 1:
        argv = [argv[1], argv[0], *argv[2:]]
    parser = argparse.ArgumentParser(
        prog='ordo-mentium recover',
        description='Read-only diagnosis, explicit owner transfer, and archive-restart recovery.')
    parser.add_argument('project', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status', aliases=['diagnose', 'report'], help='read-only diagnostic report')
    transfer_parser = sub.add_parser('transfer', aliases=['transfer-owner'],
                                     help='transfer ownership to a new supervising chat')
    transfer_parser.add_argument('new_owner_positional', nargs='?')
    transfer_parser.add_argument('--to', '--new-owner', dest='new_owner')
    transfer_parser.add_argument('--expect-owner', '--from-owner', dest='expect_owner')
    restart_parser = sub.add_parser('archive-restart', aliases=['restart', 'archive'],
                                    help='preserve the old branch/checkout and start fresh')
    restart_parser.add_argument('--new-owner', '--to', dest='new_owner')
    restart_parser.add_argument('--expect-owner', '--from-owner', dest='expect_owner')
    args = parser.parse_args(argv)
    args.command = {'diagnose': 'status', 'report': 'status', 'transfer-owner': 'transfer',
                    'restart': 'archive-restart', 'archive': 'archive-restart'}.get(
                        args.command, args.command)
    try:
        root, key = project.identify(args.project)
        runs = Path(runs_dir) if runs_dir else RUNTIME / 'projects' / key / 'runs'
        with locked_runs(runs):
            if args.command == 'status':
                print(json.dumps(diagnose(runs, root), indent=2))
                return 0
            if args.command == 'transfer':
                result = transfer(runs, args.new_owner or getattr(args, 'new_owner_positional', None),
                                  expect_owner=args.expect_owner)
            elif args.command == 'archive-restart':
                result = archive_restart(runs, root, new_owner=args.new_owner,
                                         expect_owner=args.expect_owner)
            else:  # pragma: no cover - argparse restricts choices
                parser.error(f'unknown command {args.command}')
            print(json.dumps(result, indent=2))
            return 0
    except RecoveryError as error:
        print(json.dumps({'error': str(error), 'blockers': error.blockers}, indent=2), file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError, KeyError) as error:
        print(json.dumps({'error': f'{type(error).__name__}: {error}'}, indent=2), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
