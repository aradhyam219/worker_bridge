"""Focused checks for trusted host Git/Docker paths and registration cwd.

Fake executables are empty files; nothing here runs git or docker.
"""
import os
from pathlib import Path
import stat
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from worker_bridge import host_tools, register as register_module
from worker_bridge.host_tools import docker_executable, find_trusted_executable, git_executable


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _tool(directory, name):
    """Platform executable path: bare name on Linux, ``name.exe`` on Windows."""
    suffix = '.exe' if sys.platform == 'win32' else ''
    return Path(directory) / (name + suffix)


@unittest.skipUnless(sys.platform in ('linux', 'win32'),
                      'shared trusted paths for Linux and Windows')
class TrustedExecutableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(host_tools.register_project_root, None)
        self.root = Path(self._tmp.name).resolve()
        self.project = self.root / 'project'
        self.good = self.root / 'good-bin'
        _executable(_tool(self.project, 'git'))
        _executable(_tool(self.project, 'docker'))
        _executable(_tool(self.good, 'git'))
        _executable(_tool(self.good, 'docker'))

    def env(self, *entries):
        return {'PATH': os.pathsep.join(entries)}

    def test_skips_project_relative_empty_and_dot_entries(self):
        path = os.pathsep.join([str(self.project), '.', 'bin', '', str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(self.project,)),
            str(_tool(self.good, 'git')))
        self.assertEqual(
            find_trusted_executable('docker', environ={'PATH': path}, excluded=(self.project,)),
            str(_tool(self.good, 'docker')))

    def test_skips_current_directory(self):
        current = self.root / 'current'
        _executable(_tool(current, 'git'))
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(current)
        path = os.pathsep.join([str(current), str(self.good)])
        self.assertEqual(find_trusted_executable('git', environ={'PATH': path}),
                         str(_tool(self.good, 'git')))

    @unittest.skipUnless(sys.platform == 'linux', 'file symlinks / exec bit are Linux-specific')
    def test_skips_symlink_into_project_and_non_executable(self):
        link_bin = self.root / 'link-bin'
        link_bin.mkdir()
        (link_bin / 'git').symlink_to(self.project / 'git')
        plain = self.root / 'plain-bin'
        _executable(plain / 'git')
        (plain / 'git').chmod(0o644)
        path = os.pathsep.join([str(link_bin), str(plain), str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(self.project,)),
            str(_tool(self.good, 'git')))

    def test_no_trusted_entry_fails_closed(self):
        path = os.pathsep.join([str(self.project), '.', 'relative'])
        env = {'PATH': path}
        self.assertIsNone(find_trusted_executable('git', environ=env, excluded=(self.project,)))
        with self.assertRaises(FileNotFoundError):
            git_executable(environ=env, excluded=(self.project,))
        with self.assertRaises(FileNotFoundError):
            docker_executable(environ=env, excluded=(self.project,))

    def _shadow_repo(self, *, git_file=False):
        repo = self.root / 'repo'
        source = repo / 'source'
        source.mkdir(parents=True)
        if git_file:
            (repo / '.git').write_text('gitdir: ../elsewhere\n', encoding='utf-8')
        else:
            (repo / '.git').mkdir()
        _executable(_tool(repo / 'bin', 'git'))
        _executable(_tool(repo / 'bin', 'docker'))
        return repo, source

    def test_explicit_subdir_excludes_containing_repo(self):
        # Bootstrap (identify/preflight): excluding repo/source alone must
        # not trust repo/bin; the trusted sibling outside the repo wins.
        self._trusted_cwd()
        repo, source = self._shadow_repo()
        env = {'PATH': os.pathsep.join([str(repo / 'bin'), str(self.good)])}
        self.assertEqual(git_executable(environ=env, excluded=(source,)),
                         str(_tool(self.good, 'git')))
        self.assertEqual(docker_executable(environ=env, excluded=(source,)),
                         str(_tool(self.good, 'docker')))

    def test_explicit_subdir_excludes_repo_with_git_file(self):
        self._trusted_cwd()
        repo, source = self._shadow_repo(git_file=True)
        env = {'PATH': os.pathsep.join([str(repo / 'bin'), str(self.good)])}
        self.assertEqual(git_executable(environ=env, excluded=(source,)),
                         str(_tool(self.good, 'git')))
        self.assertEqual(docker_executable(environ=env, excluded=(source,)),
                         str(_tool(self.good, 'docker')))

    def test_cwd_subdir_excludes_containing_repo(self):
        repo, source = self._shadow_repo()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(source)
        env = {'PATH': os.pathsep.join([str(repo / 'bin'), str(self.good)])}
        self.assertEqual(git_executable(environ=env), str(_tool(self.good, 'git')))
        self.assertEqual(docker_executable(environ=env), str(_tool(self.good, 'docker')))

    def test_unresolvable_exclusion_fails_closed(self):
        self._trusted_cwd()
        bad = str(self.root / 'unresolvable')
        original_resolve = Path.resolve

        def fake_resolve(self, *args, **kwargs):
            if str(self) == bad:
                raise OSError('unresolvable exclusion')
            return original_resolve(self, *args, **kwargs)

        env = {'PATH': str(self.good)}
        with mock.patch.object(Path, 'resolve', fake_resolve):
            self.assertIsNone(find_trusted_executable('git', environ=env, excluded=(bad,)))
            with self.assertRaises(FileNotFoundError):
                git_executable(environ=env, excluded=(bad,))

    def test_missing_path_falls_back_to_defpath(self):
        # os.defpath is consulted only when PATH is absent/empty.
        with mock.patch.object(os, 'defpath', str(self.good)):
            self.assertEqual(git_executable(environ={}), str(_tool(self.good, 'git')))
            self.assertEqual(git_executable(environ={'PATH': ''}, excluded=(self.project,)),
                             str(_tool(self.good, 'git')))

    def test_bare_name_required(self):
        with self.assertRaises(ValueError):
            find_trusted_executable(str(_tool(self.good, 'git')))

    def test_docker_helper_uses_trusted_absolute_path(self):
        # The sync helper has no project argument; the project is the
        # current directory, which host_tools always excludes.
        from worker_bridge import isolation
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.project)
        path = os.pathsep.join([str(self.project), str(self.good)])
        with mock.patch.dict(os.environ, {'PATH': path}), \
                mock.patch.object(isolation.subprocess, 'run') as run:
            run.return_value.stdout = b'ok\n'
            self.assertEqual(isolation.docker('ps'), 'ok')
        self.assertEqual(run.call_args.args[0][0], str(_tool(self.good, 'docker')))
        self.assertNotEqual(run.call_args.args[0][0], 'docker')

    def test_isolated_workspace_command_uses_trusted_absolute_path(self):
        import asyncio
        from worker_bridge import isolation
        workspace = isolation.IsolatedWorkspace(self.root / 'workspace', resources=None)
        # A fake shipped inside the workspace tree must be excluded too.
        _executable(_tool(self.root / 'workspace' / 'project', 'docker'))
        path = os.pathsep.join([str(self.root / 'workspace' / 'project'), str(self.good)])
        captured = {}

        async def fake_exec(*args, **kwargs):
            captured['args'] = args
            return mock.Mock()

        async def run():
            with mock.patch.dict(os.environ, {'PATH': path}), \
                    mock.patch.object(isolation.asyncio, 'create_subprocess_exec', fake_exec):
                await workspace.command('name', 'vol')

        asyncio.run(run())
        self.assertEqual(captured['args'][0], str(_tool(self.good, 'docker')))
        self.assertNotEqual(captured['args'][0], 'docker')

    def _trusted_cwd(self):
        trusted = self.root / 'trusted-home'
        trusted.mkdir(exist_ok=True)
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(trusted)

    def test_registered_project_excluded_from_trusted_cwd(self):
        # Installed cwd is trusted (not the project), so cwd exclusion
        # alone no longer protects docker/git lookups in this process.
        from worker_bridge import isolation
        self._trusted_cwd()
        host_tools.register_project_root(self.project)
        path = os.pathsep.join([str(self.project), str(self.good)])
        env = {'PATH': path}
        self.assertEqual(git_executable(environ=env), str(_tool(self.good, 'git')))
        self.assertEqual(docker_executable(environ=env), str(_tool(self.good, 'docker')))
        with mock.patch.dict(os.environ, {'PATH': path}), \
                mock.patch.object(isolation.subprocess, 'run') as run:
            run.return_value.stdout = b'ok\n'
            self.assertEqual(isolation.docker('ps'), 'ok')
        self.assertEqual(run.call_args.args[0][0], str(_tool(self.good, 'docker')))

    def test_registered_project_excluded_for_git_in_worktree(self):
        # fixture.git passes only the worktree as excluded; the worktree
        # lives outside the registered project, which must still be skipped.
        self._trusted_cwd()
        host_tools.register_project_root(self.project)
        worktree = self.root / 'worktrees' / 'worker-1' / 'project'
        worktree.mkdir(parents=True)
        path = os.pathsep.join([str(self.project), str(self.good)])
        self.assertEqual(git_executable(environ={'PATH': path}, excluded=(worktree,)),
                         str(_tool(self.good, 'git')))

    def test_root_cwd_does_not_exclude_system_bin(self):
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir('/')
        self.assertEqual(
            find_trusted_executable('git', environ=self.env(str(self.good)),
                                    excluded=(Path('/'),)),
            str(_tool(self.good, 'git')))

    def test_registration_replaces_rather_than_accumulates(self):
        self._trusted_cwd()
        host_tools.register_project_root(self.project)
        path = os.pathsep.join([str(self.project), str(self.good)])
        self.assertEqual(git_executable(environ={'PATH': path}), str(_tool(self.good, 'git')))
        other = self.root / 'other-project'
        _executable(_tool(other, 'git'))
        host_tools.register_project_root(other)
        # An unrelated later registration must not keep excluding this project.
        self.assertEqual(git_executable(environ={'PATH': path}), str(_tool(self.project, 'git')))

    def test_identify_registers_project(self):
        from worker_bridge import project as project_module
        self._trusted_cwd()
        (self.project / '.git').mkdir()
        path = os.pathsep.join([str(self.project), str(self.good)])
        with mock.patch.object(project_module, 'git',
                               side_effect=[str(self.project), str(self.project / '.git')]):
            project_module.identify(self.project)
        self.assertEqual(docker_executable(environ={'PATH': path}), str(_tool(self.good, 'docker')))

    def test_doctor_reports_same_trusted_git_or_unavailable(self):
        import io
        import json
        from contextlib import redirect_stdout
        from worker_bridge import cli, host as host_module, server
        self._trusted_cwd()
        path = os.pathsep.join([str(self.project), str(self.good)])
        host_tools.register_project_root(self.project)
        with mock.patch.object(host_module, 'read_key', side_effect=OSError('no key')), \
                mock.patch.object(server, 'app', object()), \
                mock.patch.object(cli, 'version', return_value='test'), \
                mock.patch.object(cli, 'EXE', self.root / 'missing-opencode'), \
                mock.patch.dict(os.environ, {'PATH': path}):
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli.doctor()
        self.assertEqual(json.loads(output.getvalue())['git'], str(_tool(self.good, 'git')))
        self.assertEqual(code, 1)  # opencode still missing, but git is trusted
        with mock.patch.object(host_module, 'read_key', side_effect=OSError('no key')), \
                mock.patch.object(server, 'app', object()), \
                mock.patch.object(cli, 'version', return_value='test'), \
                mock.patch.object(cli, 'EXE', self.root / 'missing-opencode'), \
                mock.patch.dict(os.environ, {'PATH': '.'}):
            output = io.StringIO()
            with redirect_stdout(output):
                cli.doctor()
        self.assertIsNone(json.loads(output.getvalue())['git'])


