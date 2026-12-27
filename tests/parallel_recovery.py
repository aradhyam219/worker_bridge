"""Check parallel isolation and crash recovery against real OpenCode workers."""
import asyncio
import json
import uuid

from tests.mcp_stop_probe import connection
from worker_bridge.acp import RUNTIME
from worker_bridge.fixture import REPO
from worker_bridge.host import process_running


async def call(client, name, request_id, *, owner='supervisor-a', **arguments):
    _, send, receive = client
    await send('tools/call', {'name': name, 'arguments': arguments, '_meta': {'threadId': owner}}, request_id)
    result = await receive(request_id)
    if result.get('isError'):
        return True, result['content'][0]['text']
    return False, result.get('structuredContent') or json.loads(result['content'][0]['text'])


async def rejected(client, name, request_id, *, owner='supervisor-a', **arguments):
    _, send, receive = client
    await send('tools/call', {'name': name, 'arguments': arguments, '_meta': {'threadId': owner}}, request_id)
    result = await receive(request_id)
    assert result.get('isError'), result
    return result['content'][0]['text']


async def fixture_started(worktree):
    async with asyncio.timeout(45):
        while not all((worktree / name).exists() for name in ('parent.pid', 'child.pid', 'heartbeat')):
            await asyncio.sleep(0.15)
    pids = tuple(int((worktree / name).read_text()) for name in ('parent.pid', 'child.pid'))
    assert all(process_running(pid) for pid in pids)
    return pids


async def stopped(pids):
    async with asyncio.timeout(8):
        while any(process_running(pid) for pid in pids):
            await asyncio.sleep(0.15)


async def main():
    marker = REPO / f'user-untracked-{uuid.uuid4().hex}.txt'
    REPO.mkdir(parents=True, exist_ok=True)
    marker.write_text('Keep this user file in the source checkout.', encoding='utf-8')
    try:
        async with connection() as client:
            process, _, _ = client
            _, first = await call(client, 'worker_start', 2, assignment='First probe', backend='stop_probe')
            _, second = await call(client, 'worker_start', 3, assignment='Second probe', backend='stop_probe')
            first_id, second_id = first['worker_id'], second['worker_id']
            first_dir = RUNTIME / 'runs' / first_id / 'worktree'
            second_dir = RUNTIME / 'runs' / second_id / 'worktree'
            assert first_dir != second_dir

            error = await rejected(client, 'worker_start', 4, owner='supervisor-b', assignment='Competing chat')
            assert 'Another supervising chat owns' in error, error
            error = await rejected(client, 'worker_cancel', 5, owner='supervisor-b', worker_id=first_id)
            assert 'Another supervising chat owns' in error, error
            failed, third = await call(client, 'worker_start', 6, assignment='Third probe', backend='stop_probe')
            assert not failed and third['status'] == 'running', third
            third_id = third['worker_id']
            third_dir = RUNTIME / 'runs' / third_id / 'worktree'
            async with connection() as competing:
                error = await rejected(competing, 'worker_start', 2, assignment='Competing bridge')
                assert 'Another bridge process owns' in error, error
            print('Competing chats and bridge processes were rejected.', flush=True)

            _, status = await call(client, 'worker_wait', 7, worker_id=first_id, seconds=0)
            assert status['status'] == 'running'
            _, status = await call(client, 'worker_wait', 8, worker_id=second_id, seconds=0)
            assert status['status'] == 'running'
            worktrees = (first_dir, second_dir, third_dir)
            assert len(set(worktrees)) == len(worktrees)
            first_pids, second_pids, third_pids = await asyncio.gather(
                *(fixture_started(path) for path in worktrees))
            assert len(set(first_pids + second_pids + third_pids)) == 6
            assert marker.exists() and all(not (path / marker.name).exists() for path in worktrees)
            print('Three workers and their children are alive in separate worktrees.', flush=True)

            _, first = await call(client, 'worker_cancel', 9, worker_id=first_id)
            assert first['status'] == 'cancelled', first
            await stopped(first_pids)
            stopped_size = (first_dir / 'heartbeat').stat().st_size
            live_size = (second_dir / 'heartbeat').stat().st_size
            await asyncio.sleep(0.6)
            assert (first_dir / 'heartbeat').stat().st_size == stopped_size
            assert (second_dir / 'heartbeat').stat().st_size > live_size
            assert all(process_running(pid) for pid in second_pids + third_pids)
            print('Cancelling the first worker stopped only its process tree.', flush=True)

            process.kill()
            await process.wait()
            await stopped(second_pids + third_pids)
            old_status = json.loads((second_dir.parent / 'status.json').read_text(encoding='utf-8'))
            assert old_status['status'] == 'running', old_status

        async with connection() as fresh:
            error = await rejected(fresh, 'worker_wait', 2, owner='supervisor-b', worker_id=second_id, seconds=0)
            assert 'belongs to another supervising chat' in error, error
            _, inventory = await call(fresh, 'worker_list', 3)
            recovered = {row['worker_id']: row for row in inventory['workers']}
            for worker_id in (second_id, third_id):
                row = recovered[worker_id]
                assert row['status'] == 'cancelled' and 'Previous bridge exited' in row['reason'], row
            _, result = await call(fresh, 'worker_result', 4, worker_id=second_id)
            assert 'Kept in the worktree if this probe is interrupted.' in result['patch'], result
            current = json.loads((second_dir.parent / 'status.json').read_text(encoding='utf-8'))
            assert current['status'] == 'cancelled' and current['session'] == old_status['session']
            assert marker.read_text(encoding='utf-8') == 'Keep this user file in the source checkout.'
            print('A fresh bridge recorded the crash, preserved the partial patch, and did not replay the worker.', flush=True)

            _, group_a = await call(fresh, 'worker_start', 5, assignment='First group member', backend='stop_probe')
            _, group_b = await call(fresh, 'worker_start', 6, assignment='Second group member', backend='stop_probe')
            group_ids = [group_a['worker_id'], group_b['worker_id']]
            group_paths = [RUNTIME / 'runs' / member / 'worktree' for member in group_ids]
            group_pids = await asyncio.gather(*(fixture_started(path) for path in group_paths))
            _, send, _ = fresh
            await send('tools/call', {'name': 'worker_wait_group',
                       'arguments': {'worker_ids': [group_ids[0]], 'seconds': 20},
                       '_meta': {'threadId': 'supervisor-a'}}, 7)
            await asyncio.sleep(0.2)
            await send('notifications/cancelled', {'requestId': 7, 'reason': 'Supervisor interrupted'})
            await stopped(group_pids[0] + group_pids[1])
            async with asyncio.timeout(8):
                while True:
                    _, status = await call(fresh, 'worker_list', 8)
                    if all(row['status'] == 'cancelled' for row in status['workers']
                           if row['worker_id'] in group_ids):
                        break
                    await asyncio.sleep(0.15)
            assert all(row['status'] == 'cancelled' for row in status['workers']
                       if row['worker_id'] in group_ids), status
            print('Interrupting one group wait stopped both worker process trees.', flush=True)
    finally:
        marker.unlink(missing_ok=True)


if __name__ == '__main__':
    asyncio.run(main())
