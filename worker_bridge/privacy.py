"""Trusted project policy and per-worker OpenRouter routing restrictions."""
from pathlib import Path
import re

from worker_bridge import state_store

_MODEL_ID = re.compile(r'[a-z0-9_.-]+(?:/[a-z0-9_.-]+)+(?::[a-z0-9_.-]+)?')


def _normalize_model_ids(value, field):
    """Sorted explicit full model IDs, or None when absent/empty (omitted)."""
    if value is None:
        return None
    if (not isinstance(value, list)
            or any(not isinstance(model, str) or not _MODEL_ID.fullmatch(model)
                   for model in value)):
        raise ValueError('%s must contain explicit full model IDs' % field)
    models = sorted(set(value))
    return models or None


def normalize_policy(policy=None):
    if policy is None:
        policy = {}
    if not isinstance(policy, dict) or set(policy) - {
            'mode', 'allowed_routes', 'strict_account_confirmed', 'strict_key_fingerprint',
            'zen_models', 'blocked_models'}:
        raise ValueError('Unknown privacy policy fields')
    mode = policy.get('mode', 'standard')
    if mode not in ('standard', 'strict_zdr'):
        raise ValueError('Privacy mode must be standard or strict_zdr')
    confirmed = policy.get('strict_account_confirmed', False)
    if type(confirmed) is not bool:
        raise ValueError('strict_account_confirmed must be boolean')
    fingerprint = policy.get('strict_key_fingerprint')
    if fingerprint is not None and (not isinstance(fingerprint, str)
                                    or not re.fullmatch(r'[0-9a-f]{64}', fingerprint)):
        raise ValueError('Invalid strict account credential fingerprint')
    if not confirmed and fingerprint is not None:
        raise ValueError('A strict credential fingerprint requires account confirmation')
    routes = policy.get('allowed_routes')
    if routes is not None:
        if (not isinstance(routes, list) or not routes
                or any(not isinstance(route, str)
                       or not re.fullmatch(r'[a-z0-9_.-]+(?:/[a-z0-9_.-]+)?', route)
                       for route in routes)):
            raise ValueError('allowed_routes must contain explicit provider route IDs')
        routes = sorted(set(routes))
    zen_models = _normalize_model_ids(policy.get('zen_models'), 'zen_models')
    if zen_models:
        # Imported here, only for a non-empty consent list: a missing Zen
        # module or an unlisted model must fail closed, never default-allow.
        try:
            from worker_bridge.zen import MODELS
        except Exception as error:
            raise ValueError('Zen model consent cannot be verified without worker_bridge.zen') from error
        if not set(zen_models).issubset(MODELS):
            raise ValueError('zen_models must contain explicit approved Zen model IDs')
    blocked_models = _normalize_model_ids(policy.get('blocked_models'), 'blocked_models')
    normalized = {'mode': mode, 'allowed_routes': routes, 'strict_account_confirmed': confirmed,
                  'strict_key_fingerprint': fingerprint}
    # Omit empty new fields so policies without Zen/block consent keep the old shape.
    if zen_models:
        normalized['zen_models'] = zen_models
    if blocked_models:
        normalized['blocked_models'] = blocked_models
    return normalized


def patch_policy(current_policy, patch):
    """Apply a partial project-policy patch mechanically.

    Omitted fields keep their current values (including strict confirmation
    and its fingerprint); a field present with ``None`` is an explicit clear
    (meaningful for ``allowed_routes``/``zen_models``/``blocked_models`` --
    ``None`` for the other fields fails normalization rather than silently
    resetting to a default).
    No monotonicity check is done here; see :func:`policy_relaxations`.
    Clearing ``strict_account_confirmed`` also clears the fingerprint, since
    a fingerprint without confirmation is not a valid policy.
    """
    if not isinstance(patch, dict):
        raise ValueError('Privacy policy patch must be an object')
    unknown = set(patch) - {'mode', 'allowed_routes', 'strict_account_confirmed',
                            'strict_key_fingerprint', 'zen_models', 'blocked_models'}
    if unknown:
        raise ValueError('Unknown privacy policy fields')
    current = normalize_policy(current_policy)
    merged = dict(current)
    merged.update(patch)
    if merged.get('strict_account_confirmed') is False and 'strict_account_confirmed' in patch:
        merged['strict_key_fingerprint'] = patch.get('strict_key_fingerprint')
    normalized = normalize_policy(merged)
    # MCP patching (the only caller of patch_policy) must never add Zen
    # consent, even with a signed approval: that consent is human-CLI only.
    # Narrowing/removing zen_models (revocation) remains allowed.
    if not set(normalized.get('zen_models', ())).issubset(current.get('zen_models', ())):
        raise ValueError('Zen model consent cannot be added via MCP; use the human-only '
                         'local policy CLI')
    return normalized


