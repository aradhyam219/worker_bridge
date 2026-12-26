"""Check scoped Codex counters without real sessions or inference."""
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from worker_bridge.codex_telemetry import FIELDS, report, thread_usage


def id_():
    return str(uuid.uuid4())


def metadata(thread, **fields):
    return {'type': 'session_meta', 'payload': {'id': thread, **fields}}


def context(turn, model='test-model', effort='high'):
    return {'type': 'turn_context', 'payload': {'turn_id': turn, 'model': model, 'effort': effort}}


def token_usage(input_, output):
    return {
        'input_tokens': input_, 'cached_input_tokens': input_ // 2, 'cache_write_input_tokens': 0,
        'output_tokens': output, 'reasoning_output_tokens': output // 2, 'total_tokens': input_ + output,
    }


def counters(total, last):
    return {'type': 'event_msg', 'payload': {
        'type': 'token_count', 'info': {'total_token_usage': total, 'last_token_usage': last,
                                       'last_usage_includes_reasoning': True}}}


class CodexTelemetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.thread = id_()
        self.turn_1, self.turn_2 = id_(), id_()

    def write(self, thread, *records):
        path = self.root / f'rollout-test-{thread}.jsonl'
        path.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
        return path

    def baseline(self):
        first = counters(token_usage(100, 20), token_usage(100, 20))
        second = counters(token_usage(200, 40), token_usage(100, 20))
        return metadata(self.thread), context(self.turn_1), first, context(self.turn_2), second, second

    def test_scope_and_repeated_cumulative_snapshots(self):
        path = self.write(self.thread, *self.baseline())
        for scope in ({'turn': self.turn_2}, {'after_turn': self.turn_1}):
            row = thread_usage(path, self.thread, **scope)
            self.assertEqual(row['tokens'], token_usage(100, 20))
            self.assertFalse(row['missing_or_incomplete_fields'])
            self.assertEqual(row['uncached_input_tokens'], 50)
        whole = thread_usage(path, self.thread)
        self.assertEqual(whole['tokens'], token_usage(200, 40))
        self.assertEqual(whole['turns'], 2)

    def test_child_fork_history_excluded_and_no_double_count_claim(self):
        self.write(self.thread, *self.baseline())
        child = id_()
        child_turn = id_()
        self.write(child, metadata(child, parent_thread_id=self.thread, subagent_history_start_ordinal=4),
                   *self.baseline()[:3], context(child_turn, model='child-model', effort='medium'),
                   counters(token_usage(30, 4), token_usage(30, 4)))
        result = report(self.root, self.thread, turn=self.turn_2, child_ids=[child, child])
        self.assertEqual(result['child_token_sum'], token_usage(30, 4))
        self.assertEqual(len(result['explicit_children_full_own_history']), 1)
        row = result['explicit_children_full_own_history'][0]
        self.assertEqual(row['models'], [{'model': 'child-model', 'reasoning_effort': 'medium'}])
        self.assertFalse(result['parent_child_overlap_verified'])
        self.assertIsNone(result['deduplicated_project_total'])

    def test_rejects_unrelated_child_missing_turn_and_unknown_fork_boundary(self):
        path = self.write(self.thread, *self.baseline())
        child = id_()
        self.write(child, metadata(child, parent_thread_id=id_(), subagent_history_start_ordinal=1),
                   context(id_()), counters(token_usage(30, 4), token_usage(30, 4)))
        with self.assertRaisesRegex(ValueError, 'belong'):
            report(self.root, self.thread, child_ids=[child])
        with self.assertRaisesRegex(ValueError, 'turn was not found'):
            thread_usage(path, self.thread, turn=id_())
        bad = self.write(child, metadata(child, parent_thread_id=self.thread), context(id_()))
        with self.assertRaisesRegex(ValueError, 'history boundary'):
            thread_usage(bad, child)

    def test_missing_fields_reset_and_nonzero_unknown_baseline(self):
        first = token_usage(1000, 100)
        partial = token_usage(1200, 120)
        del partial['cached_input_tokens']
        records = (metadata(self.thread), context(self.turn_1),
                   counters(first, token_usage(20, 2)), counters(partial, token_usage(200, 20)),
                   counters(token_usage(100, 10), token_usage(100, 10)),
                   counters(token_usage(110, 12), token_usage(10, 2)))
        path = self.write(self.thread, *records)
        row = thread_usage(path, self.thread)
        self.assertEqual(row['tokens']['input_tokens'], 210)
        self.assertIn('input_tokens', row['counter_reset_fields'])
        self.assertEqual(row['tokens']['cached_input_tokens'], 5)
        self.assertIn('cached_input_tokens', row['missing_or_incomplete_fields'])
        self.assertIsNone(row['uncached_input_tokens'])

    def test_missing_counters_are_not_zero_cost_claim(self):
        path = self.write(self.thread, metadata(self.thread), context(self.turn_1),
                          {'type': 'response_item', 'payload': {'type': 'message', 'text': 'private'}})
        row = thread_usage(path, self.thread, turn=self.turn_1)
        self.assertEqual(set(row['missing_or_incomplete_fields']), set(FIELDS))
        self.assertNotIn('private', json.dumps(row))


if __name__ == '__main__':
    unittest.main()
