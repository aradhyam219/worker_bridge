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

    def _register(self, *, source=False, replace=False, platform=None):
        patches = [
            mock.patch.object(register_module, 'require_active_release', lambda: None),
            mock.patch.object(register_module, 'identify', lambda path: (self.project, 'key')),
            mock.patch.object(register_module, 'EXE', self.exe),
            mock.patch.object(register_module, 'HOME', self.home),
            mock.patch.object(register_module, 'ROOT', self.source_root),
            mock.patch.object(register_module, 'RUNTIME', self.runtime),
            mock.patch.object(register_module, 'SOURCE', source),
        ]
        if platform is not None:
            patches.append(mock.patch.object(sys, 'platform', platform))
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return register_module.register(self.project, replace=replace)

    def _fresh(self, *, source=False, platform=None):
        self.destination.unlink(missing_ok=True)
        self._register(source=source, platform=platform)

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

    def _set_env_vars(self, toml_value):
        text = self.destination.read_text(encoding='utf-8')
        line = f'env_vars = {toml_value}\n'
        if re.search(r'(?m)^env_vars = .*$', text):
            text = re.sub(r'(?m)^env_vars = .*$', line.rstrip('\n'), text, count=1)
        else:
            header = '[mcp_servers.openrouter_workers]\n'
            text = text.replace(header, header + line, 1)
        self.destination.write_text(text, encoding='utf-8')
        return self.destination.read_bytes()

    def _assert_env_vars(self, expected):
        if expected is None:
            self.assertNotIn('env_vars', self._entry())
        else:
            self.assertEqual(self._entry()['env_vars'], expected)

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

    def test_replace_refreshes_platform_env_vars(self):
        # (platform, slots before, env_vars before, slots after, env_vars after, enabled)
        cases = [
            ('win32', True, ['WORKER_BRIDGE_STARTUP_SLOTS'], False, None, 'true'),
            ('win32', False, None, True, ['WORKER_BRIDGE_STARTUP_SLOTS'], 'false'),
            ('linux', True, ['OPENROUTER_API_KEY', 'WORKER_BRIDGE_STARTUP_SLOTS'],
             False, ['OPENROUTER_API_KEY'], 'true'),
            ('linux', False, ['OPENROUTER_API_KEY'], True,
             ['OPENROUTER_API_KEY', 'WORKER_BRIDGE_STARTUP_SLOTS'], 'true'),
        ]
        for platform, slots_before, before, slots_after, after, enabled in cases:
            with self.subTest(platform=platform, slots_before=slots_before):
                os.environ.pop('WORKER_BRIDGE_STARTUP_SLOTS', None)
                if slots_before:
                    os.environ['WORKER_BRIDGE_STARTUP_SLOTS'] = '4'
                self._fresh(platform=platform)
                self._assert_env_vars(before)
                if slots_after:
                    os.environ['WORKER_BRIDGE_STARTUP_SLOTS'] = '4'
                else:
                    os.environ.pop('WORKER_BRIDGE_STARTUP_SLOTS', None)
                self._mutate(enabled=enabled, stale=True)
                self._register(platform=platform, replace=True)
                entry = self._entry()
                self._assert_env_vars(after)
                self.assertIs(entry['enabled'], enabled == 'true')
                self.assertEqual(entry['command'], Path(sys.executable).as_posix())
                data = tomllib.loads(self.destination.read_text(encoding='utf-8'))
                self.assertIs(data['unrelated']['keep'], True)

    def test_replace_rejects_unrecognized_env_vars_without_writing(self):
        cases = [
            ('win32', '["CUSTOM_PASSTHROUGH"]'),
            ('win32', '"WORKER_BRIDGE_STARTUP_SLOTS"'),
            ('win32', '[]'),
            ('win32', '[1]'),
            ('win32', '["OPENROUTER_API_KEY"]'),
            ('linux', '["OPENROUTER_API_KEY", "CUSTOM_PASSTHROUGH"]'),
            ('linux', '"OPENROUTER_API_KEY"'),
            ('linux', '[]'),
            ('linux', '["WORKER_BRIDGE_STARTUP_SLOTS"]'),
            ('linux', '["OPENROUTER_API_KEY", "OPENROUTER_API_KEY"]'),
            ('linux', None),  # missing env_vars is not a Linux bridge shape
        ]
        for platform, toml_value in cases:
            with self.subTest(platform=platform, env_vars=toml_value):
                self._fresh(platform=platform)
                self._mutate(enabled='true', stale=True)
                if toml_value is None:
                    text = re.sub(r'(?m)^env_vars = .*\n', '',
                                  self.destination.read_text(encoding='utf-8'))
                    self.destination.write_text(text, encoding='utf-8')
                    before = self.destination.read_bytes()
                else:
                    before = self._set_env_vars(toml_value)
                with self.assertRaises(ValueError):
                    self._register(platform=platform, replace=True)
                self.assertEqual(self.destination.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
