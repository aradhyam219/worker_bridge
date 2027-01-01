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
from contextlib import ExitStack


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOME = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'OrdoMentium'


def lock_stream(stream):
    if sys.platform == 'win32':
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def atomic_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def run(*args):
    env = os.environ.copy()
    env.pop('OPENROUTER_API_KEY', None)
    subprocess.run([str(arg) for arg in args], check=True, env=env)


def active_locks(data, stack):
    for file in sorted([*data.glob('projects/*/runs/active.lock'), *data.glob('runs/active.lock')]):
        stream = stack.enter_context(file.open('r+b'))
        try:
            lock_stream(stream)
        except OSError:
            raise ValueError('An Ordo Mentium server has active work. Finish or cancel it before updating.') from None


def _acquire_lock(path, stack):
    stream = stack.enter_context(Path(path).open('a+b'))
    try:
        lock_stream(stream)
    except OSError:
        raise ValueError('Another setup is already running') from None
    return stream


def _old_data(old_home):
    config_path = old_home / 'installation.json'
    if not config_path.is_file():
        raise ValueError('Previous installation has no installation.json; refusing to start with empty data')
    try:
        config = json.loads(config_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError('Previous installation.json is invalid; refusing to start with empty data') from exc
    if not isinstance(config, dict):
        raise ValueError('Previous installation.json is invalid; refusing to start with empty data')
    raw = config.get('data')
    if not isinstance(raw, str) or not raw:
        raise ValueError('Previous installation has no data directory; refusing to start with empty data')
    # Stored paths are absolute; never resolve a relative one against the cwd.
    data = Path(raw)
    if not data.is_absolute():
        raise ValueError('Previous installation data directory is not absolute; refusing to start with empty data')
    data = data.resolve()
    if not data.is_dir():
        raise ValueError('Previous installation data directory does not exist; refusing to start with empty data')
    if data != (old_home / 'data').resolve() and not (data / 'projects').is_dir():
        raise ValueError('Previous custom data directory has no projects directory')
    return data


def discover_old_data(home, stack):
    """Return the v1.2.7 previous installation data path for the default home only.

    The caller holds the new home's setup.lock; this locks the old
    sibling's setup.lock on ``stack`` (held until the caller finishes) so
    the old config cannot change under us during handoff. Returns None
    for a custom home or when no old sibling exists. Raises ValueError
    when an old sibling is present but its config/data is missing or
    invalid, or its setup is already running. Never writes the old
    installation.json and never moves data.
    """
    home = Path(home).resolve()
    if home != DEFAULT_HOME.resolve():
        return None
    old_home = home.parent / 'WorkerBridge'
    if not old_home.exists():
        return None
    if not old_home.is_dir():
        raise ValueError('Previous installation is invalid; refusing to start with empty data')
    _acquire_lock(old_home / 'setup.lock', stack)
    return _old_data(old_home)


def setup(home, legacy=None):
    if (sys.platform not in ('win32', 'linux') or platform.machine().lower() not in ('amd64', 'x86_64')
            or sys.version_info[:2] != (3, 11)):
        raise ValueError('This release requires Windows or Linux x64 and Python 3.11')
    windows = sys.platform == 'win32'
    python_path = 'Scripts/python.exe' if windows else 'bin/python'
    package = '@opencode/cli-windows-x64' if windows else '@opencode/cli-linux-x64'
    npm = shutil.which('npm.cmd' if windows else 'npm')
    if not npm or not shutil.which('git'):
        raise ValueError('Install Node.js/npm and Git first')
    home.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        _acquire_lock(home / 'setup.lock', stack)
        config_path = home / 'installation.json'
        current = json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
        if current and legacy and Path(current['data']).resolve() != legacy:
            raise ValueError('This install already owns a different data directory')
        if legacy and not (legacy / 'projects').is_dir():
            raise ValueError('Expected the original ordo .runtime directory')
        # First setup in the default home only: adopt the previous
        # installation's data in place. An existing new installation and an
        # explicit --adopt-data take precedence and skip discovery, so a
        # custom --home never auto-adopts and a stale old config cannot
        # override the new home. The old lock stays on stack until the
        # new installation.json below is written.
        old_data = None
        if not current and not legacy:
            old_data = discover_old_data(home, stack)
        data = Path(current.get('data', legacy or old_data or home / 'data')).resolve()
        data.mkdir(parents=True, exist_ok=True)
        version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
        sources = [
            ROOT / 'pyproject.toml',
            ROOT / 'setup.py',
            ROOT / 'requirements-windows.txt',
            *sorted((ROOT / 'ordo_mentium').rglob('*.py')),
            ROOT / 'ordo_mentium/protocol.md',
            ROOT / 'ordo_mentium/isolation_assets/Dockerfile',
        ]
        digest = hashlib.sha256()
        if not windows:
            digest.update(b'linux-x64')
        for file in sources:
            digest.update(str(file.relative_to(ROOT)).encode() + b'\0' + file.read_bytes())
        release = version + '-' + digest.hexdigest()[:12]
        target = home / 'versions' / release
        python = target / python_path
        ready = target / '.ready'
        if not ready.is_file():
            if target.exists():
                # Keep failed installation evidence and use a new directory.
                release += '-' + uuid.uuid4().hex[:8]
                target = home / 'versions' / release
                python = target / python_path
                ready = target / '.ready'
            venv.EnvBuilder(with_pip=True).create(target)
            executable = target / 'runtime/node_modules' / package / 'bin' / ('opencode.exe' if windows else 'opencode')
            run(python, '-m', 'pip', 'install', '-r', ROOT / 'requirements-windows.txt', ROOT)
            run(npm, 'install', '--prefix', target / 'runtime', '--no-audit', '--no-fund', '--ignore-scripts', '--no-package-lock', package + '@2.4.5')
            profile = target / 'diagnostics'
            env = {**os.environ, **{f'XDG_{name.upper()}_HOME': str(profile / name)
                                   for name in ('cache', 'config', 'data', 'state')}}
            env.pop('OPENROUTER_API_KEY', None)
            subprocess.run([str(executable), '--version'], env=env, check=True)
            run(python, '-I', '-c', 'import ordo_mentium.server; import importlib.resources as r; assert (r.files("ordo_mentium") / "fixtures/filter_lines.py").is_file()')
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
            lock_stream(lock)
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
