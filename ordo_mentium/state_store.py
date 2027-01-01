"""Atomic, validated, durable JSON state records shared by server, integration, privacy and billing.

Writes go to a unique temp file in the target directory, are flushed (and
fsynced when ``durable``), then ``os.replace``d onto the target, so an
interrupted write never leaves a torn primary record.  Durable saves also
refresh ``<name>.bak`` -- a last-known-good copy that is *never* used
implicitly: corrupt primaries raise a typed error identifying the path and
are preserved, and overwriting them requires an explicit recovery flag.

Hot/noncritical progress should pass ``durable=False`` (still atomic, but no
fsync and no backup churn); ownership, policy and billing records are
critical and use the default ``durable=True``.

Read normalization is narrow and kind-scoped: v1.2.7 supervisor
pending/integrated rows may carry ``worker_id`` and subagent status may
carry ``worker_test``; loads expose them as ``subagent_id`` /
``subagent_test`` in memory only (files are never rewritten on read).
When both forms are present they must agree, otherwise validation fails
closed.  No other payloads (usages, approvals, nested records or unknown
kinds) are renamed.
"""
import json
import os
import sys
import uuid
from pathlib import Path

__all__ = [
    'StateError', 'CorruptStateError', 'StateValidationError', 'UnsafeMutationError',
    'StateWriteError', 'save', 'load', 'load_backup', 'restore_backup', 'diagnose',
    'diagnose_directory', 'list_records', 'backup_path', 'infer_kind', 'validate',
    'load_counter', 'save_counter',
]


class StateError(ValueError):
    """Base for durable-state errors; message always identifies the path."""

    def __init__(self, path, kind, message):
        self.path = Path(path)
        self.kind = kind
        super().__init__(f'{self.path} ({kind or "state"}): {message}')


class CorruptStateError(StateError):
    """Primary record exists but cannot be parsed/validated; original preserved."""


class StateValidationError(CorruptStateError):
    """Record parsed as JSON but its shape is unsafe for this kind."""


class UnsafeMutationError(StateError):
    """Refused to overwrite a corrupt record without explicit recovery."""


class StateWriteError(StateError):
    """Atomic write/replace failed; primary was left untouched where possible."""


def backup_path(path):
    return Path(path).with_name(Path(path).name + '.bak')


def infer_kind(path):
    path = Path(path)
    return {
        'status.json': 'subagent',
        'supervisor.json': 'supervisor',
        'privacy.json': 'privacy',
        'execution.json': 'execution',
        'usage.json': 'usage',
        'gateway.json': 'gateway',
    }.get(path.name) or ('supervisor' if path.parent.name == 'supervisor-history' else None)


def _str_field(value, where, field, required=True):
    item = value.get(field)
    if item is None and not required:
        return
    if not isinstance(item, str) or not item:
        raise ValueError(f'{where}.{field} must be a non-empty string')


def _normalize_legacy_field(row, where, legacy, current):
    """Rename a v1.2.7 field to its current name on this row only.

    Both forms present with different values is a conflict and fails
    closed; equal duplicates collapse to the current name.
    """
    if legacy not in row:
        return
    if current in row:
        if row[current] != row[legacy]:
            raise ValueError(f'{where} has conflicting {legacy!r} and {current!r} fields')
        row.pop(legacy)
        return
    row[current] = row.pop(legacy)


def _validate_subagent(value):
    if not isinstance(value, dict):
        raise ValueError('subagent status must be a JSON object')
    _normalize_legacy_field(value, 'subagent status', 'worker_test', 'subagent_test')
    missing = {'status', 'backend', 'supervisor', 'usage'} - set(value)
    if missing:
        raise ValueError(f"subagent status is missing record fields: {', '.join(sorted(missing))}")
    _str_field(value, 'subagent status', 'status')
    _str_field(value, 'subagent status', 'backend')
    if value['supervisor'] is not None:
        _str_field(value, 'subagent status', 'supervisor')
    if not isinstance(value['usage'], list):
        raise ValueError('subagent status.usage must be a list')
    if 'attempts' in value and not isinstance(value['attempts'], list):
        raise ValueError('subagent status.attempts must be a list')
    for field in ('verification', 'settings'):
        if value.get(field) is not None and not isinstance(value.get(field), dict):
            raise ValueError(f'subagent status.{field} must be an object or null')
    return value


