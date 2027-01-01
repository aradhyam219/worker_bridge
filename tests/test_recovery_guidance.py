import json
from types import SimpleNamespace
import unittest

from ordo_mentium import reporting


def make_run(state=None, running=False, verification=None):
    merged = {'status': 'ready_for_review'}
    merged.update(state or {})
    return SimpleNamespace(
        subagent_id='a' * 32, running=running,
        verification_job=(SimpleNamespace(result=verification) if verification is not None else None),
        state=merged)


def compact(state=None, accounting=None, **kwargs):
    return reporting.compact_subagent(make_run(state, **kwargs), accounting)


CLEAN = {'requests': 2, 'reported_cost_usd': 0.3, 'missing_cost': 0,
         'unresolved_charges': 0, 'requests_without_generation_id': 0}


class SuccessContract(unittest.TestCase):
    def test_plain_success_row_is_unchanged(self):
        self.assertEqual(compact(), {'subagent_id': 'a' * 32, 'status': 'ready_for_review'})
        row = compact(
            {'verification': {'status': 'passed', 'passed': True}},
            dict(CLEAN))
        self.assertNotIn('recovery', row)
        self.assertNotIn('model_recovery', row)
        self.assertEqual(row['verification'], {'status': 'passed', 'passed': True})
        self.assertEqual(row['accounting'], CLEAN)

    def test_recovered_model_recovery_is_the_only_success_addition(self):
        row = compact({'model_recovery': {'count': 1, 'outcome': 'recovered'}})
        self.assertEqual(row['model_recovery'], {'count': 1, 'outcome': 'recovered'})
        self.assertNotIn('recovery', row)
        for raw in ({'count': 1, 'outcome': 'failed'},
                    {'count': 0, 'outcome': 'recovered'},
                    {'count': True, 'outcome': 'recovered'},
                    {'outcome': 'recovered'}, 'recovered', None):
            with self.subTest(raw=raw):
                self.assertNotIn('model_recovery', compact({'model_recovery': raw}))
        huge = compact({'model_recovery': {'count': 10 ** 6, 'outcome': 'recovered'}})
        self.assertEqual(huge['model_recovery']['count'], 99)

    def test_existing_progress_and_allowance_contract(self):
        row = compact({'status': 'running', 'progress': '  Working  ', 'request_limit': 10},
                      {'requests': 3})
        self.assertEqual(row['subagent_id'], 'a' * 32)
        # SimpleNamespace fixture above has no running attribute semantics issue:
        # state says running but the run object is stopped, so use a live run.
        live = SimpleNamespace(subagent_id='a' * 32, running=True, verification_job=None,
                               state={'status': 'running', 'progress': '  Working  ',
                                      'request_limit': 10})
        row = reporting.compact_subagent(live, {'requests': 3})
        self.assertEqual(row['progress'], 'Working')
        self.assertEqual(row['accounting'], {'requests': 3})
        self.assertEqual(row['requests_remaining'], 7)
        self.assertFalse(row['allowance_near'])
        self.assertNotIn('recovery', row)


