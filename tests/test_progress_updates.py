import asyncio
import inspect
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from worker_bridge import reporting, server
from worker_bridge.telemetry import token_accounting


def make_account(requests, cost, missing=0, no_id=0):
    return {'requests': requests, 'reported_cost_usd': cost,
            'generations_with_usage': requests, 'requests_without_usage': 0,
            'requests_without_generation_id': no_id,
            'unresolved_charges': missing + no_id, 'missing_cost': missing}


class ProgressUpdates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.owners = {'a': 'progress-owner-a', 'b': 'progress-owner-b'}
        self.accounts = {'a' * 32: make_account(2, 0.3, missing=1),
                         'b' * 32: make_account(1, 0.1)}
        self.runs = {}
        self.tasks = []
        for key, owner in self.owners.items():
            worker_id = key * 32
            run = server.Run(worker_id, Path(self.temp.name),
                             {'status': 'running', 'supervisor': owner, 'reason': None,
                              'target': 'project', 'progress': 'Starting work'})
            run.task = asyncio.create_task(asyncio.sleep(60))
            self.tasks.append(run.task)
            self.runs[owner] = run
        self.addAsyncCleanup(self.stop_tasks)

        def fake_accounting(run, include_tokens=True):
            result = dict(self.accounts[run.worker_id])
            if include_tokens:
                result['tokens'] = token_accounting([], result['requests'])
            return result

        def selected(owner, worker_ids=None):
            return [self.runs[owner]]

        patches = {
            'RUNS': Path(self.temp.name), 'PROJECT_ROOT': Path(self.temp.name),
            'active': {run.worker_id: run for run in self.runs.values()},
            'project': server.Project(), 'group_observations': {},
            'integration_check': None, 'selected_runs': selected,
            'worker_accounting': fake_accounting,
            'reconcile_worker_costs': lambda owner, runs: None,
        }
        for name, value in patches.items():
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def stop_tasks(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def ctx(self, owner):
        return SimpleNamespace(request_context=SimpleNamespace(
            meta=SimpleNamespace(model_extra={'threadId': owner})))

    async def test_routine_wait_reports_progress_and_deltas_without_waking(self):
        run = self.runs[self.owners['a']]
        run.lease_until = time.monotonic() + 0.15
        first = await server.worker_wait_group(self.ctx(self.owners['a']), seconds=0)
        self.assertEqual(first['workers'][0]['delta']['requests'], 0)
        self.accounts[run.worker_id] = make_account(5, 0.85, missing=1)

        async def progress():
            await asyncio.sleep(0.1)
            run.state['progress'] = 'Reading the changed module'

        task = asyncio.create_task(progress())
        start = time.monotonic()
        result = await server.worker_wait_group(self.ctx(self.owners['a']), seconds=1)
        await task
        self.assertGreaterEqual(time.monotonic() - start, 0.8)
        self.assertGreater(run.lease_until, time.monotonic() + 30)
        self.assertEqual(result['events'], [])
        row = result['workers'][0]
        self.assertEqual(row['progress'], 'Reading the changed module')
        self.assertEqual(row['accounting']['requests'], 5)
        self.assertEqual(row['accounting']['unresolved_charges'], 1)
        self.assertEqual(row['delta']['requests'], 3)
        self.assertAlmostEqual(row['delta']['reported_cost_usd'], 0.55)
        self.assertEqual(row['delta']['unresolved_charges'], 0)
        self.assertEqual(result['costs']['total']['requests'], 5)
        self.assertAlmostEqual(result['costs']['total']['reported_cost_usd'], 0.85)
        self.assertEqual(result['costs']['delta']['requests'], 3)
        self.assertAlmostEqual(result['costs']['delta']['reported_cost_usd'], 0.55)
        self.assertEqual(set(result['costs']['total']), {
            'requests', 'generations_with_usage', 'requests_without_usage',
            'requests_without_generation_id', 'unresolved_charges', 'missing_cost',
            'reported_cost_usd', 'tokens'})
        self.assertEqual(result['costs']['total']['unresolved_charges'], 1)
        self.assertEqual(set(row['delta']), set(server.WAIT_DELTA_FIELDS))
        self.assertEqual(set(result['costs']['delta']), set(server.WAIT_DELTA_FIELDS))

    async def test_default_wait_is_below_client_timeout_and_bound_is_kept(self):
        self.assertLess(server.DEFAULT_WAIT_SECONDS, 25)
        self.assertEqual(server.WAIT_SECONDS, 120)
        default = inspect.signature(server.worker_wait_group).parameters['seconds'].default
        self.assertEqual(default, server.DEFAULT_WAIT_SECONDS)

    async def test_interrupted_wait_does_not_lose_charges(self):
        owner = self.owners['a']
        run = self.runs[owner]
        await server.worker_wait_group(self.ctx(owner), seconds=0)
        self.accounts[run.worker_id] = make_account(4, 0.7, missing=2)
        waiting = asyncio.create_task(server.worker_wait_group(self.ctx(owner), seconds=5))
        await asyncio.sleep(0.15)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        result = await server.worker_wait_group(self.ctx(owner), seconds=0)
        row = result['workers'][0]
        self.assertEqual(row['delta']['requests'], 2)
        self.assertAlmostEqual(row['delta']['reported_cost_usd'], 0.4)
        self.assertEqual(row['delta']['unresolved_charges'], 1)
        self.assertEqual(row['accounting']['unresolved_charges'], 2)
        settled = await server.worker_wait_group(self.ctx(owner), seconds=0)
        self.assertEqual(settled['workers'][0]['delta']['requests'], 0)

    async def test_deltas_are_per_chat_and_detailed_remains_available(self):
        owner_a = self.owners['a']
        owner_b = self.owners['b']
        await server.worker_wait_group(self.ctx(owner_a), seconds=0)
        await server.worker_wait_group(self.ctx(owner_b), seconds=0)
        self.accounts[self.runs[owner_a].worker_id] = make_account(5, 0.9, missing=1)
        self.accounts[self.runs[owner_b].worker_id] = make_account(2, 0.35)
        result_a = await server.worker_wait_group(self.ctx(owner_a), seconds=0)
        self.assertEqual(result_a['workers'][0]['delta']['requests'], 3)
        result_b = await server.worker_wait_group(self.ctx(owner_b), seconds=0, detailed=True)
        self.assertEqual(result_b['workers'][0]['status'], 'running')
        self.assertEqual(result_b['workers'][0]['progress'], 'Starting work')
        self.assertEqual(result_b['costs']['delta']['requests'], 1)
        self.assertAlmostEqual(result_b['costs']['delta']['reported_cost_usd'], 0.25)
        self.accounts[self.runs[owner_a].worker_id] = make_account(6, 1.1, missing=1)
        again_a = await server.worker_wait_group(self.ctx(owner_a), seconds=0)
        self.assertEqual(again_a['workers'][0]['delta']['requests'], 1)

    async def test_missing_account_preserves_baseline_for_repeated_wait(self):
        owner = self.owners['a']
        run = self.runs[owner]
        await server.worker_wait_group(self.ctx(owner), seconds=0)
        run.state['target'] = 'pilot'
        missing = await server.worker_wait_group(self.ctx(owner), seconds=0)
        self.assertNotIn('delta', missing['workers'][0])
        run.state['target'] = 'project'
        self.accounts[run.worker_id] = make_account(4, 0.7, missing=1)
        restored = await server.worker_wait_group(self.ctx(owner), seconds=0)
        self.assertEqual(restored['workers'][0]['delta']['requests'], 2)
        self.assertAlmostEqual(restored['workers'][0]['delta']['reported_cost_usd'], 0.4)

    async def test_compact_progress_is_small_and_legacy_observation_is_accepted(self):
        owner = self.owners['a']
        run = self.runs[owner]
        run.state['progress'] = 'x' * 500
        compact = server.compact_worker(run, None)
        self.assertEqual(len(compact['progress']), 160)
        states = {run.worker_id: ('running', None, None, None, False)}
        server.group_observations[owner] = (states, None, 0, False)
        result = await server.worker_wait_group(self.ctx(owner), seconds=0)
        self.assertEqual(result['workers'][0]['delta']['requests'], 2)
        self.assertAlmostEqual(result['workers'][0]['delta']['reported_cost_usd'], 0.3)


class ReportingHelpers(unittest.TestCase):
    def test_server_aliases_reporting_helpers(self):
        self.assertIs(server.compact_worker, reporting.compact_worker)
        self.assertIs(server.accounting_deltas, reporting.accounting_deltas)
        self.assertIs(server.accounting_snapshot, reporting.accounting_snapshot)
        self.assertIs(server.spending_milestone, reporting.spending_milestone)
        self.assertIs(server.observed_status, reporting.observed_status)
        self.assertIs(server.WAIT_DELTA_FIELDS, reporting.WAIT_DELTA_FIELDS)

    def test_spending_milestone_boundaries(self):
        self.assertEqual(reporting.spending_milestone(0),
                         {'reached_through_usd': 0, 'next_usd': 5, 'approaching_next': False})
        self.assertTrue(reporting.spending_milestone(4)['approaching_next'])
        self.assertEqual(reporting.spending_milestone(5)['reached_through_usd'], 5)
        self.assertFalse(reporting.spending_milestone(5)['approaching_next'])
        self.assertTrue(reporting.spending_milestone(9.99)['approaching_next'])

    def test_compact_worker_without_or_with_partial_account(self):
        run = SimpleNamespace(worker_id='a' * 32, running=False, verification_job=None,
                              state={'status': 'running', 'progress': '  Working  ',
                                     'request_limit': 10})
        compact = reporting.compact_worker(run, None)
        self.assertEqual(compact['progress'], 'Working')
        self.assertNotIn('accounting', compact)
        partial = reporting.compact_worker(run, {'requests': 3})
        self.assertEqual(partial['accounting'], {'requests': 3})
        self.assertEqual(partial['requests_remaining'], 7)
        self.assertFalse(partial['allowance_near'])

    def test_deltas_skip_absent_accounts_and_preserve_them_across_selections(self):
        worker_a = 'a' * 32
        worker_b = 'b' * 32
        baseline = reporting.accounting_snapshot(
            {worker_a: make_account(2, 0.3, missing=1), worker_b: make_account(1, 0.1)})
        selected = {worker_a: make_account(5, 0.9, missing=1), worker_b: {}}
        deltas, totals = reporting.accounting_deltas(selected, baseline)
        self.assertNotIn(worker_b, deltas)
        self.assertEqual(deltas[worker_a]['requests'], 3)
        self.assertEqual(totals['requests'], 3)
        self.assertAlmostEqual(totals['reported_cost_usd'], 0.6)
        next_baseline = reporting.accounting_snapshot(selected, baseline)
        self.assertEqual(next_baseline[worker_b]['requests'], 1)
        both = {worker_a: make_account(5, 0.9, missing=1), worker_b: make_account(2, 0.35)}
        later, later_totals = reporting.accounting_deltas(both, next_baseline)
        self.assertEqual(later[worker_a]['requests'], 0)
        self.assertEqual(later[worker_b]['requests'], 1)
        self.assertAlmostEqual(later[worker_b]['reported_cost_usd'], 0.25)
        self.assertEqual(later_totals['requests'], 1)


if __name__ == '__main__':
    unittest.main()
