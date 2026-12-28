"""Phase 6 cache-path regressions for worker, verifier and guest runs."""
import asyncio
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from worker_bridge import acp, isolation, python_checks
from worker_bridge.acp import OpenCode, child_env, tool_cache_env
from worker_bridge.fixture import verify_command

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


class ToolCacheEnvTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.candidate = self.base / 'candidate'
        self.candidate.mkdir()

    def _junction(self, alias, target):
        comspec = os.environ.get('COMSPEC', 'cmd.exe')
        result = subprocess.run([comspec, '/c', 'mklink', '/J', str(alias), str(target)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_common_tool_paths_live_under_the_cache_root(self):
        root = self.base / 'cache'
        env = tool_cache_env(root, self.candidate)
        resolved_root = root.resolve()
        resolved_candidate = self.candidate.resolve()
        for name in ('PIP_CACHE_DIR', 'UV_CACHE_DIR', 'RUFF_CACHE_DIR', 'MYPY_CACHE_DIR',
                     'HATCH_CACHE_DIR', 'POETRY_CACHE_DIR', 'PYTHONPYCACHEPREFIX',
                     'XDG_CACHE_HOME', 'COVERAGE_FILE', 'TEMP', 'TMP', 'TMPDIR',
                     'WORKER_BRIDGE_CACHE_DIR'):
            self.assertIn(name, env)
            value = Path(env[name]).resolve()
            self.assertTrue(value.is_relative_to(resolved_root), (name, value))
            self.assertFalse(value.is_relative_to(resolved_candidate), (name, value))
        self.assertEqual(env['WORKER_BRIDGE_CACHE_DIR'], str(root))
        self.assertEqual(env['XDG_CACHE_HOME'], str(root))
        self.assertEqual(env['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(env['TEMP'], env['TMP'])
        self.assertEqual(env['TEMP'], env['TMPDIR'])

    def test_guest_paths_stay_posix_on_any_host(self):
        env = tool_cache_env('/tmp/worker-bridge-cache', '/workspace', posix_paths=True)
        self.assertEqual(env['PIP_CACHE_DIR'], '/tmp/worker-bridge-cache/pip')
        self.assertEqual(env['PYTHONPYCACHEPREFIX'], '/tmp/worker-bridge-cache/pycache')
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env('/workspace/cache', '/workspace', posix_paths=True)

    def test_cache_inside_candidate_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env(self.candidate / 'cache', self.candidate)
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env(self.candidate, self.candidate)
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env(self.base / 'outside' / '..' / 'candidate' / 'cache', self.candidate)
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            child_env(self.candidate / 'cache', self.candidate)

    @unittest.skipUnless(os.name == 'nt', 'Windows NTFS junctions require Windows')
    def test_junction_cache_root_alias_into_candidate_is_refused(self):
        alias = self.base / 'cache-alias'
        self._junction(alias, self.candidate)
        self.addCleanup(alias.rmdir)
        self.assertTrue(alias.resolve().is_relative_to(self.candidate.resolve()))
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env(alias, self.candidate, create=True)
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            tool_cache_env(alias / 'cache', self.candidate, create=True)
        self.assertEqual(list(self.candidate.iterdir()), [])

    def test_create_makes_the_temp_and_coverage_parents(self):
        root = self.base / 'cache'
        env = tool_cache_env(root, self.candidate, create=True)
        self.assertTrue(Path(env['TMPDIR']).is_dir())
        self.assertTrue(Path(env['COVERAGE_FILE']).parent.is_dir())
        self.assertTrue((root / 'pip').is_dir())

    def test_child_env_filters_secrets_and_only_adds_caches_on_request(self):
        root = self.base / 'cache'
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'secret-value'}):
            plain = child_env()
            cached = child_env(root, self.candidate)
        self.assertNotIn('OPENROUTER_API_KEY', plain)
        self.assertNotIn('OPENROUTER_API_KEY', cached)
        self.assertNotIn('WORKER_BRIDGE_CACHE_DIR', plain)
        self.assertEqual(cached['WORKER_BRIDGE_CACHE_DIR'], str(root))
        self.assertEqual(cached['PYTHONDONTWRITEBYTECODE'], '1')


class PytestCacheArgsTests(unittest.TestCase):
    def test_plain_pytest_args_gain_an_outside_cache_dir(self):
        args = python_checks.pytest_cache_args(['-q', 'tests'], '/tmp/example-cache')
        self.assertEqual(args[:2], ['-o', f'cache_dir={Path("/tmp/example-cache") / "pytest"}'])
        self.assertEqual(args[2:], ['-q', 'tests'])

    def test_disabled_or_explicit_pytest_cache_is_unchanged(self):
        unchanged = [
            ['-p', 'no:cacheprovider', 'tests'],
            ['-pno:cacheprovider', 'tests'],
            ['--plugin=no:cacheprovider', 'tests'],
            ['-o', 'cache_dir=custom', 'tests'],
            ['-o=cache_dir=custom', 'tests'],
            ['--override-ini=cache_dir=custom', 'tests'],
        ]
        for args in unchanged:
            self.assertEqual(python_checks.pytest_cache_args(args, '/tmp/example-cache'), args)

    def test_no_cache_root_leaves_args_unchanged(self):
        self.assertEqual(python_checks.pytest_cache_args(['-q'], None), ['-q'])
        self.assertEqual(python_checks.pytest_cache_args(['-q'], ''), ['-q'])


class ProjectCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.root = self.base / 'candidate'
        self.root.mkdir()

    def write(self, relative, contents=''):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        if path.parent.name == 'tests' and path.name != '__init__.py':
            init = path.parent / '__init__.py'
            if not init.exists():
                init.write_text('', encoding='utf-8')
        return path

    def flat_project(self):
        self.write('mypkg/__init__.py', 'VALUE = 1\n')
        self.write('tests/test_mypkg.py',
                   'import unittest\nfrom mypkg import VALUE\n\n'
                   'class T(unittest.TestCase):\n    def test_value(self): self.assertEqual(VALUE, 1)\n')

    def assert_no_candidate_caches(self):
        self.assertEqual(list(self.root.rglob('__pycache__')), [])
        self.assertFalse((self.root / '.pytest_cache').exists())
        self.assertFalse((self.root / '.mypy_cache').exists())
        self.assertFalse((self.root / '.ruff_cache').exists())


class NativeVerifierCacheTests(ProjectCase):
    async def test_script_runs_get_fresh_ephemeral_cache_roots(self):
        script = "import os\nprint(os.environ['WORKER_BRIDGE_CACHE_DIR'])\nprint('key-present' if 'OPENROUTER_API_KEY' in os.environ else 'key-absent')"
        roots = []
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'secret-value'}):
            for _ in range(2):
                result = await verify_command(self.root, [PY, '-c', script], timeout=30)
                self.assertTrue(result['passed'], result)
                lines = result['output'].splitlines()
                self.assertEqual(lines[1], 'key-absent')
                roots.append(Path(lines[0]))
        self.assertNotEqual(roots[0], roots[1])
        for root in roots:
            self.assertFalse(root.resolve().is_relative_to(self.root.resolve()))
            self.assertFalse(root.exists())

    async def test_unittest_verifier_leaves_no_bytecode_in_candidate(self):
        self.flat_project()
        result = await verify_command(
            self.root, [PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'], timeout=30)
        self.assertTrue(result['passed'], result)
        self.assert_no_candidate_caches()

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    async def test_pytest_verifier_redirects_its_cache_outside_candidate(self):
        self.flat_project()
        self.write('tests/test_cache_env.py',
                   'import os\nfrom pathlib import Path\n\n'
                   'def test_cache_env_is_outside_candidate():\n'
                   '    root = Path(os.environ["WORKER_BRIDGE_CACHE_DIR"])\n'
                   '    assert root.is_absolute()\n'
                   '    assert not root.resolve().is_relative_to(Path.cwd().resolve())\n')
        result = await verify_command(self.root, [PY, '-m', 'pytest', '-q', 'tests'], timeout=60)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['check']['counts']['passed'], 2)
        self.assert_no_candidate_caches()

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    async def test_pytest_with_cacheprovider_disabled_still_passes(self):
        self.flat_project()
        result = await verify_command(
            self.root, [PY, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests'], timeout=60)
        self.assertTrue(result['passed'], result)
        self.assert_no_candidate_caches()


class FakeProcess:
    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()

    async def wait(self):
        return 0


class FakeJob:
    captured = {}

    def __init__(self):
        pass

    async def start(self, *args, **kwargs):
        type(self).captured = kwargs
        return FakeProcess()

    def close(self):
        pass


class NativeWorkerCacheTests(ProjectCase):
    async def test_native_worker_gets_ephemeral_caches_for_one_session(self):
        profile = self.base / 'profile'
        FakeJob.captured = {}
        with patch.object(acp, 'ManagedProcess', FakeJob):
            async with OpenCode(profile, self.root) as worker:
                env = FakeJob.captured['env']
                root = Path(env['WORKER_BRIDGE_CACHE_DIR'])
                self.assertTrue(root.is_dir())
                self.assertFalse(root.resolve().is_relative_to(self.root.resolve()))
                self.assertEqual(env['XDG_CACHE_HOME'], str(root))
                self.assertEqual(env['OPENCODE_DISABLE_FREE_MODELS'], '1')
                self.assertEqual(env['OPENCODE_DISABLE_MODELS_FETCH'], '1')
                self.assertEqual(env['XDG_CONFIG_HOME'], str(profile / 'config'))
                self.assertEqual(env['PYTHONPYCACHEPREFIX'], str(root / 'pycache'))
                if os.name == 'posix':
                    self.assertEqual(env['HOME'], str(profile))
        self.assertFalse(root.exists())
        self.assertIsNone(worker._cache_directory)


class IsolationCommandCacheTests(ProjectCase):
    async def test_docker_run_carries_guest_cache_environment(self):
        captured = {}

        async def fake_exec(*args, **kwargs):
            captured['args'] = args
            captured['kwargs'] = kwargs
            return object()

        workspace = isolation.IsolatedWorkspace(self.base)
        with patch.object(isolation, 'docker_executable', lambda **kwargs: 'docker'), \
                patch.object(asyncio, 'create_subprocess_exec', fake_exec):
            await workspace.command('worker-bridge-test', workspace.volume, 'agent', profile=True)
            self.assertIn('OPENCODE_DISABLE_FREE_MODELS=1', captured['args'])
            self.assertIn('OPENCODE_DISABLE_MODELS_FETCH=1', captured['args'])
            await workspace.command('worker-bridge-test', workspace.volume, 'verify')
            self.assertNotIn('OPENCODE_DISABLE_FREE_MODELS=1', captured['args'])
        args = captured['args']
        pairs = [args[index + 1] for index, item in enumerate(args) if item == '--env']
        values = dict(pair.split('=', 1) for pair in pairs)
        self.assertEqual(values['WORKER_BRIDGE_CACHE_DIR'], isolation.GUEST_CACHE_DIR)
        self.assertEqual(values['XDG_CACHE_HOME'], isolation.GUEST_CACHE_DIR)
        self.assertEqual(values['PYTHONPYCACHEPREFIX'], isolation.GUEST_CACHE_DIR + '/pycache')
        self.assertEqual(values['TMPDIR'], isolation.GUEST_CACHE_DIR + '/tmp')
        for value in values.values():
            self.assertFalse(value == '/workspace' or value.startswith('/workspace/'))
        self.assertLess(args.index('--env'), args.index('-B'))


class GuestRunnerCacheTests(ProjectCase):
    def load_guest(self):
        path = Path(python_checks.__file__).with_name('isolation_assets') / 'guest.py'
        return load_module(path, 'guest_cache_under_test')

    def test_guest_unittest_runner_leaves_no_candidate_caches(self):
        guest = self.load_guest()
        module = guest._load_python_checks()
        self.assertIsNotNone(module)
        self.flat_project()
        cache = self.base / 'guest-cache'
        env = {'WORKER_BRIDGE_CACHE_DIR': str(cache),
               'PYTHONPYCACHEPREFIX': str(cache / 'pycache'),
               'PYTHONDONTWRITEBYTECODE': '1'}
        with patch.dict(os.environ, env):
            code, trailer = guest.run_python_check(
                module, [PY, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'], 30, cwd=self.root)
        self.assertEqual(code, 0, trailer)
        self.assertTrue(trailer['passed'], trailer)
        self.assert_no_candidate_caches()

    @unittest.skipUnless(HAVE_PYTEST, 'pytest not installed')
    def test_guest_pytest_runner_honours_the_cache_environment(self):
        guest = self.load_guest()
        module = guest._load_python_checks()
        self.assertIsNotNone(module)
        self.flat_project()
        cache = self.base / 'guest-cache'
        env = {'WORKER_BRIDGE_CACHE_DIR': str(cache),
               'PYTHONPYCACHEPREFIX': str(cache / 'pycache'),
               'PYTHONDONTWRITEBYTECODE': '1'}
        with patch.dict(os.environ, env):
            code, trailer = guest.run_python_check(
                module, [PY, '-m', 'pytest', '-q', 'tests'], 60, cwd=self.root)
        self.assertEqual(code, 0, trailer)
        self.assertTrue(trailer['passed'], trailer)
        self.assert_no_candidate_caches()


if __name__ == '__main__':
    unittest.main()
