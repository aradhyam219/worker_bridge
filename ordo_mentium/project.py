"""Project-scoped Git worktrees and candidate evidence."""
import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
from pathlib import Path, PurePosixPath

from ordo_mentium.fixture import git
from ordo_mentium.host_tools import register_project_root
from ordo_mentium.installation import RUNTIME


WORKTREES = (Path.home() / '.codex' if os.name == 'nt' else RUNTIME) / 'worktrees'
PROTECTED = ('.git', '.codex', '.agents', '.aws')
PYTEST_CACHE_FILES = {
    '.gitignore', 'CACHEDIR.TAG', 'README.md', 'v/cache/lastfailed',
    'v/cache/nodeids', 'v/cache/stepwise',
}


def identify(path):
    path = path.resolve(strict=True)
    root = Path(git(path, 'rev-parse', '--show-toplevel')).resolve(strict=True)
    common = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    key = hashlib.sha256(os.path.normcase(str(common)).encode()).hexdigest()[:24]
    # From now on this process serves this project: never resolve host
    # git/docker from inside it, even for worktrees outside it.
    register_project_root(root)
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


SCOPE_OVERLAP_LIMIT = 20
SCOPE_RELEVANT_STATUSES = frozenset(('running', 'needs_attention', 'ready_for_review', 'accepted'))


def scope_relation(requested, existing):
    """Overlap relation between two declared edit paths, or None.

    Paths are compared case-folded (Windows names are case-insensitive).
    'parent' means the requested directory contains the existing path;
    'child' means the requested path lies inside the existing directory.
    Sibling files/directories and mere string prefixes do not overlap.
    """
    if not isinstance(requested, str) or not isinstance(existing, str):
        return None
    requested_key = requested.casefold()
    existing_key = existing.casefold()
    if requested_key == existing_key:
        return 'same'
    if requested_key.endswith('/') and existing_key.startswith(requested_key):
        return 'parent'
    if existing_key.endswith('/') and requested_key.startswith(existing_key):
        return 'child'
    return None


def _empty_scope_report():
    return {'overlaps': [], 'total_overlaps': 0, 'truncated': False, 'warning': None}


def scope_candidate(state):
    """The single projection of a subagent record used for scope checks."""
    paths = state.get('edit_paths')
    return {'status': state.get('status'), 'supervisor': state.get('supervisor'),
            'target': state.get('target'), 'workspace': state.get('workspace'),
            'ownership_generation': state.get('ownership_generation'),
            'edit_paths': list(paths) if isinstance(paths, (list, tuple)) else []}


def scope_overlap_report(requested_paths, candidates, owner, supervisor_state=None):
    """Bounded advisory report for overlapping declared edit paths.

    ``candidates`` is an iterable of ``(subagent_id, state)`` snapshots already
    read by the caller (no I/O here). Only the same owner's unfinished
    subagents and accepted-but-not-yet-integrated subagents in the current
    session are relevant: integrated subagents, closed-session history,
    subagents from a previous session's branch, stale ownership generations,
    terminal subagents and read-only subagents
    (no edit paths) are ignored, as is every other owner's work. The
    payload names no assignment, checkout or settings data.
    """
    if not requested_paths or not owner:
        return _empty_scope_report()
    if isinstance(supervisor_state, dict):
        if supervisor_state.get('closed'):
            return _empty_scope_report()
        if supervisor_state.get('owner') not in (None, owner):
            return _empty_scope_report()
        integrated = {row.get('subagent_id') for row in (supervisor_state.get('integrated') or [])
                      if isinstance(row, dict)}
        generation = supervisor_state.get('ownership_generation')
        branch = supervisor_state.get('branch')
    else:
        integrated, generation, branch = set(), None, None
    overlaps = []
    total = 0
    for subagent_id, state in candidates:
        if not isinstance(state, dict) or subagent_id in integrated:
            continue
        if state.get('supervisor') != owner:
            continue
        if state.get('target') not in (None, 'project'):
            continue
        if state.get('status') not in SCOPE_RELEVANT_STATUSES:
            continue
        if (generation is not None and state.get('ownership_generation') is not None
                and state.get('ownership_generation') != generation):
            continue
        # A subagent stamped with a previous session's branch is history even
        # when the owner matches and no ownership generation was recorded.
        # Subagents with no workspace (dispatched without an open session)
        # keep the prior behaviour and are not excluded on this ground.
        workspace = state.get('workspace')
        if branch is not None and workspace is not None and workspace != branch:
            continue
        existing_paths = state.get('edit_paths')
        if not isinstance(existing_paths, (list, tuple)):
            continue
        for existing in existing_paths:
            for requested in requested_paths:
                relation = scope_relation(requested, existing)
                if relation is None:
                    continue
                total += 1
                if len(overlaps) < SCOPE_OVERLAP_LIMIT:
                    overlaps.append({'subagent_id': subagent_id, 'status': state.get('status'),
                                     'requested_path': requested, 'existing_path': existing,
                                     'relation': relation})
    warning = None
    if total:
        warning = (f'Edit paths overlap {total} path(s) of unfinished or '
                   'accepted-but-not-integrated subagents from this chat; '
                   'review before dispatching in parallel.')[:400]
    return {'overlaps': overlaps, 'total_overlaps': total,
            'truncated': total > len(overlaps), 'warning': warning}


