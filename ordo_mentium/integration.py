"""Supervisor checkout, verified integration, and explicitly approved local promotion."""
import argparse
import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from contextlib import ExitStack

from ordo_mentium import isolation_floor, project, state_store
from ordo_mentium.fixture import git


def save(file, state, *, kind=None, durable=True, replace_corrupt=False):
    """Atomically, durably save a validated record (see state_store).

    ``replace_corrupt=True`` is only for explicit recovery paths that have
    diagnosed a damaged record first; ordinary saves fail closed and
    preserve a corrupt original.
    """
    return state_store.save(file, state, kind, durable=durable,
                            replace_corrupt=replace_corrupt)


def load(file, *, kind=None, allow_backup=False):
    """Load a validated record, None if missing. Corrupt records raise a typed
    StateError (a ValueError) naming the path -- never a silent skip/rollback.
    ``allow_backup=True`` explicitly opts into the last-known-good copy."""
    return state_store.load(file, kind, allow_backup=allow_backup)


def diagnose(file, *, kind=None):
    """Read-only diagnostic for recovery tooling; never raises on damage."""
    return state_store.diagnose(file, kind)


def head(state):
    cwd = Path(state['checkout'])
    if git(cwd, 'symbolic-ref', 'HEAD') != state['branch']:
        raise ValueError('The supervisor worktree branch changed')
    return git(cwd, 'rev-parse', 'HEAD')


def drift_info(state):
    """Report (without trusting) a supervisor checkout HEAD that moved off-record."""
    recorded = state.get('head')
    try:
        actual = head(state)
    except Exception as error:
        return {'detected': True, 'recorded_head': recorded, 'actual_head': None,
                'detail': f'cannot read supervisor HEAD/branch: {error}'}
    return {'detected': actual != recorded, 'recorded_head': recorded, 'actual_head': actual,
            'detail': None if actual == recorded else
            f'supervisor HEAD {actual} differs from recorded head {recorded}'}


RECOVERY_HINT = ('Run: ordo-mentium recover <project> status, then archive-restart to preserve '
                 'the drifted branch/checkout and start fresh. The drifted revision is never '
                 'trusted automatically.')


def start(root, file, owner):
    existing = load(file)
    if existing and not existing.get('closed'):
        if existing['owner'] != owner:
            raise ValueError('Another supervising chat owns the supervisor worktree')
        # Restart of this open session: infer/persist its pin from its own rows.
        # Closed/archived sessions are never inherited; policy controls new ones.
        if isolation_floor.refresh(existing):
            save(file, existing)
        recover(file, existing)
        drift = drift_info(existing)
        if drift['detected']:
            raise ValueError(f"Supervisor HEAD drift detected: {drift['detail']}. {RECOVERY_HINT}")
        return existing
    if existing:
        archive = file.parent / 'supervisor-history' / (existing['branch'].rsplit('/', 1)[-1] + '.json')
        save(archive, existing)
    base = git(root, 'rev-parse', 'HEAD')
    branch = git(root, 'symbolic-ref', 'HEAD')
    name = 'supervisor-' + uuid.uuid4().hex
    checkout = project.WORKTREES / name / root.name
    checkout.parent.mkdir(parents=True)
    git(root, 'worktree', 'add', '-b', f'codex/{name}', str(checkout), base)
    state = {'owner': owner, 'checkout': str(checkout), 'branch': f'refs/heads/codex/{name}',
             'destination': str(root), 'destination_branch': branch, 'base': base,
             'head': base, 'pending': None, 'integrated': []}
    save(file, state)
    return state


def ancestor(cwd, earlier, later):
    try:
        git(cwd, 'merge-base', '--is-ancestor', earlier, later)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return True


def require_clean(cwd, *, allow_registration=False):
    status = git(cwd, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=none',
                 raw=True).split(b'\0')
    if any(row and not (allow_registration and row == b'?? .codex/config.toml') for row in status):
        raise ValueError('Checkout has local changes. Preserve them before continuing.')


