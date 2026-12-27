"""Resolve machine-local installation and project data locations."""
import os
from pathlib import Path
import json
import sys


ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get('WORKER_BRIDGE_HOME', Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'WorkerBridge')).resolve()
SOURCE = (ROOT / 'pyproject.toml').is_file()


def data_directory():
    override = os.environ.get('WORKER_BRIDGE_DATA') if SOURCE else None
    if override:
        return Path(override).resolve()
    if SOURCE:
        return ROOT / '.runtime'
    config = HOME / 'installation.json'
    if config.is_file():
        return Path(json.loads(config.read_text(encoding='utf-8'))['data']).resolve()
    return HOME / 'data'


def require_active_release():
    if not SOURCE:
        config = json.loads((HOME / 'installation.json').read_text(encoding='utf-8'))
        if Path(sys.prefix).resolve() != (HOME / 'versions' / config['active']).resolve():
            raise ValueError('Worker Bridge was updated or rolled back. Refresh the project registration and reopen the chat.')


RUNTIME = data_directory()
if SOURCE and sys.platform == 'linux' and 'WORKER_BRIDGE_HOME' not in os.environ:
    HOME = RUNTIME
DEPENDENCIES = RUNTIME if SOURCE else Path(sys.prefix) / 'runtime'
if sys.platform == 'linux':
    EXE = DEPENDENCIES / 'node_modules/@opencode/cli-linux-x64/bin/opencode'
else:
    EXE = DEPENDENCIES / 'node_modules/@opencode/cli-windows-x64/bin/opencode.exe'
