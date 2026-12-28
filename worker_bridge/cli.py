"""User-local setup, diagnostics and administration commands."""
import argparse
from getpass import getpass
from importlib.metadata import version
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys

from worker_bridge.installation import HOME, RUNTIME, EXE

ZEN_RETENTION_WARNING = 'Free · Third-party availability · Data retention may apply'


def credential(action, *, allow_unresolved=False):
    from worker_bridge.host import read_key
    if sys.platform == 'win32':
        from worker_bridge.windows import save_key, remove_key, LEGACY_TARGET
    elif action != 'check':
        raise ValueError('Manage OPENROUTER_API_KEY in the Linux supervisor environment')
    from worker_bridge.live_gateway import key_metadata
    if action in ('set', 'remove') and not allow_unresolved:
        from worker_bridge.live_gateway import read_usage
        # The standalone live gateway bills the same credential and records
        # at live/usage.json, outside any project's runs.
        ledgers = itertools.chain(RUNTIME.glob('projects/*/runs/*/usage.json'),
                                  (RUNTIME / 'live' / 'usage.json',))
        for ledger in ledgers:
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
    from worker_bridge.host_tools import find_trusted_executable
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
              'git': find_trusted_executable('git'), 'opencode': executable.stdout.strip() if executable and executable.returncode == 0 else None,
              'credential_saved': saved, 'mcp': bool(server.app)}
    print(json.dumps(result, indent=2))
    return 0 if result['git'] and result['opencode'] and result['mcp'] else 1


def _project_identity(repository):
    """(root, canonical key, runs dir) from a single identify() call.

    The key (from the common Git directory) is identical for linked
    worktrees, so CLI, promotion and MCP approvals bind the same project.
    """
    from worker_bridge import project
    root, key = project.identify(repository)
    return root, key, RUNTIME / 'projects' / key / 'runs'


def _project_runs(repository):
    return _project_identity(repository)[2]


def _assert_no_unfinished_work(runs):
    """Fail closed if disk state shows unfinished work (covers a lost MCP server).

    Records go through state_store validation (not raw JSON): a corrupt,
    non-object or incomplete worker/supervisor record is refused, never
    silently treated as finished/absent.
    """
    from worker_bridge import state_store
    runs = Path(runs)
    for status_file in sorted(runs.glob('*/status.json')):
        try:
            state = state_store.load(status_file, 'worker')
        except (state_store.StateError, OSError) as error:
            raise state_store.CorruptStateError(
                status_file, 'worker',
                f'Cannot verify unfinished work: unreadable record ({error})') from error
        if state is None:
            raise state_store.CorruptStateError(
                status_file, 'worker',
                'Cannot verify unfinished work: unreadable record (vanished during check)')
        if state.get('status') in ('running', 'needs_attention', 'ready_for_review') \
                or state.get('export_pending'):
            raise ValueError('Finish or cancel active work before changing policy')
    supervisor_file = runs / 'supervisor.json'
    try:
        state = state_store.load(supervisor_file, 'supervisor')
    except (state_store.StateError, OSError) as error:
        raise state_store.CorruptStateError(
            supervisor_file, 'supervisor',
            f'Cannot verify unfinished work: unreadable record ({error})') from error
    if state and not state.get('closed') and state.get('pending'):
        raise ValueError('Finish the pending supervisor integration before changing policy')


def _policy_lock(runs):
    """Same locking discipline as promotion: setup lock + active release, then active.lock."""
    from contextlib import ExitStack
    from worker_bridge import server
    from worker_bridge.installation import HOME, SOURCE, require_active_release
    stack = ExitStack()
    if not SOURCE:
        stack.enter_context(server.lock_file(HOME / 'setup.lock'))
        require_active_release()
    stack.enter_context(server.lock_file(runs / 'active.lock'))
    return stack


def _load_approval(path):
    if path is None:
        return None
    from worker_bridge.approvals import load_approval_file
    return load_approval_file(path)