def stage(file, state, run, patch, digest, expected_head, commands):
    cwd = Path(state['checkout'])
    if state['pending']:
        raise ValueError('Finish or discard the pending integration first')
    if not patch:
        raise ValueError('A read-only candidate has no changes to integrate')
    if head(state) != expected_head or state['head'] != expected_head:
        raise ValueError('Supervisor HEAD changed. Review the current revision first.')
    if not ancestor(cwd, run.state['base'], expected_head):
        raise ValueError('Subagent base is outside the supervisor history')
    if any(row['subagent_id'] == run.subagent_id and row['sha256'] == digest for row in state['integrated']):
        raise ValueError('This candidate is already integrated')
    # Defense in depth for direct callers: this session's pin (from prior
    # integrations in this state) blocks native staging and other images.
    if run.state.get('execution') == 'isolated' and not run.state.get('image'):
        raise ValueError('An isolated integration must record its execution image')
    isolation_floor.require(state, run.state.get('execution'),
                            run.state.get('image'), 'integration')
    require_clean(cwd)
    path = run.directory / (digest + '.patch')
    path.write_bytes(patch)
    pending = {'subagent_id': run.subagent_id, 'sha256': digest, 'base': expected_head, 'staged_at': time.time(),
               'commands': commands, 'verification': None, 'status': 'applying'}
    if run.state.get('execution') == 'isolated':
        pending.update(execution='isolated', image=run.state['image'])
    state['pending'] = pending
    isolation_floor.refresh(state)
    save(file, state)
    try:
        # Three-way merge in a private Git index first. Conflicts leave the worktree clean for
        # the supervisor to resolve explicitly and stage before submitting it for verification.
        index = run.directory / 'integration.index'
        env = {**os.environ, 'GIT_INDEX_FILE': str(index)}
        git(cwd, 'read-tree', expected_head, env=env)
        try:
            git(cwd, 'apply', '--cached', '--3way', str(path), env=env)
        except subprocess.CalledProcessError:
            pending['status'] = 'needs_resolution'
            return
        merged = git(cwd, 'diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', expected_head,
                     env=env, raw=True)
        if not merged:
            raise ValueError('The candidate makes no changes on the current supervisor revision')
        merged_path = run.directory / 'integration.patch'
        merged_path.write_bytes(merged)
        git(cwd, 'apply', '--index', str(merged_path))
        pending['status'] = 'staged'
    except Exception:
        pending['status'] = 'needs_resolution'
        raise
    finally:
        save(file, state)


def fingerprint(state):
    pending = state['pending']
    cwd = Path(state['checkout'])
    base = head(state)
    if base != pending['base']:
        raise ValueError('The supervisor HEAD changed during integration')
    status = project.cleanup_generated_artifacts(cwd)
    if any(row and (row[:2] in ('??', '!!') or row[1] != ' ') for row in status):
        raise ValueError('Stage the reviewed integration and clear untracked or unstaged changes')
    tree = git(cwd, 'write-tree')
    if tree == git(cwd, 'rev-parse', f'{base}^{{tree}}'):
        raise ValueError('Stage the resolved candidate before verifying')
    names = git(cwd, 'diff', '--name-only', '--no-renames', '-z', base, tree, '--', raw=True).decode('utf-8')
    if any(part in project.PROTECTED for name in names.casefold().split('\0') for part in name.split('/')):
        raise ValueError('Protected paths cannot enter an integration')
    from ordo_mentium.python_checks import verifier_config
    verifier = verifier_config(cwd, pending['commands'],
                               execution=pending.get('execution', 'native'),
                               image=pending.get('image'))
    digest = hashlib.sha256(repr((base, tree, pending['commands'], verifier)).encode())
    for name in filter(None, names.split('\0')):
        path = cwd / name
        if path.is_symlink() or (path.exists() and (
                not path.is_file() or not path.resolve().is_relative_to(cwd.resolve()))):
            raise ValueError(f'Integration must contain only regular files: {name!r}')
        if path.is_file():
            with path.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
    return digest.hexdigest(), tree


def recover(file, state):
    # Persist this open session's pin when inferred from its pending/integrated
    # rows (restart/recovery of an existing session; no other files are read).
    changed = isolation_floor.refresh(state)
    pending = state['pending']
    if pending is None:
        if changed:
            save(file, state)
        return
    current = head(state)
    if pending.get('commit') == current:
        state['integrated'].append({**pending, 'commit': current})
        state.update(head=current, pending=None)
        isolation_floor.refresh(state)
        save(file, state)
    elif current != pending['base']:
        raise ValueError('The supervisor branch moved outside the recorded integration')
    elif pending['status'] == 'applying':
        pending['status'] = 'needs_resolution'
        save(file, state)
    elif changed:
        save(file, state)


