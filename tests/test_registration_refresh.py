"""Refresh behaviour for a v1.1.0 registration that gained ``enabled``."""
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from ordo_mentium import register as register_module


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
        os.environ.pop('ORDO_MENTIUM_STARTUP_SLOTS', None)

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
        header = '[mcp_servers.ordo_mentium]\n'
        self.assertIn(header, text)
        text = text.replace(header, header + insertion, 1)
        if stale:
            text += '\n[unrelated]\nkeep = true\n'
        self.destination.write_text(text, encoding='utf-8')
        return self.destination.read_bytes()

    def _entry(self):
        return tomllib.loads(self.destination.read_text(encoding='utf-8'))[
            'mcp_servers']['ordo_mentium']

    def _servers(self):
        return tomllib.loads(self.destination.read_text(encoding='utf-8'))[
            'mcp_servers']

    def _write_legacy(self, *, enabled=None, stale=True, args=None,
                      env_toml=None, env_vars='["WORKER_BRIDGE_STARTUP_SLOTS"]',
                      extra='', include_new=False, omit=()):
        # A recognized v1.2.7 installed-mode shape, unless overridden.
        # env_toml=None emits the old WORKER_BRIDGE_HOME entry; '' omits env.
        if args is None:
            args = ['-I', '-m', 'worker_bridge.server', '--project',
                    self.project.as_posix()]
        fields = [
            ('command', f'command = {json.dumps("C:/stale/python.exe" if stale else Path(sys.executable).as_posix())}'),
            ('args', f'args = {json.dumps(args)}'),
            ('cwd', f'cwd = {json.dumps("C:/stale" if stale else self.home.as_posix())}'),
            ('startup_timeout_sec', 'startup_timeout_sec = 20'),
            ('tool_timeout_sec', 'tool_timeout_sec = 150'),
        ]
        if env_toml is None:
            fields.append(
                ('env', f'env = {{ WORKER_BRIDGE_HOME = {json.dumps(self.home.as_posix())} }}'))
        elif env_toml:
            fields.append(('env', f'env = {env_toml}'))
        if env_vars is not None:
            fields.append(('env_vars', f'env_vars = {env_vars}'))
        if enabled is not None:
            fields.append(('enabled', f'enabled = {enabled}'))
        if extra:
            fields.append(('extra', extra.rstrip('\n')))
        lines = ['[mcp_servers.openrouter_workers]',
                 *(line for key, line in fields if key not in omit)]
        text = '\n'.join(lines) + '\n'
        if include_new:
            text += ('\n[mcp_servers.ordo_mentium]\n'
                     'command = "C:/other/python.exe"\n'
                     'args = ["-m", "ordo_mentium.server"]\n')
        text += '\n[unrelated]\nkeep = true\n'
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        self.destination.write_text(text, encoding='utf-8')
        return self.destination.read_bytes()

    def _set_env_vars(self, toml_value):
        text = self.destination.read_text(encoding='utf-8')
        line = f'env_vars = {toml_value}\n'
        if re.search(r'(?m)^env_vars = .*$', text):
            text = re.sub(r'(?m)^env_vars = .*$', line.rstrip('\n'), text, count=1)
        else:
            header = '[mcp_servers.ordo_mentium]\n'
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
            ('win32', True, ['ORDO_MENTIUM_STARTUP_SLOTS'], False, None, 'true'),
            ('win32', False, None, True, ['ORDO_MENTIUM_STARTUP_SLOTS'], 'false'),
            ('linux', True, ['OPENROUTER_API_KEY', 'ORDO_MENTIUM_STARTUP_SLOTS'],
             False, ['OPENROUTER_API_KEY'], 'true'),
            ('linux', False, ['OPENROUTER_API_KEY'], True,
             ['OPENROUTER_API_KEY', 'ORDO_MENTIUM_STARTUP_SLOTS'], 'true'),
        ]
        for platform, slots_before, before, slots_after, after, enabled in cases:
            with self.subTest(platform=platform, slots_before=slots_before):
                os.environ.pop('ORDO_MENTIUM_STARTUP_SLOTS', None)
                if slots_before:
                    os.environ['ORDO_MENTIUM_STARTUP_SLOTS'] = '4'
                self._fresh(platform=platform)
                self._assert_env_vars(before)
                if slots_after:
                    os.environ['ORDO_MENTIUM_STARTUP_SLOTS'] = '4'
                else:
                    os.environ.pop('ORDO_MENTIUM_STARTUP_SLOTS', None)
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
            ('win32', '"ORDO_MENTIUM_STARTUP_SLOTS"'),
            ('win32', '[]'),
            ('win32', '[1]'),
            ('win32', '["OPENROUTER_API_KEY"]'),
            ('linux', '["OPENROUTER_API_KEY", "CUSTOM_PASSTHROUGH"]'),
            ('linux', '"OPENROUTER_API_KEY"'),
            ('linux', '[]'),
            ('linux', '["ORDO_MENTIUM_STARTUP_SLOTS"]'),
            ('linux', '["OPENROUTER_API_KEY", "OPENROUTER_API_KEY"]'),
            ('linux', None),  # missing env_vars is not a Linux ordo shape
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

    def test_legacy_migration_via_replace_renames_server_name_and_env(self):
        self._write_legacy(enabled='false')
        # Another server and a project trust section must survive untouched.
        text = self.destination.read_text(encoding='utf-8')
        text += ('\n[mcp_servers.other]\ncommand = "C:/other/python.exe"\n'
                 f'\n[projects.{json.dumps(self.project.as_posix())}]\n'
                 'trust_level = "trusted"\n')
        self.destination.write_text(text, encoding='utf-8')
        self._register(platform='win32', replace=True)
        entry = self._entry()
        self.assertIs(entry['enabled'], False)
        self.assertEqual(entry['command'], Path(sys.executable).as_posix())
        self.assertEqual(entry['args'], ['-I', '-m', 'ordo_mentium.server',
                                         '--project', self.project.as_posix()])
        self.assertEqual(entry['cwd'], self.home.as_posix())
        self.assertEqual(entry['env'], {'ORDO_MENTIUM_HOME': self.home.as_posix()})
        self.assertNotIn('env_vars', entry)
        self.assertEqual(entry['startup_timeout_sec'], 20)
        self.assertEqual(entry['tool_timeout_sec'], 150)
        text = self.destination.read_text(encoding='utf-8')
        self.assertNotIn('openrouter_workers', text)
        self.assertNotIn('worker_bridge.server', text)
        self.assertNotIn('WORKER_BRIDGE', text)
        data = tomllib.loads(text)
        self.assertNotIn('openrouter_workers', data['mcp_servers'])
        self.assertEqual(data['mcp_servers']['other']['command'],
                         'C:/other/python.exe')
        self.assertIs(data['unrelated']['keep'], True)
        self.assertEqual(
            data['projects'][self.project.as_posix()]['trust_level'], 'trusted')
        self.assertIn(
            f'[projects.{json.dumps(self.project.as_posix())}]\n'
            'trust_level = "trusted"\n', text)

    def test_legacy_migration_rejects_unknown_trust_field(self):
        # Trust belongs in unrelated project tables, not as a server field.
        before = self._write_legacy(enabled='true', extra='trust = true\n')
        with self.assertRaises(ValueError) as caught:
            self._register(platform='win32', replace=True)
        self.assertNotIn('openrouter_workers', str(caught.exception))
        self.assertNotIn('worker_bridge', str(caught.exception))
        self.assertEqual(self.destination.read_bytes(), before)

    def test_legacy_migration_requires_replace(self):
        before = self._write_legacy(enabled='true')
        with self.assertRaises(ValueError):
            self._register(platform='win32')
        self.assertEqual(self.destination.read_bytes(), before)

    def test_legacy_collision_with_new_registration_is_rejected(self):
        before = self._write_legacy(enabled='true', include_new=True)
        with self.assertRaises(ValueError):
            self._register(platform='win32', replace=True)
        self.assertEqual(self.destination.read_bytes(), before)

    def test_legacy_migration_is_idempotent(self):
        self._write_legacy(enabled='false')
        self._register(platform='win32', replace=True)
        after_first = self.destination.read_bytes()
        self._register(platform='win32')
        self.assertEqual(self.destination.read_bytes(), after_first)
        self._register(platform='win32', replace=True)
        self.assertEqual(self.destination.read_bytes(), after_first)
        self.assertNotIn('openrouter_workers', self._servers())

    def test_legacy_migration_source_mode(self):
        self._write_legacy(
            enabled='false', env_toml='', env_vars=None,
            args=['-m', 'worker_bridge.server', '--project',
                  self.project.as_posix()])
        self._register(source=True, platform='win32', replace=True)
        entry = self._entry()
        self.assertIs(entry['enabled'], False)
        self.assertEqual(entry['args'], ['-m', 'ordo_mentium.server',
                                         '--project', self.project.as_posix()])
        self.assertEqual(entry['cwd'], self.source_root.as_posix())
        self.assertNotIn('env', entry)
        self.assertNotIn('env_vars', entry)

    def test_legacy_migration_translates_linux_env_vars(self):
        cases = [
            (True, ['OPENROUTER_API_KEY', 'ORDO_MENTIUM_STARTUP_SLOTS']),
            (False, ['OPENROUTER_API_KEY']),
        ]
        for slots_after, expected in cases:
            with self.subTest(slots_after=slots_after):
                os.environ.pop('ORDO_MENTIUM_STARTUP_SLOTS', None)
                self._write_legacy(
                    enabled='true',
                    env_vars='["OPENROUTER_API_KEY", "WORKER_BRIDGE_STARTUP_SLOTS"]')
                if slots_after:
                    os.environ['ORDO_MENTIUM_STARTUP_SLOTS'] = '4'
                self._register(platform='linux', replace=True)
                entry = self._entry()
                self.assertEqual(entry['env_vars'], expected)
                self.assertIs(entry['enabled'], True)
                self.assertEqual(entry['env'],
                                 {'ORDO_MENTIUM_HOME': self.home.as_posix()})

    def test_replace_rejects_unrecognized_legacy_shapes_without_writing(self):
        project = self.project.as_posix()
        home = self.home.as_posix()
        cases = [
            ('bogus key', dict(extra='bogus = 1')),
            ('wrong module', dict(
                args=['-I', '-m', 'worker_bridge.other', '--project', project])),
            ('missing project value', dict(
                args=['-I', '-m', 'worker_bridge.server', '--project'])),
            ('extra arg', dict(
                args=['-I', '-m', 'worker_bridge.server', '--project',
                      project, 'extra'])),
            ('other project', dict(
                args=['-I', '-m', 'worker_bridge.server', '--project',
                      'C:/other/project'])),
            ('missing command', dict(omit=('command',))),
            ('missing args', dict(omit=('args',))),
            ('missing cwd', dict(omit=('cwd',))),
            ('missing startup timeout', dict(omit=('startup_timeout_sec',))),
            ('missing tool timeout', dict(omit=('tool_timeout_sec',))),
            ('missing env', dict(omit=('env',))),
            ('custom env_vars', dict(env_vars='["CUSTOM_PASSTHROUGH"]')),
            ('mixed env_vars', dict(
                env_vars='["WORKER_BRIDGE_STARTUP_SLOTS", '
                         '"ORDO_MENTIUM_STARTUP_SLOTS"]')),
            ('new env_vars only', dict(
                env_vars='["ORDO_MENTIUM_STARTUP_SLOTS"]')),
            ('both home envs', dict(
                env_toml=(f'{{ WORKER_BRIDGE_HOME = {json.dumps(home)}, '
                          f'ORDO_MENTIUM_HOME = {json.dumps(home)} }}'))),
            ('custom env', dict(env_toml='{ CUSTOM = "x" }')),
            ('env not a table', dict(env_toml='"WORKER_BRIDGE_HOME"')),
            ('non-string home', dict(env_toml='{ WORKER_BRIDGE_HOME = 1 }')),
            ('invalid enabled', dict(enabled='"true"')),
            ('unknown trust field', dict(extra='trust = true')),
            ('unknown trust_level field', dict(extra='trust_level = "trusted"')),
        ]
        for label, kwargs in cases:
            with self.subTest(shape=label):
                before = self._write_legacy(**kwargs)
                with self.assertRaises(ValueError):
                    self._register(platform='win32', replace=True)
                self.assertEqual(self.destination.read_bytes(), before)

    def test_legacy_migration_rejects_inline_table_shape(self):
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        args = json.dumps(['-I', '-m', 'worker_bridge.server', '--project',
                           self.project.as_posix()])
        entry = ('{ '
                 f'command = {json.dumps(Path(sys.executable).as_posix())}, '
                 f'args = {args}, '
                 f'cwd = {json.dumps(self.home.as_posix())}, '
                 'startup_timeout_sec = 20, tool_timeout_sec = 150, '
                 f'env = {{ WORKER_BRIDGE_HOME = {json.dumps(self.home.as_posix())} }}'
                 ' }')
        self.destination.write_text(
            f'[mcp_servers]\nopenrouter_workers = {entry}\n',
            encoding='utf-8')
        before = self.destination.read_bytes()
        with self.assertRaises(ValueError):
            self._register(platform='win32', replace=True)
        self.assertEqual(self.destination.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
