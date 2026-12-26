"""Install a release into a user-local, versioned Python environment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tomllib
import uuid
import venv
import msvcrt
from contextlib import ExitStack


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOME = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'WorkerBridge'


def atomic_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def run(*args):
    subprocess.run([str(arg) for arg in args], check=True)


def active_locks(data, stack):
    for file in sorted([*data.glob('projects/*/runs/active.lock'), *data.glob('runs/active.lock')]):
        stream = stack.enter_context(file.open('r+b'))
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ValueError('A Worker Bridge server has active work. Finish or cancel it before updating.') from None


def setup(home, legacy=None):
    if sys.platform != 'win32' or platform.machine().lower() not in ('amd64', 'x86_64') or sys.version_info[:2] != (3, 11):
        raise ValueError('This release requires Windows x64 and Python 3.11')
    npm = shutil.which('npm.cmd')
    if not npm or not shutil.which('git'):
        raise ValueError('Install Node.js/npm and Git first')
    home.mkdir(parents=True, exist_ok=True)
    with (home / 'setup.lock').open('a+b') as lock, ExitStack() as stack:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ValueError('Another setup is already running') from None
        config_path = home / 'installation.json'
        current = json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
        if current and legacy and Path(current['data']).resolve() != legacy:
            raise ValueError('This install already owns a different data directory')
        if legacy and not (legacy / 'projects').is_dir():
            raise ValueError('Expected the original bridge .runtime directory')
        data = Path(current.get('data', legacy or home / 'data')).resolve()
        data.mkdir(parents=True, exist_ok=True)
        version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
        sources = [ROOT / 'pyproject.toml', ROOT / 'requirements-windows.txt', *sorted((ROOT / 'worker_bridge').rglob('*.py')),
                   ROOT / 'worker_bridge/protocol.md', ROOT / 'worker_bridge/isolation_assets/Dockerfile']
        digest = hashlib.sha256()
        for file in sources:
            digest.update(str(file.relative_to(ROOT)).encode() + b'\0' + file.read_bytes())
        release = version + '-' + digest.hexdigest()[:12]
        target = home / 'versions' / release
        python = target / 'Scripts/python.exe'
        ready = target / '.ready'
        if not ready.is_file():
            if target.exists():
                # Keep failed installation evidence and use a new directory.
                release += '-' + uuid.uuid4().hex[:8]
                target = home / 'versions' / release
                python = target / 'Scripts/python.exe'
                ready = target / '.ready'
            venv.EnvBuilder(with_pip=True).create(target)
            executable = target / 'runtime/node_modules/@opencode/cli-windows-x64/bin/opencode.exe'
            run(python, '-m', 'pip', 'install', '-r', ROOT / 'requirements-windows.txt', ROOT)
            run(npm, 'install', '--prefix', target / 'runtime', '--no-audit', '--no-fund', '--ignore-scripts', '--no-package-lock', '@opencode/cli-windows-x64@2.4.5')
            profile = target / 'diagnostics'
            env = {**os.environ, **{f'XDG_{name.upper()}_HOME': str(profile / name)
                                   for name in ('cache', 'config', 'data', 'state')}}
            subprocess.run([str(executable), '--version'], env=env, check=True)
            run(python, '-I', '-c', 'import worker_bridge.server; import importlib.resources as r; assert (r.files("worker_bridge") / "fixtures/filter_lines.py").is_file()')
            ready.touch()
        active_locks(data, stack)
        previous = current.get('active') if current.get('active') != release else current.get('previous')
        launcher = home / 'launch.py'
        staged_launcher = home / 'launch.py.tmp'
        shutil.copyfile(ROOT / 'scripts/launch.py', staged_launcher)
        staged_launcher.replace(launcher)
        atomic_json(config_path, {'active': release, 'previous': previous, 'data': str(data)})
    print(json.dumps({'version': release, 'launcher': str(home / 'launch.py'), 'data': str(data)}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=DEFAULT_HOME)
    parser.add_argument('--adopt-data', type=Path, help='Reuse an existing .runtime directory without moving worktrees')
    parser.add_argument('--rollback', action='store_true', help='Select the previous installed release')
    args = parser.parse_args()
    home = args.home.resolve()
    if args.rollback:
        if args.adopt_data:
            parser.error('Rollback and data adoption are separate operations')
        with (home / 'setup.lock').open('a+b') as lock, ExitStack() as stack:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            path = home / 'installation.json'
            config = json.loads(path.read_text(encoding='utf-8'))
            previous = config.get('previous')
            if not previous or not (home / 'versions' / previous / '.ready').is_file():
                raise ValueError('No verified previous release is available')
            active_locks(Path(config['data']), stack)
            config['active'], config['previous'] = previous, config['active']
            atomic_json(path, config)
            print('Selected previous release:', previous)
    else:
        setup(home, args.adopt_data.resolve() if args.adopt_data else None)


if __name__ == '__main__':
    main()
