"""Preview-first cleanup of closed clean Ordo Mentium-owned worktrees."""
import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ordo_mentium import project, state_store
from ordo_mentium.fixture import git
from ordo_mentium.host import lock
from ordo_mentium.installation import HOME, RUNTIME, SOURCE, require_active_release

FINAL_SUBAGENT = frozenset(('accepted', 'cancelled', 'failed'))
PARENT = re.compile(r'(subagent|supervisor|worker)-([0-9a-f]{32})')
SHA = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')


class CleanupError(ValueError):
    def __init__(self, message, blockers=None, removed=None):
        super().__init__(message)
        self.blockers = list(blockers or [])
        self.removed = list(removed or [])


def _resolve(path):
    return Path(path).resolve(strict=False)


def _canon(path):
    text = str(_resolve(path))
    return os.path.normcase(text) if sys.platform == 'win32' else text


def _is_link(path):
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


def _plain_file(path):
    return Path(path).is_file() and not _is_link(path)


def _link_exists(path):
    return os.path.lexists(path) and _is_link(path)


def _hash_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load_record(path, kind, damaged):
    path = Path(path)
    if _is_link(path):
        damaged.append({'file': str(path), 'error': 'record path is a link'})
        return None
    try:
        return state_store.load(path, kind)
    except (state_store.StateError, OSError, ValueError) as error:
        damaged.append({'file': str(path), 'error': str(error)})
        return None


@contextmanager
def _locked(runs):
    runs = Path(runs)
    if _link_exists(runs):
        raise CleanupError('Runs directory is a link')
    runs.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        if not SOURCE:
            stream = (HOME / 'setup.lock')
            if _link_exists(stream):
                raise CleanupError('Setup lock path is a link')
            stream.parent.mkdir(parents=True, exist_ok=True)
            handle = stream.open('a+b')
            try:
                lock(handle)
            except OSError:
                handle.close()
                raise CleanupError('Another Ordo Mentium process owns the active lock') from None
            stack.callback(handle.close)
            require_active_release()
        target = runs / 'active.lock'
        if _link_exists(target):
            raise CleanupError('Active lock path is a link')
        handle = target.open('a+b')
        try:
            lock(handle)
        except OSError:
            handle.close()
            raise CleanupError('Another Ordo Mentium process owns the active lock') from None
        stack.callback(handle.close)
        yield runs


