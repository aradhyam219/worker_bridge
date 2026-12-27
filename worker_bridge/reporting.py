"""Pure compact progress reporting helpers."""

from decimal import Decimal


WAIT_DELTA_FIELDS = ('requests', 'reported_cost_usd', 'missing_cost',
                     'unresolved_charges', 'requests_without_generation_id')
_COMPACT_ACCOUNTING_FIELDS = ('requests', 'reported_cost_usd', 'missing_cost',
                              'unresolved_charges', 'requests_without_generation_id')


def observed_status(run):
    """Status visible to supervisors while a run may still be finishing."""
    if getattr(run, 'running', False):
        return 'running'
    state = getattr(run, 'state', None) or {}
    return state.get('status')


def spending_milestone(cost):
    crossed = int(cost // 5) * 5
    next_milestone = crossed + 5
    return {'reached_through_usd': crossed, 'next_usd': next_milestone,
            'approaching_next': cost >= next_milestone - 1}


def accounting_snapshot(accounts, baseline=None):
    result = {worker_id: {field: account.get(field, 0) for field in WAIT_DELTA_FIELDS}
              for worker_id, account in (accounts or {}).items() if account}
    for worker_id, prior in (baseline or {}).items():
        if prior and worker_id not in result:
            result[worker_id] = {field: prior.get(field, 0) for field in WAIT_DELTA_FIELDS}
    return result


def accounting_deltas(accounts, baseline):
    baseline = baseline or {}
    totals = {field: Decimal(0) if field == 'reported_cost_usd' else 0
              for field in WAIT_DELTA_FIELDS}
    deltas = {}
    for worker_id, account in (accounts or {}).items():
        if not account:
            continue
        prior = baseline.get(worker_id) or {}
        delta = {}
        for field in WAIT_DELTA_FIELDS:
            if field == 'reported_cost_usd':
                change = Decimal(str(account.get(field, 0))) - Decimal(str(prior.get(field, 0)))
                delta[field] = float(change)
            else:
                change = account.get(field, 0) - prior.get(field, 0)
                delta[field] = change
            totals[field] += change
        deltas[worker_id] = delta
    totals['reported_cost_usd'] = float(totals['reported_cost_usd'])
    return deltas, totals


def compact_worker(run, accounting):
    state = getattr(run, 'state', None) or {}
    verification_job = getattr(run, 'verification_job', None)
    verification = verification_job.result if verification_job else state.get('verification')
    result = {'worker_id': run.worker_id, 'status': observed_status(run)}
    progress = str(state.get('progress') or '').strip()
    if progress:
        result['progress'] = progress[:160]
    for field in ('reason', 'attention'):
        if state.get(field):
            result[field] = state[field]
    if state.get('export_pending'):
        result['export_pending'] = True
        if state.get('export_error'):
            result['export_error'] = state['export_error']
        # Actionable evidence while still running: the finished prompt outcome
        # is preserved internally and published when the task ends.
        outcome = state.get('agent_outcome') or getattr(run, '_agent_status', None)
        if outcome:
            result['agent_outcome'] = outcome
    if isinstance(verification, dict) and verification:
        result['verification'] = {'status': verification.get('status'),
                                  'passed': verification.get('passed')}
    if accounting:
        result['accounting'] = {key: accounting[key] for key in _COMPACT_ACCOUNTING_FIELDS
                                if key in accounting}
        limit = state.get('request_limit')
        if limit and 'requests' in accounting:
            result['requests_remaining'] = max(0, limit - accounting['requests'])
            result['allowance_near'] = result['requests_remaining'] <= min(10, max(1, limit // 5))
    return result
