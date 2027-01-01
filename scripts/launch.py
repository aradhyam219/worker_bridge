"""Stable launcher retained across installed Ordo Mentium versions."""
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    home = Path(__file__).resolve().parent
    config = json.loads((home / 'installation.json').read_text(encoding='utf-8'))
    python = home / 'versions' / config['active'] / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    env = dict(os.environ, ORDO_MENTIUM_HOME=str(home))
    env.pop('ORDO_MENTIUM_DATA', None)
    return subprocess.call([str(python), '-I', '-m', 'ordo_mentium.cli', *sys.argv[1:]], env=env)


if __name__ == '__main__':
    raise SystemExit(main())