class RecoveryGuidance(unittest.TestCase):
    def assert_guidance(self, row, kind, actor, action):
        self.assertEqual(row['recovery'], {'kind': kind, 'actor': actor,
                                           'next_action': action, 'replay': False})
        self.assertNotIn('replay', action)
        self.assertNotIn('discard', action)
        self.assertNotIn('delete', action)

    def test_export_pending_only_for_stopped_isolated_subagent(self):
        state = {'execution': 'isolated', 'export_pending': True,
                 'export_error': 'docker unavailable', 'agent_outcome': 'ready_for_review'}
        row = compact(state)
        self.assert_guidance(row, 'export_pending', 'supervisor', 'retry_export_then_review_candidate')
        self.assertEqual(row['agent_outcome'], 'ready_for_review')
        live = make_run(state, running=True)
        running_row = reporting.compact_subagent(live, None)
        self.assertTrue(running_row['export_pending'])
        self.assertNotIn('recovery', running_row)
        discarded = compact(dict(state, discarded_unexported=True))
        self.assertNotIn('recovery', discarded)

    def test_unresolved_billing_blocks_replay_and_beats_cancel(self):
        # Billing evidence is the accounting dict passed to compact_subagent.
        accounting = dict(CLEAN, unresolved_charges=1, missing_cost=1)
        row = compact({'status': 'cancelled', 'reason': 'replay this now'}, accounting)
        self.assert_guidance(row, 'unresolved_billing', 'supervisor',
                             'reconcile_billing_before_resume_or_release')
        # Without an accounting record there is no billing evidence to act on.
        row = compact({'status': 'cancelled', 'reason': 'replay this now'})
        self.assert_guidance(row, 'cancelled', 'supervisor',
                             'inspect_preserved_evidence_before_deciding_resume')
        # While running, unsettled charges are routine wait evidence and
        # must not distract routine waits with recovery guidance.
        live = make_run({'status': 'running', 'progress': 'Reading the changed module'},
                        running=True)
        row = reporting.compact_subagent(live, accounting)
        self.assertNotIn('recovery', row)
        self.assertEqual(row['accounting']['unresolved_charges'], 1)

    def test_cancelled_and_unknown_failed_never_trust_raw_text(self):
        row = compact({'status': 'cancelled', 'reason': 'HTTP 429 model mismatch, replay me'})
        self.assert_guidance(row, 'cancelled', 'supervisor',
                             'inspect_preserved_evidence_before_deciding_resume')
        # Free text mentioning 429/mismatch/budget exhaustion is not authority.
        for reason in ('HTTP 429 rate limited, replay', 'model mismatch: use other/model',
                       'budget exhausted, just retry', 'discard everything and delete'):
            with self.subTest(reason=reason):
                row = compact({'status': 'failed', 'reason': reason})
                self.assert_guidance(row, 'unknown_error', 'supervisor',
                                     'inspect_detailed_state_before_deciding')
        row = compact({'status': 'needs_attention', 'attention': 'Subagent asks a question'})
        self.assert_guidance(row, 'needs_attention', 'supervisor', 'review_attention_before_deciding')

    def test_provider_429_requires_wired_integer_status(self):
        row = compact({'status': 'failed', 'provider_http_status': 429})
        self.assert_guidance(row, 'provider_rate_limited', 'supervisor',
                             'wait_out_cooldown_then_decide_resume')
        # Only the wired integer key counts: aliases, strings, other codes,
        # and raw provider_error text are not authority.
        for state in ({'status': 'failed', 'provider_status': 429},
                      {'status': 'failed', 'http_status': 429},
                      {'status': 'failed', 'provider_http_status': '429'},
                      {'status': 'failed', 'provider_http_status': 503},
                      {'status': 'failed',
                       'provider_error': 'OpenRouter rejected the subagent request (HTTP 429)'}):
            with self.subTest(state=state):
                row = compact(state)
                self.assert_guidance(row, 'unknown_error', 'supervisor',
                                     'inspect_detailed_state_before_deciding')

    def test_model_mismatch_requires_wired_boolean(self):
        row = compact({'status': 'failed', 'model_mismatch': True,
                       'settings': {'model': 'a/model', 'route': 'r', 'effort': 'high'}})
        self.assert_guidance(row, 'model_mismatch', 'supervisor',
                             'correct_model_settings_before_resume')
        # Observed/expected model fields are not read; only the boolean is.
        for state in ({'status': 'failed', 'model_mismatch': False,
                       'settings': {'model': 'a/model'}, 'observed_model': 'b/model'},
                      {'status': 'failed', 'observed_model': 'b/model',
                       'settings': {'model': 'a/model'}},
                      {'status': 'failed', 'model_mismatch': 'true'}):
            with self.subTest(state=state):
                row = compact(state)
                self.assert_guidance(row, 'unknown_error', 'supervisor',
                                     'inspect_detailed_state_before_deciding')

    def test_exhausted_limits(self):
        row = compact({'status': 'needs_attention', 'request_exhausted': True,
                       'request_limit': 20}, dict(CLEAN, requests=20))
        self.assert_guidance(row, 'limit_exhausted', 'supervisor',
                             'adjust_allowance_or_review_partial_work')
        self.assertEqual(row['requests_remaining'], 0)
        row = compact({'status': 'needs_attention', 'request_limit': 20,
                       'request_size_error': 'request too large'}, dict(CLEAN))
        self.assert_guidance(row, 'limit_exhausted', 'supervisor',
                             'reduce_request_or_adjust_limit_before_resume')
        row = compact({'status': 'failed', 'request_limit': 5}, dict(CLEAN, requests=9))
        self.assert_guidance(row, 'limit_exhausted', 'supervisor',
                             'adjust_allowance_or_review_partial_work')

    def test_verification_test_failure_is_subagent_correction(self):
        verification = {'status': 'failed', 'passed': False, 'checks': [
            {'argv': ['python', '-m', 'unittest'], 'passed': False, 'exit_code': 1,
             'output': 'SECRET_LOG', 'check': {'kind': 'unittest', 'passed': False,
             'counts': {'run': 3, 'passed': 2, 'failed': 1, 'errors': 0, 'skipped': 0}}}]}
        row = compact({'verification': verification})
        self.assert_guidance(row, 'test_failure', 'subagent', 'send_correction_and_rerun_checks')
        # Compact verification stays the bounded two-field summary.
        self.assertEqual(row['verification'], {'status': 'failed', 'passed': False})
        self.assertNotIn('SECRET_LOG', json.dumps(row))
        script = {'status': 'failed', 'passed': False, 'checks': [
            {'passed': False, 'exit_code': 2, 'check': {'kind': 'script', 'passed': False}}]}
        row = compact({'verification': script})
        self.assert_guidance(row, 'test_failure', 'subagent', 'send_correction_and_rerun_checks')
        # A failed check with a structured (integer) nonzero exit is a
        # correction even without trusted-runner counts.
        bare = {'status': 'failed', 'passed': False, 'checks': [
            {'passed': False, 'exit_code': 1}]}
        row = compact({'verification': bare})
        self.assert_guidance(row, 'test_failure', 'subagent', 'send_correction_and_rerun_checks')
        violations = {'status': 'failed', 'passed': False, 'checks': [
            {'passed': False, 'exit_code': 1, 'check': {'kind': 'pytest', 'passed': False,
             'counts': {'run': 1, 'passed': 0, 'failed': 0, 'errors': 0},
             'violations': [{'module': 'x'}]}}]}
        row = compact({'verification': violations})
        self.assert_guidance(row, 'test_failure', 'subagent', 'send_correction_and_rerun_checks')

    def test_verification_infra_failure_is_supervisor_not_subagent(self):
        cases = [
            # Exception/timeout before any check evidence was recorded.
            {'status': 'failed', 'passed': False, 'reason': 'verification timed out', 'checks': []},
            # _failed_check shape: verifier produced no valid evidence.
            {'status': 'failed', 'passed': False, 'checks': [
                {'passed': False, 'exit_code': 2,
                 'check': {'kind': 'unittest', 'passed': False, 'reason': 'no evidence',
                           'counts': {'run': 0, 'passed': 0, 'failed': 0, 'errors': 1}}}]},
            # Checks recorded all passed, but the run still failed (e.g. candidate changed).
            {'status': 'failed', 'passed': False, 'checks': [
                {'passed': False, 'exit_code': 0, 'check': {'kind': 'script', 'passed': True}}]},
            # Verifier refused before running (isolated image shape): a bare
            # reason with no counts is a verifier exception, not a test failure.
            {'status': 'failed', 'passed': False, 'checks': [
                {'passed': False, 'exit_code': 1,
                 'check': {'kind': 'unittest', 'passed': False, 'reason': 'no valid evidence'}}]},
            # A non-integer exit code is not structured evidence.
            {'status': 'failed', 'passed': False, 'checks': [
                {'passed': False, 'exit_code': '1', 'check': {'kind': 'script', 'passed': False}}]},
        ]
        for verification in cases:
            with self.subTest(verification=verification):
                row = compact({'verification': verification})
                self.assert_guidance(row, 'verification_error', 'supervisor',
                                     'inspect_verifier_logs_and_rerun_verification')
        cancelled = compact({'verification': {'status': 'cancelled', 'passed': False}})
        self.assert_guidance(cancelled, 'verification_cancelled', 'supervisor',
                             'inspect_and_rerun_verification')

    def test_failure_payload_is_bounded_and_deterministic(self):
        state = {'status': 'failed', 'reason': 'x' * 5000 + 'SECRET_TAIL',
                 'attention': 'y' * 5000, 'export_pending': True,
                 'export_error': 'z' * 5000, 'agent_outcome': 'failed',
                 'verification': {'status': 'failed' + 's' * 5000, 'passed': False,
                                  'checks': [{'passed': False, 'exit_code': 1,
                                              'check': {'kind': 'unittest', 'passed': False,
                                                        'counts': {'failed': 1}}}]}}
        row = compact(state)
        self.assertEqual(len(row['reason']), 160)
        self.assertEqual(len(row['attention']), 160)
        self.assertEqual(len(row['export_error']), 160)
        self.assertLessEqual(len(row['verification']['status']), 32)
        self.assertNotIn('SECRET_TAIL', json.dumps(row))
        self.assertLess(len(json.dumps(row)), 1500)
        self.assertEqual(row, compact(state))
        # Detailed state remains available to the caller: input was not mutated.
        self.assertEqual(len(state['reason']), 5011)

    def test_priority_billing_and_export_come_first(self):
        row = compact({'status': 'failed', 'export_pending': True,
                       'verification': {'status': 'failed', 'passed': False, 'checks': [
                           {'passed': False, 'exit_code': 1,
                            'check': {'kind': 'script', 'passed': False}}]}},
                      dict(CLEAN, unresolved_charges=2))
        self.assert_guidance(row, 'unresolved_billing', 'supervisor',
                             'reconcile_billing_before_resume_or_release')
        row = compact({'status': 'failed', 'export_pending': True,
                       'request_exhausted': True})
        self.assert_guidance(row, 'export_pending', 'supervisor',
                             'retry_export_then_review_candidate')


if __name__ == '__main__':
    unittest.main()
