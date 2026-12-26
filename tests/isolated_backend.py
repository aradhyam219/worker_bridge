"""Synthetic, unpaid isolation checks. Requires the prepared local Docker image."""
import asyncio
from pathlib import Path
import tempfile
import tarfile
import io
import subprocess

from worker_bridge.fixture import git
from worker_bridge.fixture_script import tool_call
from worker_bridge.isolation import IsolatedWorkspace, docker, extract_snapshot, sync_mirror
from worker_bridge.provider import ScriptedProvider, config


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
                async with workspace.agent(profile, upstream.url, 'isolated-fake-token') as worker:
                    response = await worker.open()
                    assert response['sessionId']
                    result = await worker.prompt('Change app.py to VALUE = 2 and run python -B verify.py')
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
            # A hard disconnect must stop the container without an explicit rm:
            actor = await workspace.command(workspace.actor_name, workspace.volume, 'agent', profile=True,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            actor.stdin.close()
            await asyncio.wait_for(actor.wait(), 5)
            assert not docker('ps', '-q', '--filter', f'name=^/?{workspace.actor_name}$')
        finally:
            await workspace.close()
    print('Isolated fake worker, broker relay, export, host mirror, and independent verifier passed.')


if __name__ == '__main__':
    asyncio.run(main())
