"""Opt-in scanning of one tracked Git snapshot for likely secrets.

Findings contain only repository-relative locations and finding kinds.
Git object identifiers are used for content reads so worktree paths and
symbolic links are never followed.
"""
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import subprocess

from worker_bridge.host_tools import git_executable


MAX_FILES = 10000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_FINDINGS = 1000
_TIMEOUT = 30

_SHA = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
_SELECTOR = re.compile(r'[A-Za-z0-9._/@^{}~-]{1,200}')
_DETECTORS = (
    ('openrouter_api_key', re.compile(rb'sk-or-v1-[0-9a-fA-F]{64}(?![0-9a-fA-F])')),
    ('private_key_header', re.compile(rb'-----BEGIN (?:[A-Z0-9]+(?: [A-Z0-9]+)* )?PRIVATE KEY-----')),
    ('aws_access_key_id', re.compile(rb'(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])')),
    ('github_token', re.compile(rb'(?:gh[pousr]_[A-Za-z0-9_]{20,255}|github_pat_[A-Za-z0-9_]{22,255})')),
    ('gitlab_token', re.compile(rb'glpat-[A-Za-z0-9_-]{20,}')),
    ('stripe_live_secret_key', re.compile(rb'(?<![A-Za-z0-9])sk_live_[A-Za-z0-9]{16,}')),
    ('slack_token', re.compile(rb'xox[baprs]-[A-Za-z0-9-]{10,}')),
    ('google_api_key', re.compile(rb'AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])')),
)
_SENSITIVE_NAMES = {
    '.env', '.netrc', 'credentials', 'credentials.json', '.credentials',
    'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa',
    'service-account.json', 'service_account.json',
}
_SENSITIVE_SUFFIXES = ('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore')
_SAFE_ENV_PREFIXES = ('.env.example', '.env.sample', '.env.template', '.env.dist')


class PreflightError(Exception):
    pass


def _environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_CONFIG')}
    env.pop('OPENROUTER_API_KEY', None)
    env['GIT_PAGER'] = 'cat'
    env['GIT_TERMINAL_PROMPT'] = '0'
    return env


def _git_args(executable, root, *args):
    return [
        str(executable), '--no-pager',
        '-c', f'core.hooksPath={os.devnull}',
        '-c', 'core.fsmonitor=false',
        '-c', 'core.pager=cat',
        '-C', str(root), *args,
    ]


