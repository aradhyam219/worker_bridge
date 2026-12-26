"""Trusted project policy and per-worker OpenRouter routing restrictions."""
import json
from pathlib import Path
import re


def normalize_policy(policy=None):
    if policy is None:
        policy = {}
    if not isinstance(policy, dict) or set(policy) - {
            'mode', 'allowed_routes', 'strict_account_confirmed', 'strict_key_fingerprint'}:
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
    return {'mode': mode, 'allowed_routes': routes, 'strict_account_confirmed': confirmed,
            'strict_key_fingerprint': fingerprint}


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
    return worker


def load_project_policy(path):
    path = Path(path)
    return normalize_policy(json.loads(path.read_text(encoding='utf-8')) if path.exists() else None)


def save_project_policy(path, policy):
    path = Path(path)
    normalized = normalize_policy(policy)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix('.tmp')
    staged.write_text(json.dumps(normalized, indent=2), encoding='utf-8')
    staged.replace(path)
    return normalized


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
