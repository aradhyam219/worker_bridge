"""Trusted host executable lookup.

Linux: resolve ``git``/``docker`` only from absolute PATH entries,
skipping relative/empty entries and anything inside the current
directory or a caller-supplied excluded (project) tree.  Results are
cached by (tool, PATH, excluded roots) so repeated Git calls stay fast.
Windows is deferred: delegate to ``shutil.which`` unchanged.
"""
import os
import shutil
import sys
from functools import lru_cache
from pathlib import Path


def _within(path, root):
    return path == root or root in path.parents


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
    try:
        roots.append(Path.cwd().resolve())
    except OSError:
        pass
    for root in excluded:
        try:
            resolved = Path(root).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return _search(name, path_value, tuple(roots))


# Short alias kept for callers/tests that prefer resolve_* naming.
trusted_executable = find_trusted_executable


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
