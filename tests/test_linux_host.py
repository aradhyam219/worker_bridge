"""Unpaid checks for Linux supervisor ownership, cleanup and secrets."""
import asyncio
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from worker_bridge import host, project
from worker_bridge.acp import child_env
from worker_bridge.fixture import verify_command
from worker_bridge.server import lock_file


@unittest.skipUnless(sys.platform == 'linux', 'Linux host')
class LinuxHostTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_lock_released_on_close(self):
        path = self.root / 'active.lock'
        with lock_file(path):
            with self.assertRaisesRegex(ValueError, 'Another bridge process'):
                lock_file(path)
        with lock_file(path):
            pass

    def test_shell_arguments_round_trip(self):
        argv = ['python', 'file with spaces.py', "don't", '']
        self.assertEqual(shlex.split(project.command_text(argv)), argv)

    async def test_key_stays_out_of_worker_environment(self):
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'fixture-key'}):
            self.assertEqual(host.pilot_key(), 'fixture-key')
            with self.assertRaisesRegex(ValueError, 'fingerprintable'):
                host.strict_key()
            self.assertNotIn('OPENROUTER_API_KEY', child_env())
            result = await verify_command(self.root, [
                sys.executable, '-c', 'import os; assert "OPENROUTER_API_KEY" not in os.environ'])
            self.assertTrue(result['passed'], result)
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': ''}):
            with self.assertRaisesRegex(ValueError, 'OPENROUTER_API_KEY'):
                host.pilot_key()

    async def test_verifier_exit_reaps_detached_descendant(self):
        script = """
import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                         start_new_session=True)
print(child.pid, flush=True)
sys.exit(7)
"""
        result = await verify_command(self.root, [sys.executable, '-c', script], timeout=5)
        self.assertEqual(result['exit_code'], 7)
        self.assertFalse(host.process_running(int(result['output'])))

    async def test_verifier_cancellation_reaps_command(self):
        command = [sys.executable, '-c',
                   'import os, pathlib, time; pathlib.Path("pid").write_text(str(os.getpid())); time.sleep(30)']
        task = asyncio.create_task(verify_command(self.root, command))
        async with asyncio.timeout(5):
            while not (self.root / 'pid').exists() or not (self.root / 'pid').stat().st_size:
                await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(host.process_running(int((self.root / 'pid').read_text())))
