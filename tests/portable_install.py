"""Check an installed release's configuration and local MCP discovery without inference."""
import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import uuid

from tests.parallel_recovery import call, connection


def run(*args):
    return subprocess.run([str(arg) for arg in args], capture_output=True, text=True, check=True).stdout


async def verify(home):
    launcher = home / 'launch.py'
    checkout = Path(__file__).resolve().parents[1]
    plugin_version = json.loads((checkout / 'plugin.json').read_text(encoding='utf-8'))['version']
    project_version = tomllib.loads((checkout / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    assert plugin_version == project_version, (
        f'Version mismatch: wrong checkout or stale candidate manifest? checkout={checkout} '
        f'plugin.json={plugin_version!r} pyproject.toml={project_version!r}')
    settings = json.loads((home / 'installation.json').read_text(encoding='utf-8'))
    source = Path(settings['data']) / 'portable-tests' / uuid.uuid4().hex
    source.mkdir(parents=True)
    run('git', '-C', source, 'init', '-q')
    (source / 'app.py').write_text('VALUE = 1\n')
    run('git', '-C', source, 'add', 'app.py')
    run('git', '-C', source, '-c', 'user.name=Bridge Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Fixture')
    directory = source / '.codex'
    directory.mkdir()
    config = directory / 'config.toml'
    original = '[mcp_servers.another]\ncommand = "example"\n'
    config.write_text(original, encoding='utf-8')
    command = [sys.executable, launcher, 'register', source]
    run(*command)
    first = config.read_bytes()
    run(*command)
    assert first == config.read_bytes()
    data = tomllib.loads(first.decode())
    assert data['mcp_servers']['another'] == {'command': 'example'}
    entry = data['mcp_servers']['openrouter_workers']
    assert entry['cwd'] == home.as_posix() and entry['env']['WORKER_BRIDGE_HOME'] == home.as_posix()
    assert entry['args'][:3] == ['-I', '-m', 'worker_bridge.server']
    config.write_bytes(first.replace(b'startup_timeout_sec = 20', b'startup_timeout_sec = 11') + b'\n[unrelated]\nvalue = 3\n')
    run(*command, '--replace')
    updated = tomllib.loads(config.read_text(encoding='utf-8'))
    assert updated['mcp_servers']['openrouter_workers'] == entry and updated['unrelated']['value'] == 3
    async with connection(entry) as client:
        error, status = await call(client, 'project_status', 2)
        installed_version = run(sys.executable, launcher, 'version').strip()
        assert not error and Path(status['repository']) == source and status['version'] == installed_version, status
        assert installed_version == plugin_version == project_version, (
            f'Version mismatch: wrong checkout or stale candidate manifest? checkout={checkout} '
            f'plugin.json={plugin_version!r} pyproject.toml={project_version!r} '
            f'launcher={installed_version!r} project_status={status.get("version")!r}')
        _, send, receive = client
        await send('tools/call', {'name': 'worker_protocol', 'arguments': {}}, 3)
        protocol = await receive(3)
        assert not protocol.get('isError') and 'Worker Bridge operating protocol' in protocol['content'][0]['text']
        error, state = await call(client, 'supervisor_start', 4)
        assert not error and state['destination'] == str(source), state
        error, closed = await call(client, 'supervisor_close', 5)
        assert not error and closed['closed'], closed
    print('Installed MCP registration, replacement, project identity, and supervisor lifecycle passed:', source)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('home', type=Path)
    asyncio.run(verify(parser.parse_args().home.resolve()))
