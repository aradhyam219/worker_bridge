"""Default-home upgrade from the previous (v1.2.7) home.

No real installation is performed: setup() runs with its venv, pip/npm
and subprocess steps mocked, against temporary homes only.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('ordo_setup_under_test', ROOT / 'scripts' / 'setup.py')
setup_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup_module)


class UpgradeHomeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.default_home = self.base / 'OrdoMentium'
        self.old_home = self.base / 'WorkerBridge'
        self.old_data = self.old_home / 'data'
        patcher = patch.object(setup_module, 'DEFAULT_HOME', self.default_home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_old(self, config=None, raw=None, data=None, create_data=True):
        self.old_home.mkdir(parents=True, exist_ok=True)
        data = self.old_data if data is None else data
        if create_data:
            data.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            (self.old_home / 'installation.json').write_text(raw, encoding='utf-8')
        else:
            if config is None:
                config = {'active': '1.2.7-old', 'previous': None, 'data': str(data)}
            (self.old_home / 'installation.json').write_text(json.dumps(config), encoding='utf-8')
        return data

    def old_config_bytes(self):
        return (self.old_home / 'installation.json').read_bytes()

    def run_setup(self, home, legacy=None, recorder=None, lock_stream=None):
        recorder = {} if recorder is None else recorder
        recorder.setdefault('venv', [])
        recorder.setdefault('run', [])
        recorder.setdefault('subprocess', [])

        class FakeBuilder:
            def __init__(self, with_pip=True):
                pass

            def create(self, target):
                recorder['venv'].append(Path(target))
                Path(target).mkdir(parents=True, exist_ok=True)

        def fake_run(*args, **kwargs):
            recorder['run'].append(args)

        def fake_subprocess_run(*args, **kwargs):
            recorder['subprocess'].append(args)

        with patch.object(sys, 'platform', 'win32'), \
                patch.object(sys, 'version_info', (3, 11, 0, 'final', 0)), \
                patch.object(setup_module.platform, 'machine', lambda: 'AMD64'), \
                patch.object(setup_module.shutil, 'which', lambda name: 'fake-' + name), \
                patch.object(setup_module.venv, 'EnvBuilder', FakeBuilder), \
                patch.object(setup_module, 'run', fake_run), \
                patch.object(setup_module.subprocess, 'run', fake_subprocess_run), \
                patch.object(setup_module, 'lock_stream', lock_stream or (lambda stream: None)), \
                contextlib.redirect_stdout(io.StringIO()):
            setup_module.setup(Path(home), Path(legacy).resolve() if legacy else None)
        return recorder

    def test_default_home_reuses_valid_old_data_without_writing_old_config(self):
        data = self.make_old()
        (data / 'marker.txt').write_text('keep-me', encoding='utf-8')
        before = self.old_config_bytes()
        with contextlib.ExitStack() as stack:
            self.assertEqual(setup_module.discover_old_data(self.default_home, stack), data.resolve())
        self.assertEqual(self.old_config_bytes(), before)
        self.assertEqual((data / 'marker.txt').read_text(encoding='utf-8'), 'keep-me')
        self.assertTrue(data.is_dir())

    def test_custom_data_requires_an_existing_project_store(self):
        data = self.make_old(data=self.base / 'adopted')
        with contextlib.ExitStack() as stack:
            with self.assertRaisesRegex(ValueError, 'projects directory'):
                setup_module.discover_old_data(self.default_home, stack)
        (data / 'projects').mkdir()
        with contextlib.ExitStack() as stack:
            self.assertEqual(setup_module.discover_old_data(self.default_home, stack), data.resolve())

    def test_no_old_sibling_returns_none_for_fresh_default_home(self):
        with contextlib.ExitStack() as stack:
            self.assertIsNone(setup_module.discover_old_data(self.default_home, stack))

    def test_custom_home_never_auto_adopts(self):
        self.make_old()
        custom = self.base / 'CustomHome'
        with contextlib.ExitStack() as stack:
            self.assertIsNone(setup_module.discover_old_data(custom, stack))

    def test_old_lock_is_held_on_the_stack_until_exit(self):
        self.make_old()
        held = []

        def fake_lock(stream):
            held.append(stream)

        with patch.object(setup_module, 'lock_stream', fake_lock):
            with contextlib.ExitStack() as stack:
                setup_module.discover_old_data(self.default_home, stack)
                self.assertEqual(len(held), 1)
                self.assertFalse(held[0].closed)
            self.assertTrue(held[0].closed)

    def test_old_setup_lock_contention_fails_closed(self):
        self.make_old()
        before = self.old_config_bytes()

        def busy(stream):
            raise OSError('locked')

        with patch.object(setup_module, 'lock_stream', busy), \
                self.assertRaisesRegex(ValueError, 'Another setup is already running'):
            with contextlib.ExitStack() as stack:
                setup_module.discover_old_data(self.default_home, stack)
        self.assertEqual(self.old_config_bytes(), before)

    def test_missing_old_config_fails_closed(self):
        self.old_home.mkdir(parents=True)
        with contextlib.ExitStack() as stack:
            with self.assertRaisesRegex(ValueError, 'no installation\\.json'):
                setup_module.discover_old_data(self.default_home, stack)
        self.assertFalse((self.old_home / 'installation.json').exists())

    def test_invalid_old_configs_fail_closed(self):
        file_data = self.base / 'a-file'
        file_data.write_text('not a directory', encoding='utf-8')
        cases = [
            ('not json', '{nope'),
            ('not a dict', '[]'),
            ('missing data', '{}'),
            ('null data', json.dumps({'data': None})),
            ('numeric data', json.dumps({'data': 123})),
            ('blank data', json.dumps({'data': '  '})),
            ('relative data', json.dumps({'data': 'relative/data'})),
            ('missing data dir', json.dumps({'data': str(self.base / 'nope')})),
            ('data is a file', json.dumps({'data': str(file_data)})),
        ]
        for name, raw in cases:
            with self.subTest(name=name):
                shutil.rmtree(self.old_home, ignore_errors=True)
                self.make_old(raw=raw, create_data=False)
                before = self.old_config_bytes()
                with contextlib.ExitStack() as stack:
                    with self.assertRaises(ValueError):
                        setup_module.discover_old_data(self.default_home, stack)
                self.assertEqual(self.old_config_bytes(), before)

    def test_first_setup_default_home_reuses_old_data_in_place(self):
        data = self.make_old()
        (data / 'projects').mkdir(exist_ok=True)
        (data / 'marker.txt').write_text('keep-me', encoding='utf-8')
        before = self.old_config_bytes()
        recorder = self.run_setup(self.default_home)
        config = json.loads((self.default_home / 'installation.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(config['data']), data.resolve())
        self.assertTrue(config['active'])
        self.assertEqual(self.old_config_bytes(), before)
        self.assertEqual((data / 'marker.txt').read_text(encoding='utf-8'), 'keep-me')
        self.assertFalse((self.default_home / 'data').exists())
        self.assertEqual(len(recorder['venv']), 1)

    def test_first_setup_custom_home_does_not_auto_adopt(self):
        data = self.make_old()
        before = self.old_config_bytes()
        custom = self.base / 'CustomHome'
        self.run_setup(custom)
        config = json.loads((custom / 'installation.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(config['data']), (custom / 'data').resolve())
        self.assertNotEqual(Path(config['data']), data.resolve())
        self.assertEqual(self.old_config_bytes(), before)

    def test_first_setup_invalid_old_data_fails_closed_without_install(self):
        self.make_old(config={'active': '1.2.7-old', 'data': str(self.base / 'missing-data')}, create_data=False)
        before = self.old_config_bytes()
        recorder = {}
        with self.assertRaisesRegex(ValueError, 'does not exist'):
            self.run_setup(self.default_home, recorder=recorder)
        self.assertFalse((self.default_home / 'installation.json').exists())
        self.assertEqual(recorder.get('venv', []), [])
        self.assertEqual(recorder.get('run', []), [])
        self.assertEqual(self.old_config_bytes(), before)

    def test_explicit_adopt_data_takes_precedence_over_old_sibling(self):
        old_data = self.make_old()
        before = self.old_config_bytes()
        adopted = self.base / 'adopted'
        (adopted / 'projects').mkdir(parents=True)
        self.run_setup(self.default_home, legacy=adopted)
        config = json.loads((self.default_home / 'installation.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(config['data']), adopted.resolve())
        self.assertNotEqual(Path(config['data']), old_data.resolve())
        self.assertEqual(self.old_config_bytes(), before)

    def test_explicit_adopt_data_bypasses_invalid_old_sibling(self):
        self.make_old(raw='{invalid', create_data=False)
        before = self.old_config_bytes()
        adopted = self.base / 'adopted'
        (adopted / 'projects').mkdir(parents=True)
        self.run_setup(self.default_home, legacy=adopted)
        config = json.loads((self.default_home / 'installation.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(config['data']), adopted.resolve())
        self.assertEqual(self.old_config_bytes(), before)

    def test_existing_new_installation_ignores_stale_old_sibling(self):
        self.make_old(raw='{invalid', create_data=False)
        before = self.old_config_bytes()
        existing_data = self.base / 'existing-data'
        existing_data.mkdir()
        self.default_home.mkdir(parents=True)
        (self.default_home / 'installation.json').write_text(
            json.dumps({'active': 'existing-release', 'previous': None, 'data': str(existing_data)}),
            encoding='utf-8')
        self.run_setup(self.default_home)
        config = json.loads((self.default_home / 'installation.json').read_text(encoding='utf-8'))
        self.assertEqual(Path(config['data']), existing_data.resolve())
        self.assertEqual(self.old_config_bytes(), before)

    def test_active_lock_in_adopted_data_blocks_new_config(self):
        data = self.make_old()
        active = data / 'projects' / 'demo' / 'runs' / 'active.lock'
        active.parent.mkdir(parents=True)
        active.touch()
        before = self.old_config_bytes()

        def fake_lock(stream):
            if str(stream.name).endswith('active.lock'):
                raise OSError('locked')

        with self.assertRaisesRegex(ValueError, 'active work'):
            self.run_setup(self.default_home, lock_stream=fake_lock)
        self.assertFalse((self.default_home / 'installation.json').exists())
        self.assertEqual(self.old_config_bytes(), before)

    def test_rollback_uses_only_the_new_home(self):
        data = self.make_old(config={'active': '1.2.7-old', 'previous': 'old-release', 'data': str(self.old_data)})
        ready = self.old_home / 'versions' / 'old-release' / '.ready'
        ready.parent.mkdir(parents=True)
        ready.touch()
        before = self.old_config_bytes()
        self.assertTrue(data.is_dir())
        self.default_home.mkdir(parents=True)
        with patch.object(sys, 'argv', ['setup.py', '--rollback']):
            with self.assertRaises((FileNotFoundError, ValueError)):
                setup_module.main()
        self.assertFalse((self.default_home / 'installation.json').exists())
        self.assertEqual(self.old_config_bytes(), before)


if __name__ == '__main__':
    unittest.main()
