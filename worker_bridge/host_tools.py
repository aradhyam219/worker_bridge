"""Trusted host executable lookup.

Linux: resolve ``git``/``docker`` only from absolute PATH entries,
skipping relative/empty entries and anything inside the current
directory, the registered project tree, or a caller-supplied excluded
tree.  Results are cached by (tool, PATH, excluded roots) so repeated
Git calls stay fast.  Windows is deferred: delegate to
``shutil.which`` unchanged.
"""
import os
import shutil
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

    Pass None to clear.  No-op on non-Linux platforms (Windows lookup is
    unchanged).  A filesystem-root project excludes nothing: '/' would
    otherwise exclude every absolute PATH entry such as /usr/bin.
    """
    global _registered_project
    if sys.platform != 'linux':
        return
    if root is None:
        _registered_project = None
        return
    try:
        resolved = Path(root).resolve()
    except OSError:
        return
    _registered_project = None if resolved == Path(resolved.anchor) else resolved


@lru_cache(maxsize=128)
def _search(name, path_value, excluded):
    seen, seen_resolved = set(), set()
    for entry in path_value.split(os.pathsep):
        if not entry or entry in seen:
            continue
        seen.add(entry)
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue  # relative, '.' and empty entries are never trusted
        try:
            resolved_entry = entry_path.resolve()
        except OSError:
            continue
        if resolved_entry in seen_resolved or any(_within(resolved_entry, root) for root in excluded):
            continue
        seen_resolved.add(resolved_entry)
        candidate = entry_path / name
        try:
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if any(_within(resolved, root) for root in excluded):
            continue  # symlink into an excluded tree
        return str(candidate)
    return None


def find_trusted_executable(name, *, environ=None, excluded=()):
    """First trusted absolute path for bare *name*, or None (Linux semantics)."""
    if not name or '/' in name or '\\' in name or name in ('.', '..'):
        raise ValueError(f'Expected a bare executable name, not {name!r}')
    if sys.platform != 'linux':
        env = os.environ if environ is None else environ
        return shutil.which(name, path=env.get('PATH'))
    env = os.environ if environ is None else environ
    path_value = env.get('PATH') or os.defpath
    roots = []

    def add(resolved):
        # A '/' root (e.g. cwd) must not exclude all of /usr/bin etc.
        if resolved != Path(resolved.anchor) and resolved not in roots:
            roots.append(resolved)

    try:
        add(Path.cwd().resolve())
    except OSError:
        pass
    if _registered_project is not None:
        add(_registered_project)
    for root in excluded:
        try:
            add(Path(root).resolve())
        except OSError:
            continue
    return _search(name, path_value, tuple(roots))


def host_tool(name, *, environ=None, excluded=()):
    """Trusted path for *name*; raises FileNotFoundError on Linux if none."""
    found = find_trusted_executable(name, environ=environ, excluded=excluded)
    if found is not None:
        return found
    if sys.platform != 'linux':
        return name  # preserve the platform loader's lookup/error behaviour
    raise FileNotFoundError(f'No trusted {name} executable found in PATH')


def git_executable(*, environ=None, excluded=()):
    return host_tool('git', environ=environ, excluded=excluded)


def docker_executable(*, environ=None, excluded=()):
    return host_tool('docker', environ=environ, excluded=excluded)
