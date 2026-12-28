"""Refresh behaviour for a v1.1.0 registration that gained ``enabled``."""
import os
import re
import sys
import tempfile
import tomllib
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from worker_bridge import register as register_module


class RegistrationRefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.home = self.root / 'installation'
        self.home.mkdir()
        self.exe = self.root / 'opencode.exe'
        self.exe.write_bytes(b'')
        self.runtime = self.root / 'runtime'
        (self.runtime / 'python' / 'mcp').mkdir(parents=True)
        self.source_root = self.root / 'source-root'
        self.source_root.mkdir()
        self.destination = self.project / '.codex' / 'config.toml'
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop('WORKER_BRIDGE_STARTUP_SLOTS', None)

    def _register(self, *, source=False, replace=False):
        patches = [
            mock.patch.object(register_module, 'require_active_release', lambda: None),
            mock.patch.object(register_module, 'identify', lambda path: (self.project, 'key')),
            mock.patch.object(register_module, 'EXE', self.exe),
            mock.patch.object(register_module, 'HOME', self.home),
            mock.patch.object(register_module, 'ROOT', self.source_root),
            mock.patch.object(register_module, 'RUNTIME', self.runtime),
            mock.patch.object(register_module, 'SOURCE', source),
        ]
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return register_module.register(self.project, replace=replace)

    def _fresh(self, *, source=False):
        self.destination.unlink(missing_ok=True)
        self._register(source=source)

    def _mutate(self, *, enabled=None, stale=False, extra=''):
        text = self.destination.read_text(encoding='utf-8')
        if stale:
            text = re.sub(r'(?m)^command = .*$', 'command = "C:/stale/python.exe"', text)
            text = re.sub(r'(?m)^cwd = .*$', 'cwd = "C:/stale"', text)
        insertion = ''
        if enabled is not None:
            insertion += f'enabled = {enabled}\n'
        insertion += extra
        header = '[mcp_servers.openrouter_workers]\n'
        self.assertIn(header, text)
        text = text.replace(header, header + insertion, 1)
        if stale:
            text += '\n[unrelated]\nkeep = true\n'
        self.destination.write_text(text, encoding='utf-8')
        return self.destination.read_bytes()

    def _entry(self):
        return tomllib.loads(self.destination.read_text(encoding='utf-8'))[
            'mcp_servers']['openrouter_workers']

    def test_replace_preserves_enabled_true_and_updates_stale_registration(self):
        self._fresh()
        self._mutate(enabled='true', stale=True)
        self._register(replace=True)
        entry = self._entry()
        self.assertIs(entry['enabled'], True)
        self.assertEqual(entry['command'], Path(sys.executable).as_posix())
        self.assertEqual(entry['cwd'], self.home.as_posix())
        data = tomllib.loads(self.destination.read_text(encoding='utf-8'))
        self.assertIs(data['unrelated']['keep'], True)

    def test_replace_preserves_enabled_false(self):
        self._fresh()
        self._mutate(enabled='false', stale=True)
        self._register(replace=True)
        entry = self._entry()
        self.assertIs(entry['enabled'], False)
        self.assertEqual(entry['cwd'], self.home.as_posix())

    def test_noop_preserves_enabled_true_and_false(self):
        for token, expected in [('true', True), ('false', False)]:
            with self.subTest(enabled=token):
                self._fresh()
                before = self._mutate(enabled=token)
                self._register(replace=False)
                self.assertEqual(self.destination.read_bytes(), before)
                self.assertIs(self._entry()['enabled'], expected)

    def test_replace_rejects_invalid_enabled_values(self):
        for token in ['"true"', '1']:
            with self.subTest(enabled=token):
                self._fresh()
                before = self._mutate(enabled=token, stale=True)
                with self.assertRaises(ValueError):
                    self._register(replace=True)
                self.assertEqual(self.destination.read_bytes(), before)

    def test_replace_rejects_unknown_setting(self):
        self._fresh()
        before = self._mutate(enabled='true', stale=True, extra='bogus = 1\n')
        with self.assertRaises(ValueError):
            self._register(replace=True)
        self.assertEqual(self.destination.read_bytes(), before)

    def test_differing_registration_requires_replace_gate(self):
        self._fresh()
        before = self._mutate(enabled='true', stale=True)
        with self.assertRaises(ValueError):
            self._register(replace=False)
        self.assertEqual(self.destination.read_bytes(), before)

    def test_source_mode_replace_preserves_enabled_false(self):
        self._fresh(source=True)
        self._mutate(enabled='false', stale=True)
        self._register(source=True, replace=True)
        entry = self._entry()
        self.assertIs(entry['enabled'], False)
        self.assertEqual(entry['cwd'], self.source_root.as_posix())
        self.assertNotIn('-I', entry['args'])

    def test_replace_without_enabled_stays_without_enabled(self):
        self._fresh()
        self._mutate(stale=True)
        self._register(replace=True)
        entry = self._entry()
        self.assertNotIn('enabled', entry)
        self.assertEqual(entry['command'], Path(sys.executable).as_posix())


if __name__ == '__main__':
    unittest.main()