def _validate_supervisor(value):
    if not isinstance(value, dict):
        raise ValueError('supervisor state must be a JSON object')
    required = {'owner', 'checkout', 'branch', 'destination', 'destination_branch',
                'base', 'head', 'pending', 'integrated'}
    missing = required - set(value)
    if missing:
        raise ValueError(f"supervisor state is missing record fields: {', '.join(sorted(missing))}")
    for field in ('owner', 'checkout', 'branch', 'destination', 'destination_branch', 'base', 'head'):
        _str_field(value, 'supervisor state', field)
    if 'closed' in value and type(value['closed']) is not bool:
        raise ValueError('supervisor state.closed must be boolean')
    if not isinstance(value['integrated'], list):
        raise ValueError('supervisor state.integrated must be a list')
    for row in value['integrated']:
        if not isinstance(row, dict):
            raise ValueError('supervisor state.integrated rows must be objects')
        _normalize_legacy_field(row, 'integrated row', 'worker_id', 'subagent_id')
        _str_field(row, 'integrated row', 'commit')
        if 'subagent_id' in row:
            _str_field(row, 'integrated row', 'subagent_id')
    pending = value['pending']
    if pending is not None:
        if not isinstance(pending, dict):
            raise ValueError('supervisor state.pending must be an object or null')
        _normalize_legacy_field(pending, 'pending integration', 'worker_id', 'subagent_id')
        for field in ('subagent_id', 'base', 'sha256', 'status'):
            if field in pending:
                _str_field(pending, 'pending integration', field)
    return value


def _validate_execution(value):
    if not isinstance(value, dict):
        raise ValueError('execution policy must be a JSON object')
    if set(value) - {'mode', 'image', 'isolated_resources'}:
        raise ValueError('execution policy has unknown fields')
    if value.get('mode') not in ('native', 'isolated'):
        raise ValueError('execution policy.mode must be native or isolated')
    _str_field(value, 'execution policy', 'image')
    if value.get('isolated_resources') is not None and not isinstance(value.get('isolated_resources'), dict):
        raise ValueError('execution policy.isolated_resources must be an object or null')
    return value


def _validate_privacy(value):
    if not isinstance(value, dict):
        raise ValueError('privacy policy must be a JSON object')
    from ordo_mentium.privacy import normalize_policy
    return normalize_policy(value)


def _validate_usage(value):
    if not isinstance(value, list):
        raise ValueError('usage ledger must be a JSON list')
    seen = set()
    for row in value:
        if not isinstance(row, dict):
            raise ValueError('usage rows must be objects')
        _str_field(row, 'usage row', 'generation')
        if row['generation'] in seen:
            raise ValueError(f"duplicate usage generation {row['generation']!r}")
        seen.add(row['generation'])
        if not isinstance(row.get('usage'), dict):
            raise ValueError('usage row.usage must be an object')
    return value


def _validate_gateway(value):
    if not isinstance(value, dict):
        raise ValueError('gateway endpoint must be a JSON object')
    for field in ('url', 'token', 'model', 'route', 'effort'):
        _str_field(value, 'gateway endpoint', field)
    return value


_VALIDATORS = {
    'subagent': _validate_subagent,
    'supervisor': _validate_supervisor,
    'execution': _validate_execution,
    'privacy': _validate_privacy,
    'usage': _validate_usage,
    'gateway': _validate_gateway,
}


def validate(value, path, kind=None):
    """Return the validated (possibly normalized) value or raise StateValidationError."""
    kind = kind or infer_kind(path)
    try:
        if kind in _VALIDATORS:
            return _VALIDATORS[kind](value)
        if kind is not None:
            raise ValueError(f'unknown state kind {kind!r}')
        if not isinstance(value, dict):
            raise ValueError('state record must be a JSON object')
        return value
    except ValueError as error:
        raise StateValidationError(path, kind, f'invalid record: {error}. '
                               'The record was preserved; diagnose it with state_store.diagnose '
                               'and recover explicitly (never silently skipped).') from error


def _parse(raw, path, kind):
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CorruptStateError(path, kind, f'corrupt record ({error}). The original was preserved; '
                              f'last-known-good backup: {backup_path(path)}; diagnose with '
                              'state_store.diagnose before any recovery.') from error
    return validate(value, path, kind)


def _read_validated(path, kind):
    return _parse(Path(path).read_bytes(), path, kind)


def load(path, kind=None, *, allow_backup=False):
    """Load and validate a record; None when missing. Corrupt records raise, never fall back silently."""
    path = Path(path)
    kind = kind or infer_kind(path)
    if path.exists() and not path.is_file():
        raise CorruptStateError(path, kind, 'record path exists but is not a regular file')
    if not path.is_file():
        return None
    try:
        return _read_validated(path, kind)
    except (CorruptStateError, OSError) as error:
        if allow_backup and backup_path(path).is_file():
            try:
                return load_backup(path, kind)
            except StateError:
                pass
        if isinstance(error, CorruptStateError):
            raise
        raise CorruptStateError(path, kind, f'unreadable record ({error}). The original was preserved.') from error


