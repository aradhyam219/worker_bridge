"""Read explicitly selected local Codex usage counters without exporting chat content."""
import argparse
import json
import os
import re
import uuid
from pathlib import Path


FIELDS = (
    'input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
    'output_tokens', 'reasoning_output_tokens', 'total_tokens',
)
RECORD_TYPE = re.compile(r'"type"\s*:\s*"([^"]+)"')
EVENT_PAYLOAD = re.compile(
    r'\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"(token_count|task_started|task_complete|turn_started|turn_completed)"')


def exact_id(value):
    if str(uuid.UUID(value)) != value:
        raise ValueError('Use the exact canonical Codex thread or turn ID')
    return value


def session_file(sessions, thread):
    matches = list(sessions.rglob(f'rollout-*-{exact_id(thread)}.jsonl'))
    if len(matches) != 1:
        raise ValueError(f'Expected one rollout for {thread}; found {len(matches)}')
    return matches[0]


def read_metadata(line):
    """Decode only metadata, lifecycle and token records; other records are skipped."""
    record = RECORD_TYPE.search(line)
    if not record or record.group(1) not in ('session_meta', 'turn_context', 'event_msg'):
        return None
    if record.group(1) == 'event_msg' and not EVENT_PAYLOAD.match(line, record.end()):
        return None
    decoded = json.loads(line)
    payload = decoded.get('payload')
    if not isinstance(payload, dict):
        return None
    return decoded['type'], payload


def observed(value):
    return value if type(value) is int and value >= 0 else None


def thread_usage(path, thread, *, turn=None, after_turn=None):
    """Sum cumulative-counter increments in a thread, excluding copied fork history."""
    exact_id(thread)
    for boundary in (turn, after_turn):
        if boundary is not None:
            exact_id(boundary)
    if turn is not None and after_turn is not None:
        raise ValueError('Choose either one turn or a baseline turn')
    counts = dict.fromkeys(FIELDS, 0)
    previous = dict.fromkeys(FIELDS)
    seen_fields = set()
    missing, resets, model_settings, reasoning_flags = set(), set(), set(), set()
    found_turns = set()
    selected_turns = set()
    metadata = None
    first_own_ordinal = 0
    seen_baseline = after_turn is None
    current_turn = None
    selected = False
    selected_snapshots = malformed = unattributed = own_snapshots = 0

    def select_turn(value):
        nonlocal current_turn, seen_baseline, selected
        if not isinstance(value, str):
            return
        current_turn = value
        found_turns.add(value)
        if value == after_turn:
            seen_baseline = True
        selected = value == turn if turn else seen_baseline and value != after_turn
        if selected:
            selected_turns.add(value)

    with path.open(encoding='utf-8-sig') as stream:
        for ordinal, line in enumerate(stream):
            if metadata is not None and ordinal < first_own_ordinal:
                continue
            try:
                record = read_metadata(line)
            except ValueError:
                malformed += 1
                continue
            if record is None:
                continue
            kind, payload = record
            if metadata is None:
                if kind != 'session_meta' or payload.get('id') != thread:
                    raise ValueError('Rollout identity does not match the requested thread')
                source = payload.get('source')
                subagent = source.get('subagent') if isinstance(source, dict) else None
                spawn = subagent.get('thread_spawn') if isinstance(subagent, dict) else None
                spawn = spawn if isinstance(spawn, dict) else {}
                parent = payload.get('parent_thread_id') or spawn.get('parent_thread_id')
                if parent and not isinstance(parent, str):
                    raise ValueError('Rollout parent identity is malformed')
                if parent:
                    start = observed(payload.get('subagent_history_start_ordinal'))
                    if start is None or start < 1:
                        raise ValueError('Child rollout does not identify its own history boundary')
                    first_own_ordinal = start
                metadata = {
                    'thread_id': thread,
                    'parent_thread_id': parent,
                    'agent_path': payload.get('agent_path') or spawn.get('agent_path'),
                    'agent_nickname': payload.get('agent_nickname') or spawn.get('agent_nickname'),
                    'agent_role': spawn.get('agent_role'),
                    'model_provider': payload.get('model_provider'),
                    'first_own_ordinal': first_own_ordinal,
                }
                continue
            if kind == 'turn_context':
                select_turn(payload.get('turn_id'))
                if selected:
                    model, effort = payload.get('model'), payload.get('effort') or payload.get('reasoning_effort')
                    if isinstance(model, str):
                        model_settings.add((model, effort if isinstance(effort, str) else None))
                continue
            if kind != 'event_msg':
                continue
            event = payload.get('type')
            if event in ('task_started', 'turn_started'):
                select_turn(payload.get('turn_id'))
                continue
            if event in ('task_complete', 'turn_completed'):
                if payload.get('turn_id') == current_turn:
                    current_turn, selected = None, False
                continue
            if event != 'token_count':
                continue
            info = payload.get('info')
            if not isinstance(info, dict) or not isinstance(info.get('total_token_usage'), dict):
                continue
            usage = info['total_token_usage']
            last = info.get('last_token_usage')
            last = last if isinstance(last, dict) else {}
            own_snapshots += 1
            include = selected or (current_turn is None and turn is None and after_turn is None)
            if include:
                selected_snapshots += 1
                if current_turn is None:
                    unattributed += 1
                flag = info.get('last_usage_includes_reasoning')
                if isinstance(flag, bool):
                    reasoning_flags.add(flag)
            for field in FIELDS:
                value = observed(usage.get(field))
                old = previous[field]
                if value is None:
                    if include:
                        missing.add(field)
                    # Do not count later cumulative increments across an unknown boundary.
                    previous[field] = None
                    continue
                if (old is None and own_snapshots == 1 and field not in seen_fields
                        and value == observed(last.get(field))):
                    old = 0
                if include:
                    if old is None:
                        missing.add(field)
                    elif value < old:
                        resets.add(field)
                        missing.add(field)
                    else:
                        counts[field] += value - old
                previous[field] = value
                seen_fields.add(field)
    if metadata is None:
        raise ValueError('Rollout does not contain matching session metadata')
    if turn and turn not in found_turns or after_turn and after_turn not in found_turns:
        raise ValueError('Requested turn was not found in this thread’s own history')
    if not selected_snapshots:
        missing.update(FIELDS)
    if malformed:
        missing.update(FIELDS)
    if counts['cached_input_tokens'] > counts['input_tokens']:
        missing.update(('input_tokens', 'cached_input_tokens'))
    if counts['reasoning_output_tokens'] > counts['output_tokens']:
        missing.update(('output_tokens', 'reasoning_output_tokens'))
    return {
        **metadata, 'scope': {'turn_id': turn, 'after_turn_id': after_turn},
        'models': [{'model': model, 'reasoning_effort': effort}
                   for model, effort in sorted(model_settings, key=lambda pair: (pair[0], pair[1] or ''))],
        'turns': len(selected_turns), 'token_snapshots': selected_snapshots,
        'unattributed_snapshots': unattributed, 'malformed_records': malformed,
        'tokens': counts, 'missing_or_incomplete_fields': sorted(missing),
        'counter_reset_fields': sorted(resets),
        'uncached_input_tokens': (counts['input_tokens'] - counts['cached_input_tokens']
                                  if not {'input_tokens', 'cached_input_tokens'} & missing else None),
        'last_usage_includes_reasoning_flags': sorted(reasoning_flags),
        'reported_total_equals_input_plus_output': (
            counts['total_tokens'] == counts['input_tokens'] + counts['output_tokens']
            if not {'total_tokens', 'input_tokens', 'output_tokens'} & missing else None),
    }


