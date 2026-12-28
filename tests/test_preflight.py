"""Focused synthetic tests for opt-in repository preflight scanning."""
import errno
import io
import json
import os
from contextlib import redirect_stderr
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from worker_bridge import cli
from worker_bridge.preflight import PreflightError
from worker_bridge.preflight import scan_repository

FAKE_OPENROUTER = 'sk-or-v1-' + 'a' * 64
FAKE_PRIVATE_HEADER = '-----BEGIN RSA ' + 'PRIVATE KEY-----'
FAKE_PRIVATE_BODY = 'ZmFrZXBvbGlzaGVyZXZhbHVl'
FAKE_AWS = 'AKIA' + 'B' * 16


class RepositoryPreflightTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Synthetic Tests')
        self.git('config', 'user.email', 'synthetic@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')

    def git(self, *args, input_text=None):
        env = dict(os.environ)
        env.pop('OPENROUTER_API_KEY', None)
        stream = {'input': input_text} if input_text is not None else {'stdin': subprocess.DEVNULL}
        result = subprocess.run(
            ['git', '-C', str(self.repo), *args], env=env,
            capture_output=True, text=True, check=True, timeout=30, **stream)
        return result.stdout.strip()

    def write(self, relative, contents):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, bytes):
            path.write_bytes(contents)
        else:
            path.write_text(contents, encoding='utf-8')
        return path

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'Synthetic fixture')
        return self.git('rev-parse', 'HEAD')

    def invoke_cli(self, *extra):
        argv = ['worker-bridge', 'preflight', str(self.repo), *extra]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, 'argv', argv):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_clean_snapshot_ignores_dirty_and_untracked_worktree(self):
        self.write('README.md', 'Clean fixture\n')
        self.write('src/app.py', 'value = 1\n')
        head = self.commit()
        self.write('src/app.py', 'value = "' + FAKE_OPENROUTER + '"\n')
        self.write('untracked.txt', FAKE_OPENROUTER + '\n')
        report = scan_repository(self.repo)
        self.assertEqual(report['commit'], head)
        self.assertEqual(report['status'], 'clean')
        self.assertEqual(report['exit_code'], 0)
        self.assertTrue(report['complete'])
        self.assertEqual(report['tracked_files'], 2)
        self.assertEqual(report['scanned_files'], 2)
        self.assertEqual(report['findings'], [])
        self.assertNotIn(FAKE_OPENROUTER, json.dumps(report))

    def test_findings_report_only_locations_and_kinds(self):
        self.write('src/app.py', 'one\n' + FAKE_OPENROUTER + '\nthree\n')
        self.write('private.txt', FAKE_PRIVATE_HEADER + '\n' + FAKE_PRIVATE_BODY + '\n')
        self.write('.env', 'EXAMPLE=placeholder\n')
        self.write('keys/server.pem', 'placeholder\n')
        self.write('blob.bin', b'before\x00' + FAKE_AWS.encode() + b'\nafter\n')
        self.commit()
        report = scan_repository(self.repo)
        found = {
            (item['path'], item['kind'], item.get('line'))
            for item in report['findings']
        }
        self.assertEqual(report['status'], 'findings')
        self.assertEqual(report['exit_code'], 1)
        self.assertTrue(report['complete'])
        self.assertEqual(report['tracked_files'], 5)
        self.assertEqual(report['scanned_files'], 5)
        self.assertIn(('src/app.py', 'openrouter_api_key', 2), found)
        self.assertIn(('private.txt', 'private_key_header', 1), found)
        self.assertIn(('.env', 'sensitive_path', None), found)
        self.assertIn(('keys/server.pem', 'sensitive_path', None), found)
        self.assertIn(('blob.bin', 'aws_access_key_id', 1), found)
        rendered = json.dumps(report)
        self.assertNotIn(FAKE_OPENROUTER, rendered)
        self.assertNotIn(FAKE_PRIVATE_HEADER, rendered)
        self.assertNotIn(FAKE_PRIVATE_BODY, rendered)
        self.assertNotIn(FAKE_AWS, rendered)

    def test_secret_like_filename_is_redacted_in_report(self):
        self.write(FAKE_OPENROUTER + '.pem', 'placeholder\n')
        self.commit()
        report = scan_repository(self.repo)
        self.assertEqual(report['findings'], [{'path': '<redacted>', 'kind': 'sensitive_path'}])
        self.assertNotIn(FAKE_OPENROUTER, json.dumps(report))

    def test_selected_commit_and_tracked_symlink_not_followed(self):
        self.write('clean.txt', 'clean\n')
        clean_head = self.commit()
        outside = self.base / 'outside-secret.txt'
        outside.write_text(FAKE_OPENROUTER + '\n', encoding='utf-8')
        link = self.repo / 'link_out'
        target = '../outside-secret.txt'
        real_symlink = False
        try:
            link.symlink_to(outside)
        except OSError as error:
            if getattr(error, 'winerror', None) != 1314 and error.errno not in (
                    errno.EACCES, errno.EPERM):
                raise
        else:
            real_symlink = True
            self.assertTrue(link.is_symlink())
            self.assertTrue(link.samefile(outside))
        blob = self.git('hash-object', '-w', '--stdin', input_text=target)
        self.git('update-index', '--add', '--cacheinfo', f'120000,{blob},link_out')
        self.git('commit', '-qm', 'Synthetic fixture')
        dirty_head = self.git('rev-parse', 'HEAD')
        self.assertEqual(
            self.git('ls-tree', 'HEAD', 'link_out'), f'120000 blob {blob}\tlink_out')
        if not real_symlink:
            link.write_text(FAKE_OPENROUTER + '\n', encoding='utf-8')
        report = scan_repository(self.repo)
        self.assertEqual(report['commit'], dirty_head)
        self.assertEqual(report['findings'], [])
        self.assertEqual(report['skipped']['symlink'], 1)
        self.assertEqual(report['scanned_files'], 1)
        self.assertEqual(report['exit_code'], 0)
        rendered = json.dumps(report)
        self.assertNotIn(FAKE_OPENROUTER, rendered)
        self.assertNotIn(str(outside), rendered)
        older = scan_repository(self.repo, 'HEAD~1')
        self.assertEqual(older['commit'], clean_head)
        self.assertEqual(older['tracked_files'], 1)
        explicit = scan_repository(self.repo, clean_head)
        self.assertEqual(explicit['commit'], clean_head)

    def test_coverage_limits_mark_scan_incomplete(self):
        self.write('big.txt', 'x' * 100 + FAKE_OPENROUTER + '\n')
        self.write('small.txt', 'clean\n')
        self.commit()
        large = scan_repository(self.repo, max_file_bytes=10)
        self.assertEqual(large['skipped']['large_file'], 1)
        self.assertEqual(large['scanned_files'], 1)
        self.assertEqual(large['findings'], [])
        self.assertFalse(large['complete'])
        self.assertEqual(large['status'], 'incomplete')
        self.assertEqual(large['exit_code'], 2)
        self.assertNotIn(FAKE_OPENROUTER, json.dumps(large))
        self.write('big.txt', 'clean\n')
        self.commit()
        limited = scan_repository(self.repo, max_files=1)
        self.assertEqual(limited['tracked_files'], 2)
        self.assertEqual(limited['skipped']['file_limit'], 1)
        self.assertEqual(limited['scanned_files'], 1)
        self.assertFalse(limited['complete'])
        self.assertEqual(limited['exit_code'], 2)

    def test_errors_do_not_echo_secret_like_input(self):
        self.write('clean.txt', 'clean\n')
        self.commit()
        with self.assertRaises(PreflightError) as caught:
            scan_repository(self.repo, FAKE_OPENROUTER)
        self.assertNotIn(FAKE_OPENROUTER, str(caught.exception))
        with self.assertRaises(PreflightError):
            scan_repository(self.repo, '../outside')
        other = self.base / 'not-a-repo'
        other.mkdir()
        (other / 'file.txt').write_text(FAKE_OPENROUTER + '\n', encoding='utf-8')
        with self.assertRaises(PreflightError) as caught:
            scan_repository(other)
        self.assertNotIn(FAKE_OPENROUTER, str(caught.exception))

    def test_cli_preflight_exit_codes_and_safe_output(self):
        self.write('clean.txt', 'clean\n')
        self.commit()
        code, stdout, stderr = self.invoke_cli()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, '')
        report = json.loads(stdout)
        self.assertEqual(report['status'], 'clean')
        self.assertEqual(report['exit_code'], 0)
        self.write('leak.txt', FAKE_OPENROUTER + '\n')
        self.commit()
        code, stdout, stderr = self.invoke_cli()
        self.assertEqual(code, 1)
        self.assertEqual(stderr, '')
        report = json.loads(stdout)
        self.assertEqual(report['findings'][0]['path'], 'leak.txt')
        self.assertNotIn(FAKE_OPENROUTER, stdout)
        code, stdout, stderr = self.invoke_cli('--commit', FAKE_OPENROUTER)
        self.assertEqual(code, 2)
        self.assertEqual(stdout, '')
        payload = json.loads(stderr)
        self.assertEqual(payload['error'], 'preflight_failed')
        self.assertEqual(payload['exit_code'], 2)
        self.assertNotIn(FAKE_OPENROUTER, stdout + stderr)


if __name__ == '__main__':
    unittest.main()