def _run_text(executable, cwd, root, *args):
    try:
        result = subprocess.run(
            _git_args(executable, root, *args), cwd=str(cwd),
            env=_environment(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise PreflightError('Git could not be run for this repository') from error
    if result.returncode != 0:
        return None
    return result.stdout.decode('utf-8', 'replace').strip()


def _popen(executable, root, *args):
    try:
        return subprocess.Popen(
            _git_args(executable, root, *args), env=_environment(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise PreflightError('Git could not be run for this repository') from error


def _close(process):
    if process is None:
        return
    try:
        if process.stdin is not None:
            process.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    finally:
        if process.stdout is not None:
            process.stdout.close()


def _resolve_root(executable, repository):
    try:
        given = repository.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise PreflightError('Repository path is not available') from error
    if not given.is_dir():
        raise PreflightError('Repository path is not a directory')
    text = _run_text(executable, given, given, 'rev-parse', '--show-toplevel')
    if text:
        return Path(text).resolve()
    text = _run_text(executable, given, given, 'rev-parse', '--absolute-git-dir')
    if text:
        return Path(text).resolve()
    raise PreflightError('Repository is not a Git repository')


def _resolve_commit(executable, root, commit):
    selector = 'HEAD' if commit is None else str(commit)
    if not _SELECTOR.fullmatch(selector) or selector.startswith('-') or '..' in selector:
        raise PreflightError('Invalid commit selection')
    resolved = _run_text(executable, root, root, 'rev-parse', '--verify', f'{selector}^{{commit}}')
    if not resolved or not _SHA.fullmatch(resolved):
        raise PreflightError('Selected commit is not available')
    kind = _run_text(executable, root, root, 'cat-file', '-t', resolved)
    if kind != 'commit':
        raise PreflightError('Selected commit is not available')
    return resolved


def _unsafe_path(path):
    if not path or path.startswith('/') or re.match(r'[A-Za-z]:', path):
        return True
    parts = PurePosixPath(path).parts
    return not parts or '..' in parts or '.' in parts


def _sensitive_path(path):
    parts = [part.casefold() for part in PurePosixPath(path).parts]
    name = parts[-1]
    if name.startswith('.env.') and name.startswith(_SAFE_ENV_PREFIXES):
        pass
    elif name == '.env' or name.startswith('.env.'):
        return True
    if name in _SENSITIVE_NAMES or name.endswith(_SENSITIVE_SUFFIXES):
        return True
    if '.ssh' in parts:
        return True
    return '.aws' in parts and name in ('credentials', 'config')


def _report_path(path):
    encoded = path.encode('utf-8', 'replace')
    if any(pattern.search(encoded) for _, pattern in _DETECTORS):
        return '<redacted>'
    return path


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(min(65536, remaining))
        if not chunk:
            raise PreflightError('Git object data ended early')
        chunks.append(chunk)
        remaining -= len(chunk)
    return b''.join(chunks)


def scan_repository(repository, commit=None, *, max_files=MAX_FILES,
                    max_file_bytes=MAX_FILE_BYTES, max_total_bytes=MAX_TOTAL_BYTES,
                    max_findings=MAX_FINDINGS):
    """Scan tracked blobs at HEAD or at a selected commit.

    Worktree files are never opened. Symlinks and submodules are counted
    as skipped categories without following them.
    """
    limits = (max_files, max_file_bytes, max_total_bytes, max_findings)
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in limits):
        raise PreflightError('Invalid preflight limits')
    repository = Path(repository)
    try:
        executable = git_executable(environ=_environment(), excluded=(repository,))
    except (OSError, RuntimeError) as error:
        raise PreflightError('Git could not be run for this repository') from error
    root = _resolve_root(executable, repository)
    resolved = _resolve_commit(executable, root, commit)
    findings = []
    truncated_findings = False
    skipped = {
        'large_file': 0, 'file_limit': 0, 'total_limit': 0,
        'missing_blob': 0, 'symlink': 0, 'submodule': 0, 'unsafe_path': 0,
    }
    counters = {'tracked': 0}

    def add_finding(path, kind, line=None):
        nonlocal truncated_findings
        if len(findings) >= max_findings:
            truncated_findings = True
            return
        item = {'path': path, 'kind': kind}
        if line is not None:
            item['line'] = line
        findings.append(item)

    candidates = []

    def consider(entry):
        if not entry:
            return
        header, separator, raw_path = entry.partition(b'\t')
        parts = header.split()
        counters['tracked'] += 1
        if not separator or len(parts) != 3:
            skipped['unsafe_path'] += 1
            return
        mode, kind, oid = parts
        try:
            oid_text = oid.decode('ascii')
            path = raw_path.decode('utf-8', 'replace')
        except (UnicodeDecodeError, ValueError):
            skipped['unsafe_path'] += 1
            return
        if not _SHA.fullmatch(oid_text) or _unsafe_path(path):
            skipped['unsafe_path'] += 1
            return
        report_path = _report_path(path)
        if _sensitive_path(path):
            add_finding(report_path, 'sensitive_path')
        if kind != b'blob':
            skipped['submodule'] += 1
            return
        if mode == b'120000':
            skipped['symlink'] += 1
            return
        if mode not in (b'100644', b'100755'):
            skipped['unsafe_path'] += 1
            return
        if len(candidates) >= max_files:
            skipped['file_limit'] += 1
            return
        candidates.append((oid_text, report_path))

    listing = _popen(executable, root, 'ls-tree', '-r', '-z', resolved)
    try:
        buffer = bytearray()
        while True:
            chunk = listing.stdout.read(65536)
            if not chunk:
                break
            buffer.extend(chunk)
            while b'\x00' in buffer:
                entry, _, rest = bytes(buffer).partition(b'\x00')
                buffer = bytearray(rest)
                consider(entry)
        if buffer:
            consider(bytes(buffer))
        if listing.wait(timeout=_TIMEOUT) != 0:
            raise PreflightError('Git could not list the selected snapshot')
    except subprocess.TimeoutExpired as error:
        raise PreflightError('Git could not list the selected snapshot') from error
    finally:
        _close(listing)

    eligible = []
    bytes_scanned = 0
    check = _popen(executable, root, 'cat-file', '--batch-check')
    try:
        for oid, path in candidates:
            try:
                check.stdin.write((oid + '\n').encode('ascii'))
                check.stdin.flush()
                line = check.stdout.readline().decode('utf-8', 'replace').strip()
            except (BrokenPipeError, OSError) as error:
                raise PreflightError('Git could not inspect snapshot objects') from error
            parts = line.split()
            if len(parts) >= 2 and parts[1] == 'missing':
                skipped['missing_blob'] += 1
                continue
            if len(parts) != 3 or parts[0] != oid or parts[1] != 'blob':
                raise PreflightError('Git returned an unexpected object description')
            try:
                size = int(parts[2])
            except ValueError as error:
                raise PreflightError('Git returned an unexpected object description') from error
            if size < 0:
                raise PreflightError('Git returned an unexpected object description')
            if size > max_file_bytes:
                skipped['large_file'] += 1
                continue
            if bytes_scanned + size > max_total_bytes:
                skipped['total_limit'] += 1
                continue
            bytes_scanned += size
            eligible.append((oid, path, size))
    finally:
        _close(check)

    scanned_files = 0
    batch = _popen(executable, root, 'cat-file', '--batch')
    try:
        for oid, path, size in eligible:
            try:
                batch.stdin.write((oid + '\n').encode('ascii'))
                batch.stdin.flush()
                header = batch.stdout.readline().decode('utf-8', 'replace').strip()
            except (BrokenPipeError, OSError) as error:
                raise PreflightError('Git could not read snapshot objects') from error
            parts = header.split()
            if len(parts) >= 2 and parts[1] == 'missing':
                skipped['missing_blob'] += 1
                bytes_scanned -= size
                continue
            if len(parts) != 3 or parts[0] != oid or parts[1] != 'blob':
                raise PreflightError('Git returned an unexpected object description')
            try:
                actual_size = int(parts[2])
            except ValueError as error:
                raise PreflightError('Git returned an unexpected object description') from error
            if actual_size != size:
                raise PreflightError('Git returned an unexpected object description')
            data = _read_exact(batch.stdout, size)
            if batch.stdout.read(1) != b'\n':
                raise PreflightError('Git returned an unexpected object description')
            scanned_files += 1
            for kind, pattern in _DETECTORS:
                for match in pattern.finditer(data):
                    add_finding(path, kind, data.count(b'\n', 0, match.start()) + 1)
    finally:
        _close(batch)

    findings.sort(key=lambda item: (item['path'], item['kind'], item.get('line', 0)))
    incomplete = truncated_findings or any(skipped[name] for name in (
        'large_file', 'file_limit', 'total_limit', 'missing_blob', 'unsafe_path'))
    if findings:
        status = 'findings'
        exit_code = 1
    elif incomplete:
        status = 'incomplete'
        exit_code = 2
    else:
        status = 'clean'
        exit_code = 0
    return {
        'commit': resolved,
        'tracked_files': counters['tracked'],
        'scanned_files': scanned_files,
        'scanned_bytes': bytes_scanned,
        'findings': findings,
        'skipped': skipped,
        'complete': not incomplete,
        'status': status,
        'exit_code': exit_code,
        'limits': {
            'max_files': max_files,
            'max_file_bytes': max_file_bytes,
            'max_total_bytes': max_total_bytes,
            'max_findings': max_findings,
        },
    }
