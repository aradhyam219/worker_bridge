"""Synthetic, unpaid isolation checks. Requires the prepared local Docker image."""
import asyncio
from contextlib import suppress
import json
from pathlib import Path
import tempfile
import tarfile
import io
import subprocess

from ordo_mentium.fixture import git
from ordo_mentium.fixture_script import tool_call
from ordo_mentium.isolation import IsolatedWorkspace, docker, extract_snapshot, sync_mirror
from ordo_mentium.provider import ScriptedProvider, config


def rejects_bad_archive(root):
    for i, name in enumerate(('../escape', '.git/config', 'dir/../x', 'NUL', 'link')):
        tar = root / f'{i}.tar'
        with tarfile.open(tar, 'w') as stream:
            info = tarfile.TarInfo(name)
            if name == 'link':
                info.type = tarfile.SYMTYPE
                info.linkname = '../target'
                stream.addfile(info)
            else:
                info.size = 1
                stream.addfile(info, io.BytesIO(b'x'))
        try:
            extract_snapshot(tar, root / f'bad{i}')
        except ValueError:
            pass
        else:
            raise AssertionError(name)


async def main():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        rejects_bad_archive(root)
        mirror = root / 'mirror'
        mirror.mkdir()
        (mirror / 'app.py').write_text('VALUE = 1\n')
        (mirror / 'verify.py').write_text('from app import VALUE\nassert VALUE == 2\n')
        (mirror / 'security.py').write_text('''import os, socket, pathlib
assert os.getuid() == 65532
assert not pathlib.Path('/var/run/docker.sock').exists()
assert not pathlib.Path('/mnt/c').exists()
try:
    socket.create_connection(('1.1.1.1', 443), timeout=1)
except OSError:
    pass
else:
    raise AssertionError('External network reachable')
print('containment verified')
''')
        (mirror / '.gitignore').write_text('__pycache__/\n')
        git(mirror, 'init', '-q')
        git(mirror, 'add', '.')
        git(mirror, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Initial')
        revision = git(mirror, 'rev-parse', 'HEAD')
        run = root / 'run'
        run.mkdir()
        workspace = IsolatedWorkspace(run)
        try:
            await workspace.initialize(mirror)
            script = iter([
                tool_call('read', path='app.py'),
                tool_call('edit', path='app.py', oldString='VALUE = 1', newString='VALUE = 2'),
                tool_call('shell', command='python -B verify.py', description='Run fixture check'),
                {'role': 'assistant', 'content': 'Complete'}])
            def answer(body):
                return next(script) if body.get('tools') else {'role': 'assistant', 'content': 'Fixture'}
            with ScriptedProvider(answer) as upstream:
                profile = run / 'local_profile'
                config(profile, upstream.url, 'isolated-fake-token', project_scope=(['app.py'], ['python -B verify.py']))
                async with workspace.agent(profile, upstream.url, 'isolated-fake-token') as subagent:
                    response = await subagent.open()
                    assert response['sessionId']
                    result = await subagent.prompt('Change app.py to VALUE = 2 and run python -B verify.py')
                    assert result['stopReason'] == 'end_turn', result
                    assert docker('ps', '-q', '--filter', f'name=^/?{workspace.actor_name}$')
                assert upstream.requests
            exported = root / 'exported'
            modes = await workspace.export(exported)
            assert (exported / 'app.py').read_text() == 'VALUE = 2\n'
            assert (mirror / 'app.py').read_text() == 'VALUE = 1\n'
            sync_mirror(exported, mirror, modes)
            assert git(mirror, 'rev-parse', 'HEAD') == revision
            assert (mirror / 'app.py').read_text() == 'VALUE = 2\n'
            result = await workspace.verify(mirror, ['python', '-B', 'verify.py'], 30, root / 'verify.log')
            assert result['passed'], result
            result = await workspace.verify(mirror, ['python', '-B', 'security.py'], 30, root / 'security.log')
            assert result['passed'], result
            for script in ('from pathlib import Path; Path("app.py").write_text("tampered")',
                           'import os; os.chmod("app.py", 0o755)',
                           'from pathlib import Path; Path("unexpected").write_text("tampered")'):
                try:
                    await workspace.verify(mirror, ['python', '-c', script], 30, root / 'tamper.log')
                except ValueError:
                    pass
                else:
                    raise AssertionError('Verifier tampering was accepted')
            # A hard disconnect must stop the container without an explicit rm.
            # Cold `docker run` startup is outside the disconnect bound: drive
            # the guest's init handshake to its `ready` frame first (separate
            # 60s bound), then time only the stop after stdin EOF.
            actor = await workspace.command(workspace.actor_name, workspace.volume, 'agent', profile=True,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            init = {'kind': 'init',
                    'config': json.loads((profile / 'config/opencode/opencode.json').read_text(encoding='utf-8')),
                    'token': 'isolated-fake-token', 'request_bytes': 1024}
            actor.stdin.write((json.dumps(init, separators=(',', ':')) + '\n').encode())
            await actor.stdin.drain()
            loop = asyncio.get_running_loop()
            ready_deadline = loop.time() + 60
            while True:
                remaining = ready_deadline - loop.time()
                if remaining <= 0:
                    raise AssertionError('isolated guest did not send ready within 60s')
                line = await asyncio.wait_for(actor.stdout.readline(), remaining)
                if not line:
                    raise AssertionError(f'isolated guest exited before ready (rc={actor.returncode})')
                event = json.loads(line)
                if isinstance(event, dict) and event.get('kind') == 'ready':
                    break
            actor.stdin.close()
            # The guest itself must stop within 5s of EOF (container leaves
            # `docker ps`) while the CLI's --rm teardown gets its own bound.
            stop_deadline = loop.time() + 5
            while await asyncio.to_thread(docker, 'ps', '-q', '--filter', f'name=^/?{workspace.actor_name}$'):
                if loop.time() >= stop_deadline:
                    raise AssertionError('isolated guest did not stop within 5s of stdin EOF')
                await asyncio.sleep(0.1)
            await asyncio.wait_for(actor.wait(), 30)
            assert not docker('ps', '-q', '--filter', f'name=^/?{workspace.actor_name}$')
        except BaseException:
            # Cleanup must not mask the primary failure (e.g. a volume-busy
            # error from close() while the timed-out container still exists).
            with suppress(Exception):
                await workspace.close()
            raise
        else:
            await workspace.close()
    print('Isolated fake subagent, broker relay, export, host mirror, and independent verifier passed.')


if __name__ == '__main__':
    asyncio.run(main())
