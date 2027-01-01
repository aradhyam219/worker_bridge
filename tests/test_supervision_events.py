import asyncio
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from ordo_mentium import server


class SupervisionEvents(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.owner = 'test-owner'
        self.ctx = SimpleNamespace(request_context=SimpleNamespace(
            meta=SimpleNamespace(model_extra={'threadId': self.owner})))
        self.run = server.Run('0' * 32, Path(self.temp.name),
                              {'status': 'running', 'supervisor': self.owner})
        self.run.task = asyncio.create_task(asyncio.sleep(20))
        self.addAsyncCleanup(self.stop)
        for name, value in {
            'RUNS': Path(self.temp.name), 'PROJECT_ROOT': None,
            'active': {self.run.subagent_id: self.run},
            'project': server.Project(), 'group_observations': {},
            'integration_check': None,
            'selected_runs': lambda owner, ids: [self.run],
        }.items():
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def stop(self):
        self.run.task.cancel()
        await asyncio.gather(self.run.task, return_exceptions=True)

    async def test_routine_progress_does_not_wake_wait(self):
        self.run.lease_until = time.monotonic() + 0.15
        async def progress():
            await asyncio.sleep(0.1)
            self.run.state['progress'] = 'Reading file'
        task = asyncio.create_task(progress())
        start = time.monotonic()
        result = await server.subagent_wait_group(self.ctx, seconds=1)
        await task
        self.assertGreaterEqual(time.monotonic() - start, 0.8)
        self.assertGreater(self.run.lease_until, time.monotonic())
        self.assertEqual(result['events'], [])
        self.assertEqual(result['subagents'][0]['progress'], 'Reading file')

    async def test_ready_event_and_review_window(self):
        await server.subagent_wait_group(self.ctx, seconds=0)
        await server.subagent_review_window(self.ctx, seconds=180)
        self.assertGreater(self.run.lease_until - time.monotonic(), 170)
        async def finish():
            await asyncio.sleep(0.1)
            self.run.state['status'] = 'ready_for_review'
            self.run.task.cancel()
        task = asyncio.create_task(finish())
        start = time.monotonic()
        result = await server.subagent_wait_group(self.ctx, seconds=5)
        await task
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(result['events'][0]['status'], 'ready_for_review')

    def write_accounting(self, rows):
        server.write_usage(self.run.directory / 'usage.json',
                           {row['generation']: row for row in rows})
        (self.run.directory / 'request-count.txt').write_text(
            str(len(rows)), encoding='ascii')

    def mixed_rows(self):
        return [
            {'generation': 'gen-foreign-legacy', 'route': 'opencode-foreign',
             'usage': {'cost': 0}},
            {'generation': 'gen-foreign-catalog', 'route': 'opencode-foreign',
             'cost_source': 'foreign_catalog', 'usage': {'cost': 0.01}},
            {'generation': 'gen-foreign-response', 'route': 'opencode-foreign',
             'cost_source': 'foreign_response', 'usage': {'cost': 0}},
            {'generation': 'gen-paid', 'route': 'meta', 'usage': {'cost': 0.25}},
        ]

    async def test_subagent_accounting_preserves_mixed_totals(self):
        self.write_accounting(self.mixed_rows())
        account = server.subagent_accounting(self.run)
        # Exact key set proves no extra counter field is present.
        self.assertEqual(set(account), {
            'requests', 'generations_with_usage', 'requests_without_usage',
            'requests_without_generation_id', 'unresolved_charges',
            'reported_cost_usd', 'missing_cost', 'ledger', 'tokens'})
        self.assertAlmostEqual(account['reported_cost_usd'], 0.26)
        self.assertEqual(account['requests'], 4)
        self.assertEqual(account['generations_with_usage'], 4)
        self.assertEqual(account['requests_without_generation_id'], 0)
        self.assertEqual(account['missing_cost'], 0)
        self.assertEqual(account['unresolved_charges'], 0)
        # The live gateway record view counts the same rows the same way.
        self.run.gateway = SimpleNamespace(
            lock=threading.Lock(),
            records={row['generation']: row for row in self.mixed_rows()},
            requests=4)
        self.assertAlmostEqual(
            server.subagent_accounting(self.run)['reported_cost_usd'], 0.26)

    async def test_subagent_accounting_paid_only_totals(self):
        self.write_accounting([
            {'generation': 'gen-paid-1', 'route': 'meta', 'usage': {'cost': 0.1}},
            {'generation': 'gen-paid-2', 'route': 'meta',
             'cost_source': 'generation', 'usage': {'cost': 0.2}},
        ])
        account = server.subagent_accounting(self.run)
        self.assertAlmostEqual(account['reported_cost_usd'], 0.3)
        self.assertEqual(account['unresolved_charges'], 0)

    async def test_subagent_costs_total_preserves_paid_totals(self):
        self.write_accounting(self.mixed_rows())
        self.run.state.update(target='project', settings={
            'model': 'meta/muse-ember-1.1', 'route': 'meta', 'effort': 'high'})
        with patch.object(server, 'PROJECT_ROOT', Path(self.temp.name)):
            result = await server.subagent_costs(self.ctx)
        self.assertEqual(set(result['total']), {
            'requests', 'generations_with_usage', 'requests_without_usage',
            'requests_without_generation_id', 'unresolved_charges', 'missing_cost',
            'reported_cost_usd', 'tokens'})
        self.assertAlmostEqual(result['total']['reported_cost_usd'], 0.26)
        self.assertEqual(result['total']['unresolved_charges'], 0)
        self.assertEqual(result['total']['missing_cost'], 0)

    async def test_group_wait_total_preserves_paid_totals(self):
        self.write_accounting(self.mixed_rows())
        self.run.state['target'] = 'project'
        with patch.object(server, 'PROJECT_ROOT', Path(self.temp.name)):
            result = await server.subagent_wait_group(self.ctx, seconds=0)
        self.assertEqual(set(result['costs']['total']), {
            'requests', 'generations_with_usage', 'requests_without_usage',
            'requests_without_generation_id', 'unresolved_charges', 'missing_cost',
            'reported_cost_usd', 'tokens'})
        self.assertAlmostEqual(result['costs']['total']['reported_cost_usd'], 0.26)
        self.assertEqual(result['costs']['total']['unresolved_charges'], 0)
        self.assertEqual(result['costs']['total']['missing_cost'], 0)

    async def test_reconcile_skips_reserved_prefix_foreign_receipts(self):
        self.write_accounting([
            {'generation': 'gen-foreign-missing', 'route': 'opencode-foreign',
             'usage': {'cost': None}},
        ])
        run = SimpleNamespace(directory=self.run.directory, subagent_id='f' * 32,
                              running=False)
        with patch.object(server, 'generation_costs') as lookup:
            server.reconcile_subagent_costs('reconcile-owner', [run])
        lookup.assert_not_called()
        self.assertNotIn('reconcile-owner', server.reconciliation_tasks)

    async def test_subagent_models_rejects_reserved_model_before_network(self):
        with patch.object(server, 'catalog') as lookup, \
                patch.object(server, 'model_settings') as settings:
            with self.assertRaises(ValueError):
                await server.subagent_models(model='opencode/some-model')
        lookup.assert_not_called()
        settings.assert_not_called()

    async def test_expired_lease_cannot_be_revived(self):
        self.run.lease_until = time.monotonic() - 1
        expired = self.run.lease_until
        await server.subagent_review_window(self.ctx, seconds=120)
        self.assertEqual(self.run.lease_until, expired)


if __name__ == '__main__':
    unittest.main()