def policy(args):
    """Human-only local policy CLI: the separate channel for relaxations MCP cannot make.

    Ordinary trusted-local limit: this is channel separation, not proof of
    human consent -- any same-user process (including a compromised model
    with shell access) could run it. Protected deployments pin an Ed25519
    public key outside the project (see worker_bridge.approvals); then even
    this CLI requires ``--approval-file`` with a valid external signature
    binding the exact project, operation and old/new state.
    """
    root, project_id, runs = _project_identity(args.repository)
    runs.mkdir(parents=True, exist_ok=True)
    with _policy_lock(runs):
        _assert_no_unfinished_work(runs)
        return _policy_locked(args, root, project_id, runs)


def _policy_locked(args, root, project_id, runs):
    if args.policy_command == 'privacy':
        from worker_bridge.approvals import require_approval_when_protected
        from worker_bridge.privacy import load_project_policy, normalize_policy, save_project_policy
        file = runs / 'privacy.json'
        current = load_project_policy(file)
        candidate = dict(current)
        if args.mode is not None:
            candidate['mode'] = args.mode
        if args.clear_routes:
            candidate['allowed_routes'] = None
        elif args.routes is not None:
            candidate['allowed_routes'] = [route for route in
                                           (part.strip() for part in args.routes.split(',')) if route]
        if args.confirm_strict:
            import hashlib
            from worker_bridge.host import strict_key
            candidate['strict_account_confirmed'] = True
            candidate['strict_key_fingerprint'] = hashlib.sha256(strict_key().encode()).hexdigest()
        elif args.clear_confirmation:
            candidate['strict_account_confirmed'] = False
            candidate['strict_key_fingerprint'] = None
        # getattr defaults keep pre-Zen callers (old arg objects) working.
        zen_models = getattr(args, 'zen_models', None)
        accept_zen_retention = getattr(args, 'accept_zen_retention', False)
        disable_zen = getattr(args, 'disable_zen', False)
        blocked_models = getattr(args, 'blocked_models', None)
        clear_blocked_models = getattr(args, 'clear_blocked_models', False)
        consenting_zen = False
        if disable_zen and zen_models is not None:
            raise ValueError('--disable-zen cannot be combined with --zen-models')
        if accept_zen_retention and zen_models is None:
            raise ValueError('--accept-zen-retention requires --zen-models')
        if zen_models is not None:
            if not accept_zen_retention:
                raise ValueError('--zen-models requires --accept-zen-retention (%s)'
                                 % ZEN_RETENTION_WARNING)
            parsed_zen = [model for model in (part.strip() for part in zen_models.split(',')) if model]
            if not parsed_zen:
                raise ValueError('--zen-models must contain at least one explicit Zen model ID')
            candidate['zen_models'] = parsed_zen
            consenting_zen = True
        elif disable_zen:
            candidate.pop('zen_models', None)
        if clear_blocked_models and blocked_models is not None:
            raise ValueError('--clear-blocked-models cannot be combined with --blocked-models')
        if blocked_models is not None:
            parsed_blocked = [model for model in
                              (part.strip() for part in blocked_models.split(',')) if model]
            if not parsed_blocked:
                raise ValueError('--blocked-models must contain at least one explicit model ID')
            candidate['blocked_models'] = parsed_blocked
        elif clear_blocked_models:
            candidate.pop('blocked_models', None)
        candidate = normalize_policy(candidate)
        require_approval_when_protected(project_id, 'privacy', current, candidate,
                                        _load_approval(args.approval_file), project_root=root, runs_dir=runs)
        saved = save_project_policy(file, candidate)
        if consenting_zen:
            print('Warning: Zen consent recorded. %s.' % ZEN_RETENTION_WARNING, file=sys.stderr)
        print(json.dumps({key: value for key, value in saved.items()
                          if key != 'strict_key_fingerprint'}, indent=2))
    else:
        from worker_bridge import integration
        from worker_bridge.approvals import require_approval_when_protected
        from worker_bridge.isolation import IMAGE
        file = runs / 'execution.json'
        current = integration.load(file) or {'mode': 'native', 'image': IMAGE}
        candidate = dict(current)
        if args.mode is not None:
            candidate['mode'] = args.mode
        if args.image is not None:
            candidate['image'] = args.image
        if candidate['mode'] != 'isolated':
            candidate.pop('isolated_resources', None)
        if candidate['mode'] == 'isolated' or args.image is not None:
            # Pin the validated image ID, never a mutable tag (also binds approvals).
            from worker_bridge.isolation import resolve_image
            candidate['image'] = resolve_image(candidate['image'])
        if candidate['mode'] == 'isolated':
            # Match MCP worker_execution: persist complete, validated
            # isolated_resources (defaults filled) so the approval signature
            # binds exactly the shape that is saved.
            from worker_bridge.isolation import normalize_resources
            candidate['isolated_resources'] = normalize_resources(candidate.get('isolated_resources'))
        require_approval_when_protected(project_id, 'execution', current, candidate,
                                        _load_approval(args.approval_file), project_root=root, runs_dir=runs)
        saved = integration.save(file, candidate)
        print(json.dumps(saved, indent=2))
    return 0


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
    if sys.argv[1:2] == ['recover']:
        from worker_bridge.recovery import main as recover_main
        sys.argv.pop(1)
        return recover_main()
    if sys.argv[1:2] == ['codex-usage']:
        from worker_bridge.codex_telemetry import main as usage_main
        sys.argv.pop(1)
        return usage_main()
    if sys.argv[1:2] == ['promote']:
        from worker_bridge.integration import main as promote
        sys.argv.pop(1)
        return promote()
    if sys.argv[1:2] == ['cleanup']:
        from worker_bridge.cleanup import main as cleanup_main
        sys.argv.pop(1)
        return cleanup_main()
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
    preflight = commands.add_parser(
        'preflight', help='Scan a tracked Git snapshot for likely secrets without printing secret values')
    preflight.add_argument('repository', type=Path)
    preflight.add_argument('--commit', help='Commit to scan instead of HEAD')
    commands.add_parser('smoke')
    commands.add_parser('build-isolation', help='Prepare the pinned Linux worker image locally')
    commands.add_parser('promote', help='Promote an explicitly approved local commit')
    commands.add_parser('cleanup', help='Preview or apply cleanup of closed clean bridge-owned worktrees')
    policy_command = commands.add_parser(
        'policy', help='Human-only local policy changes MCP cannot make (channel separation, not '
                       'consent proof in ordinary local mode; signed approval required if a key is pinned)')
    policy_sub = policy_command.add_subparsers(dest='policy_command', required=True)
    privacy = policy_sub.add_parser('privacy')
    privacy.add_argument('repository', type=Path)
    privacy.add_argument('--mode', choices=['standard', 'strict_zdr'])
    privacy.add_argument('--routes', help='Comma-separated provider route IDs')
    privacy.add_argument('--clear-routes', action='store_true')
    privacy.add_argument('--confirm-strict', action='store_true',
                         help='Bind strict ZDR to the locally configured credential fingerprint')
    privacy.add_argument('--clear-confirmation', action='store_true')
    privacy.add_argument('--zen-models',
                         help='Comma-separated explicit Zen model IDs to consent to '
                              '(requires --accept-zen-retention)')
    privacy.add_argument('--accept-zen-retention', action='store_true',
                         help='Acknowledge: Free · Third-party availability · Data retention may apply')
    privacy.add_argument('--disable-zen', action='store_true',
                         help='Revoke all Zen model consent for this project')
    privacy.add_argument('--blocked-models',
                         help='Comma-separated explicit full model IDs to block')
    privacy.add_argument('--clear-blocked-models', action='store_true',
                         help='Remove all model blocks for this project')
    privacy.add_argument('--approval-file', type=Path)
    execution = policy_sub.add_parser('execution')
    execution.add_argument('repository', type=Path)
    execution.add_argument('--mode', choices=['native', 'isolated'])
    execution.add_argument('--image')
    execution.add_argument('--approval-file', type=Path)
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
        elif args.command == 'policy':
            return policy(args)
        elif args.command == 'protocol':
            print(Path(__file__).with_name('protocol.md').read_text(encoding='utf-8'))
        elif args.command == 'preflight':
            from worker_bridge.preflight import PreflightError, scan_repository
            try:
                report = scan_repository(args.repository, args.commit)
            except PreflightError as error:
                print(json.dumps(
                    {'error': 'preflight_failed', 'message': str(error), 'exit_code': 2},
                    indent=2, sort_keys=True), file=sys.stderr)
                return 2
            print(json.dumps(report, indent=2, sort_keys=True))
            return report['exit_code']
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
