"""Credential rotation/removal guard over billing ledgers.

The Windows ``credentials set``/``remove`` guard must refuse to rotate or
drop the credential while any generation charge is unreconciled -- in a
project run ledger (``projects/*/runs/*/usage.json``) or in the standalone
live gateway ledger (``live/usage.json``, written by
``worker_bridge.live_gateway`` outside any project). Damaged ledgers fail
closed. Every credential action is mocked and ledgers live in a temporary
runtime, so no real credential or network is touched.
"""
import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from worker_bridge import cli, host, live_gateway, state_store

FAKE_KEY = 'sk-or-v1-' + '0' * 64
UNRESOLVED = 'Unreconciled generation charges'
STANDALONE = Path('live') / 'usage.json'
PROJECT = Path('projects') / 'proj' / 'runs' / 'worker-1' / 'usage.json'


class CredentialLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name)
        self.save_key = mock.Mock(name='save_key')
        self.remove_key = mock.Mock(name='remove_key')
        self.getpass = mock.Mock(name='getpass', return_value=FAKE_KEY)
        self.key_metadata = mock.Mock(
            name='key_metadata',
            return_value={'limit': None, 'limit_reset': None,
                          'limit_remaining': None, 'usage': 0})
        self.read_key = mock.Mock(name='read_key', return_value=FAKE_KEY)

    def _write_ledger(self, relative, rows):
        path = self.runtime / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows), encoding='utf-8')
        return path

    def _invoke(self, action, *, allow_unresolved=False):
        windows = types.ModuleType('worker_bridge.windows')
        windows.save_key = self.save_key
        windows.remove_key = self.remove_key
        windows.LEGACY_TARGET = 'codex-muse-ember-pilot'
        stdin = types.SimpleNamespace(isatty=lambda: True)
        with mock.patch.dict(sys.modules, {'worker_bridge.windows': windows}), \
                mock.patch.object(sys, 'platform', 'win32'), \
                mock.patch.object(sys, 'stdin', stdin), \
                mock.patch.object(cli, 'RUNTIME', self.runtime), \
                mock.patch.object(cli, 'getpass', self.getpass), \
                mock.patch.object(host, 'read_key', self.read_key), \
                mock.patch.object(live_gateway, 'key_metadata', self.key_metadata), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.credential(action, allow_unresolved=allow_unresolved)

    def test_standalone_missing_cost_blocks_remove(self):
        # Cost key absent from the usage object counts as unresolved.
        ledger = self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {}}])
        before = ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, UNRESOLVED):
            self._invoke('remove')
        self.remove_key.assert_not_called()
        self.assertEqual(ledger.read_bytes(), before)

    def test_standalone_missing_cost_blocks_set_before_prompt(self):
        self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {'cost': None}}])
        with self.assertRaisesRegex(ValueError, UNRESOLVED):
            self._invoke('set')
        self.save_key.assert_not_called()
        self.getpass.assert_not_called()
        self.key_metadata.assert_not_called()

    def test_project_missing_cost_blocks_remove(self):
        ledger = self._write_ledger(PROJECT, [{'generation': 'gen-2', 'usage': {}}])
        before = ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, UNRESOLVED):
            self._invoke('remove')
        self.remove_key.assert_not_called()
        self.assertEqual(ledger.read_bytes(), before)

    def test_resolved_costs_allow_remove(self):
        # A reported cost of 0 is resolved, not missing.
        self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {'cost': 0}}])
        self._write_ledger(PROJECT, [{'generation': 'gen-2', 'usage': {'cost': 1.25}}])
        self._invoke('remove')
        self.remove_key.assert_called_once_with()

    def test_missing_ledgers_allow_remove(self):
        self._invoke('remove')
        self.remove_key.assert_called_once_with()

    def test_allow_unresolved_bypasses_missing_cost_in_both_ledgers(self):
        self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {'cost': None}}])
        self._write_ledger(PROJECT, [{'generation': 'gen-2', 'usage': {}}])
        self._invoke('remove', allow_unresolved=True)
        self.remove_key.assert_called_once_with()

    def test_damaged_standalone_ledger_fails_closed_without_mutation(self):
        ledger = self.runtime / STANDALONE
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b'not json')
        with self.assertRaisesRegex(state_store.CorruptStateError, r'usage\.json'):
            self._invoke('remove')
        self.remove_key.assert_not_called()
        self.assertEqual(ledger.read_bytes(), b'not json')

    def test_damaged_project_ledger_fails_closed_without_mutation(self):
        # Valid JSON, invalid ledger shape (object where a row list belongs).
        ledger = self._write_ledger(PROJECT, {'generation': 'gen-2'})
        before = ledger.read_bytes()
        with self.assertRaisesRegex(state_store.CorruptStateError, r'usage\.json'):
            self._invoke('set')
        self.save_key.assert_not_called()
        self.getpass.assert_not_called()
        self.assertEqual(ledger.read_bytes(), before)

    def test_set_proceeds_when_costs_resolved(self):
        self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {'cost': 0.5}}])
        self._invoke('set')
        self.getpass.assert_called_once()
        self.key_metadata.assert_called_once_with(FAKE_KEY)
        self.save_key.assert_called_once_with(FAKE_KEY)

    def test_check_is_not_blocked_by_missing_cost(self):
        self._write_ledger(STANDALONE, [{'generation': 'gen-1', 'usage': {'cost': None}}])
        self._invoke('check')
        self.key_metadata.assert_called_once_with(FAKE_KEY)
        self.save_key.assert_not_called()
        self.remove_key.assert_not_called()

    def test_counter_only_does_not_block(self):
        # The counter alone does not block here: this guard only checks the
        # cost of recorded generations. worker_accounting still counts a
        # request with no generation ID as unresolved, so review it separately.
        counter = self.runtime / PROJECT.parent / 'request-count.txt'
        counter.parent.mkdir(parents=True, exist_ok=True)
        counter.write_text('7\n', encoding='ascii')
        self._invoke('remove')
        self.remove_key.assert_called_once_with()
        self.assertEqual(counter.read_text(encoding='ascii'), '7\n')


if __name__ == '__main__':
    unittest.main()