def policy_relaxations(old_policy, new_policy):
    """Fields whose change weakens or rebinds ``old_policy`` (empty = tightening/no-op)."""
    old, new = normalize_policy(old_policy), normalize_policy(new_policy)
    relaxations = []
    if old['mode'] == 'strict_zdr' and new['mode'] != 'strict_zdr':
        relaxations.append('mode')
    if old['allowed_routes'] is not None and (
            new['allowed_routes'] is None or not set(new['allowed_routes']).issubset(old['allowed_routes'])):
        relaxations.append('allowed_routes')
    if not set(new.get('zen_models', ())).issubset(old.get('zen_models', ())):
        relaxations.append('zen_models')
    if not set(old.get('blocked_models', ())).issubset(new.get('blocked_models', ())):
        relaxations.append('blocked_models')
    if new['strict_account_confirmed'] and not old['strict_account_confirmed']:
        relaxations.append('strict_account_confirmed')  # a new confirmation is never self-service
    elif old['strict_account_confirmed'] and not new['strict_account_confirmed']:
        relaxations.append('strict_account_confirmed')
    if new['strict_key_fingerprint'] != old['strict_key_fingerprint']:
        relaxations.append('strict_key_fingerprint')
    return relaxations


def assert_monotonic_policy(old_policy, new_policy):
    """Reject any weakening; MCP callers may bypass only with a signed approval."""
    relaxations = policy_relaxations(old_policy, new_policy)
    if relaxations:
        raise ValueError('Privacy policy cannot be weakened via MCP (%s); use the '
                         'human-only local policy CLI or a signed out-of-band approval'
                         % ', '.join(relaxations))
    return normalize_policy(new_policy)


def merge_policy(project_policy, worker_policy=None):
    """A worker may narrow its project's policy, never relax it."""
    project = normalize_policy(project_policy)
    if worker_policy is None:
        return project
    if not isinstance(worker_policy, dict):
        raise ValueError('Worker privacy policy must be an object')
    worker = normalize_policy({**project, **worker_policy})
    if project['mode'] == 'strict_zdr' and worker['mode'] != 'strict_zdr':
        raise ValueError('A worker cannot weaken the project privacy mode')
    allowed, selected = project['allowed_routes'], worker['allowed_routes']
    if allowed is not None and (selected is None or not set(selected).issubset(allowed)):
        raise ValueError('A worker cannot broaden the project provider routes')
    if (worker['strict_account_confirmed'] and not project['strict_account_confirmed']
            or worker['strict_key_fingerprint'] != project['strict_key_fingerprint']):
        raise ValueError('Confirm the account ZDR-only setting in the project privacy policy first')
    if not set(worker.get('zen_models', ())).issubset(project.get('zen_models', ())):
        raise ValueError('A worker cannot broaden the project Zen model consent')
    if not set(project.get('blocked_models', ())).issubset(worker.get('blocked_models', ())):
        raise ValueError('A worker cannot remove project model blocks')
    return worker


def load_project_policy(path):
    path = Path(path)
    # Missing file means "no project policy yet"; an existing but corrupt or
    # malformed file raises a typed, path-identifying error (fail closed).
    loaded = state_store.load(path, 'privacy')
    return normalize_policy(loaded)


def save_project_policy(path, policy):
    path = Path(path)
    normalized = normalize_policy(policy)
    return state_store.save(path, normalized, 'privacy')


def provider_policy(route, policy=None):
    """Pin request routing; even old saved sessions deny data collection."""
    effective = normalize_policy(policy)
    if effective['allowed_routes'] is not None and route not in effective['allowed_routes']:
        raise ValueError('The selected provider route is not approved for this project')
    fields = {'only': [route], 'allow_fallbacks': False, 'require_parameters': True,
              'data_collection': 'deny'}
    if effective['mode'] == 'strict_zdr':
        if not effective['strict_account_confirmed'] or not effective['strict_key_fingerprint']:
            raise ValueError('Confirm OpenRouter ZDR-only settings, with Safety Retention and prompt logging disabled')
        fields['zdr'] = True
    return fields


def route_retention(model, route, zdr_rows):
    """Use exact online route entries; missing policy data is not strict evidence."""
    eligible = [row for row in zdr_rows if isinstance(row, dict)
                and row.get('model_id') == model and row.get('tag') == route
                and row.get('service_tier') in (None, 'default')
                and 'tools' in row.get('supported_parameters', [])]
    return {'zdr_eligible': bool(eligible),
            'strict_zdr_eligible': bool(eligible) and all(row.get('safety_retention') is False for row in eligible)}


def assert_route_privacy(model, route, policy, zdr_rows=None):
    fields = provider_policy(route, policy)
    if fields.get('zdr') and not route_retention(model, route, zdr_rows or [])['strict_zdr_eligible']:
        raise ValueError('The selected route is not listed as strict ZDR without Safety Retention')
    return fields
