"""User-local setup, diagnostics and administration commands."""
import argparse
from getpass import getpass
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from worker_bridge.installation import HOME, RUNTIME, EXE


def credential(action, *, allow_unresolved=False):
    from worker_bridge.host import read_key
    if sys.platform == 'win32':
        from worker_bridge.windows import save_key, remove_key, LEGACY_TARGET
    elif action != 'check':
        raise ValueError('Manage OPENROUTER_API_KEY in the Linux supervisor environment')
    from worker_bridge.live_gateway import key_metadata
    if action in ('set', 'remove') and not allow_unresolved:
        from worker_bridge.live_gateway import read_usage
        for ledger in RUNTIME.glob('projects/*/runs/*/usage.json'):
            if any(row['usage'].get('cost') is None for row in read_usage(ledger).values()):
                raise ValueError('Unreconciled generation charges exist. Reconcile them first, or explicitly use --allow-unresolved after reviewing the outstanding charges.')
    if action in ('set', 'migrate'):
        if action == 'set' and not sys.stdin.isatty():
            raise ValueError('Use an interactive terminal or Windows Credential Manager for secret entry')
        if action == 'migrate':
            try:
                read_key()
            except OSError as error:
                if error.winerror != 1168:
                    raise
            else:
                raise ValueError('A Worker Bridge credential already exists. Use credentials check or set.')
        key = getpass('OpenRouter API key: ') if action == 'set' else read_key(LEGACY_TARGET)
        print(json.dumps(key_metadata(key)))
        save_key(key)
        print('Worker Bridge credential saved.')
    elif action == 'check':
        print(json.dumps(key_metadata(read_key())))
    else:
        remove_key()
        print('Worker Bridge credential removed.')


def doctor():
    from worker_bridge.host import read_key
    from worker_bridge import server
    try:
        read_key()
        saved = True
    except (OSError, ValueError):
        saved = False
    profile = HOME / 'diagnostics'
    env = {**os.environ, **{f'XDG_{name.upper()}_HOME': str(profile / name) for name in ('cache', 'config', 'data', 'state')}}
    env.pop('OPENROUTER_API_KEY', None)
    executable = subprocess.run([str(EXE), '--version'], env=env, capture_output=True, text=True, timeout=15) if EXE.is_file() else None
    result = {'version': version('worker-bridge'), 'python': sys.executable, 'data': str(RUNTIME),
              'git': shutil.which('git'), 'opencode': executable.stdout.strip() if executable and executable.returncode == 0 else None,
              'credential_saved': saved, 'mcp': bool(server.app)}
    print(json.dumps(result, indent=2))
    return 0 if result['git'] and result['opencode'] and result['mcp'] else 1


def smoke():
    import asyncio
    import uuid
    from worker_bridge.acp import OpenCode
    from worker_bridge.fixture import checkout, verify
    from worker_bridge.fixture_script import steps
    from worker_bridge.provider import ScriptedProvider, config

    async def run():
        directory = RUNTIME / 'runs' / ('installation-smoke-' + uuid.uuid4().hex)
        directory.mkdir(parents=True)
        worktree = directory / 'worktree'
        base = checkout(worktree)
        profile = directory / 'profile'
        finish = {'role': 'assistant', 'content': 'Done.'}
        actions = iter([*steps(0), finish, *steps(1), finish])
        with ScriptedProvider(lambda body: next(actions, finish) if body.get('tools') else finish) as fake:
            config(profile, fake.url, 'fake')
            async with OpenCode(profile, worktree) as worker:
                await asyncio.wait_for(worker.open(), 20)
                await asyncio.wait_for(worker.prompt('Implement ignore-case.'), 40)
                if (await verify(worktree, base))['passed']:
                    raise ValueError('Expected independent first-pass verifier failure')
                await asyncio.wait_for(worker.prompt('Implement invert-match.'), 40)
                if not (await verify(worktree, base))['passed']:
                    raise ValueError('Independent verification failed after the correction')
        print('Unpaid installed OpenCode smoke passed:', directory)

    asyncio.run(run())


def main():
    if sys.argv[1:2] == ['codex-usage']:
        from worker_bridge.codex_telemetry import main as usage_main
        sys.argv.pop(1)
        return usage_main()
    if sys.argv[1:2] == ['promote']:
        from worker_bridge.integration import main as promote
        sys.argv.pop(1)
        return promote()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('doctor')
    commands.add_parser('version')
    register = commands.add_parser('register')
    register.add_argument('repository', type=Path)
    register.add_argument('--replace', action='store_true')
    credentials = commands.add_parser('credentials')
    credentials.add_argument('action', choices=['set', 'check', 'migrate', 'remove'])
    credentials.add_argument('--allow-unresolved', action='store_true', help='Acknowledge that the old key may be needed to reconcile remaining charges')
    commands.add_parser('protocol')
    commands.add_parser('smoke')
    commands.add_parser('build-isolation', help='Prepare the pinned Linux worker image locally')
    commands.add_parser('promote', help='Promote an explicitly approved local commit')
    args = parser.parse_args()
    try:
        if args.command == 'doctor':
            return doctor()
        if args.command == 'version':
            print(version('worker-bridge'))
        elif args.command == 'register':
            from worker_bridge.register import register
            print(register(args.repository, replace=args.replace))
        elif args.command == 'credentials':
            if args.action == 'check' or sys.platform == 'linux':
                credential(args.action)
            else:
                from worker_bridge.server import lock_file
                from contextlib import ExitStack
                with lock_file(HOME / 'setup.lock'), ExitStack() as stack:
                    for file in sorted([*RUNTIME.glob('projects/*/runs/active.lock'), *RUNTIME.glob('runs/active.lock')]):
                        stack.enter_context(lock_file(file))
                    credential(args.action, allow_unresolved=args.allow_unresolved)
        elif args.command == 'protocol':
            print(Path(__file__).with_name('protocol.md').read_text(encoding='utf-8'))
        elif args.command == 'smoke':
            from worker_bridge.server import lock_file
            HOME.mkdir(parents=True, exist_ok=True)
            with lock_file(HOME / 'setup.lock'):
                smoke()
        elif args.command == 'build-isolation':
            from worker_bridge.isolation import build_image, resolve_image, DEFAULT_IMAGE
            build_image()
            print(resolve_image(DEFAULT_IMAGE))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Worker Bridge {args.command} failed ({type(error).__name__}): {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
