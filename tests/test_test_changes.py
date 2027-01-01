"""Test-change advisory for subagent_result, built from exact git candidates."""
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from ordo_mentium import project as git_project, server
from ordo_mentium.fixture import git


EDIT_PATHS = ['app.py', 'unrelated.py', 'tests/', 'pyproject.toml', 'pytest.ini',
              'conftest.py']
CHECKS = [[sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.']]


def write(root, relative, contents):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding='utf-8')
    return path


class GitRepoCase:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base_dir = Path(self.temp.name)
        self.root = self.base_dir / 'repo'
        self.root.mkdir()
        self.index = self.base_dir / 'candidate.index'
        write(self.root, 'app.py', 'VALUE = 1\n')
        write(self.root, 'unrelated.py', 'OTHER = 1\n')
        write(self.root, 'tests/__init__.py', '')
        write(self.root, 'tests/test_app.py', 'VALUE = 1\n')
        write(self.root, 'tests/conftest.py', '')
        write(self.root, 'tests/old_name.py', 'OLD = 1\n')
        write(self.root, 'pyproject.toml', '[project]\nname = "fixture"\nversion = "0.1"\n')
        git(self.root, 'init', '-q')
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
            'add', '-A')
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
            'commit', '-qm', 'Fixture')
        self.base = git(self.root, 'rev-parse', 'HEAD')

    def candidate(self, changed_out=None):
        return git_project.candidate(self.root, self.base, EDIT_PATHS, CHECKS,
                                     self.index, changed_out=changed_out)

    def advisory(self):
        changed = []
        patch, digest = self.candidate(changed)
        return patch, digest, changed, git_project.test_change_advisory(changed)


class RealGitCandidateTests(GitRepoCase, unittest.TestCase):
    def test_modified_test_flagged_unrelated_not_and_shape_fingerprint_kept(self):
        write(self.root, 'tests/test_app.py', 'VALUE = 2\n')
        write(self.root, 'app.py', 'VALUE = 2\n')
        write(self.root, 'unrelated.py', 'OTHER = 2\n')
        patch, digest, changed, advisory = self.advisory()
        self.assertEqual(set(changed), {'app.py', 'tests/test_app.py', 'unrelated.py'})
        self.assertEqual(advisory['paths'], ['tests/test_app.py'])
        self.assertEqual(advisory['total'], 1)
        self.assertFalse(advisory['truncated'])
        self.assertTrue(advisory['warning'])
        self.assertIn('tests/test_app.py', patch.decode('utf-8'))
        self.assertEqual(self.candidate(), (patch, digest))

    def test_removed_and_renamed_tests_are_flagged(self):
        (self.root / 'tests/test_app.py').unlink()
        (self.root / 'tests/old_name.py').rename(self.root / 'tests/test_new_name.py')
        _, _, changed, advisory = self.advisory()
        self.assertEqual(set(changed), {'tests/old_name.py', 'tests/test_app.py',
                                         'tests/test_new_name.py'})
        self.assertEqual(advisory['paths'],
                         ['tests/old_name.py', 'tests/test_app.py', 'tests/test_new_name.py'])
        self.assertEqual(advisory['total'], 3)

    def test_runner_config_and_conftest_flagged(self):
        write(self.root, 'pyproject.toml',
              '[project]\nname = "fixture"\nversion = "0.1"\n# changed\n')
        write(self.root, 'tests/conftest.py', '# fixture\n')
        write(self.root, 'pytest.ini', '[pytest]\n')
        _, _, _, advisory = self.advisory()
        self.assertEqual(advisory['paths'],
                         ['pyproject.toml', 'pytest.ini', 'tests/conftest.py'])

    def test_unrelated_changes_omit_advisory(self):
        write(self.root, 'app.py', 'VALUE = 2\n')
        write(self.root, 'unrelated.py', 'OTHER = 2\n')
        _, _, changed, advisory = self.advisory()
        self.assertEqual(set(changed), {'app.py', 'unrelated.py'})
        self.assertIsNone(advisory)

    def test_detection_edges_and_bounded_sorted_output(self):
        self.assertIsNone(git_project.test_change_advisory([
            'src/contest.py', 'src/latest.py', 'app.py']))
        flagged = git_project.test_change_advisory([
            'src/test_utils.py', 'feature/app_test.py', 'TeStS/helper.py',
            'conftest.py', 'pkg/pyproject.toml', 'tools/test_data/x.py',
            'test.py', 'tests.py', 'TestWidget.py', 'src/app.test.js',
            'src/widget.spec.ts', '.pytest.ini'])
        self.assertEqual(flagged['paths'], sorted(flagged['paths']))
        self.assertEqual(set(flagged['paths']), {
            'src/test_utils.py', 'feature/app_test.py', 'TeStS/helper.py',
            'conftest.py', 'pkg/pyproject.toml', 'tools/test_data/x.py',
            'test.py', 'tests.py', 'TestWidget.py', 'src/app.test.js',
            'src/widget.spec.ts', '.pytest.ini'})
        many = [f'tests/test_{i:02d}.py' for i in range(25, 0, -1)]
        many.append('tests/test_01.py')
        bounded = git_project.test_change_advisory(many)
        self.assertEqual(bounded['total'], 25)
        self.assertEqual(bounded['paths'],
                         [f'tests/test_{i:02d}.py' for i in range(1, 21)])
        self.assertTrue(bounded['truncated'])
        self.assertLessEqual(len(bounded['warning']), 400)

    def test_non_python_test_paths_flagged(self):
        groups = [
            {'src/__tests__/app.js', 'src/__TESTS__/helper.ts',
             'src/components/__snapshots__/app.snap', 'spec/models/user.rb',
             'Specs/helper.rb', 'handlers/foo_test.go', 'handlers/Foo_TEST.GO',
             'dashboard/user_spec.rb', 'pkg/package.json', 'web/jest.config.ts',
             'web/Vitest.Config.mts', 'web/vitest.workspace.json',
             'web/vite.config.mjs'},
            {'src/main/java/com/example/FooTest.java',
             'src/main/java/com/example/FooTests.java',
             'src/main/kotlin/com/example/FooTest.kt',
             'src/main/kotlin/com/example/FooTests.kt',
             'src/FooTests.cs', 'src/FooTest.cs', 'app/FooTest.php',
             'app/FooTests.php', 'src/FooTests.CS',
             'deep/nested/FooTest.JAVA'},
        ]
        for expected in groups:
            with self.subTest(expected=sorted(expected)):
                flagged = git_project.test_change_advisory(sorted(expected))
                self.assertEqual(flagged['paths'], sorted(expected))
                self.assertEqual(flagged['total'], len(expected))
                self.assertFalse(flagged['truncated'])

    def test_similar_non_test_paths_not_flagged(self):
        self.assertIsNone(git_project.test_change_advisory([
            'src/Contest.java', 'src/Latest.cs', 'src/contest.kt',
            'src/latest.php', 'src/Protest.java', 'src/Attest.cs',
            'src/latest_test.java', 'src/FooTest.cs.bak',
            'src/foo_test.go.bak', 'src/user_spec.rb.bak',
            'src/package.json.bak', 'src/myjest.config.js', 'src/jest.config',
            'src/vitest.workspace', 'src/vite.configs.js',
            'src/special/helper.py', 'src/__tests_/helper.js',
            'src/testing/helper.py']))


