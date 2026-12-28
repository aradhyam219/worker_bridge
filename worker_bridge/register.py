"""Opt a Git repository into the worker bridge through project-local Codex config."""
import argparse
import json
import os
import re
import sys
import tomllib
import tempfile
from pathlib import Path

from worker_bridge.acp import EXE, ROOT, RUNTIME
from worker_bridge.installation import HOME, SOURCE, require_active_release
from worker_bridge.project import identify


NAME = 'openrouter_workers'


def register(path, *, replace=False):
    require_active_release()
    project, _ = identify(path)
    if SOURCE and project == ROOT:
        raise ValueError('Register a separate Git repository. This workspace already hosts the pilot.')
    if not EXE.is_file():
        raise ValueError('Install the bridge runtime dependencies first')
    if SOURCE and not (RUNTIME / 'python' / 'mcp').is_dir():
        from importlib.util import find_spec
        if find_spec('mcp') is None:
            raise ValueError('Install the bridge Python dependencies first')
    directory = project / '.codex'
    destination = directory / 'config.toml'
    if directory.resolve().parent != project or destination.is_symlink():
        raise ValueError('Use a project-local .codex/config.toml')
    existing = destination.read_bytes().decode('utf-8') if destination.exists() else ''
    settings = {
        'command': Path(sys.executable).as_posix(),
        'args': ['-m', 'worker_bridge.server', '--project', project.as_posix()],
        # Installed registrations start from the trusted installation
        # directory, never the (untrusted) project directory.
        'cwd': (ROOT if SOURCE else HOME).as_posix(),
        'startup_timeout_sec': 20,
        'tool_timeout_sec': 150,
    }
    if not SOURCE:
        settings['args'].insert(0, '-I')
        settings['env'] = {'WORKER_BRIDGE_HOME': HOME.as_posix()}
    base_env_vars = ['OPENROUTER_API_KEY'] if sys.platform == 'linux' else []
    slots_env_vars = [*base_env_vars, 'WORKER_BRIDGE_STARTUP_SLOTS']
    current_env_vars = (slots_env_vars if os.environ.get('WORKER_BRIDGE_STARTUP_SLOTS')
                        else base_env_vars)
    if current_env_vars:
        settings['env_vars'] = current_env_vars
    configured = tomllib.loads(existing).get('mcp_servers', {}).get(NAME)
    if isinstance(configured, dict) and 'enabled' in configured:
        # Codex may add enabled; preserve a boolean value exactly.
        if not isinstance(configured['enabled'], bool):
            raise ValueError('Existing registration is not a recognized Worker Bridge table')
        settings['enabled'] = configured['enabled']
    if configured == settings:
        return destination
    if configured is not None and not replace:
        raise ValueError(f'Existing {NAME} registration differs. Review it before replacing it.')
    if configured is not None:
        # Only replace the exact table shape emitted by this bridge. Preserve other configuration.
        args = configured.get('args', [])
        if isinstance(args, list) and args[:1] == ['-I']:
            args = args[1:]
        known_env_vars = tuple(value for value in (base_env_vars, slots_env_vars) if value)
        existing_env_vars = configured.get('env_vars')
        env_vars_recognized = existing_env_vars in known_env_vars or (
            existing_env_vars is None and not base_env_vars)
        if (not isinstance(args, list) or args[:3] != ['-m', 'worker_bridge.server', '--project']
                or len(args) != 4 or set(configured) - set(settings) - {'env', 'env_vars'}
                or not env_vars_recognized):
            raise ValueError('Existing registration is not a recognized Worker Bridge table')
        matches = list(re.finditer(r'(?m)^\[mcp_servers\.openrouter_workers\][ \t]*\r?$', existing))
        if len(matches) != 1:
            raise ValueError('Review the existing registration manually')
        start = matches[0].start()
        following = re.search(r'(?m)^\s*\[', existing[matches[0].end():])
        end = matches[0].end() + following.start() if following else len(existing)
        prefix, suffix = existing[:start], existing[end:]
    else:
        prefix, suffix = existing + ('\n\n' if existing else ''), ''
    def literal(value):
        if isinstance(value, dict):
            return '{ ' + ', '.join(f'{key} = {json.dumps(item)}' for key, item in value.items()) + ' }'
        return json.dumps(value, ensure_ascii=False)
    block = '\n'.join([f'[mcp_servers.{NAME}]',
                       *(f'{key} = {literal(value)}' for key, value in settings.items())])
    updated = prefix + block + '\n' + suffix
    expected = tomllib.loads(existing)
    expected.setdefault('mcp_servers', {})[NAME] = settings
    if tomllib.loads(updated) != expected:
        raise ValueError('Registration would change unrelated configuration')
    directory.mkdir(exist_ok=True)
    if not destination.exists():
        with destination.open('xb') as stream:
            stream.write(updated.encode('utf-8'))
    else:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(updated.encode('utf-8'))
        try:
            if destination.read_bytes() != existing.encode('utf-8'):
                raise ValueError('Project MCP configuration changed during registration')
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', type=Path)
    parser.add_argument('--replace', action='store_true', help='Replace a reviewed previous bridge registration')
    args = parser.parse_args()
    print(register(args.repository, replace=args.replace))
