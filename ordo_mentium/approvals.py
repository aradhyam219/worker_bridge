"""Out-of-band Ed25519 approvals for protected deployments.

Ordinary trusted-local mode needs no key: policy relaxations and promotion
are simply refused over MCP and must be done through the separate human
``policy`` / ``promote`` CLI entry points (a channel separation, *not* proof
of human consent against a same-user process that can run that CLI).

Protected mode is opt-in by pinning an Ed25519 *public* key outside the
project, in the environment of Ordo Mentium process:

* ``ORDO_MENTIUM_APPROVAL_PUBLIC_KEY`` -- the 32-byte key as 64 hex chars, or
* ``ORDO_MENTIUM_APPROVAL_PUBLIC_KEY_FILE`` -- an absolute path to a file
  outside the project containing the same hex (or the raw 32 bytes).

The first time a key is seen for a project it is also pinned (public key
only, hex) to ``approval-public-key.txt`` in that project's runs directory.
Thereafter protected mode cannot silently disappear: a missing environment
variable still uses the pin, a conflicting environment key or a corrupt pin
fails closed, and the pin is never replaced implicitly. Removing protection
is a deliberate operator action outside Ordo Mentium (delete the pin and run
without the environment configuration).

Once pinned, a relaxation (privacy, execution downgrade/image change) or a
promotion additionally requires a valid signature over the canonical message
binding the exact project, operation, old and new state (or approved commit
and expected destination) and an expiry. Verify with the ``cryptography``
library; no private key material is ever stored in, or accepted by, the
ordo -- sign externally (e.g. an offline/air-gapped signer) and pass the
hex signature plus ``expires_at`` in an approval file/object.

This does not protect against a caller who controls Ordo Mentium process
environment (they could unpin the key) or the host account; it raises the bar
to anyone who can merely invoke MCP tools or the local CLI as that user.
"""
import json
import os
import time
from pathlib import Path

PUBLIC_KEY_ENV = 'ORDO_MENTIUM_APPROVAL_PUBLIC_KEY'
PUBLIC_KEY_FILE_ENV = 'ORDO_MENTIUM_APPROVAL_PUBLIC_KEY_FILE'
LEGACY_PUBLIC_KEY_ENV = 'WORKER_BRIDGE_APPROVAL_PUBLIC_KEY'
LEGACY_PUBLIC_KEY_FILE_ENV = 'WORKER_BRIDGE_APPROVAL_PUBLIC_KEY_FILE'
_PUBLIC_KEY_ENV_PAIRS = ((PUBLIC_KEY_ENV, PUBLIC_KEY_FILE_ENV),
                        (LEGACY_PUBLIC_KEY_ENV, LEGACY_PUBLIC_KEY_FILE_ENV))
PINNED_KEY_FILENAME = 'approval-public-key.txt'


def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
    except ImportError as error:
        raise ValueError('cryptography is required for signed approvals') from error
    return Ed25519PublicKey, InvalidSignature


def _decode_key_bytes(value):
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) == 32:
            return raw
        try:
            raw = bytes.fromhex(raw.decode('ascii').strip())
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError('Approval public key must be 32 bytes or 64 hex characters') from error
    elif isinstance(value, str):
        try:
            raw = bytes.fromhex(value.strip())
        except ValueError as error:
            raise ValueError('Approval public key must be 32 bytes or 64 hex characters') from error
    else:
        raise ValueError('Approval public key must be 32 bytes or 64 hex characters')
    if len(raw) != 32:
        raise ValueError('Approval public key must be 32 bytes or 64 hex characters')
    return raw


def _key_from_env_pair(key_env, file_env, project_root=None):
    # Within a pair a direct key takes precedence over its file (existing
    # behaviour); the same key/file checks apply to either pair.
    configured = os.environ.get(key_env)
    if configured:
        return _decode_key_bytes(configured)
    configured_file = os.environ.get(file_env)
    if not configured_file:
        return None
    path = Path(configured_file)
    if not path.is_absolute():
        raise ValueError('The pinned approval public key file must be an absolute path')
    resolved = path.resolve()
    if project_root is not None and resolved.is_relative_to(Path(project_root).resolve()):
        raise ValueError('The pinned approval public key must be configured outside the project')
    return _decode_key_bytes(resolved.read_bytes())


def _configured_key_bytes(project_root=None):
    candidates = []
    for key_env, file_env in _PUBLIC_KEY_ENV_PAIRS:
        candidate = _key_from_env_pair(key_env, file_env, project_root)
        if candidate is not None:
            candidates.append(candidate)
    if not candidates:
        return None
    if any(candidate != candidates[0] for candidate in candidates[1:]):
        raise ValueError('Conflicting approval public key configuration: configured '
                         'approval public keys differ; refusing to pick one silently '
                         'or drop to ordinary mode')
    return candidates[0]


def _pin_path(runs_dir, project_root=None):
    runs = Path(runs_dir).resolve()
    if project_root is not None and runs.is_relative_to(Path(project_root).resolve()):
        raise ValueError('The durable approval key pin must be outside the project')
    return runs / PINNED_KEY_FILENAME