class SubagentResultAdvisoryTests(GitRepoCase, unittest.IsolatedAsyncioTestCase):
    def make_run(self, execution, name):
        directory = self.base_dir / f'run-{name}'
        directory.mkdir()
        state = {'target': 'project', 'status': 'ready_for_review', 'backend': 'live',
                 'supervisor': 'owner', 'usage': [], 'base': self.base,
                 'checkout': str(self.root), 'edit_paths': list(EDIT_PATHS),
                 'checks': [list(argv) for argv in CHECKS],
                 'settings': {'model': 'm', 'route': 'r', 'effort': 'high'},
                 'assignment': 'change it', 'execution': execution,
                 'verification': None,
                 'summary': '', 'attention': None, 'attempts': [{'dispatched_at': 0}]}
        if execution == 'isolated':
            state['image'] = 'subagent-test:1'
            state['export_pending'] = False
        return server.Run('a' * 32 if name == 'native' else 'b' * 32, directory, state)

    async def result_for(self, run):
        patches = [
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'get', return_value=run),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return await server.subagent_result(run.subagent_id, mock.Mock())

    async def test_subagent_result_advisory_native_and_isolated(self):
        write(self.root, 'tests/test_app.py', 'VALUE = 2\n')
        write(self.root, 'app.py', 'VALUE = 2\n')
        for execution in ('native', 'isolated'):
            with self.subTest(execution=execution):
                run = self.make_run(execution, execution)
                result = await self.result_for(run)
                self.assertEqual(result['test_changes']['paths'], ['tests/test_app.py'])
                self.assertEqual(result['test_changes']['total'], 1)
                self.assertFalse(result['test_changes']['truncated'])
                self.assertTrue(result['test_changes']['warning'])
                self.assertIn('tests/test_app.py', result['patch'])
                self.assertEqual(result['sha256'], run.candidate()[1])

    async def test_subagent_result_omits_advisory_without_test_changes(self):
        write(self.root, 'app.py', 'VALUE = 2\n')
        run = self.make_run('native', 'clean')
        result = await self.result_for(run)
        self.assertNotIn('test_changes', result)
        self.assertIn('app.py', result['patch'])

    async def test_zero_arg_candidate_double_still_works(self):
        run = self.make_run('native', 'double')
        run.candidate = lambda: (b'patch', 'a' * 64)
        result = await self.result_for(run)
        self.assertEqual(result['sha256'], 'a' * 64)
        self.assertNotIn('test_changes', result)

    async def test_candidate_type_error_propagates_without_retry(self):
        run = self.make_run('native', 'boom')
        calls = []

        def boom():
            calls.append(1)
            raise TypeError('boom')

        run.candidate = boom
        with self.assertRaises(TypeError):
            await self.result_for(run)
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
