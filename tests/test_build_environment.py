"""Focused checks for the environment passed to ``docker build``.

Windows Docker Desktop needs ``ProgramFiles`` present for BuildKit/buildx
plugin discovery, but ``child_env`` deliberately excludes it for subagents.
Nothing here runs docker: ``subprocess.run`` is mocked and the environment
handed to it is captured.
"""
import os
import subprocess
import unittest
from unittest import mock

from ordo_mentium import isolation


def _captured_docker_env(test_case, args, *, os_name, environ):
    captured = {}

    def fake_run(command, **kwargs):
        captured['command'] = command
        captured['env'] = dict(kwargs['env'])
        return subprocess.CompletedProcess(command, 0, stdout=b'ok\n')

    with mock.patch.dict(os.environ, environ, clear=True), \
            mock.patch.object(isolation.os, 'name', os_name), \
            mock.patch.object(isolation, 'child_env', lambda: {'PATH': 'trusted-path'}), \
            mock.patch.object(isolation, 'docker_executable', lambda **kwargs: 'docker'), \
            mock.patch.object(isolation.subprocess, 'run', fake_run):
        test_case.assertEqual(isolation.docker(*args), 'ok')
    return captured['env']


class DockerBuildEnvironmentTests(unittest.TestCase):
    def test_windows_build_restores_only_programfiles(self):
        env = _captured_docker_env(
            self, ('build', '--tag', 'img', '.'), os_name='nt',
            environ={
                'ProgramFiles': r'C:\Program Files',
                'BUILDX_CONFIG': r'C:\secret\buildx',
                'DOCKER_CONFIG': r'C:\secret\docker',
                'SECRET_TOKEN': 'must-not-leak',
            })
        self.assertEqual(env, {'PATH': 'trusted-path', 'ProgramFiles': r'C:\Program Files'})

    def test_windows_build_without_programfiles_adds_nothing(self):
        env = _captured_docker_env(
            self, ('build', '.'), os_name='nt',
            environ={'SECRET_TOKEN': 'must-not-leak'})
        self.assertEqual(env, {'PATH': 'trusted-path'})

    def test_windows_non_build_commands_do_not_restore_programfiles(self):
        for args in (('version',), ('buildx', 'version'), ('run', 'img'), ('ps',)):
            with self.subTest(args=args):
                env = _captured_docker_env(
                    self, args, os_name='nt',
                    environ={'ProgramFiles': r'C:\Program Files',
                             'SECRET_TOKEN': 'must-not-leak'})
                self.assertEqual(env, {'PATH': 'trusted-path'})

    def test_posix_build_preserves_existing_allowlist_without_programfiles(self):
        posix_vars = {
            'BUILDX_CONFIG': '/cfg/buildx',
            'HTTPS_PROXY': 'https://proxy.example',
            'HTTP_PROXY': 'http://proxy.example',
            'NO_PROXY': 'localhost',
            'https_proxy': 'https://proxy.example',
            'http_proxy': 'http://proxy.example',
            'no_proxy': 'localhost',
        }
        env = _captured_docker_env(
            self, ('build', '.'), os_name='posix',
            environ={**posix_vars, 'ProgramFiles': r'C:\Program Files',
                     'SECRET_TOKEN': 'must-not-leak'})
        self.assertEqual(env, {'PATH': 'trusted-path', **posix_vars})

    def test_posix_non_build_commands_copy_nothing_extra(self):
        env = _captured_docker_env(
            self, ('version',), os_name='posix',
            environ={'BUILDX_CONFIG': '/cfg/buildx',
                     'HTTPS_PROXY': 'https://proxy.example',
                     'ProgramFiles': r'C:\Program Files'})
        self.assertEqual(env, {'PATH': 'trusted-path'})

    def test_child_env_still_excludes_programfiles_for_subagents(self):
        with mock.patch.dict(os.environ, {'ProgramFiles': r'C:\Program Files'}, clear=True):
            env = isolation.child_env()
        self.assertNotIn('ProgramFiles', env)


if __name__ == '__main__':
    unittest.main()