def report(sessions, thread, *, turn=None, after_turn=None, child_ids=()):
    parent = thread_usage(session_file(sessions, thread), thread, turn=turn, after_turn=after_turn)
    children = []
    seen = {thread}
    for child in dict.fromkeys(child_ids):
        if child == thread:
            raise ValueError('The supervisor must not be listed as a child')
        row = thread_usage(session_file(sessions, child), child)
        if row['parent_thread_id'] not in seen:
            raise ValueError('Explicit child must belong to the selected supervisor or an earlier selected child')
        seen.add(child)
        children.append(row)
    return {
        'supervisor': parent, 'explicit_children_full_own_history': children,
        'child_token_sum': {field: sum(row['tokens'][field] for row in children) for field in FIELDS},
        'child_missing_or_incomplete_fields': sorted({
            field for row in children for field in row['missing_or_incomplete_fields']}),
        'parent_child_overlap_verified': False,
        'deduplicated_project_total': None,
        'note': ('Parent and child counters are reported separately; whether they overlap is unverified. '
                 'The child sum includes explicit IDs only and their entire own histories. '
                 'Cached and cache-write tokens are input breakdowns and reasoning is an output breakdown. '
                 'Missing counters are not exact zero usage.'),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('thread_id')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--turn-id')
    selection.add_argument('--after-turn-id', help='Exclude this baseline turn and all earlier turns')
    parser.add_argument('--child-id', action='append', default=[])
    parser.add_argument('--sessions-dir', type=Path,
                        default=Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'sessions')
    args = parser.parse_args()
    try:
        print(json.dumps(report(args.sessions_dir, args.thread_id, turn=args.turn_id,
                                after_turn=args.after_turn_id, child_ids=args.child_id), indent=2))
    except (OSError, ValueError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
