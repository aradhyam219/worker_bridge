import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from worker_bridge import server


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
            'active': {self.run.worker_id: self.run},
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
        result = await server.worker_wait_group(self.ctx, seconds=1)
        await task
        self.assertGreaterEqual(time.monotonic() - start, 0.8)
        self.assertGreater(self.run.lease_until, time.monotonic())
        self.assertEqual(result['events'], [])
        self.assertEqual(result['workers'][0]['progress'], 'Reading file')

    async def test_ready_event_and_review_window(self):
        await server.worker_wait_group(self.ctx, seconds=0)
        await server.worker_review_window(self.ctx, seconds=180)
        self.assertGreater(self.run.lease_until - time.monotonic(), 170)
        async def finish():
            await asyncio.sleep(0.1)
            self.run.state['status'] = 'ready_for_review'
            self.run.task.cancel()
        task = asyncio.create_task(finish())
        start = time.monotonic()
        result = await server.worker_wait_group(self.ctx, seconds=5)
        await task
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(result['events'][0]['status'], 'ready_for_review')

    async def test_expired_lease_cannot_be_revived(self):
        self.run.lease_until = time.monotonic() - 1
        expired = self.run.lease_until
        await server.worker_review_window(self.ctx, seconds=120)
        self.assertEqual(self.run.lease_until, expired)


if __name__ == '__main__':
    unittest.main()
