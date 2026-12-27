"""Unpaid tests for disposable artifacts and provider accounting."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from worker_bridge.fixture import git
from worker_bridge.project import candidate, cleanup_generated_artifacts
from worker_bridge.telemetry import combine_token_accounting, prompt_diagnostics, token_accounting


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'repo'
        self.root.mkdir()
        self.index = self.root.parent / 'candidate.index'
        self.write('app.py', 'VALUE = 1\n')
        self.write('.gitignore', '__pycache__/\nignored.bin\n')
        self.write('tracked.txt', 'tracked\n')
        git(self.root, 'init', '-q')
        git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '-qm', 'Fixture')
        self.base = git(self.root, 'rev-parse', 'HEAD')

    def write(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    def fingerprint(self, paths=None):
        return candidate(self.root, self.base, paths or ['app.py'], [['python', 'verify.py']], self.index)

    @unittest.skipUnless(os.name == 'posix', 'Case-sensitive checkout required')
    def test_case_variant_is_out_of_scope(self):
        self.write('App.py', 'VALUE = 2')
        with self.assertRaisesRegex(ValueError, 'outside the allowed scope'):
            self.fingerprint(['app.py'])

    def test_known_artifacts_preserve_candidate_and_are_removed(self):
        self.write('app.py', 'VALUE = 2\n')
        before = self.fingerprint()
        bytecode = self.write('__pycache__/app.cpython-311.pyc', 'bytecode')
        cache = self.write('.pytest_cache/v/cache/nodeids', '[]')
        self.write('.pytest_cache/.gitignore', '*\n')
        after = self.fingerprint()
        self.assertEqual(before, after)
        self.assertFalse(bytecode.exists())
        self.assertFalse(cache.exists())

    def test_unrecognized_ignored_file_is_never_deleted(self):
        artifact = self.write('ignored.bin', 'unexpected')
        with self.assertRaisesRegex(ValueError, 'outside the allowed scope'):
            self.fingerprint()
        self.assertTrue(artifact.exists())

    def test_unrecognized_files_in_cache_directories_are_never_deleted(self):
        paths = ['__pycache__/orphan.cpython-311.pyc', '.pytest_cache/config.toml']
        for relative in paths:
            self.write(relative, 'unexpected')
        remaining = cleanup_generated_artifacts(self.root)
        self.assertEqual({row[3:] for row in remaining if row}, set(paths))
        for relative in paths:
            self.assertTrue((self.root / relative).exists())

    def test_tracked_artifact_is_not_automatically_removed(self):
        relative = '.pytest_cache/v/cache/nodeids'
        path = self.write(relative, '[]')
        git(self.root, 'add', '-f', relative)
        git(self.root, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '-qm', 'Track cache file')
        self.base = git(self.root, 'rev-parse', 'HEAD')
        self.write(relative, '["changed"]')
        with self.assertRaisesRegex(ValueError, 'outside the allowed scope'):
            self.fingerprint()
        self.assertTrue(path.exists())

    def test_hardlinked_artifact_is_preserved(self):
        outside = self.root.parent / 'outside.txt'
        outside.write_text('private')
        path = self.root / '__pycache__' / 'app.cpython-311.pyc'
        path.parent.mkdir()
        try:
            os.link(outside, path)
        except OSError:
            self.skipTest('Hardlinks unavailable in this environment')
        with self.assertRaisesRegex(ValueError, 'outside the allowed scope'):
            self.fingerprint()
        self.assertTrue(path.exists())
        self.assertEqual(outside.read_text(), 'private')

    def test_symlink_artifact_ancestor_is_preserved(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        target = outside / 'app.cpython-311.pyc'
        target.write_text('private')
        try:
            (self.root / '__pycache__').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('Symlinks unavailable in this environment')
        # Git may report the symlink itself rather than an artifact beneath it.
        records = ['!! __pycache__/app.cpython-311.pyc']
        self.assertEqual(cleanup_generated_artifacts(self.root, records), records)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(), 'private')

    @unittest.skipUnless(os.name == "nt", "Windows junctions require NTFS")
    def test_junction_artifact_ancestor_is_preserved(self):
        import _winapi

        outside = self.root.parent / 'outside'
        outside.mkdir()
        target = outside / 'app.cpython-311.pyc'
        target.write_text('private')
        link = self.root / '__pycache__'
        try:
            _winapi.CreateJunction(str(outside), str(link))
        except OSError:
            self.skipTest('Junctions unavailable in this environment')
        try:
            records = ['!! __pycache__/app.cpython-311.pyc']
            self.assertEqual(cleanup_generated_artifacts(self.root, records), records)
            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(), 'private')
        finally:
            link.rmdir()


class TelemetryTests(unittest.TestCase):
    def test_token_subsets_and_missing_records(self):
        rows = [
            {'generation': 'a', 'usage': {
                'prompt_tokens': 100, 'completion_tokens': 20,
                'prompt_tokens_details': {'cached_tokens': 60, 'cache_write_tokens': 30},
                'completion_tokens_details': {'reasoning_tokens': 12}}},
            {'generation': 'b', 'usage': {'prompt_tokens': 10, 'completion_tokens': 3}},
            {'generation': 'c', 'usage': {'cost': 0.1}, 'cost_source': 'generation'},
        ]
        total = token_accounting(rows, 4)
        self.assertEqual(total['input_tokens'], 110)
        self.assertEqual(total['cached_input_tokens'], 60)
        self.assertEqual(total['uncached_input_tokens'], 40)
        self.assertEqual(total['cache_write_tokens'], 30)
        self.assertEqual(total['output_tokens'], 23)
        self.assertEqual(total['reasoning_tokens'], 12)
        self.assertEqual(total['cache_hit_rate'], .6)
        self.assertEqual(total['missing']['cached_input_tokens'], 3)
        self.assertEqual(total['missing']['input_tokens'], 2)

    def test_invalid_breakdowns_report_missing_and_generations_deduplicate(self):
        row = {'generation': 'same', 'usage': {
            'prompt_tokens': 10, 'completion_tokens': 5,
            'prompt_tokens_details': {'cached_tokens': 11, 'cache_write_tokens': True},
            'completion_tokens_details': {'reasoning_tokens': 6}}}
        total = token_accounting([row, row], 1)
        self.assertEqual(total['input_tokens'], 10)
        self.assertEqual(total['output_tokens'], 5)
        self.assertIsNone(total['cache_hit_rate'])
        self.assertTrue(all(total['missing'][name] == 1 for name in (
            'cached_input_tokens', 'uncached_input_tokens', 'cache_write_tokens', 'reasoning_tokens')))

    def test_combined_cache_rate_is_weighted(self):
        def usage(generation, prompt, cached):
            return token_accounting([{'generation': generation, 'usage': {
                'prompt_tokens': prompt, 'prompt_tokens_details': {'cached_tokens': cached}}}], 1)
        total = combine_token_accounting([usage('a', 10, 0), usage('b', 90, 90)])
        self.assertEqual(total['cache_hit_rate'], .9)
        self.assertEqual(total['missing']['output_tokens'], 2)

    def test_keyed_prompt_diagnostics_detect_appending_and_prefix_changes(self):
        messages = [{'role': 'system', 'content': 'private-not-in-ledger'},
                    {'role': 'user', 'content': 'assignment'}]
        body = {'messages': messages, 'tools': [{'name': 'test'}]}
        first = prompt_diagnostics(body, b'a private key')
        second = prompt_diagnostics({**body, 'messages': messages + [{'role': 'assistant', 'content': 'done'}]},
                                    b'a private key', first)
        self.assertEqual(second['shared_prefix_messages_lower_bound'], 2)
        self.assertTrue(second['tools_unchanged'])
        changed = prompt_diagnostics({**body, 'messages': [{'role': 'system', 'content': 'new'}] + messages[1:]},
                                     b'a private key', first)
        self.assertEqual(changed['shared_prefix_messages_lower_bound'], 0)
        self.assertNotEqual(prompt_diagnostics(body, b'other key')['tools_fingerprint'],
                            first['tools_fingerprint'])
        self.assertNotIn('private-not-in-ledger', json.dumps(first))
        self.assertNotIn('a private key', json.dumps(first))


if __name__ == '__main__':
    unittest.main()