def load_backup(path, kind=None):
    """Explicitly load the last-known-good backup (primary is left untouched)."""
    path = Path(path)
    kind = kind or infer_kind(path)
    backup = backup_path(path)
    if not backup.is_file():
        raise CorruptStateError(path, kind, f'no last-known-good backup at {backup}')
    try:
        return _read_validated(backup, kind)
    except (CorruptStateError, OSError) as error:
        raise CorruptStateError(path, kind, f'backup {backup} is also invalid ({error})') from error


def _fsync_dir(directory):
    if sys.platform.startswith('win'):
        return  # Directories cannot be opened/fsynced portably on Windows; replace is still atomic.
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _tmp_path(path):
    return path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')


def _atomic_write(path, raw, kind, durable):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _tmp_path(path)
    try:
        with temporary.open('wb') as stream:
            stream.write(raw)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise StateWriteError(path, kind, f'atomic write failed ({error}); previous record preserved') from error
    if durable:
        _fsync_dir(path.parent)


def save(path, value, kind=None, *, durable=True, replace_corrupt=False):
    """Validate then atomically write a record. Refuses to overwrite a corrupt primary unless
    ``replace_corrupt`` is set by an explicit recovery path. Returns the validated value."""
    path = Path(path)
    kind = kind or infer_kind(path)
    validated = validate(value, path, kind)
    if path.exists() and not replace_corrupt:
        try:
            _read_validated(path, kind)
        except StateError as error:
            raise UnsafeMutationError(
                path, kind, f'refusing to overwrite a corrupt record without explicit recovery '
                f'({error})') from error
        except OSError as error:
            raise UnsafeMutationError(path, kind, f'refusing to overwrite an unreadable record ({error})') from error
    try:
        raw = (json.dumps(validated, indent=2) + '\n').encode('utf-8')
    except (TypeError, ValueError) as error:
        raise StateValidationError(path, kind, f'value is not JSON-serializable: {error}') from error
    _atomic_write(path, raw, kind, durable)
    if durable:
        try:
            _atomic_write(backup_path(path), raw, kind, durable)
        except StateWriteError as error:
            raise StateWriteError(path, kind, 'primary record updated but last-known-good '
                                  f'backup refresh failed ({error})') from error
    return validated


def restore_backup(path, kind=None, *, durable=True):
    """Explicit recovery: replace the primary with the validated last-known-good backup."""
    value = load_backup(path, kind)
    save(path, value, kind, durable=durable, replace_corrupt=True)
    return value


def _diagnose_one(path, kind):
    path = Path(path)
    kind = kind or infer_kind(path)
    info = {'path': str(path), 'kind': kind, 'exists': path.is_file(), 'ok': False,
            'error_type': None, 'error': None,
            'backup': {'path': str(backup_path(path)), 'exists': backup_path(path).is_file(),
                       'ok': False, 'error': None},
            'stale_tmp': sorted(p.name for p in path.parent.glob(f'.{path.name}.*.tmp')) if path.parent.is_dir() else []}
    if info['backup']['exists']:
        try:
            _read_validated(backup_path(path), kind)
            info['backup']['ok'] = True
        except Exception as error:  # diagnostics must never raise on damaged records
            info['backup']['error'] = str(error)
    if not info['exists']:
        info['error_type'], info['error'] = 'missing', f'no record at {path}'
        return info
    try:
        _read_validated(path, kind)
        info['ok'] = True
    except Exception as error:
        info['error_type'] = type(error).__name__
        info['error'] = str(error)
    return info


def diagnose(path, kind=None):
    """Read-only diagnostic for one record; never modifies anything and never raises on damage."""
    try:
        return _diagnose_one(path, kind)
    except Exception as error:  # pragma: no cover - defensive
        return {'path': str(path), 'kind': kind, 'exists': False, 'ok': False,
                'error_type': type(error).__name__, 'error': str(error), 'backup': {}, 'stale_tmp': []}


def diagnose_directory(directory, pattern='*/status.json', kind='subagent'):
    """Read-only listing of every record matching ``pattern`` -- damaged records are
    included with their error, never silently skipped."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    return [diagnose(path, kind) for path in sorted(directory.glob(pattern))]


def list_records(directory, pattern='*/status.json', kind='subagent'):
    return diagnose_directory(directory, pattern, kind)


def load_counter(path, default=0):
    path = Path(path)
    if not path.is_file():
        return default
    try:
        text = path.read_text(encoding='ascii')
    except (OSError, UnicodeDecodeError) as error:
        raise CorruptStateError(path, 'counter', f'unreadable request counter ({error}); original preserved') from error
    stripped = text.strip()
    if not stripped.isdigit():
        raise CorruptStateError(path, 'counter', f'corrupt request counter {text!r}; original preserved')
    return int(stripped)


def save_counter(path, value, *, durable=True):
    if type(value) is not int or value < 0:
        raise StateValidationError(path, 'counter', 'request counter must be a non-negative integer')
    _atomic_write(Path(path), f'{value}\n'.encode('ascii'), 'counter', durable)
    return value
