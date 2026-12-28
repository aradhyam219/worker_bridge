"""Trusted host executable lookup.

Linux and Windows: resolve ``git``/``docker`` only from absolute PATH
entries, skipping relative/empty entries and anything inside the current
directory, the registered project tree, or a caller-supplied excluded
tree (cwd and caller roots inside a repository exclude the whole
containing repository, found via the nearest ancestor ``.git``).
On Windows only ``<name>.exe`` files are trusted -- PATHEXT
scripts (``.bat``/``.cmd``/``.com``/...) and extensionless files are
never returned (the resolved final target must also be ``.exe``), there
is no implicit current-directory lookup, and comparisons are
case-insensitive over resolved (junction/symlink-free) paths, so
aliases into an excluded tree are rejected in any case spelling.  The
resolved final absolute ``.exe`` path is returned, never a link.
Results are cached on Linux by (tool, PATH, excluded roots) so repeated
Git calls stay fast; Windows lookups are uncached so a
removed or repointed link can never yield a stale trusted path.  Missing
tools fail closed (``None`` / ``FileNotFoundError``) on every platform.
"""
import os
import sys
from functools import lru_cache
from pathlib import Path


def _within(path, root):
    return path == root or root in path.parents


# Resolved root of the project registered in this process, or None.  The
# installed server starts from a trusted cwd, so the project tree is no
# longer the cwd; registering it here keeps every host-tool lookup (git
# in a worktree, docker, CLI image resolution) from using executables
# shipped inside that project.  Only the most recently registered
# project is excluded, so unrelated projects keep their usual lookup.
_registered_project = None


def register_project_root(root):
    """Exclude the registered project tree from trusted lookups.

    Pass None to clear.  A filesystem-root project excludes nothing: '/'
    (or a drive root such as 'C:\\') would otherwise exclude every
    absolute PATH entry such as /usr/bin.
    """
    global _registered_project
    if root is None:
        _registered_project = None
        return
    try:
        resolved = Path(root).resolve()
    except OSError:
        return
    _registered_project = None if resolved == Path(resolved.anchor) else resolved


def _containing_repo(resolved):
    """Nearest ancestor (including itself) holding a ``.git`` dir/file, or None."""
    for ancestor in (resolved, *resolved.parents):
        if os.path.lexists(ancestor / '.git'):
            return ancestor
    return None


def _search_uncached(name, path_value, excluded, windows):
    filename = name + '.exe' if windows and not name.casefold().endswith('.exe') else name
    seen, seen_resolved = set(), set()
    for entry in path_value.split(os.pathsep):
        if windows and len(entry) >= 2 and entry[0] == '"' and entry[-1] == '"':
            entry = entry[1:-1]
        if not entry or entry in seen:
            continue
        seen.add(entry)
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue  # relative, '.' and empty entries are never trusted
        if windows and not entry_path.drive:
            continue  # rooted but drive-relative ('\\bin'): implicit drive
        try:
            resolved_entry = entry_path.resolve()
        except OSError:
            continue
        if resolved_entry in seen_resolved or any(_within(resolved_entry, root) for root in excluded):
            continue
        seen_resolved.add(resolved_entry)
        candidate = entry_path / filename
        try:
            if not candidate.is_file():
                continue
            if not windows and not os.access(candidate, os.X_OK):
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if any(_within(resolved, root) for root in excluded):
            continue  # symlink/junction into an excluded tree
        if windows:
            # Final target must be a trusted .exe, not a linked script.
            if resolved.suffix.casefold() != '.exe':
                continue
            return str(resolved)
        return str(candidate)
    return None


@lru_cache(maxsize=128)
def _search(name, path_value, excluded):
    return _search_uncached(name, path_value, excluded, False)


def find_trusted_executable(name, *, environ=None, excluded=()):
    """First trusted absolute path for bare *name*, or None."""
    if not name or '/' in name or '\\' in name or name in ('.', '..'):
        raise ValueError(f'Expected a bare executable name, not {name!r}')
    if sys.platform == 'win32' and ':' in name:
        raise ValueError(f'Expected a bare executable name, not {name!r}')
    env = os.environ if environ is None else environ
    path_value = env.get('PATH') or os.defpath
    roots = []

    def add(resolved):
        # A '/' root (e.g. cwd) must not exclude all of /usr/bin etc.
        if resolved != Path(resolved.anchor) and resolved not in roots:
            roots.append(resolved)

    def add_tree(resolved):
        add(resolved)
        repo = _containing_repo(resolved)
        if repo is not None:
            add(repo)

    try:
        add_tree(Path.cwd().resolve())
    except (OSError, RuntimeError):
        return None  # unresolvable cwd exclusion: fail closed
    if _registered_project is not None:
        add_tree(_registered_project)
    for root in excluded:
        try:
            resolved = Path(root).resolve()
        except (OSError, RuntimeError):
            return None  # unresolvable exclusion: fail closed
        add_tree(resolved)
    if sys.platform == 'win32':
        # Uncached: never hand back a stale link to a removed/repointed tool.
        return _search_uncached(name, path_value, tuple(roots), True)
    return _search(name, path_value, tuple(roots))


def host_tool(name, *, environ=None, excluded=()):
    """Trusted path for *name*; raises FileNotFoundError if none."""
    found = find_trusted_executable(name, environ=environ, excluded=excluded)
    if found is not None:
        return found
    raise FileNotFoundError(f'No trusted {name} executable found in PATH')


def git_executable(*, environ=None, excluded=()):
    return host_tool('git', environ=environ, excluded=excluded)


def docker_executable(*, environ=None, excluded=()):
    return host_tool('docker', environ=environ, excluded=excluded)