def command_text(argv):
    # OpenCode matches the scanner's command string. Independent verification uses argv directly.
    return subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)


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


def checkout_destination(root, subagent_id):
    return WORKTREES / f'subagent-{subagent_id}' / Path(root).name


def discard_checkout(root, subagent_id, destination, *, isolated=False):
    """Remove only a newly created checkout for this subagent under WORKTREES.

    Returns True when the destination matched the expected subagent-owned
    location. Anything else is refused untouched so cleanup can never
    delete user files. Native worktrees are deregistered with Git first
    and only removed as a directory when Git refuses.
    """
    destination = Path(destination)
    parent = WORKTREES / f'subagent-{subagent_id}'
    try:
        relative = destination.relative_to(parent)
    except ValueError:
        return False
    if len(relative.parts) != 1 or relative.parts[0] != Path(root).name:
        return False
    try:
        if destination.is_symlink():
            return False
    except OSError:
        return False
    if isolated:
        shutil.rmtree(destination, ignore_errors=True)
    elif destination.exists():
        removed = False
        try:
            git(root, 'worktree', 'remove', '--force', str(destination))
            removed = True
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
        if not removed:
            try:
                git(root, 'worktree', 'prune')
            except Exception:
                pass
    else:
        try:
            git(root, 'worktree', 'prune')
        except Exception:
            pass
    try:
        parent.rmdir()
    except OSError:
        pass
    return True


def checkout_project(root, subagent_id, base=None, *, isolated=False):
    base = git(root, 'rev-parse', 'HEAD^{commit}') if base is None else base
    require_commit(root, base)
    destination = checkout_destination(root, subagent_id)
    destination.parent.mkdir(parents=True)
    if isolated:
        # The inspection clone is host-owned, and uses the same line endings as
        # the Linux guest without changing the user's repository configuration.
        git(root, 'clone', '--no-local', '--no-checkout', '--no-tags', str(root), str(destination))
        git(destination, 'config', 'core.autocrlf', 'false')
        git(destination, 'config', 'core.eol', 'lf')
        git(destination, 'remote', 'remove', 'origin')
        git(destination, 'checkout', '--detach', base)
    else:
        git(root, 'worktree', 'add', '--detach', str(destination), base)
    return base, destination


def status_records(cwd):
    return git(cwd, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all',
               '--ignored', '--ignore-submodules=none', raw=True).decode('utf-8').split('\0')


def regular_workspace_file(root, relative):
    """Require a plain file and reject symlink/junction ancestors before cleanup."""
    path = root
    relative_path = PurePosixPath(relative)
    parts = relative_path.parts
    if (not parts or relative_path.is_absolute() or '\\' in relative or ':' in relative
            or any(part in ('..', '.') or part.casefold() in PROTECTED for part in parts)):
        return None
    try:
        for part in parts:
            path = path / part
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)):
                return None
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not path.resolve(strict=True).is_relative_to(root)):
            return None
    except OSError:
        return None
    return path


def disposable_artifact(root, name):
    parts = PurePosixPath(name).parts
    if len(parts) > 1 and parts[-2] == '__pycache__':
        match = re.fullmatch(r'(.+)\.cpython-\d+(?:\.opt-[12])?\.pyc', parts[-1])
        if match:
            source = PurePosixPath(*parts[:-2], match.group(1) + '.py').as_posix()
            return regular_workspace_file(root, source) is not None
    if '.pytest_cache' in parts:
        cache_index = parts.index('.pytest_cache')
        return PurePosixPath(*parts[cache_index + 1:]).as_posix() in PYTEST_CACHE_FILES
    return False


