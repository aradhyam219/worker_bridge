"""Phase 1 verification-correctness regressions: trusted Python test runner."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from worker_bridge import python_checks
from worker_bridge.fixture import git, verify_command
from worker_bridge.project import candidate as project_candidate
from worker_bridge.verification import Verification, read_only_report

PY = sys.executable
try:
    import pytest  # noqa: F401
    HAVE_PYTEST = True
except ImportError:
    HAVE_PYTEST = False


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProjectCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'candidate'
        self.root.mkdir()

    def write(self, relative, contents=''):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        # `unittest discover -s tests -t .` requires an importable start dir.
        if path.parent.name == 'tests' and path.name != '__init__.py':
            init = path.parent / '__init__.py'
            if not init.exists():
                init.write_text('', encoding='utf-8')
        return path

    async def check(self, argv, timeout=30):
        return await verify_command(self.root, argv, timeout=timeout)


class ModuleImportTests(unittest.TestCase):
    def test_bridge_modules_import(self):
        import worker_bridge.integration  # noqa: F401
        import worker_bridge.isolation  # noqa: F401
        import worker_bridge.server  # noqa: F401

    def test_default_image_tag_and_freshness_label(self):
        import worker_bridge.isolation as isolation
        self.assertEqual(isolation.IMAGE, 'worker-bridge-isolated:2.4.5-verifier1')
        dockerfile = (Path(isolation.ASSETS) / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('LABEL worker-bridge-verifier="3"', dockerfile)
        self.assertNotIn('pip install', dockerfile)  # no pytest in the default image


class ClassifyAndRootsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def write(self, relative, contents='VALUE = 1\n'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        return path

    def test_classify_common_forms(self):
        self.assertEqual(python_checks.classify([PY, '-B', '-m', 'unittest', '-v', 'tests.test_x'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['python3', '-m', 'unittest', 'discover', '-s', 'tests'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['python3.11', '-m', 'pytest', '-q'])['kind'], 'pytest')
        self.assertEqual(python_checks.classify(['python3.11.exe', '-m', 'unittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify([PY, '-W', 'ignore', '-m', 'unittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['pytest', '-q', 'tests'])['kind'], 'pytest')
        self.assertIsNone(python_checks.classify([PY, '-c', 'print("Ran 1 test")']))
        self.assertIsNone(python_checks.classify([PY, '-c', '-m unittest']))
        self.assertIsNone(python_checks.classify([PY, '-B', 'verify.py', '-m', 'unittest']))
        self.assertIsNone(python_checks.classify([PY, '-m', 'other_tool']))

    def test_classify_cluster_and_attached_forms(self):
        cases = [
            ([PY, '-Bm', 'unittest', '-v'], 'unittest', ['-v']),
            ([PY, '-munittest', 'discover'], 'unittest', ['discover']),
            ([PY, '-Bmunittest', 'discover'], 'unittest', ['discover']),
            ([PY, '-Bmpytest', '-q'], 'pytest', ['-q']),
            ([PY, '-B', '-m', 'unittest'], 'unittest', []),
            ([PY, '-W', 'ignore', '-m', 'unittest'], 'unittest', []),
            ([PY, '-Wignore', '-m', 'unittest'], 'unittest', []),
            ([PY, '-BW', 'ignore', '-m', 'unittest'], 'unittest', []),
            ([PY, '-BWignore', '-m', 'unittest'], 'unittest', []),
            ([PY, '-X', 'dev', '-m', 'unittest'], 'unittest', []),
            ([PY, '-Xdev', '-Bg', '-m', 'unittest'], None, None),
            ([PY, '-BXdev', '-munittest'], 'unittest', []),
            ([PY, '-Xm', '-m', 'unittest'], 'unittest', []),
            ([PY, '--check-hash-based-pycs', 'always', '-m', 'unittest'], 'unittest', []),
            ([PY, '--check-hash-based-pycs=always', '-m', 'unittest'], 'unittest', []),
        ]
        for argv, kind, args in cases:
            with self.subTest(argv=argv):
                info = python_checks.classify(argv)
                if kind is None:
                    self.assertIsNone(info, argv)
                else:
                    self.assertEqual(info, {'kind': kind, 'args': args}, argv)

    def test_classify_skips_operands_and_preserves_scripts(self):
        # -W/-X/-c operands and script parameters are never re-read as -m.
        self.assertIsNone(python_checks.classify([PY, '-W', '-m', 'unittest']))
        self.assertIsNone(python_checks.classify([PY, '-X', '-m', 'unittest']))
        self.assertIsNone(python_checks.classify([PY, '-Bc', '-m unittest']))
        self.assertIsNone(python_checks.classify([PY, '-c-m unittest']))
        self.assertIsNone(python_checks.classify([PY, '-B', 'verify.py', '-m', 'unittest']))
        self.assertIsNone(python_checks.classify([PY, '-Bmother_tool']))
        self.assertIsNone(python_checks.classify([PY, '-Z', '-m', 'unittest']))
        # unittest.main is a different entry point, not the -m unittest runner.
        self.assertIsNone(python_checks.classify([PY, '-m', 'unittest.main']))
        self.assertIsNone(python_checks.classify([PY, '-munittest.main']))

    def test_classify_py_launcher_and_interpreter_command(self):
        self.assertEqual(python_checks.classify(['py', '-3.11', '-m', 'unittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['py', '-3.11', '-Bm', 'unittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['py.exe', '-V:3.11', '-munittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(['py', '-3.11-64', '-m', 'pytest'])['kind'], 'pytest')
        self.assertEqual(python_checks.classify(['py', '-V:Company/Tag', '-m', 'unittest'])['kind'], 'unittest')
        self.assertIsNone(python_checks.classify(['py', '-3.11', '-c', '-m unittest']))
        self.assertIsNone(python_checks.classify(['py', '-3.11', 'verify.py', '-m', 'unittest']))
        command = python_checks.interpreter_command(['py', '-3.11', '-Bm', 'unittest'])
        self.assertEqual(command[1:], ['-3.11'])
        self.assertTrue(Path(command[0]).stem.casefold() in ('py', 'pyw'), command)
        planned = python_checks.plan(self.root, ['py', '-3.11', '-Bm', 'unittest'])
        self.assertEqual(planned['kind'], 'unittest')
        self.assertEqual(planned['interpreter'][1:], ['-3.11'])
        # resolve_interpreter stays a plain executable path; the selector is
        # already bound into the fingerprint through the recorded argv.
        self.assertEqual(Path(python_checks.resolve_interpreter(
            ['py', '-3.11', '-m', 'unittest'])).stem.casefold(), 'py')
        self.assertEqual(Path(python_checks.resolve_interpreter([PY, '-m', 'unittest'])), Path(PY))
        config = python_checks.verifier_config(self.root, [['py', '-V:Company/Tag', '-m', 'unittest']])
        self.assertEqual(config['commands'][0]['argv'], ['py', '-V:Company/Tag', '-m', 'unittest'])
        self.assertEqual(python_checks.interpreter_command(
            ['py', '-V:Company/Tag', '-m', 'unittest'])[1:], ['-V:Company/Tag'])

    def test_classify_dotted_pytest_and_program_names(self):
        # Path.stem('py.test') == 'py': dotted pytest must not become the
        # py launcher, and only a trailing .exe is stripped.
        for argv0 in ('py.test', 'py.test.exe', 'pytest', 'pytest.exe', 'Py.Test.Exe',
                      '/usr/local/bin/py.test', r'C:\venv\Scripts\pytest.exe'):
            with self.subTest(argv0=argv0):
                self.assertEqual(python_checks.classify([argv0, '-q', 'tests']),
                                 {'kind': 'pytest', 'args': ['-q', 'tests']})
        self.assertEqual(python_checks.classify(
            ['python3.13t.exe', '-m', 'unittest'])['kind'], 'unittest')
        self.assertEqual(python_checks.classify(
            ['python3.13t', '-m', 'pytest'])['kind'], 'pytest')
        self.assertEqual(python_checks.classify(
            ['pyw.exe', '-3.11', '-m', 'unittest'])['kind'], 'unittest')
        # Scripts named by stem alone are neither launchers nor launchers' interpreters.
        for argv0 in ('py.py', 'python.py', 'pytest.py', 'py.test.py'):
            with self.subTest(argv0=argv0):
                self.assertIsNone(python_checks.classify([argv0, '-m', 'unittest']))

    def test_pytest_interpreter_uses_only_verified_venv_sibling(self):
        venv = self.root / 'venv'
        scripts = venv / 'Scripts'
        scripts.mkdir(parents=True)
        pytest_exe = scripts / 'pytest.exe'
        python_exe = scripts / 'python.exe'
        pytest_exe.write_bytes(b'MZnot-a-script')
        python_exe.write_bytes(b'MZpython')
        # No venv marker: a merely adjacent python.exe is not trusted.
        self.assertEqual(python_checks.interpreter_command([str(pytest_exe), '-q']),
                         [sys.executable])
        (venv / 'pyvenv.cfg').write_text('home = x\n', encoding='utf-8')
        self.assertEqual(python_checks.interpreter_command([str(pytest_exe), '-q']),
                         [str(python_exe)])
        self.assertEqual(python_checks.resolve_interpreter([str(pytest_exe), '-q']),
                         str(python_exe))
        other = self.root / 'other'
        other.mkdir()
        other_pytest = other / 'pytest.exe'
        other_pytest.write_bytes(b'MZ')
        (other / 'python.exe').write_bytes(b'MZ')
        self.assertEqual(python_checks.resolve_interpreter([str(other_pytest)]),
                         sys.executable)
        # resolve_interpreter agrees with the sole resolver in interpreter_command.
        for argv in (['py.test', '-q'], ['py', '-3.11', '-m', 'unittest'], [PY, '-m', 'unittest']):
            with self.subTest(argv=argv):
                self.assertEqual(python_checks.resolve_interpreter(argv),
                                 python_checks.interpreter_command(argv)[0])

    def test_script_verifier_config_does_not_scan_roots(self):
        self.write('src/dup/__init__.py')
        self.write('dup/__init__.py')  # ambiguous for test roots, irrelevant for scripts
        config = python_checks.verifier_config(self.root, [[PY, 'verify.py']])
        self.assertIsNone(config['roots_error'])
        self.assertEqual(config['import_roots'], [])

    def test_src_flat_and_namespace_roots(self):
        self.write('src/mypkg/__init__.py')
        self.write('src/mypkg/core.py')
        self.write('tests/test_core.py', 'import unittest\n')
        roots = python_checks.detect_import_roots(self.root)
        self.assertIn((self.root / 'src').resolve(), roots)
        self.assertEqual(python_checks.candidate_top_names(roots).keys() >= {'mypkg'}, True)

    def test_prepare_paths_drops_editable_finder_and_inherited_entries(self):
        class FakeEditableFinder:
            def find_spec(self, *args, **kwargs):
                return None
        fake = FakeEditableFinder()
        old_path, old_meta = list(sys.path), list(sys.meta_path)
        try:
            sys.meta_path.insert(0, fake)
            sys.path.insert(0, '/nonexistent-original-checkout')
            python_checks._prepare_paths(
                {'cwd': str(self.root), 'import_roots': [str(self.root)]})
            self.assertNotIn(fake, sys.meta_path)
            self.assertEqual(sys.path[0], str(self.root.resolve()))
            self.assertNotIn('/nonexistent-original-checkout', sys.path)
        finally:
            sys.path[:] = old_path
            sys.meta_path[:] = old_meta

    def test_origin_check_flags_module_outside_candidate(self):
        import types
        outside = Path(self.directory.name) / 'original' / 'mypkg.py'
        outside.parent.mkdir()
        outside.write_text('', encoding='utf-8')
        candidate_root = Path(self.directory.name) / 'candidate'
        candidate_root.mkdir()
        module = types.ModuleType('mypkg')
        module.__file__ = str(outside)
        sys.modules['mypkg'] = module
        try:
            origins, violations = python_checks._origin_check(
                {'cwd': str(candidate_root), 'import_roots': [str(candidate_root)],
                 'top_names': ['mypkg']}, {})
        finally:
            del sys.modules['mypkg']
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['location'], str(outside.resolve()))

    def test_ambiguous_roots_require_explicit_config(self):
        self.write('src/dup/__init__.py')
        self.write('dup/__init__.py')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            python_checks.detect_import_roots(self.root)
        self.write('pyproject.toml',
                   '[tool.worker_bridge]\npython_import_roots = ["src"]\n')
        roots = python_checks.detect_import_roots(self.root)
        self.assertEqual(roots, [(self.root / 'src').resolve()])


class NativeRunnerTests(ProjectCase):
    def flat_project(self, value=1, expected=1):
        self.write('mypkg/__init__.py', f'VALUE = {value}\n')
        self.write('tests/__init__.py', '')
        self.write('tests/test_mypkg.py',
                   'import unittest\nfrom mypkg import VALUE\n\n'
                   f'class T(unittest.TestCase):\n    def test_value(self): self.assertEqual(VALUE, {expected})\n')

    async def test_flat_unittest_passes_with_candidate_origin(self):
        self.flat_project()
        result = await self.check([PY, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['counts']['run'], 1)
        origins = result['check']['origins']
        self.assertIn('mypkg', origins)
        for location in origins['mypkg']:
            self.assertTrue(Path(location).resolve().is_relative_to(self.root.resolve()), location)

    async def test_src_unittest_named_module(self):
        self.write('src/mypkg/__init__.py', 'VALUE = 3\n')
        self.write('test_named.py',
                   'import unittest\nfrom mypkg import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 3)\n')
        result = await self.check([PY, '-m', 'unittest', '-v', 'test_named'])
        self.assertTrue(result['passed'], result)
        self.assertIn(str((self.root / 'src' / 'mypkg').resolve()),
                      [str(Path(p).resolve()) for p in result['check']['origins']['mypkg']])

    async def test_editable_shadow_origins_candidate_and_fails(self):
        # An "original" checkout that would pass, shadowed via PYTHONPATH,
        # must not be inherited: the candidate value (2) is what runs.
        original = Path(self.directory.name) / 'original'
        (original / 'mypkg').mkdir(parents=True)
        (original / 'mypkg' / '__init__.py').write_text('VALUE = 1\n', encoding='utf-8')
        self.write('src/mypkg/__init__.py', 'VALUE = 2\n')
        self.write('tests/test_mypkg.py',
                   'import unittest\nfrom mypkg import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 1)\n')
        with patch.dict(os.environ, {'PYTHONPATH': str(original)}):
            result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertFalse(result['passed'], result)
        for location in result['check']['origins']['mypkg']:
            self.assertTrue(Path(location).resolve().is_relative_to(self.root.resolve()), location)

    async def test_empty_discovery_fails(self):
        self.write('tests/.keep', '')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['check']['counts']['run'], 0)

    async def test_all_skipped_fails(self):
        self.write('tests/test_skip.py',
                   'import unittest\n'
                   'class T(unittest.TestCase):\n'
                   '    @unittest.skip("no")\n'
                   '    def test_v(self): pass\n')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['check']['counts']['skipped'], 1)

    async def test_failing_test_fails(self):
        self.flat_project(value=1, expected=99)
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertFalse(result['passed'], result)

    async def test_forged_stdout_and_early_exit_cannot_pass(self):
        self.write('tests/test_forge.py',
                   'import os, unittest\n'
                   'class T(unittest.TestCase):\n'
                   '    def test_v(self):\n'
                   '        print("Ran 1 test in 0.001s\\n\\nOK")\n'
                   '        os._exit(0)\n')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertFalse(result['passed'], result)
        self.assertNotIn('nonce', result['check'])

    async def test_namespace_package_origin(self):
        self.write('src/nspkg/sub/__init__.py', 'VALUE = 7\n')
        self.write('tests/test_ns.py',
                   'import unittest\nfrom nspkg.sub import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 7)\n')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertTrue(result['passed'], result)
        for location in result['check']['origins']['nspkg']:
            self.assertTrue(Path(location).resolve().is_relative_to(self.root.resolve()), location)

    async def test_explicit_multi_package_config(self):
        self.write('libs/a/src/pkga/__init__.py', 'VALUE = 1\n')
        self.write('libs/b/src/pkgb/__init__.py', 'VALUE = 2\n')
        self.write('pyproject.toml',
                   '[tool.worker_bridge]\npython_import_roots = ["libs/a/src", "libs/b/src"]\n')
        self.write('tests/test_multi.py',
                   'import unittest\nfrom pkga import VALUE as A\nfrom pkgb import VALUE as B\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual((A, B), (1, 2))\n')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['verifier']['import_roots'], ['libs/a/src', 'libs/b/src'])
        for top in ('pkga', 'pkgb'):
            for location in result['check']['origins'][top]:
                self.assertTrue(Path(location).resolve().is_relative_to(self.root.resolve()), location)

    async def test_standalone_script_semantics_preserved(self):
        self.write('verify.py', 'assert 1 + 1 == 2\nprint("Ran 0 tests OK")\n')
        result = await self.check([PY, '-B', 'verify.py'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['kind'], 'script')
        result = await self.check([PY, '-c', 'raise SystemExit(3)'])
        self.assertEqual(result['exit_code'], 3)
        self.assertFalse(result['passed'])

    async def test_cluster_and_attached_unittest_forms_use_trusted_runner(self):
        self.flat_project()
        forms = ([PY, '-Bm', 'unittest'], [PY, '-munittest'], [PY, '-Bmunittest'])
        for form in forms:
            result = await self.check([*form, 'discover', '-s', 'tests', '-t', '.'])
            self.assertTrue(result['passed'], (form, result))
            self.assertEqual(result['check']['kind'], 'unittest')
            self.assertEqual(result['check']['counts']['run'], 1)
            empty = await self.check([*form, 'discover', '-s', 'tests', '-t', '.',
                                      '-p', 'test_nope*.py'])
            self.assertFalse(empty['passed'], (form, empty))
            self.assertEqual(empty['check']['counts']['run'], 0)
        self.write('tests/test_skiponly.py',
                   'import unittest\nclass T(unittest.TestCase):\n'
                   '    @unittest.skip("no")\n    def test_v(self): pass\n')
        for form in forms:
            result = await self.check([*form, 'discover', '-s', 'tests', '-t', '.',
                                       '-p', 'test_skiponly.py'])
            self.assertFalse(result['passed'], (form, result))
            self.assertEqual(result['check']['counts']['skipped'], 1)

    @unittest.skipUnless(shutil.which('py'), 'Windows py launcher not available')
    async def test_py_launcher_forms_use_trusted_runner(self):
        launcher = shutil.which('py') or 'py'
        selector = f'-{sys.version_info[0]}.{sys.version_info[1]}'
        self.flat_project()
        for form in ([launcher, selector, '-m', 'unittest'],
                     [launcher, selector, '-Bm', 'unittest'],
                     [launcher, selector, '-munittest']):
            result = await self.check([*form, 'discover', '-s', 'tests', '-t', '.'])
            self.assertTrue(result['passed'], (form, result))
            self.assertEqual(result['check']['counts']['run'], 1)
        empty = await self.check([launcher, selector, '-Bm', 'unittest', 'discover',
                                  '-s', 'tests', '-t', '.', '-p', 'test_nope*.py'])
        self.assertFalse(empty['passed'], empty)
        self.assertEqual(empty['check']['counts']['run'], 0)

    async def test_script_parameters_and_dash_c_cluster_not_reclassified(self):
        self.write('verify.py',
                   'import sys\nassert sys.argv[1:] == ["-m", "unittest"]\n'
                   'print("Ran 0 tests OK")\n')
        result = await self.check([PY, '-B', 'verify.py', '-m', 'unittest'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['kind'], 'script')
        result = await self.check([PY, '-Bc', 'pass'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['kind'], 'script')

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    async def test_pytest_passes_and_counts(self):
        self.flat_project()
        result = await self.check([PY, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['counts']['passed'], 1)
        self.assertIn('mypkg', result['check']['origins'])

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    async def test_pytest_empty_and_all_skipped_fail(self):
        self.write('tests/test_empty.py', 'VALUE = 1\n')
        result = await self.check([PY, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests'])
        self.assertFalse(result['passed'], result)
        self.write('tests/test_skip.py',
                   'import pytest\n@pytest.mark.skip(reason="no")\ndef test_v():\n    pass\n')
        result = await self.check([PY, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests/test_skip.py'])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['check']['counts']['skipped'], 1)
        self.assertEqual(result['check']['counts']['run'], 1)
        self.assertIn('skipped', result['check']['reason'])

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    async def test_dotted_pytest_executable_all_skipped_uses_trusted_runner(self):
        # The dummy py.test file would exit 0 if executed as a script; only
        # the trusted pytest runner reports this all-skipped failure.
        exe = self.write('bin/py.test', 'definitely not a test runner\n')
        if os.name != 'nt':
            exe.chmod(0o755)
        self.write('tests/test_skip.py',
                   'import pytest\n@pytest.mark.skip(reason="no")\ndef test_v():\n    pass\n')
        result = await self.check([str(exe), '-q', '-p', 'no:cacheprovider', 'tests/test_skip.py'])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['check']['kind'], 'pytest')
        self.assertEqual(result['check']['counts']['skipped'], 1)
        self.assertIn('skipped', result['check']['reason'])

    async def test_standard_discover_pattern_preserved(self):
        self.write('tests/__init__.py', '')
        self.write('tests/test_a.py',
                   'import unittest\nclass T(unittest.TestCase):\n    def test_v(self): pass\n')
        self.write('tests/test_b.py',
                   'import unittest\nclass T(unittest.TestCase):\n    def test_v(self): assert False\n')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.',
                                   '-p', 'test_a*.py'])
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['counts']['run'], 1)

    async def test_discovery_outside_candidate_refused(self):
        outside = Path(self.directory.name) / 'outside'
        (outside / 'tests').mkdir(parents=True)
        (outside / 'tests' / '__init__.py').write_text('', encoding='utf-8')
        (outside / 'tests' / 'test_out.py').write_text(
            'import unittest\nclass T(unittest.TestCase):\n    def test_v(self): pass\n', encoding='utf-8')
        result = await self.check([PY, '-m', 'unittest', 'discover', '-s', str(outside / 'tests'),
                                   '-t', str(outside)])
        self.assertFalse(result['passed'], result)
        self.assertIn('escapes', result['check']['reason'])

    async def test_log_mode_records_evidence(self):
        self.flat_project()
        log = Path(self.directory.name) / 'check.log'
        result = await verify_command(self.root, [PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
                                      timeout=30, log=log)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['output'], str(log))
        self.assertTrue(log.is_file())


class FakePytestTests(ProjectCase):
    def run_with_fake_pytest(self, report_outcome='passed', report_when='call'):
        import types
        root = self.root
        class Item:
            path = root / 'tests' / 'test_fake.py'
        class Report:
            when = report_when
            passed = report_outcome == 'passed'
            failed = report_outcome == 'failed'
            skipped = report_outcome == 'skipped'
        fake = types.ModuleType('pytest')
        def main(args, plugins=None):
            collector = plugins[0]
            collector.pytest_collection_finish(types.SimpleNamespace(items=[Item()]))
            collector.pytest_runtest_logreport(Report())
            collector.pytest_sessionfinish(None, 0 if report_outcome == 'passed' else 1)
            return 0 if report_outcome == 'passed' else 1
        fake.main = main
        previous = sys.modules.get('pytest')
        sys.modules['pytest'] = fake
        try:
            return python_checks._summarise_pytest(
                {'cwd': str(root), 'args': [], 'import_roots': [str(root)], 'top_names': []})
        finally:
            if previous is None:
                sys.modules.pop('pytest', None)
            else:
                sys.modules['pytest'] = previous

    def test_pytest_collector_counts_and_pass(self):
        passed, counts, _origins, _violations, reason = self.run_with_fake_pytest('passed')
        self.assertTrue(passed, reason)
        self.assertEqual(counts['passed'], 1)
        self.assertEqual(counts['collected'], 1)

    def test_pytest_collector_all_skipped_fails(self):
        passed, counts, _origins, _violations, reason = self.run_with_fake_pytest('skipped')
        self.assertFalse(passed)
        self.assertEqual(counts['skipped'], 1)

    def test_pytest_collector_setup_skipped_fails(self):
        # Real @pytest.mark.skip reports during setup, with no call report.
        passed, counts, _origins, _violations, reason = self.run_with_fake_pytest(
            'skipped', report_when='setup')
        self.assertFalse(passed)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['run'], 1)
        self.assertEqual(reason, 'all pytest tests were skipped')


class GuestSharingTests(ProjectCase):
    def test_guest_uses_shared_runner(self):
        guest = load_module(Path(python_checks.__file__).with_name('isolation_assets') / 'guest.py',
                            'guest_under_test')
        module = guest._load_python_checks()
        self.assertIsNotNone(module)
        self.assertEqual(module.RUNNER_VERSION, python_checks.RUNNER_VERSION)
        self.write('mypkg/__init__.py', 'VALUE = 5\n')
        self.write('tests/test_g.py',
                   'import unittest\nfrom mypkg import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 5)\n')
        argv = [PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']
        code, trailer = guest.run_python_check(module, argv, 30, cwd=self.root)
        self.assertEqual(code, 0, trailer)
        self.assertTrue(trailer['passed'], trailer)
        self.assertEqual(trailer['counts']['run'], 1)

    def test_guest_cluster_forms_and_fallback_detection(self):
        guest = load_module(Path(python_checks.__file__).with_name('isolation_assets') / 'guest.py',
                            'guest_cluster_under_test')
        module = guest._load_python_checks()
        self.assertIsNotNone(module)
        self.assertTrue(guest._looks_like_test_command([PY, '-Bm', 'unittest']))
        self.assertTrue(guest._looks_like_test_command(['py', '-3.11', '-munittest']))
        self.assertTrue(guest._looks_like_test_command(['py', '-V:Company/Tag', '-m', 'unittest']))
        self.assertTrue(guest._looks_like_test_command(
            [PY, '--check-hash-based-pycs', 'always', '-m', 'unittest']))
        self.assertFalse(guest._looks_like_test_command([PY, 'verify.py', '-m', 'unittest']))
        self.assertFalse(guest._looks_like_test_command([PY, '-Bc', '-m unittest']))
        self.assertFalse(guest._looks_like_test_command([PY, '-m', 'unittest.main']))
        self.assertTrue(guest._looks_like_test_command(['py.test', '-q']))
        self.assertTrue(guest._looks_like_test_command(['pytest.exe', '-q']))
        self.assertTrue(guest._looks_like_test_command(['python3.13t.exe', '-m', 'pytest']))
        self.assertFalse(guest._looks_like_test_command(['py.py', '-m', 'unittest']))
        self.assertFalse(guest._looks_like_test_command(['pytest.py', '-q']))
        self.write('mypkg/__init__.py', 'VALUE = 5\n')
        self.write('tests/test_g.py',
                   'import unittest\nfrom mypkg import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 5)\n')
        code, trailer = guest.run_python_check(
            module, [PY, '-Bmunittest', 'discover', '-s', 'tests', '-t', '.'], 30, cwd=self.root)
        self.assertEqual(code, 0, trailer)
        self.assertTrue(trailer['passed'], trailer)
        self.assertEqual(trailer['counts']['run'], 1)
        code, trailer = guest.run_python_check(
            module, [PY, '-Bm', 'unittest', 'discover', '-s', 'tests', '-t', '.',
                     '-p', 'test_nope*.py'], 30, cwd=self.root)
        self.assertEqual(code, 1, trailer)
        self.assertFalse(trailer['passed'], trailer)
        self.assertEqual(trailer['counts']['run'], 0)

    def test_trailer_takes_last_line_from_bounded_tail(self):
        log = Path(self.directory.name) / 'big.log'
        real = {'passed': True, 'kind': 'unittest', 'runner_version': python_checks.RUNNER_VERSION}
        log.write_text('x' * 100000 + '\nnoise\nWORKER_BRIDGE_CHECK_RESULT '
                       + json.dumps(real) + '\n', encoding='utf-8')
        trailer = python_checks.parse_trailer_file(log, limit=4096)
        self.assertEqual(trailer, real)
        self.assertTrue(python_checks.valid_trailer(trailer, 'unittest'))
        self.assertFalse(python_checks.valid_trailer({**real, 'runner_version': '1'}, 'unittest'))
        self.assertFalse(python_checks.valid_trailer(real, 'pytest'))
        log.write_text('Ran 1 test OK\n', encoding='utf-8')
        self.assertIsNone(python_checks.parse_trailer_file(log))


class BindingTests(ProjectCase):
    def git_project(self):
        self.write('app.py', 'VALUE = 1\n')
        self.write('mypkg/__init__.py', 'VALUE = 1\n')
        git(self.root, 'init', '-q')
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
            'add', '-A')
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
            'commit', '-qm', 'Fixture')
        return git(self.root, 'rev-parse', 'HEAD')

    async def test_verification_records_verifier_and_rejects_empty(self):
        self.write('mypkg/__init__.py', 'VALUE = 1\n')
        self.write('tests/test_m.py',
                   'import unittest\nfrom mypkg import VALUE\n'
                   'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 1)\n')
        results = []
        done = asyncio.Event()
        def finished(result):
            results.append(result)
            done.set()
        job = Verification(self.root, [[PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']],
                           lambda: 'fingerprint', 'fingerprint', Path(self.directory.name),
                           30, finished)
        await asyncio.wait_for(done.wait(), 30)
        self.assertTrue(results[0]['passed'], results)
        self.assertEqual(results[0]['verifier_digest'],
                         python_checks.config_digest(results[0]['verifier']))
        self.assertEqual(results[0]['checks'][0]['check']['counts']['run'], 1)

        empty_done = asyncio.Event()
        empty = Verification(self.root, [], lambda: 'x', 'x', Path(self.directory.name),
                             30, lambda result: empty_done.set())
        await asyncio.wait_for(empty_done.wait(), 30)
        self.assertFalse(empty.result['passed'])
        self.assertEqual(empty.result['status'], 'failed')

    def test_candidate_digest_binds_verifier_config(self):
        base = self.git_project()
        index = Path(self.directory.name) / 'candidate.index'
        commands = [[PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']]
        first = project_candidate(self.root, base, ['app.py'], commands, index)
        other_image = python_checks.verifier_config(self.root, commands, execution='isolated',
                                                    image='sha256:' + 'a' * 64)
        second = project_candidate(self.root, base, ['app.py'], commands, index, verifier=other_image)
        self.assertNotEqual(first[1], second[1])
        changed_roots = python_checks.verifier_config(self.root, commands)
        changed_roots = {**changed_roots, 'import_roots': ['src']}
        third = project_candidate(self.root, base, ['app.py'], commands, index, verifier=changed_roots)
        self.assertNotEqual(first[1], third[1])

    def test_verifier_config_changes_with_explicit_roots(self):
        self.write('src/mypkg/__init__.py')
        before = python_checks.verifier_config(self.root, [[PY, '-m', 'unittest']])
        self.write('pyproject.toml', '[tool.worker_bridge]\npython_import_roots = ["src"]\n')
        after = python_checks.verifier_config(self.root, [[PY, '-m', 'unittest']])
        self.assertNotEqual(python_checks.config_digest(before), python_checks.config_digest(after))
        self.assertTrue(after['explicit_roots'])


class IntegrityOnlyTests(ProjectCase):
    async def run_job(self, commands, fingerprint=lambda: 'x', expected='x', integrity_only=False):
        done = asyncio.Event()
        job = Verification(self.root, commands, fingerprint, expected, Path(self.directory.name),
                           30, lambda result: done.set(), integrity_only=integrity_only)
        await asyncio.wait_for(done.wait(), 30)
        return job.result

    def test_read_only_report_distinction(self):
        self.assertTrue(read_only_report([], [], b''))
        self.assertTrue(read_only_report(None, None, ''))
        self.assertFalse(read_only_report(['app.py'], [], b''))  # edit with no tests
        self.assertFalse(read_only_report([], [[PY, '-B', 'verify.py']], b''))
        self.assertFalse(read_only_report([], [], b'patch'))

    async def test_integrity_only_empty_passes_labelled_without_checks(self):
        result = await self.run_job([], integrity_only=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['fingerprint'], 'x')
        self.assertEqual(result['checks'], [])
        self.assertTrue(result['integrity_only'])
        self.assertEqual(result['kind'], 'integrity_only')
        self.assertEqual(result['label'], 'integrity-only')

    async def test_generic_empty_still_fails(self):
        result = await self.run_job([])
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result.get('integrity_only'))

    async def test_integrity_only_changed_fingerprint_fails(self):
        calls = []
        def fingerprint():
            calls.append(1)
            return 'x' if len(calls) == 1 else 'y'
        result = await self.run_job([], fingerprint=fingerprint, integrity_only=True)
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['checks'], [])

    async def test_integrity_only_does_not_rescue_commands(self):
        # A supplied check still decides: failing command and empty test
        # discovery fail even if integrity_only was requested.
        result = await self.run_job([[PY, '-c', 'raise SystemExit(1)']], integrity_only=True)
        self.assertFalse(result['passed'], result)
        self.assertFalse(result.get('integrity_only'))
        self.write('tests/.keep', '')
        result = await self.run_job(
            [[PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']], integrity_only=True)
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['checks'][0]['check']['counts']['run'], 0)


class AbandonedVerifyVolumeTests(unittest.TestCase):
    def setUp(self):
        import worker_bridge.isolation as isolation
        self.isolation = isolation
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.owner = 'a' * 32

    def volume_name(self, number=1):
        return f'worker-bridge-verify-{number:032x}'

    def labels(self, volume, owner=None):
        return {self.isolation.VERIFY_LABEL_OWNER: self.owner if owner is None else owner,
                self.isolation.VERIFY_LABEL_KIND: self.isolation.VERIFY_VOLUME_KIND,
                self.isolation.VERIFY_LABEL_ID: self.isolation._verify_volume_id(volume)}

    def dead_marker(self, volume):
        marker = self.isolation._VerifyMarker.create(self.root, self.owner, volume)
        marker.finish(remove_file=False)
        return self.root / self.isolation.VERIFY_MARKER_DIRNAME / volume

    def cleanup(self, fake, excluded=()):
        with patch.object(self.isolation, 'docker', fake):
            return self.isolation._cleanup_abandoned_verify_volumes_sync(
                self.root, self.owner, excluded)

    def make_fake(self, labels=None, users='', inspect_error=None, rm_error=None):
        calls = []

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('volume', 'inspect'):
                if inspect_error is not None:
                    raise inspect_error
                found = labels(args[2]) if callable(labels) else labels
                return json.dumps([{'Name': args[2], 'Labels': found}])
            if args[:2] == ('volume', 'rm'):
                if rm_error is not None:
                    raise rm_error
                return ''
            if args[:2] == ('ps', '-a'):
                volume = args[args.index('--filter') + 1].removeprefix('volume=')
                return users(volume) if callable(users) else users
            raise AssertionError(args)

        return fake, calls

    def docker_error(self, text):
        return subprocess.CalledProcessError(1, ['docker'], stderr=text)

    def test_proven_abandoned_volume_removed_and_marker_cleared(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)
        fake, calls = self.make_fake(labels=lambda name: self.labels(name))
        self.assertEqual(self.cleanup(fake), 1)
        self.assertIn(('volume', 'rm', volume), calls)
        self.assertFalse(path.exists())

    def test_later_worker_can_reclaim_only_dead_scratch_in_its_project(self):
        runs = self.root / 'runs'
        old, new = [self.isolation.IsolatedWorkspace(runs / (name * 32)) for name in 'ab']
        self.assertNotEqual(old.volume, new.volume)
        marker = self.isolation._VerifyMarker.create(old.registry, old.identity, self.volume_name())
        fake, calls = self.make_fake(labels=lambda name: self.labels(name, old.identity))
        with patch.object(self.isolation, 'docker', fake):
            asyncio.run(new._cleanup_abandoned_verify_volumes())
            self.assertFalse(calls)
            marker.finish(remove_file=False)
            asyncio.run(new._cleanup_abandoned_verify_volumes())
        self.assertIn(('volume', 'rm', self.volume_name()), calls)

    def test_active_container_blocks_removal(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)
        fake, calls = self.make_fake(labels=lambda name: self.labels(name),
                                     users=lambda name: f'{name}-run\n')
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    def test_locked_marker_owner_alive_blocks_removal(self):
        volume = self.volume_name()
        live = self.isolation._VerifyMarker.create(self.root, self.owner, volume)
        try:
            fake, calls = self.make_fake(labels=lambda name: self.labels(name))
            self.assertEqual(self.cleanup(fake), 0)
            self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))
        finally:
            live.finish(remove_file=False)

    def test_marker_lock_held_by_other_process_blocks_then_reclaims(self):
        # The same-process test above cannot prove the lock is visible
        # across processes, so hold the real marker in a child Python
        # process: recovery must preserve it while busy and reclaim it
        # only after the child releases the lock in an orderly finish.
        import time
        from contextlib import suppress
        from textwrap import dedent

        volume = self.volume_name()
        marker_dir = self.root / self.isolation.VERIFY_MARKER_DIRNAME
        marker_path = marker_dir / volume
        marker_dir.mkdir()
        unrelated = self.root / 'unrelated.txt'
        unrelated.write_bytes(b'unrelated host file\n')
        persistent = marker_dir / f'worker-bridge-{self.owner}-workspace'
        persistent.write_bytes(b'persistent workspace marker\n')
        fake, calls = self.make_fake(labels=lambda name: self.labels(name))
        ready = self.root / 'ready'
        script = dedent('''
            import sys
            from pathlib import Path
            from worker_bridge.isolation import _VerifyMarker
            registry, owner, volume, ready = sys.argv[1:5]
            marker = _VerifyMarker.create(registry, owner, volume)
            try:
                Path(ready).write_text('ready', encoding='utf-8')
                sys.stdin.readline()
            finally:
                marker.finish(remove_file=False)
            ''')
        # cwd puts this checkout first for `-c`, so the child imports
        # the repo's worker_bridge rather than an installed copy.
        repo = Path(__file__).resolve().parents[1]
        child = subprocess.Popen(
            [PY, '-B', '-c', script, str(self.root), self.owner, volume,
             str(ready)],
            cwd=str(repo), stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 15
            while not ready.exists():
                if child.poll() is not None:
                    raise AssertionError(
                        f'child exited rc={child.returncode} before ready')
                if time.monotonic() >= deadline:
                    raise AssertionError('timed out waiting for child ready')
                time.sleep(0.02)

            # Busy: the other process still holds the marker lock, so
            # recovery preserves the marker and makes no Docker call.
            self.assertEqual(self.cleanup(fake), 0)
            self.assertFalse(calls, calls)
            self.assertTrue(marker_path.is_file())
            self.assertEqual(unrelated.read_bytes(), b'unrelated host file\n')
            self.assertEqual(persistent.read_bytes(),
                             b'persistent workspace marker\n')

            # Orderly release through stdin: the child finishes (keeping
            # the marker file) and exits, making it reclaimable.
            child.stdin.write(b'go\n')
            child.stdin.flush()
            self.assertEqual(child.wait(timeout=10), 0)
            self.assertEqual(
                marker_path.read_text(encoding='utf-8'),
                f'owner={self.owner}\nvolume={volume}\n'
                f'container={volume}-run\n')
            self.assertEqual(self.cleanup(fake), 1)
            self.assertIn(('volume', 'rm', volume), calls)
            self.assertFalse(marker_path.exists())
            self.assertEqual(unrelated.read_bytes(), b'unrelated host file\n')
            self.assertEqual(persistent.read_bytes(),
                             b'persistent workspace marker\n')
        finally:
            # Closing stdin gives EOF (an orderly release if the child is
            # still waiting); then bounded wait/terminate/kill directly
            # on the process so it can never be left behind.
            with suppress(Exception):
                if child.stdin is not None:
                    child.stdin.close()
            if child.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=2)
            if child.poll() is None:
                child.terminate()
                with suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=2)
            if child.poll() is None:
                child.kill()
                with suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=2)

    def test_foreign_or_unlabelled_volume_never_removed(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)
        fake, calls = self.make_fake(labels=lambda name: self.labels(name, owner='b' * 32),
                                     users='')
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('ps', '-a') for call in calls))

    def test_docker_uncertainty_fails_closed(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)
        fake, _calls = self.make_fake(inspect_error=self.docker_error(b'daemon hiccup'))
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())

    def test_missing_volume_clears_marker_without_rm(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)
        fake, calls = self.make_fake(inspect_error=self.docker_error(b'no such volume'))
        self.assertEqual(self.cleanup(fake), 1)
        self.assertFalse(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    def test_no_marker_means_no_docker_call(self):
        def fake(*args, timeout=60):
            raise AssertionError(args)
        self.assertEqual(self.cleanup(fake), 0)

    def test_persistent_volume_names_are_excluded(self):
        persistent = f'worker-bridge-{self.owner}-workspace'
        self.assertFalse(self.isolation._verify_labels_ok(
            persistent, self.labels(self.volume_name()), self.owner))
        marker_dir = self.root / self.isolation.VERIFY_MARKER_DIRNAME
        marker_dir.mkdir()
        (marker_dir / persistent).write_text(
            f'owner={self.owner}\nvolume={persistent}\n', encoding='utf-8')

        def fake(*args, timeout=60):
            raise AssertionError(args)
        self.assertEqual(self.cleanup(fake, excluded=(persistent,)), 0)

    def test_extra_label_blocks_removal(self):
        volume = self.volume_name()
        path = self.dead_marker(volume)

        def labels(name):
            return {**self.labels(name), 'extra': 'label'}

        fake, calls = self.make_fake(labels=labels)
        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))

    @unittest.skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_symlinked_marker_is_never_followed(self):
        volume = self.volume_name()
        target = self.root / 'elsewhere.txt'
        target.write_text(f'owner={self.owner}\nvolume={volume}\ncontainer={volume}-run\n',
                          encoding='utf-8')
        marker_dir = self.root / self.isolation.VERIFY_MARKER_DIRNAME
        marker_dir.mkdir()
        try:
            os.symlink(target, marker_dir / volume)
        except (OSError, NotImplementedError):
            self.skipTest('cannot create symlinks here')

        def fake(*args, timeout=60):
            raise AssertionError(args)

        self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(target.exists())

    def test_total_time_bound_stops_before_removal(self):
        import time
        volume = self.volume_name()
        path = self.dead_marker(volume)
        calls = []

        def fake(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('volume', 'inspect'):
                time.sleep(0.15)
                return json.dumps([{'Name': args[2], 'Labels': self.labels(args[2])}])
            return ''

        with patch.object(self.isolation, 'VERIFY_CLEANUP_TOTAL_TIMEOUT', 0.05):
            self.assertEqual(self.cleanup(fake), 0)
        self.assertTrue(path.exists())
        self.assertFalse(any(call[:2] == ('volume', 'rm') for call in calls))
        self.assertFalse(any(call[:2] == ('ps', '-a') for call in calls))

    def test_cleanup_is_bounded_per_start(self):
        paths = [self.dead_marker(self.volume_name(number)) for number in range(1, 7)]
        fake, calls = self.make_fake(labels=lambda name: self.labels(name))
        self.assertEqual(self.cleanup(fake), self.isolation.VERIFY_CLEANUP_LIMIT)
        self.assertEqual(sum(call[:2] == ('volume', 'rm') for call in calls),
                         self.isolation.VERIFY_CLEANUP_LIMIT)
        self.assertEqual(sum(path.exists() for path in paths),
                         6 - self.isolation.VERIFY_CLEANUP_LIMIT)


class _FakeProcess:
    def __init__(self, returncode):
        self.returncode = returncode

    async def wait(self):
        return self.returncode


class IsolatedVerifyRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import worker_bridge.isolation as isolation
        self.isolation = isolation
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.workspace_dir = self.base / 'workspace'
        self.workspace_dir.mkdir()
        self.snapshot = self.base / 'snapshot'
        self.snapshot.mkdir()
        (self.snapshot / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
        self.log = self.base / 'check.log'
        self.argv = [PY, '-c', 'pass']

    def transient(self):
        return subprocess.CalledProcessError(
            1, ['docker'], stderr=b'Cannot connect to the Docker daemon at unix:///run/docker.sock. '
                                   b'Is the docker daemon running?')

    def make_workspace(self, command_effects, create_outcomes):
        workspace = self.isolation.IsolatedWorkspace(self.workspace_dir)
        workspace.prepare = AsyncMock()
        workspace.command = AsyncMock(side_effect=command_effects)
        calls = []
        outcomes = list(create_outcomes)

        def fake_docker(*args, timeout=60):
            calls.append(args)
            if args[:2] == ('volume', 'create'):
                outcome = outcomes.pop(0) if outcomes else ''
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            return ''

        async def fake_export(volume, destination):
            destination = Path(destination)
            destination.mkdir(parents=True, exist_ok=True)
            (destination / 'app.py').write_text(
                (self.snapshot / 'app.py').read_text(encoding='utf-8'), encoding='utf-8')
            return {'app.py': 0o100644}

        workspace._export = AsyncMock(side_effect=fake_export)
        return workspace, calls, fake_docker

    async def run_verify(self, workspace, fake_docker):
        with patch.object(self.isolation, 'docker', fake_docker):
            return await workspace.verify(self.snapshot, self.argv, 30, self.log)

    def create_calls(self, calls):
        return [call for call in calls if call[:2] == ('volume', 'create')]

    async def test_transient_volume_create_retried_once_same_volume(self):
        workspace, calls, fake = self.make_workspace(
            [_FakeProcess(0)], [self.transient(), ''])
        unchanged = (self.snapshot / 'app.py').read_bytes()
        result = await self.run_verify(workspace, fake)
        self.assertTrue(result['passed'], result)
        creates = self.create_calls(calls)
        self.assertEqual(len(creates), 2)
        self.assertEqual(creates[0], creates[1])
        joined = ' '.join(creates[0])
        self.assertIn(f'{self.isolation.VERIFY_LABEL_OWNER}={workspace.identity}', joined)
        self.assertIn(self.isolation.VERIFY_LABEL_KIND, joined)
        self.assertEqual(workspace.command.await_count, 1)
        self.assertEqual((self.snapshot / 'app.py').read_bytes(), unchanged)
        marker_dir = self.workspace_dir / self.isolation.VERIFY_MARKER_DIRNAME
        self.assertFalse(marker_dir.exists() and list(marker_dir.glob('*')))

    async def test_transient_prepare_retried_once(self):
        workspace, calls, fake = self.make_workspace([_FakeProcess(0)], [''])
        workspace.prepare = AsyncMock(side_effect=[self.transient(), None])
        result = await self.run_verify(workspace, fake)
        self.assertTrue(result['passed'], result)
        self.assertEqual(workspace.prepare.await_count, 2)
        self.assertEqual(workspace.command.await_count, 1)
        self.assertEqual(len(self.create_calls(calls)), 1)

    async def test_spawn_failure_is_never_retried(self):
        # Launch is ambiguous (a check may have started): even a transient
        # spawn error is not retried, and the marker is still cleaned up.
        workspace, calls, fake = self.make_workspace(
            [self.transient(), _FakeProcess(0)], [''])
        with self.assertRaises(subprocess.CalledProcessError):
            await self.run_verify(workspace, fake)
        self.assertEqual(workspace.command.await_count, 1)
        self.assertEqual(len(self.create_calls(calls)), 1)
        marker_dir = self.workspace_dir / self.isolation.VERIFY_MARKER_DIRNAME
        self.assertFalse(marker_dir.exists() and list(marker_dir.glob('*')))

    async def test_invalid_runner_label_not_retried(self):
        workspace, calls, fake = self.make_workspace([_FakeProcess(0)], [''])
        argv = [PY, '-m', 'unittest', 'discover', '-s', 'tests']
        with patch.object(self.isolation, 'image_verifier_version', return_value=None) as probe:
            with patch.object(self.isolation, 'docker', fake):
                result = await workspace.verify(self.snapshot, argv, 30, self.log)
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(workspace.prepare.await_count, 1)
        self.assertEqual(workspace.command.await_count, 0)
        self.assertEqual(self.create_calls(calls), [])

    async def test_failing_check_is_never_retried(self):
        workspace, _calls, fake = self.make_workspace([_FakeProcess(1)], [''])
        result = await self.run_verify(workspace, fake)
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(workspace.command.await_count, 1)

    async def test_non_transient_create_failure_not_retried(self):
        denied = subprocess.CalledProcessError(1, ['docker'], stderr=b'permission denied')
        workspace, calls, fake = self.make_workspace([_FakeProcess(0)], [denied])
        with self.assertRaises(subprocess.CalledProcessError):
            await self.run_verify(workspace, fake)
        self.assertEqual(len(self.create_calls(calls)), 1)
        self.assertEqual(workspace.command.await_count, 0)

    async def test_transient_failure_retried_at_most_once(self):
        workspace, calls, fake = self.make_workspace(
            [_FakeProcess(0)], [self.transient(), self.transient(), ''])
        with self.assertRaises(subprocess.CalledProcessError):
            await self.run_verify(workspace, fake)
        self.assertEqual(len(self.create_calls(calls)), 2)
        self.assertEqual(workspace.command.await_count, 0)

    async def test_cancellation_is_never_retried(self):
        workspace, _calls, fake = self.make_workspace([asyncio.CancelledError()], [''])
        with self.assertRaises(asyncio.CancelledError):
            await self.run_verify(workspace, fake)
        self.assertEqual(workspace.command.await_count, 1)
        # No marker leak on the cancelled path (removal may finish tracked
        # in the background, so settle briefly before asserting).
        marker_dir = self.workspace_dir / self.isolation.VERIFY_MARKER_DIRNAME
        for _ in range(100):
            if not marker_dir.exists() or not list(marker_dir.glob('*')):
                break
            await asyncio.sleep(0.01)
        self.assertFalse(marker_dir.exists() and list(marker_dir.glob('*')))


if __name__ == '__main__':
    unittest.main()
