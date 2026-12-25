"""Project-scoped Git worktrees and candidate evidence."""
import hashlib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from worker_bridge.fixture import git


WORKTREES = Path.home() / '.codex' / 'worktrees'
PROTECTED = ('.git', '.codex', '.agents', '.aws')


def identify(path):
    path = path.resolve(strict=True)
    root = Path(git(path, 'rev-parse', '--show-toplevel')).resolve(strict=True)
    common = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    key = hashlib.sha256(os.path.normcase(str(common)).encode()).hexdigest()[:24]
    return root, key


def edit_scope(paths):
    edit_paths = set()
    for scope in paths:
        name = scope.removesuffix('/')
        parts = name.split('/')
        if (not name or str(PurePosixPath(name)) != name or not all(
                part not in ('', '.', '..') and part.casefold() not in PROTECTED
                and part.rstrip(' .') == part and not re.search(r'[<>:"\\|?*~\[\]\x00-\x1f]', part)
                and not Path(part).is_reserved() for part in parts)):
            raise ValueError(f'Expected a repository-relative file or directory ending in /: {scope!r}')
        edit_paths.add(scope)
    if len({name.casefold() for name in edit_paths}) != len(edit_paths):
        raise ValueError('Edit paths must have distinct Windows names')
    return sorted(edit_paths)


def command_text(argv):
    # OpenCode matches the scanner's command string. Independent verification uses argv directly.
    return subprocess.list2cmdline(argv)


def check_commands(commands):
    for argv in commands:
        if not argv or not argv[0] or len(command_text(argv)) > 1500 or any(
                re.search(r'[\x00-\x1f;&|<>*?$`%!]', arg) for arg in argv):
            raise ValueError('Use executable arguments without shell operators or wildcard expansion')
        if Path(argv[0]).stem.casefold() in ('cmd', 'powershell', 'pwsh', 'sh', 'bash'):
            raise ValueError('Use the verifier executable directly')
    return commands


def require_commit(root, base):
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', base):
        raise ValueError('Use a full commit ID')
    if git(root, 'cat-file', '-t', base) != 'commit':
        raise ValueError('Use a commit ID, rather than a tag or other Git object')


def checkout_project(root, worker_id, base=None):
    base = git(root, 'rev-parse', 'HEAD^{commit}') if base is None else base
    require_commit(root, base)
    destination = WORKTREES / f'worker-{worker_id}' / root.name
    destination.parent.mkdir(parents=True)
    git(root, 'worktree', 'add', '--detach', str(destination), base)
    return base, destination


def candidate(cwd, base, paths, commands, index):
    if git(cwd, 'rev-parse', 'HEAD') != base:
        raise ValueError('Worker base revision changed')
    status = git(cwd, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all', '--ignored',
                 '--ignore-submodules=none',
                 raw=True).decode('utf-8')
    changed = set()
    files = {path.casefold() for path in paths if not path.endswith('/')}
    directories = tuple(path.casefold() for path in paths if path.endswith('/'))
    for record in status.split('\0'):
        if not record:
            continue
        name = record[3:]
        normalized = name.casefold()
        if (any(part in PROTECTED for part in normalized.split('/'))
                or not (normalized in files or normalized.startswith(directories))
                or record[:2] not in (' M', ' D', '??')):
            raise ValueError(f'Worker produced a change outside the allowed scope: {name!r}')
        changed.add(name)
    contents = hashlib.sha256()
    for name in sorted(changed):
        file = cwd / name
        contents.update(name.encode() + b'\0')
        if file.exists() or file.is_symlink():
            if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(cwd.resolve()):
                raise ValueError(f'Candidate must be a regular file in the worktree: {name!r}')
            with file.open('rb') as stream:
                contents.update(hashlib.file_digest(stream, 'sha256').digest())
    env = {**os.environ, 'GIT_INDEX_FILE': str(index), 'GIT_LITERAL_PATHSPECS': '1'}
    git(cwd, 'read-tree', base, env=env)
    if changed:
        names = b'\0'.join(name.encode('utf-8') for name in sorted(changed)) + b'\0'
        git(cwd, 'add', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
            env=env, raw=True, input_bytes=names)
    patch = git(cwd, 'diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv',
                base, '--', env=env, raw=True)
    digest = hashlib.sha256(repr((base, patch, commands, contents.hexdigest())).encode()).hexdigest()
    return patch, digest