def cleanup_generated_artifacts(cwd, records=None):
    """Remove only known, untracked Python artifacts from the disposable checkout.

    Return remaining Git status records; unknown ignored files, links and tracked
    modifications remain visible to the caller's scope checks.
    """
    root = cwd.resolve(strict=True)
    records = status_records(cwd) if records is None else records
    remaining = []
    for record in records:
        if record[:2] in ('??', '!!'):
            name = record[3:]
            if disposable_artifact(root, name):
                path = regular_workspace_file(root, name)
                if path is not None:
                    path.unlink()
                    continue
        remaining.append(record)
    return remaining


TEST_CHANGE_LIMIT = 20
TEST_RUNNER_CONFIGS = frozenset((
    '.coveragerc', '.pytest.ini', 'noxfile.py', 'package.json', 'pyproject.toml',
    'pytest.ini', 'setup.cfg', 'tox.ini'))
TEST_RUNNER_CONFIG_PREFIXES = (
    'jest.config.', 'vite.config.', 'vitest.config.', 'vitest.workspace.')
TEST_DIRECTORY_NAMES = frozenset((
    '__snapshots__', '__tests__', 'spec', 'specs', 'test', 'tests'))
# The stem suffix is case-sensitive (FooTest, not Contest or Latest);
# only the extension is matched case-insensitively.
CAMEL_TEST_EXTENSIONS = frozenset(('cs', 'java', 'kt', 'php'))


def _is_test_change(path):
    if not isinstance(path, str) or not path:
        return False
    raw_parts = PurePosixPath(path).parts
    parts = tuple(part.casefold() for part in raw_parts)
    if not parts:
        return False
    name, directories = parts[-1], parts[:-1]
    stem, _, extension = raw_parts[-1].rpartition('.')
    camel_test = (extension.casefold() in CAMEL_TEST_EXTENSIONS
                  and stem.endswith(('Test', 'Tests')))
    return (name == 'conftest.py' or name in TEST_RUNNER_CONFIGS
            or any(name.startswith(prefix) and len(name) > len(prefix)
                   for prefix in TEST_RUNNER_CONFIG_PREFIXES)
            or '.test.' in name or '.spec.' in name
            or name.endswith(('_spec.rb', '_test.go', '_test.py'))
            or any(part in TEST_DIRECTORY_NAMES or part.startswith('test_')
                   for part in directories)
            or name.startswith('test_')
            or (name.startswith('test') and name.endswith('.py'))
            or camel_test)


def test_change_advisory(changed):
    """Bounded advisory for test/config paths in a candidate snapshot, or None."""
    paths = sorted({path for path in changed or () if _is_test_change(path)})
    if not paths:
        return None
    shown = paths[:TEST_CHANGE_LIMIT]
    total = len(paths)
    warning = ('Review changes to assertions and test discovery. Run the original '
               'suite against the product changes before acceptance.')
    return {'paths': shown, 'total': total, 'truncated': total > len(shown),
            'warning': warning}


def candidate(cwd, base, paths, commands, index, verifier=None, changed_out=None):
    if git(cwd, 'rev-parse', 'HEAD') != base:
        raise ValueError('Subagent base revision changed')
    status = cleanup_generated_artifacts(cwd)
    changed = set()
    normalize = str.casefold if os.name == 'nt' else str
    files = {normalize(path) for path in paths if not path.endswith('/')}
    directories = tuple(normalize(path) for path in paths if path.endswith('/'))
    for record in status:
        if not record:
            continue
        name = record[3:]
        normalized = normalize(name)
        if (any(part in PROTECTED for part in name.casefold().split('/'))
                or not (normalized in files or normalized.startswith(directories))
                or record[:2] not in (' M', ' D', '??')):
            raise ValueError(f'Subagent produced a change outside the allowed scope: {name!r}')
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
    if verifier is None:
        from ordo_mentium.python_checks import verifier_config
        verifier = verifier_config(cwd, commands)
    digest = hashlib.sha256(repr((base, patch, commands, contents.hexdigest(), verifier)).encode()).hexdigest()
    if changed_out is not None:
        changed_out.extend(changed)
    return patch, digest