def _common_dir(root):
    return _resolve(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir'))


def _worktree_list(root):
    entries = {}
    current = {}
    for line in git(root, 'worktree', 'list', '--porcelain').splitlines():
        if not line:
            if current.get('worktree'):
                entries[_canon(current['worktree'])] = current
            current = {}
            continue
        key, _, value = line.partition(' ')
        if key == 'worktree':
            current['worktree'] = value
        elif key == 'HEAD':
            current['head'] = value
        elif key == 'branch':
            current['branch'] = value
        elif key == 'detached':
            current['detached'] = True
        elif key in ('bare', 'locked', 'prunable'):
            current[key] = value or True
    if current.get('worktree'):
        entries[_canon(current['worktree'])] = current
    return entries


def _scan_symlinks(checkout):
    blockers = []
    stack = [Path(checkout)]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as error:
            blockers.append(f'cannot scan worktree ({error})')
            return blockers
        for entry in entries:
            if directory == Path(checkout) and entry.name == '.git':
                continue
            path = Path(entry.path)
            if _is_link(path):
                blockers.append(f'link inside worktree {entry.name!r}')
                return blockers
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif not entry.is_file(follow_symlinks=False):
                blockers.append(f'non-regular file inside worktree {entry.name!r}')
                return blockers
    return blockers


def _candidate():
    return {'supervisors': [], 'subagents': [], 'entry': None, 'blockers': [], 'path': None, 'lexical': None}


def _build(root, key, runs, worktrees):
    root = _resolve(root)
    runs = Path(runs)
    worktrees = Path(worktrees)
    worktrees_resolved = _resolve(worktrees)
    damaged = []
    global_blockers = []
    if not runs.is_dir():
        global_blockers.append('runs directory is missing')
    elif _is_link(runs):
        global_blockers.append('runs directory is a link')
    journal = runs / 'transfer-journal.json'
    if os.path.lexists(journal):
        global_blockers.append('interrupted transfer or recovery journal is present')
    supervisors = []
    subagents = []
    if (runs / 'supervisor.json').exists():
        value = _load_record(runs / 'supervisor.json', 'supervisor', damaged)
        if value is not None:
            supervisors.append((runs / 'supervisor.json', value))
    history_dir = runs / 'supervisor-history'
    if history_dir.is_dir() and _is_link(history_dir):
        global_blockers.append('supervisor history directory is a link')
    elif history_dir.is_dir():
        for file in sorted(history_dir.glob('*.json')):
            value = _load_record(file, 'supervisor', damaged)
            if value is not None:
                supervisors.append((file, value))
    if runs.is_dir():
        for file in sorted(runs.glob('*/status.json')):
            if _is_link(file.parent):
                damaged.append({'file': str(file), 'error': 'subagent record directory is a link'})
                continue
            value = _load_record(file, 'subagent', damaged)
            if value is not None:
                subagents.append((file.parent.name, file, value))
    try:
        listed = _worktree_list(root)
        common = _common_dir(root)
    except (OSError, subprocess.CalledProcessError) as error:
        raise CleanupError(f'cannot identify repository worktrees ({error})') from error
    candidates = {}

    def slot(path, lexical=None):
        marker = _canon(path)
        item = candidates.setdefault(marker, _candidate())
        if item['path'] is None:
            item['path'] = str(_resolve(path))
        if lexical is not None and item['lexical'] is None:
            item['lexical'] = str(Path(lexical))
        return item

    for file, state in supervisors:
        checkout = state.get('checkout')
        if isinstance(checkout, str) and checkout:
            item = slot(checkout, checkout)
            item['supervisors'].append((file, state))
    for subagent_id, file, state in subagents:
        checkout = state.get('checkout')
        under = False
        if isinstance(checkout, str) and checkout:
            try:
                under = _resolve(checkout).is_relative_to(worktrees_resolved)
            except ValueError:
                under = False
        if state.get('target') == 'project' or under:
            item = slot(checkout or (file.parent / 'worktree'), checkout)
            item['subagents'].append((subagent_id, file, state))
    for marker, entry in listed.items():
        path = _resolve(entry['worktree'])
        try:
            relative = path.relative_to(worktrees_resolved)
        except ValueError:
            continue
        if len(relative.parts) == 2:
            slot(path, entry['worktree'])['entry'] = entry
    if worktrees.is_dir():
        for parent in sorted(worktrees.glob('*-*')):
            leaf = parent / root.name
            if leaf.exists():
                marker = _canon(leaf)
                if marker not in candidates:
                    slot(leaf, leaf)
    predicted_key = hashlib.sha256(os.path.normcase(str(common)).encode()).hexdigest()[:24]
    if predicted_key != key:
        global_blockers.append('repository identity does not match its records directory')
    pending_subagents = set()
    for _, state in supervisors:
        pending = state.get('pending')
        if isinstance(pending, dict) and isinstance(pending.get('subagent_id'), str):
            pending_subagents.add(pending['subagent_id'])
    results = []
    for marker in sorted(candidates):
        item = candidates[marker]
        results.append(_assess(root, key, runs, worktrees, worktrees_resolved, common, listed, item, damaged, global_blockers, pending_subagents))
    results.sort(key=lambda row: (not (row['id'] or '').startswith('supervisor-'), row['id'] or '', row['path'] or ''))
    eligible = [row for row in results if not row['blockers']]
    blocked = [row for row in results if row['blockers']]
    digest = hashlib.sha256(json.dumps({
        'version': 1, 'project_key': key,
        'eligible': [{name: row[name] for name in ('id', 'kind', 'path', 'head', 'branch', 'record_sha256', 'usage_sha256', 'gitdir')} for row in eligible],
    }, sort_keys=True).encode()).hexdigest()
    return {
        'project': str(root), 'project_key': key, 'runs': str(runs), 'worktrees': str(worktrees),
        'digest': digest, 'eligible': eligible, 'blocked': blocked,
        'damaged': damaged, 'blockers': sorted(set(global_blockers)),
    }


def _assess(root, key, runs, worktrees, worktrees_resolved, common, listed, item, damaged, global_blockers, pending_subagents):
    blockers = list(global_blockers)
    if damaged:
        blockers.append('damaged ordo records are present')
    path_text = item['path'] or ''
    path = Path(path_text)
    lexical = Path(item['lexical']) if item['lexical'] else path
    supervisors = item['supervisors']
    subagents = item['subagents']
    if len(supervisors) + len(subagents) != 1:
        blockers.append('worktree ownership is missing or ambiguous')
    kind = None
    record_file = None
    state = None
    subagent_id = None
    if len(supervisors) == 1 and not subagents:
        kind = 'supervisor'
        record_file, state = supervisors[0]
    elif len(subagents) == 1 and not supervisors:
        kind = 'subagent'
        subagent_id, record_file, state = subagents[0]
    else:
        kind = 'subagent' if subagents else 'supervisor'
        if supervisors:
            record_file, state = supervisors[0]
        elif subagents:
            subagent_id, record_file, state = subagents[0]
    try:
        relative = path.relative_to(worktrees_resolved)
    except ValueError:
        relative = None
    match = PARENT.fullmatch(relative.parts[0]) if relative is not None and len(relative.parts) == 2 else None
    parent_kind = match.group(1) if match else None
    suffix = match.group(2) if match else None
    candidate_id = f'{parent_kind}-{suffix}' if match else None
    if match is None:
        blockers.append('checkout is not a direct Ordo Mentium-owned worktree path')
    elif relative.parts[1] != root.name:
        blockers.append('checkout leaf does not match the project name')
    if kind == 'subagent' and parent_kind not in ('subagent', 'worker'):
        blockers.append('subagent checkout path is inconsistent with its record')
    if kind == 'supervisor' and parent_kind != 'supervisor':
        blockers.append('supervisor checkout path is inconsistent with its record')
    if lexical != path and _canon(lexical) == _canon(path):
        expected = worktrees / (candidate_id or '') / root.name
        if match and _canon(expected) != _canon(lexical):
            blockers.append('recorded checkout path is not the canonical ordo path')
        if any(part in ('.', '..') for part in Path(str(lexical)).parts):
            blockers.append('recorded checkout path contains traversal')
    for depth in range(1, 3):
        if relative is not None and len(relative.parts) >= depth:
            probe = worktrees_resolved.joinpath(*relative.parts[:depth])
            prefix = worktrees.joinpath(*relative.parts[:depth])
            if probe.exists() and _is_link(prefix):
                blockers.append('link in ordo worktree path')
                break
    if _is_link(worktrees):
        blockers.append('ordo worktrees root is a link')
    record_sha = None
    usage_sha = None
    if record_file is not None and _plain_file(record_file):
        try:
            record_sha = _hash_file(record_file)
        except OSError as error:
            blockers.append(f'cannot hash owning record ({error})')
    if path == root or not path.is_relative_to(worktrees_resolved):
        blockers.append('checkout is the project or outside ordo worktrees')
    entry = item['entry']
    head = None
    branch = None
    gitdir = None
    if state is not None and kind == 'supervisor':
        if state.get('closed') is not True:
            blockers.append('supervisor session is not closed')
        if _canon(state.get('destination', '')) != _canon(root):
            blockers.append('supervisor destination does not match this project')
        if state.get('pending') is not None:
            blockers.append('supervisor integration is pending')
        if state.get('integrated') and state.get('promoted') != state.get('head'):
            blockers.append('unpromoted supervisor commits are preserved')
        if not isinstance(state.get('branch'), str) or not state['branch'].startswith('refs/heads/codex/supervisor-'):
            blockers.append('supervisor branch is not a ordo branch')
        elif suffix and state['branch'] != f'refs/heads/codex/supervisor-{suffix}':
            blockers.append('supervisor branch does not match its checkout')
    if state is not None and kind == 'subagent':
        if not isinstance(state.get('checkout'), str) or not state['checkout']:
            blockers.append('subagent checkout is missing from its record')
        if subagent_id != suffix:
            blockers.append('subagent record directory does not match its checkout')
        if state.get('status') not in FINAL_SUBAGENT:
            blockers.append('subagent work is not final')
        if state.get('export_pending') and not state.get('discarded_unexported'):
            blockers.append('subagent has unexported work')
        if not isinstance(state.get('supervisor'), str) or not state['supervisor']:
            blockers.append('subagent ownership is ambiguous')
        if state.get('target') != 'project':
            blockers.append('subagent record is not a project subagent')
        verification = state.get('verification')
        if isinstance(verification, dict) and verification.get('status') == 'running':
            blockers.append('subagent verification is still running')
        if subagent_id in pending_subagents:
            blockers.append('supervisor integration is pending for this subagent')
        usage_file = record_file.parent / 'usage.json' if record_file else None
        if usage_file is not None and usage_file.exists():
            if not _plain_file(usage_file):
                blockers.append('subagent accounting record is a link or not a regular file')
            else:
                usage_sha = _hash_file(usage_file)
                try:
                    state_store.load(usage_file, 'usage')
                except (state_store.StateError, OSError, ValueError):
                    blockers.append('subagent accounting record is damaged')
    if entry is None:
        blockers.append('checkout is not a registered linked worktree')
    else:
        head = entry.get('head')
        branch = entry.get('branch')
        if entry.get('bare') or entry.get('locked') or entry.get('prunable'):
            blockers.append('worktree is bare locked or prunable')
    if not SHA.fullmatch(head or ''):
        blockers.append('worktree HEAD is not a full commit')
    git_file = path / '.git'
    if not path.is_dir() or _is_link(path):
        blockers.append('checkout is missing or is a link')
    elif not _plain_file(git_file):
        blockers.append('checkout git file is missing or is a link')
    else:
        try:
            text = git_file.read_text(encoding='utf-8').strip()
            if not text.startswith('gitdir:'):
                raise ValueError('unexpected git file')
            admin = _resolve(text.split(':', 1)[1].strip())
            gitdir = str(admin)
            if admin.parent != common / 'worktrees':
                blockers.append('worktree admin directory is outside the project repository')
            if _is_link(admin) or not admin.is_dir():
                blockers.append('worktree admin directory is missing or is a link')
            elif _plain_file(admin / 'commondir'):
                pointed = (admin / Path((admin / 'commondir').read_text(encoding='utf-8').strip())).resolve(strict=False)
                if pointed != common:
                    blockers.append('worktree common directory does not match this project')
            if _plain_file(admin / 'gitdir'):
                pointed = (admin / Path((admin / 'gitdir').read_text(encoding='utf-8').strip())).resolve(strict=False)
                if pointed != git_file:
                    blockers.append('worktree admin back-reference does not match')
        except (OSError, ValueError) as error:
            blockers.append(f'cannot verify worktree identity ({error})')
    if state is not None and kind == 'supervisor' and head and state.get('head') != head:
        blockers.append('supervisor HEAD has drifted from its record')
    if state is not None and kind == 'supervisor' and branch and state.get('branch') != branch:
        blockers.append('supervisor branch has drifted from its record')
    if state is not None and kind == 'subagent':
        if branch is not None or not entry or not entry.get('detached'):
            blockers.append('subagent checkout is not detached')
        base = state.get('base')
        if not isinstance(base, str) or not SHA.fullmatch(base):
            blockers.append('subagent base is missing or is not a full commit')
        elif head and head != base:
            blockers.append('subagent HEAD has unpromoted commits')
        if state.get('execution') == 'isolated':
            blockers.append('isolated clone is not a linked worktree')
    if path.is_dir() and not _is_link(path):
        try:
            records = [row for row in project.status_records(path) if row]
        except (OSError, subprocess.CalledProcessError) as error:
            blockers.append(f'cannot verify a clean checkout ({error})')
            records = ['dirty']
        if records:
            blockers.append('checkout is dirty or has untracked or ignored files')
        blockers.extend(_scan_symlinks(path))
    return {
        'id': candidate_id, 'kind': kind, 'path': path_text, 'head': head, 'branch': branch,
        'gitdir': gitdir, 'record_sha256': record_sha, 'usage_sha256': usage_sha,
        'blockers': sorted(set(blockers)),
    }


def _plan(repository, runs_dir=None, worktrees_root=None):
    root, key = project.identify(repository)
    runs = Path(runs_dir) if runs_dir is not None else RUNTIME / 'projects' / key / 'runs'
    worktrees = Path(worktrees_root) if worktrees_root is not None else Path(project.WORKTREES)
    return _build(root, key, runs, worktrees), root


def preview(repository, *, runs_dir=None, worktrees_root=None):
    """Build a read-only preview bound by its digest."""
    plan, _ = _plan(repository, runs_dir, worktrees_root)
    return plan


def _recheck(entry, root):
    path = Path(entry['path'])
    if not path.is_dir() or _is_link(path) or not _plain_file(path / '.git'):
        raise CleanupError(f'refusing to remove changed worktree {entry["path"]}')
    text = (path / '.git').read_text(encoding='utf-8').strip()
    if not text.startswith('gitdir:') or str(_resolve(text.split(':', 1)[1].strip())) != entry['gitdir']:
        raise CleanupError(f'refusing to remove worktree with changed identity {entry["path"]}')
    if git(path, 'rev-parse', 'HEAD') != entry['head']:
        raise CleanupError(f'refusing to remove worktree with changed HEAD {entry["path"]}')
    if [row for row in project.status_records(path) if row]:
        raise CleanupError(f'refusing to remove dirty worktree {entry["path"]}')


def apply_preview(repository, *, digest=None, ids=None, runs_dir=None, worktrees_root=None):
    """Remove exactly the previewed eligible worktrees under the active lock."""
    if not digest and not ids:
        raise CleanupError('Explicit apply requires a preview digest or exact preview ids')
    if ids is not None and len(set(ids)) != len(ids):
        raise CleanupError('Preview ids must be exact and unique')
    root, key = project.identify(repository)
    runs = Path(runs_dir) if runs_dir is not None else RUNTIME / 'projects' / key / 'runs'
    worktrees = Path(worktrees_root) if worktrees_root is not None else Path(project.WORKTREES)
    removed = []
    with _locked(runs):
        plan = _build(root, key, runs, worktrees)
        eligible_ids = [row['id'] for row in plan['eligible']]
        if digest is not None and digest != plan['digest']:
            raise CleanupError('Stale cleanup preview digest', removed=removed)
        if ids is not None and set(ids) != set(eligible_ids):
            raise CleanupError('Cleanup ids do not exactly match the current preview', removed=removed)
        if not plan['eligible']:
            raise CleanupError('No eligible worktrees in the current preview', removed=removed)
        for entry in plan['eligible']:
            try:
                _recheck(entry, root)
            except CleanupError as error:
                raise CleanupError(str(error), removed=removed) from error
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                raise CleanupError(f'cannot reverify {entry["path"]} ({error})', removed=removed) from error
            try:
                git(root, 'worktree', 'remove', entry['path'])
            except (OSError, subprocess.CalledProcessError) as error:
                raise CleanupError(f'git refused to remove {entry["path"]} ({error})', removed=removed) from error
            if Path(entry['path']).exists():
                raise CleanupError(f'worktree removal left {entry["path"]} in place', removed=removed)
            removed.append(entry['id'])
    return {'project': str(root), 'project_key': key, 'digest': plan['digest'], 'removed': removed, 'runs': str(runs)}


def main(argv=None, *, runs_dir=None, worktrees_root=None):
    parser = argparse.ArgumentParser(prog='ordo-mentium cleanup', description='Preview-first cleanup of closed clean Ordo Mentium-owned worktrees.')
    parser.add_argument('repository', type=Path)
    parser.add_argument('--apply', action='store_true', help='Remove the exact previewed eligible worktrees')
    parser.add_argument('--preview-digest')
    parser.add_argument('--id', action='append', dest='ids')
    args = parser.parse_args(argv)
    try:
        if args.apply:
            result = apply_preview(args.repository, digest=args.preview_digest, ids=args.ids, runs_dir=runs_dir, worktrees_root=worktrees_root)
        else:
            if args.preview_digest or args.ids:
                raise CleanupError('Preview binding options require --apply')
            result = preview(args.repository, runs_dir=runs_dir, worktrees_root=worktrees_root)
        print(json.dumps(result, indent=2))
        return 0
    except CleanupError as error:
        print(json.dumps({'error': str(error), 'blockers': error.blockers, 'removed': error.removed}, indent=2), file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(json.dumps({'error': f'{type(error).__name__}: {error}'}, indent=2), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