def commit(file, state, sha256, subject, body):
    pending = state['pending']
    if not subject.strip() or '\n' in subject or '\r' in subject or not body.strip():
        raise ValueError('A one-line subject and separate commit body are required')
    if pending is None:
        raise ValueError('No integration is pending')
    # A native pending candidate must not commit on top of an earlier
    # isolated integration, even if it was staged before checks existed.
    if pending.get('execution') == 'isolated' and not pending.get('image'):
        raise ValueError('An isolated integration must record its execution image')
    isolation_floor.require({'integrated': state.get('integrated') or []},
                            pending.get('execution'), pending.get('image'),
                            'committing an integration')
    current, tree = fingerprint(state)
    verification = pending.get('verification') or {}
    from ordo_mentium.python_checks import verifier_config
    expected_verifier = verifier_config(Path(state['checkout']), pending['commands'],
                                        execution=pending.get('execution', 'native'),
                                        image=pending.get('image'))
    if sha256 != current or verification.get('fingerprint') != current or not verification.get('passed') \
            or verification.get('verifier') != expected_verifier:
        raise ValueError('The staged supervisor candidate lacks current passing verification')
    cwd = Path(state['checkout'])
    revision = git(cwd, 'commit-tree', tree, '-p', pending['base'], '-m', subject.strip(), '-m', body.strip())
    pending['commit'] = revision
    pending['committed_at'] = time.time()
    save(file, state)
    git(cwd, 'update-ref', state['branch'], revision, pending['base'])
    recover(file, state)
    return revision


def promote(file, state, approved_commit, expected_destination, approval=None):
    destination = Path(state['destination'])
    # Protected deployments (externally pinned Ed25519 public key): promotion
    # additionally requires a signature binding this exact project/operation
    # and the expected-destination -> approved-commit pair. Ordinary local
    # mode is unchanged: this separate CLI, run by the human with the exact
    # commit/destination arguments, is the approval channel -- not proof
    # against a same-user process that could run it (see approvals.py).
    from ordo_mentium.approvals import pin_runs_dir_for_state_file, require_approval_when_protected
    # Canonical ID is the identify() key, identical across linked worktrees.
    require_approval_when_protected(
        project.identify(destination)[1], 'promote', expected_destination, approved_commit, approval,
        project_root=destination, runs_dir=pin_runs_dir_for_state_file(file))
    project.require_commit(destination, approved_commit)
    project.require_commit(destination, expected_destination)
    if approved_commit not in {row['commit'] for row in state['integrated']}:
        raise ValueError('This commit is outside the recorded supervisor integrations')
    if git(destination, 'symbolic-ref', 'HEAD') != state['destination_branch']:
        raise ValueError('The original local branch is no longer checked out at the registered destination')
    current = git(destination, 'rev-parse', 'HEAD')
    if current not in (expected_destination, approved_commit):
        raise ValueError('The destination branch moved. Review its new HEAD before promotion.')
    require_clean(destination, allow_registration=True)
    if not ancestor(destination, current, approved_commit):
        raise ValueError('The destination and approved commit have diverged')
    if current != approved_commit:
        git(destination, 'merge', '--ff-only', '--no-overwrite-ignore', approved_commit)
    isolation_floor.refresh(state)
    state['promoted'] = approved_commit
    save(file, state)
    return {'destination': str(destination), 'branch': state['destination_branch'], 'commit': approved_commit}


def main():
    from ordo_mentium import server
    from ordo_mentium.installation import HOME, SOURCE, require_active_release
    parser = argparse.ArgumentParser(description='Fast-forward only after the user approves the exact local commit.')
    parser.add_argument('project', type=Path)
    parser.add_argument('--approved-commit', required=True)
    parser.add_argument('--expected-destination', required=True)
    parser.add_argument('--approval-file', type=Path,
                        help='JSON {expires_at, signature} from an external signer (required only in '
                             'protected mode with a pinned approval public key)')
    args = parser.parse_args()
    _, key = project.identify(args.project)
    runs = server.RUNTIME / 'projects' / key / 'runs'
    file = runs / 'supervisor.json'
    try:
        with ExitStack() as stack:
            if not SOURCE:
                stack.enter_context(server.lock_file(HOME / 'setup.lock'))
                require_active_release()
            stack.enter_context(server.lock_file(runs / 'active.lock'))
            for record in (file, *sorted((runs / 'supervisor-history').glob('*.json'))):
                state = load(record)
                if state and any(row['commit'] == args.approved_commit for row in state['integrated']):
                    file = record
                    break
            else:
                raise ValueError('This commit is outside the recorded supervisor integrations')
            approval = None
            if args.approval_file is not None:
                from ordo_mentium.approvals import load_approval_file
                approval = load_approval_file(args.approval_file)
            print(json.dumps(promote(file, state, args.approved_commit, args.expected_destination,
                                     approval=approval)))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Local promotion stopped: {error}\n')


if __name__ == '__main__':
    main()
