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
    result = {subagent_id: {field: account.get(field, 0) for field in WAIT_DELTA_FIELDS}
              for subagent_id, account in (accounts or {}).items() if account}
    for subagent_id, prior in (baseline or {}).items():
        if prior and subagent_id not in result:
            result[subagent_id] = {field: prior.get(field, 0) for field in WAIT_DELTA_FIELDS}
    return result


def accounting_deltas(accounts, baseline):
    baseline = baseline or {}
    totals = {field: Decimal(0) if field == 'reported_cost_usd' else 0
              for field in WAIT_DELTA_FIELDS}
    deltas = {}
    for subagent_id, account in (accounts or {}).items():
        if not account:
            continue
        prior = baseline.get(subagent_id) or {}
        delta = {}
        for field in WAIT_DELTA_FIELDS:
            if field == 'reported_cost_usd':
                change = Decimal(str(account.get(field, 0))) - Decimal(str(prior.get(field, 0)))
                delta[field] = float(change)
            else:
                change = account.get(field, 0) - prior.get(field, 0)
                delta[field] = change
            totals[field] += change
        deltas[subagent_id] = delta
    totals['reported_cost_usd'] = float(totals['reported_cost_usd'])
    return deltas, totals


_TEXT_LIMIT = 160
_STATUS_LIMIT = 32
_MODEL_RECOVERY_COUNT_LIMIT = 99


def _bounded_text(value, limit=_TEXT_LIMIT):
    return value[:limit] if isinstance(value, str) and value else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    return None if value != value else value  # drop NaN


def _positive(value):
    number = _number(value)
    return number is not None and number > 0


def _guidance(kind, actor, next_action):
    # Fixed tokens only: never copied from raw error text, and never a
    # blind replay (uncertain billing/cancel/budget may already be charged).
    return {'kind': kind, 'actor': actor, 'next_action': next_action, 'replay': False}


def _limit_action(state, accounting):
    """Next action for an exhausted/size limit, from real state/accounting keys."""
    if state.get('request_exhausted') is True:
        return 'adjust_allowance_or_review_partial_work'
    if state.get('request_size_error'):
        return 'reduce_request_or_adjust_limit_before_resume'
    limit = _number(state.get('request_limit'))
    requests = _number(accounting.get('requests')) if isinstance(accounting, dict) else None
    if limit is not None and requests is not None and limit > 0 and requests >= limit:
        return 'adjust_allowance_or_review_partial_work'
    return None


def _verification_guidance(verification):
    if not isinstance(verification, dict) or not verification:
        return None
    status = verification.get('status')
    if status == 'cancelled':
        return _guidance('verification_cancelled', 'supervisor', 'inspect_and_rerun_verification')
    if verification.get('passed') is not False and status != 'failed':
        return None
    checks = verification.get('checks')
    if isinstance(checks, (list, tuple)):
        for check in checks:
            if not isinstance(check, dict) or check.get('passed') is not False:
                continue
            inner = check.get('check') if isinstance(check.get('check'), dict) else {}
            counts = inner.get('counts') if isinstance(inner.get('counts'), dict) else {}
            # Actual test evidence (trusted runner counts / violations /
            # a failed check with a structured nonzero exit), not stdout
            # or free-text reasons. Verifier-only shapes (no test ran:
            # errors with run == 0, or a bare reason with no counts)
            # fall through to the supervisor review below.
            if _positive(counts.get('failed')) or inner.get('violations'):
                return _guidance('test_failure', 'subagent', 'send_correction_and_rerun_checks')
            exit_code = check.get('exit_code')
            verifier_only = (counts.get('run') == 0 and _positive(counts.get('errors'))) \
                or (inner.get('reason') and not counts)
            if type(exit_code) is int and exit_code != 0 and not verifier_only:
                return _guidance('test_failure', 'subagent', 'send_correction_and_rerun_checks')
    # Failed/cancelled-by-exception with no failing-test evidence (no checks,
    # verifier errors only, or timeout/candidate-changed): infra, not subagent.
    return _guidance('verification_error', 'supervisor', 'inspect_verifier_logs_and_rerun_verification')


