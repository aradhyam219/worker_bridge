"""Opt a Git repository into the Ordo Mentium through project-local Codex config."""
import argparse
import json
import os
import re
import sys
import tomllib
import tempfile
from pathlib import Path

from ordo_mentium.acp import EXE, ROOT, RUNTIME
from ordo_mentium.installation import HOME, SOURCE, require_active_release
from ordo_mentium.project import identify


NAME = 'ordo_mentium'
LEGACY_NAME = 'openrouter_workers'
LEGACY_MODULE = 'worker_bridge.server'
LEGACY_HOME_ENV = 'WORKER_BRIDGE_HOME'
LEGACY_SLOTS_ENV = 'WORKER_BRIDGE_STARTUP_SLOTS'
REQUIRED_FIELDS = ('command', 'args', 'cwd', 'startup_timeout_sec',
                   'tool_timeout_sec')


def register(path, *, replace=False):
    require_active_release()
    project, _ = identify(path)
    if SOURCE and project == ROOT:
        raise ValueError('Register a separate Git repository. This workspace already hosts the pilot.')
    if not EXE.is_file():
        raise ValueError('Install Ordo Mentium runtime dependencies first')
    if SOURCE and not (RUNTIME / 'python' / 'mcp').is_dir():
        from importlib.util import find_spec
        if find_spec('mcp') is None:
            raise ValueError('Install Ordo Mentium Python dependencies first')
    directory = project / '.codex'
    destination = directory / 'config.toml'
    if directory.resolve().parent != project or destination.is_symlink():
        raise ValueError('Use a project-local .codex/config.toml')
    existing = destination.read_bytes().decode('utf-8') if destination.exists() else ''
    settings = {
        'command': Path(sys.executable).as_posix(),
        'args': ['-m', 'ordo_mentium.server', '--project', project.as_posix()],
        # Installed registrations start from the trusted installation
        # directory, never the (untrusted) project directory.
        'cwd': (ROOT if SOURCE else HOME).as_posix(),
        'startup_timeout_sec': 20,
        'tool_timeout_sec': 150,
    }
    if not SOURCE:
        settings['args'].insert(0, '-I')
        settings['env'] = {'ORDO_MENTIUM_HOME': HOME.as_posix()}
    base_env_vars = ['OPENROUTER_API_KEY'] if sys.platform == 'linux' else []
    slots_env_vars = [*base_env_vars, 'ORDO_MENTIUM_STARTUP_SLOTS']
    current_env_vars = (slots_env_vars if os.environ.get('ORDO_MENTIUM_STARTUP_SLOTS')
                        else base_env_vars)
    if current_env_vars:
        settings['env_vars'] = current_env_vars
    document = tomllib.loads(existing)
    servers = document.get('mcp_servers', {})
    if not isinstance(servers, dict):
        raise ValueError('Existing MCP registration is not a recognized Ordo Mentium table')
    configured = servers.get(NAME)
    legacy = servers.get(LEGACY_NAME)
    if configured is not None and legacy is not None:
        raise ValueError('Existing MCP registrations conflict. '
                         'Review them before replacing either.')
    # One recognized-shape path serves both table names; only the emitted
    # module and environment names differ between them.
    previous = legacy if legacy is not None else configured
    previous_name = LEGACY_NAME if legacy is not None else NAME
    expected_module = LEGACY_MODULE if legacy is not None else 'ordo_mentium.server'
    home_env = LEGACY_HOME_ENV if legacy is not None else 'ORDO_MENTIUM_HOME'
    recognized_slots_env_vars = (
        [*base_env_vars, LEGACY_SLOTS_ENV] if legacy is not None else slots_env_vars)
    if previous is not None and not isinstance(previous, dict):
        raise ValueError('Existing registration is not a recognized Ordo Mentium table')
    if previous is not None and 'enabled' in previous:
        # Codex may add enabled; preserve a boolean value exactly.
        if not isinstance(previous['enabled'], bool):
            raise ValueError('Existing registration is not a recognized Ordo Mentium table')
        settings['enabled'] = previous['enabled']
    if configured == settings:
        return destination
    if previous is not None and not replace:
        raise ValueError('Existing registration differs. Review it before replacing it.')
    if previous is not None:
        # Only replace the exact recognized shape emitted for this project.
        # Preserve other configuration, including unrelated trust tables.
        args = previous.get('args', [])
        if isinstance(args, list) and args[:1] == ['-I']:
            args = args[1:]
        known_env_vars = tuple(
            value for value in (base_env_vars, recognized_slots_env_vars) if value)
        existing_env_vars = previous.get('env_vars')
        env_vars_recognized = existing_env_vars in known_env_vars or (
            existing_env_vars is None and not base_env_vars)
        existing_env = previous.get('env')
        env_recognized = (
            (SOURCE and 'env' not in previous)
            or (isinstance(existing_env, dict)
                and set(existing_env) == {home_env}
                and isinstance(existing_env.get(home_env), str)
                and bool(existing_env.get(home_env))))
        required_fields = set(REQUIRED_FIELDS)
        if not SOURCE:
            required_fields.add('env')
        text_fields_recognized = all(
            isinstance(previous.get(key), str) and bool(previous.get(key))
            for key in ('command', 'cwd'))
        timeouts_recognized = all(
            isinstance(previous.get(key), (int, float))
            and not isinstance(previous.get(key), bool)
            for key in ('startup_timeout_sec', 'tool_timeout_sec'))
        args_recognized = args == [
            '-m', expected_module, '--project', project.as_posix()]
        if (not required_fields <= set(previous)
                or not text_fields_recognized
                or not timeouts_recognized
                or not args_recognized
                or set(previous) - set(settings) - {'env', 'env_vars'}
                or not env_vars_recognized or not env_recognized):
            raise ValueError('Existing registration is not a recognized Ordo Mentium table')
        matches = list(re.finditer(
            rf'(?m)^\[mcp_servers\.{re.escape(previous_name)}\][ \t]*\r?$', existing))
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
    expected_servers = expected.setdefault('mcp_servers', {})
    expected_servers[NAME] = settings
    if legacy is not None:
        expected_servers.pop(LEGACY_NAME, None)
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
    parser.add_argument('--replace', action='store_true', help='Replace a reviewed previous ordo registration')
    args = parser.parse_args()
    print(register(args.repository, replace=args.replace))