@unittest.skipUnless(sys.platform == 'win32', 'Windows trusted paths')
class WindowsTrustedExecutableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(host_tools.register_project_root, None)
        self.root = Path(self._tmp.name).resolve()
        self.project = self.root / 'project'
        self.good = self.root / 'good-bin'
        self.scripts = self.root / 'scripts-bin'
        for directory in (self.project, self.good, self.scripts):
            directory.mkdir(parents=True, exist_ok=True)
        _executable(self.project / 'git.exe')
        _executable(self.project / 'docker.exe')
        _executable(self.good / 'git.exe')
        _executable(self.good / 'docker.exe')
        # PATHEXT scripts / extensionless fakes must never be trusted.
        for name in ('git.bat', 'git.cmd', 'git.com', 'git.ps1', 'git',
                     'docker.bat', 'docker.cmd', 'docker'):
            (self.scripts / name).write_bytes(b'')
        trusted = self.root / 'trusted-home'
        trusted.mkdir()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(trusted)

    def _junction(self, alias, target):
        import subprocess
        comspec = os.environ.get('COMSPEC', 'cmd.exe')
        result = subprocess.run([comspec, '/c', 'mklink', '/J', str(alias), str(target)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_only_absolute_exe_and_no_pathext_scripts_or_implicit_cwd(self):
        env = {'PATH': os.pathsep.join(['.', '', 'relative', str(self.scripts),
                                        str(self.project), str(self.good)]),
               'PATHEXT': '.BAT;.CMD;.COM;.PS1;.EXE'}
        found = find_trusted_executable('git', environ=env, excluded=(self.project,))
        self.assertEqual(found, str(self.good / 'git.exe'))
        self.assertTrue(Path(found).is_absolute())
        self.assertTrue(found.casefold().endswith('.exe'))
        self.assertEqual(find_trusted_executable('docker', environ=env, excluded=(self.project,)),
                         str(self.good / 'docker.exe'))

    def test_scripts_only_fails_closed_no_bare_name(self):
        env = {'PATH': str(self.scripts), 'PATHEXT': '.BAT;.CMD;.EXE'}
        self.assertIsNone(find_trusted_executable('git', environ=env))
        with self.assertRaises(FileNotFoundError):
            git_executable(environ=env)
        with self.assertRaises(FileNotFoundError):
            docker_executable(environ=env)

    def test_case_variant_excluded_root_and_path_entry(self):
        upper_project = self.root / 'PROJECT'
        path = os.pathsep.join([str(upper_project), str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(self.project,)),
            str(self.good / 'git.exe'))
        path = os.pathsep.join([str(self.project), str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(upper_project,)),
            str(self.good / 'git.exe'))
        host_tools.register_project_root(upper_project)
        self.assertEqual(git_executable(environ={'PATH': path}), str(self.good / 'git.exe'))
        self.assertEqual(docker_executable(environ={'PATH': path}), str(self.good / 'docker.exe'))

    def test_junction_alias_into_excluded_tree_skipped(self):
        alias = self.root / 'alias-bin'
        self._junction(alias, self.project)
        path = os.pathsep.join([str(alias), str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(self.project,)),
            str(self.good / 'git.exe'))
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': str(self.project)}, excluded=(alias,)),
            None)
        with self.assertRaises(FileNotFoundError):
            git_executable(environ={'PATH': str(self.project)}, excluded=(alias,))

    def test_junction_into_containing_repo_skipped_via_subdir_exclusion(self):
        repo = self.root / 'repo'
        source = repo / 'source'
        source.mkdir(parents=True)
        (repo / '.git').mkdir()
        _executable(repo / 'bin' / 'git.exe')
        alias = self.root / 'alias-bin'
        self._junction(alias, repo / 'bin')
        path = os.pathsep.join([str(alias), str(self.good)])
        self.assertEqual(
            find_trusted_executable('git', environ={'PATH': path}, excluded=(source,)),
            str(self.good / 'git.exe'))

    def test_resolved_link_target_must_be_trusted_exe(self):
        # File symlinks need an unavailable privilege, so resolve() is
        # stubbed; real junction aliases are covered above.
        link_bin = self.root / 'link-bin'
        _executable(link_bin / 'git.exe')
        candidate = str(link_bin / 'git.exe').casefold()
        original_resolve = Path.resolve

        def located(target):
            def fake_resolve(self, *args, **kwargs):
                if str(self).casefold() == candidate:
                    return target
                return original_resolve(self, *args, **kwargs)
            return fake_resolve

        path = os.pathsep.join([str(link_bin), str(self.good)])
        with mock.patch.object(Path, 'resolve', located(self.scripts / 'git.bat')):
            self.assertEqual(find_trusted_executable('git', environ={'PATH': path}),
                             str(self.good / 'git.exe'))
        with mock.patch.object(Path, 'resolve', located(self.project / 'git.exe')):
            self.assertEqual(
                find_trusted_executable('git', environ={'PATH': path}, excluded=(self.project,)),
                str(self.good / 'git.exe'))

    def test_no_stale_cached_result_after_removal(self):
        env = {'PATH': str(self.good)}
        self.assertEqual(find_trusted_executable('git', environ=env), str(self.good / 'git.exe'))
        (self.good / 'git.exe').unlink()
        self.assertIsNone(find_trusted_executable('git', environ=env))
        with self.assertRaises(FileNotFoundError):
            git_executable(environ=env)

    def test_current_directory_case_variant_skipped(self):
        current = self.root / 'CurrentDir'
        _executable(current / 'git.exe')
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(current)
        upper = self.root / 'CURRENTDIR'
        path = os.pathsep.join([str(upper), str(self.good)])
        self.assertEqual(find_trusted_executable('git', environ={'PATH': path}),
                         str(self.good / 'git.exe'))


class RegistrationCwdTests(unittest.TestCase):
    """Installed registration must start from HOME, not the project."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.home = self.root / 'installation'
        self.home.mkdir()
        self.exe = _executable(self.root / 'opencode')

    def _register(self, *, source):
        runtime = self.root / 'runtime'
        (runtime / 'python' / 'mcp').mkdir(parents=True)
        source_root = self.root / 'source-root'
        source_root.mkdir()
        patches = [
            mock.patch.object(register_module, 'require_active_release', lambda: None),
            mock.patch.object(register_module, 'identify', lambda path: (self.project, 'key')),
            mock.patch.object(register_module, 'EXE', self.exe),
            mock.patch.object(register_module, 'HOME', self.home),
            mock.patch.object(register_module, 'ROOT', source_root),
            mock.patch.object(register_module, 'RUNTIME', runtime),
            mock.patch.object(register_module, 'SOURCE', source),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        destination = register_module.register(self.project)
        return tomllib.loads(destination.read_text(encoding='utf-8'))['mcp_servers']['openrouter_workers'], source_root

    def test_installed_registration_starts_at_installation_home(self):
        entry, _ = self._register(source=False)
        self.assertEqual(entry['cwd'], self.home.as_posix())
        self.assertNotEqual(entry['cwd'], self.project.as_posix())
        self.assertEqual(entry['env']['WORKER_BRIDGE_HOME'], self.home.as_posix())

    def test_source_registration_still_starts_at_source_root(self):
        entry, source_root = self._register(source=True)
        self.assertEqual(entry['cwd'], source_root.as_posix())


if __name__ == '__main__':
    unittest.main()