def pin_runs_dir_for_state_file(state_file):
    """Runs directory for a supervisor state file (current or archived)."""
    parent = Path(state_file).resolve().parent
    return parent.parent if parent.name == 'supervisor-history' else parent


def load_pinned_public_key(project_root=None, runs_dir=None):
    """The externally pinned Ed25519 public key, or None in ordinary local mode.

    With ``runs_dir`` given, a configured key is pinned once to
    ``<runs_dir>/approval-public-key.txt``; afterwards the pin is consulted
    first, a missing environment variable does not drop protected mode, and
    a conflicting configured key fails closed instead of replacing the pin.
    """
    pin_file = _pin_path(runs_dir, project_root) if runs_dir is not None else None
    pinned = None
    if pin_file is not None and pin_file.is_file():
        pinned = _decode_key_bytes(pin_file.read_bytes())  # corrupt pin: fail closed
    configured = _configured_key_bytes(project_root)
    if pinned is not None:
        if configured is not None and configured != pinned:
            raise ValueError('Configured approval public key differs from the durable '
                             'project pin; refusing to replace it silently')
        raw = pinned
    elif configured is None:
        return None  # ordinary local mode never imports cryptography
    else:
        raw = configured
        if pin_file is not None:
            pin_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                with pin_file.open('x', encoding='utf-8') as stream:
                    stream.write(raw.hex() + '\n')
            except FileExistsError:
                existing = _decode_key_bytes(pin_file.read_bytes())
                if existing != raw:
                    raise ValueError('Configured approval public key differs from the durable '
                                     'project pin; refusing to replace it silently') from None
    Ed25519PublicKey, _ = _ed25519()
    return Ed25519PublicKey.from_public_bytes(raw)


def protected_mode(project_root=None, runs_dir=None):
    return load_pinned_public_key(project_root, runs_dir=runs_dir) is not None


def canonical_message(project_id, operation, old, new, expires_at):
    """Exact bytes a signer must sign: project, operation, old/new state, expiry."""
    payload = {'version': 1, 'project': str(project_id), 'operation': operation,
               'old': old, 'new': new, 'expires_at': int(expires_at)}
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')


def _signature_bytes(signature):
    if isinstance(signature, (bytes, bytearray)):
        raw = bytes(signature)
    elif isinstance(signature, str):
        try:
            raw = bytes.fromhex(signature.strip())
        except ValueError as error:
            raise ValueError('Approval signature must be 64 bytes or 128 hex characters') from error
    else:
        raise ValueError('Approval signature must be 64 bytes or 128 hex characters')
    if len(raw) != 64:
        raise ValueError('Approval signature must be 64 bytes or 128 hex characters')
    return raw


def verify_approval(project_id, operation, old, new, expires_at, signature, *,
                    public_key=None, now=None, project_root=None, runs_dir=None):
    """Verify a signed approval for this exact change; raise ValueError otherwise."""
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        raise ValueError('Approval expiry (expires_at) is required')
    if int(expires_at) <= int(time.time() if now is None else now):
        raise ValueError('Approval has expired')
    key = public_key or load_pinned_public_key(project_root, runs_dir=runs_dir)
    if key is None:
        raise ValueError('No pinned approval public key is configured; a signed approval '
                         'cannot be verified (use the human-only local policy CLI in '
                         'ordinary trusted-local mode)')
    _, InvalidSignature = _ed25519()
    try:
        key.verify(_signature_bytes(signature),
                   canonical_message(project_id, operation, old, new, expires_at))
    except InvalidSignature as error:
        raise ValueError('Invalid approval signature for this exact project, operation and change') from error
    return True


def approval_from_object(approval):
    if not isinstance(approval, dict):
        raise ValueError('A signed approval ({expires_at, signature}) is required for this change')
    return approval.get('expires_at'), approval.get('signature')


def require_approval(project_id, operation, old, new, approval, *, project_root=None, now=None,
                     runs_dir=None):
    """Verify ``approval`` (dict with expires_at/signature) for this exact change."""
    expires_at, signature = approval_from_object(approval)
    return verify_approval(project_id, operation, old, new, expires_at, signature,
                           now=now, project_root=project_root, runs_dir=runs_dir)


def require_approval_when_protected(project_id, operation, old, new, approval, *,
                                    project_root=None, now=None, runs_dir=None):
    """No-op in ordinary local mode; in protected mode a valid signature is mandatory."""
    if load_pinned_public_key(project_root, runs_dir=runs_dir) is None:
        return False
    require_approval(project_id, operation, old, new, approval, project_root=project_root,
                     now=now, runs_dir=runs_dir)
    return True


def load_approval_file(path):
    """Load {expires_at, signature} JSON produced by an external signer."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    expires_at, signature = approval_from_object(data)
    if expires_at is None or signature is None:
        raise ValueError('Approval file must contain expires_at and signature')
    return {'expires_at': expires_at, 'signature': signature}