def _recovery_guidance(status, state, verification, accounting):
    """Deterministic guidance for a stopped subagent, by structured evidence.

    Only real state/accounting keys are read: unresolved charges come from
    the accounting dict; model mismatch and provider rate limiting come
    from the wired ``model_mismatch`` boolean / ``provider_http_status`` int.
    Raw reason/attention/export/provider text is never parsed as authority.
    Returns None for running/plain-success rows.
    """
    if isinstance(accounting, dict) and any(
            _positive(accounting.get(field))
            for field in ('unresolved_charges', 'missing_cost', 'requests_without_generation_id')):
        return _guidance('unresolved_billing', 'supervisor',
                         'reconcile_billing_before_resume_or_release')
    if state.get('export_pending') and not state.get('discarded_unexported'):
        return _guidance('export_pending', 'supervisor', 'retry_export_then_review_candidate')
    if state.get('model_mismatch') is True:
        return _guidance('model_mismatch', 'supervisor', 'correct_model_settings_before_resume')
    if type(state.get('provider_http_status')) is int and state.get('provider_http_status') == 429:
        return _guidance('provider_rate_limited', 'supervisor', 'wait_out_cooldown_then_decide_resume')
    action = _limit_action(state, accounting)
    if action:
        return _guidance('limit_exhausted', 'supervisor', action)
    guidance = _verification_guidance(verification)
    if guidance:
        return guidance
    if status == 'cancelled':
        return _guidance('cancelled', 'supervisor', 'inspect_preserved_evidence_before_deciding_resume')
    if status == 'needs_attention':
        return _guidance('needs_attention', 'supervisor', 'review_attention_before_deciding')
    if status == 'failed':
        return _guidance('unknown_error', 'supervisor', 'inspect_detailed_state_before_deciding')
    return None


def _setup_recovery(raw):
    if not isinstance(raw, dict) or raw.get('outcome') != 'recovered':
        return None
    count = raw.get('count')
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return None
    return {'count': min(count, _MODEL_RECOVERY_COUNT_LIMIT), 'outcome': 'recovered'}


def compact_subagent(run, accounting):
    state = getattr(run, 'state', None) or {}
    if not isinstance(state, dict):
        state = {}
    verification_job = getattr(run, 'verification_job', None)
    verification = getattr(verification_job, 'result', None) if verification_job \
        else state.get('verification')
    result = {'subagent_id': run.subagent_id, 'status': observed_status(run)}
    progress = str(state.get('progress') or '').strip()
    if progress:
        result['progress'] = progress[:160]
    for field in ('reason', 'attention'):
        text = _bounded_text(state.get(field))
        if text:
            result[field] = text
    if state.get('export_pending'):
        result['export_pending'] = True
        text = _bounded_text(state.get('export_error'))
        if text:
            result['export_error'] = text
        # Actionable evidence while still running: the finished prompt outcome
        # is preserved internally and published when the task ends.
        outcome = state.get('agent_outcome') or getattr(run, '_agent_status', None)
        text = _bounded_text(outcome, _STATUS_LIMIT)
        if text:
            result['agent_outcome'] = text
    if isinstance(verification, dict) and verification:
        result['verification'] = {'status': _bounded_text(verification.get('status'), _STATUS_LIMIT),
                                  'passed': verification.get('passed')
                                  if isinstance(verification.get('passed'), bool) else None}
    if isinstance(accounting, dict) and accounting:
        result['accounting'] = {key: accounting[key] for key in _COMPACT_ACCOUNTING_FIELDS
                                if key in accounting and _number(accounting[key]) is not None}
        limit = _number(state.get('request_limit'))
        requests = _number(accounting.get('requests'))
        if limit and requests is not None:
            result['requests_remaining'] = max(0, limit - requests)
            result['allowance_near'] = result['requests_remaining'] <= min(10, max(1, limit // 5))
    for field in ('model_recovery', 'crash_recovery'):
        recovery = _setup_recovery(state.get(field))
        if recovery:
            result[field] = recovery
    if not getattr(run, 'running', False):
        guidance = _recovery_guidance(result['status'], state, verification, accounting)
        if guidance:
            result['recovery'] = guidance
    return result
