"""Durable-state checks: atomic writes, validated reads, corrupt-record behaviour."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ordo_mentium import integration, privacy, state_store
from ordo_mentium.live_gateway import read_usage, write_usage


SUBAGENT = {'status': 'running', 'backend': 'live', 'supervisor': 'chat-1', 'usage': [], 'attempts': []}
SUPERVISOR = {'owner': 'chat-1', 'checkout': '/tmp/co', 'branch': 'refs/heads/codex/x',
              'destination': '/tmp/dest', 'destination_branch': 'refs/heads/main',
              'base': 'abc', 'head': 'abc', 'pending': None, 'integrated': []}
EXECUTION = {'mode': 'native', 'image': 'ordo-mentium-isolated:2.4.5'}


class DurabilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_round_trip_and_backup(self):
        path = self.root / 'status.json'
        state_store.save(path, SUBAGENT, 'subagent')
        self.assertEqual(state_store.load(path, 'subagent'), SUBAGENT)
        self.assertTrue(state_store.backup_path(path).is_file())
        self.assertEqual(state_store.load_backup(path, 'subagent'), SUBAGENT)
        info = state_store.diagnose(path, 'subagent')
        self.assertTrue(info['ok'], info)
        self.assertTrue(info['backup']['ok'])

    def test_missing_loads_none_and_defaults(self):
        self.assertIsNone(state_store.load(self.root / 'status.json', 'subagent'))
        self.assertIsNone(integration.load(self.root / 'supervisor.json'))
        self.assertEqual(privacy.load_project_policy(self.root / 'privacy.json'),
                         privacy.normalize_policy())
        self.assertEqual(read_usage(self.root / 'usage.json'), {})
        self.assertFalse(state_store.diagnose(self.root / 'status.json')['ok'])

    def test_empty_and_garbage_preserved_with_typed_path_error(self):
        for payload in (b'', b'not json', b'{"status": '):
            path = self.root / 'status.json'
            path.write_bytes(payload)
            with self.assertRaises(state_store.CorruptStateError) as caught:
                state_store.load(path, 'subagent')
            self.assertIn(str(path), str(caught.exception))
            self.assertIsInstance(caught.exception, ValueError)
            self.assertEqual(path.read_bytes(), payload)  # original preserved

    def test_malformed_shapes_rejected(self):
        cases = [
            ('status.json', 'subagent', {'status': 'running'}),  # missing fields
            ('status.json', 'subagent', ['running']),
            ('status.json', 'subagent', None),
            ('supervisor.json', 'supervisor', {**SUPERVISOR, 'owner': ''}),
            ('supervisor.json', 'supervisor', {**SUPERVISOR, 'integrated': [{'x': 1}]}),
            ('supervisor.json', 'supervisor', []),
            ('execution.json', 'execution', {}),
            ('execution.json', 'execution', {'mode': 'bogus', 'image': 'x'}),
            ('privacy.json', 'privacy', None),
            ('privacy.json', 'privacy', []),
            ('privacy.json', 'privacy', {'mode': 'nope'}),
            ('usage.json', 'usage', {'generation': 'g'}),
            ('usage.json', 'usage', [{'generation': 'g'}]),  # no usage object
            ('usage.json', 'usage', [{'generation': 'g', 'usage': {}},
                                     {'generation': 'g', 'usage': {}}]),  # duplicate
        ]
        for name, kind, value in cases:
            path = self.root / name
            path.write_text(json.dumps(value), encoding='utf-8')
            with self.assertRaises(state_store.StateValidationError, msg=(name, value)):
                state_store.load(path, kind)
            path.unlink()

    def test_corrupt_primary_never_silently_rolls_back_or_overwrites(self):
        path = self.root / 'status.json'
        state_store.save(path, SUBAGENT, 'subagent')
        good = path.read_bytes()
        path.write_bytes(b'garbage')
        with self.assertRaises(state_store.CorruptStateError):
            state_store.load(path, 'subagent')  # backup exists but is not used implicitly
        with self.assertRaises(state_store.UnsafeMutationError):
            state_store.save(path, {**SUBAGENT, 'status': 'failed'}, 'subagent')
        self.assertEqual(path.read_bytes(), b'garbage')  # unsafe mutation blocked
        # Explicit recovery only:
        self.assertEqual(state_store.load(path, 'subagent', allow_backup=True), SUBAGENT)
        self.assertEqual(state_store.restore_backup(path, 'subagent'), SUBAGENT)
        self.assertEqual(json.loads(path.read_text()), SUBAGENT)
        self.assertEqual(good, state_store.backup_path(path).read_bytes())

    def test_diagnose_and_directory_listing_include_damaged(self):
        (self.root / 'good').mkdir()
        (self.root / 'bad').mkdir()
        state_store.save(self.root / 'good' / 'status.json', SUBAGENT, 'subagent')
        (self.root / 'bad' / 'status.json').write_bytes(b'')
        listing = state_store.diagnose_directory(self.root)
        self.assertEqual(len(listing), 2)  # damaged record reported, not skipped
        by_path = {entry['path']: entry for entry in listing}
        self.assertTrue(by_path[str(self.root / 'good' / 'status.json')]['ok'])
        bad = by_path[str(self.root / 'bad' / 'status.json')]
        self.assertFalse(bad['ok'])
        self.assertIn('status.json', bad['error'])
        self.assertEqual((self.root / 'bad' / 'status.json').read_bytes(), b'')

    def test_interrupted_write_preserves_primary(self):
        path = self.root / 'status.json'
        state_store.save(path, SUBAGENT, 'subagent')
        original = path.read_bytes()
        newer = {**SUBAGENT, 'status': 'failed'}
        with mock.patch.object(os, 'replace', side_effect=OSError('simulated crash')):
            with self.assertRaises(state_store.StateWriteError):
                state_store.save(path, newer, 'subagent')
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(state_store.load(path, 'subagent'), SUBAGENT)
        # A leftover temp from a hard kill is ignored by loads and surfaced by diagnose.
        stale = path.with_name('.status.json.999.deadbeef.tmp')
        stale.write_text('{"status": "run', encoding='utf-8')
        self.assertEqual(state_store.load(path, 'subagent'), SUBAGENT)
        self.assertIn(stale.name, state_store.diagnose(path, 'subagent')['stale_tmp'])

    def test_fsync_only_when_durable(self):
        path = self.root / 'status.json'
        with mock.patch.object(os, 'fsync') as fsync:
            state_store.save(path, SUBAGENT, 'subagent', durable=False)
            fsync.assert_not_called()
            state_store.save(path, SUBAGENT, 'subagent', durable=True)
            self.assertTrue(fsync.called)

    def test_invalid_value_never_touches_disk(self):
        path = self.root / 'status.json'
        with self.assertRaises(state_store.StateValidationError):
            state_store.save(path, {'status': 'running'}, 'subagent')
        self.assertFalse(path.exists())
        with self.assertRaises(state_store.StateValidationError):
            state_store.save_counter(self.root / 'request-count.txt', -1)

    def test_integration_and_privacy_and_usage_wrappers(self):
        supervisor = self.root / 'supervisor.json'
        integration.save(supervisor, SUPERVISOR)
        self.assertEqual(integration.load(supervisor), SUPERVISOR)
        supervisor.write_text('', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'supervisor\\.json'):
            integration.load(supervisor)

        policy = self.root / 'privacy.json'
        strict = {'mode': 'strict_zdr', 'allowed_routes': ['meta'],
                  'strict_account_confirmed': False, 'strict_key_fingerprint': None}
        privacy.save_project_policy(policy, strict)
        self.assertEqual(privacy.load_project_policy(policy), privacy.normalize_policy(strict))
        policy.write_text('{"mode": 3}', encoding='utf-8')
        with self.assertRaises(state_store.CorruptStateError):
            privacy.load_project_policy(policy)
        with self.assertRaises(state_store.UnsafeMutationError):
            privacy.save_project_policy(policy, strict)

        execution = self.root / 'execution.json'
        integration.save(execution, EXECUTION)
        self.assertEqual(integration.load(execution), EXECUTION)

        ledger = self.root / 'usage.json'
        rows = {'gen-1': {'generation': 'gen-1', 'usage': {'cost': 0.5}}}
        write_usage(ledger, rows)
        self.assertEqual(read_usage(ledger), rows)
        ledger.write_bytes(b'[] trailing garbage')
        with self.assertRaises(state_store.CorruptStateError):
            read_usage(ledger)

    def test_server_claim_fails_closed_on_corrupt_status(self):
        from ordo_mentium import server
        runs = self.root / 'runs'
        (runs / 'bad').mkdir(parents=True)
        (runs / 'bad' / 'status.json').write_bytes(b'')
        original = server.RUNS
        server.RUNS = runs
        try:
            with self.assertRaisesRegex(state_store.CorruptStateError, 'status\\.json'):
                server.claim_project_work('chat-1')
        finally:
            server.RUNS = original

    def test_counter_round_trip_and_corruption(self):
        counter = self.root / 'request-count.txt'
        self.assertEqual(state_store.load_counter(counter), 0)
        state_store.save_counter(counter, 7, durable=False)
        self.assertEqual(state_store.load_counter(counter), 7)
        counter.write_text('seven', encoding='ascii')
        with self.assertRaisesRegex(state_store.CorruptStateError, 'request-count'):
            state_store.load_counter(counter)
        self.assertEqual(counter.read_text(), 'seven')


if __name__ == '__main__':
    unittest.main()
