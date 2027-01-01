"""Resume of v1.2.7 runs: frozen guidance under the previous filename.

New runs freeze ``subagent-guidance.md``; v1.2.7 project runs froze the same
text as ``worker-guidance.md``. Resuming such a run must replay the previous
file when the new name is absent, prefer the new name when both are present,
and otherwise preserve the original error handling.
"""
import errno
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest import mock


def _stub_mcp_dependencies():
    import sys
    import types
    try:
        __import__('mcp.server.fastmcp')
    except Exception:
        fastmcp = types.ModuleType('mcp.server.fastmcp')

        class Context:
            pass

        class FastMCP:
            def __init__(self, *args, **kwargs):
                pass

            def tool(self, *args, **kwargs):
                def decorator(function):
                    return function
                return decorator

        fastmcp.Context = Context
        fastmcp.FastMCP = FastMCP
        package = types.ModuleType('mcp')
        server_package = types.ModuleType('mcp.server')
        server_package.fastmcp = fastmcp
        package.server = server_package
        sys.modules.setdefault('mcp', package)
        sys.modules.setdefault('mcp.server', server_package)
        sys.modules['mcp.server.fastmcp'] = fastmcp
    try:
        __import__('pydantic')
    except Exception:
        pydantic = types.ModuleType('pydantic')

        class BaseModel:
            pass

        pydantic.BaseModel = BaseModel
        sys.modules.setdefault('pydantic', pydantic)


_stub_mcp_dependencies()

from ordo_mentium import server  # noqa: E402
from ordo_mentium.server import frozen_guidance  # noqa: E402


NEW = 'subagent-guidance.md'
OLD = 'worker-guidance.md'


class FrozenGuidanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')

    def link_to_outside(self, name):
        outside = self.root / 'outside.txt'
        outside.write_text('OUTSIDE_TEXT', encoding='utf-8')
        link = self.root / name
        try:
            link.symlink_to(outside)
        except OSError as error:
            if getattr(error, 'winerror', None) != 1314 and error.errno not in (
                    errno.EACCES, errno.EPERM):
                raise
            self.skipTest('cannot create symlinks on this host')
        self.assertTrue(link.is_symlink())
        return link

    def test_reads_new_name(self):
        self.write(NEW, 'new guidance')
        self.assertEqual(frozen_guidance(self.root), 'new guidance')

    def test_reads_previous_name_when_new_absent(self):
        self.write(OLD, 'previous guidance')
        self.assertEqual(frozen_guidance(self.root), 'previous guidance')

    def test_new_name_takes_precedence_over_previous(self):
        self.write(NEW, 'new guidance')
        self.write(OLD, 'previous guidance')
        self.assertEqual(frozen_guidance(self.root), 'new guidance')

    def test_missing_both_preserves_file_not_found_for_new_name(self):
        with self.assertRaises(FileNotFoundError) as caught:
            frozen_guidance(self.root)
        self.assertEqual(Path(caught.exception.filename).name, NEW)

    def test_directory_at_new_name_does_not_fall_back(self):
        (self.root / NEW).mkdir()
        self.write(OLD, 'previous guidance')
        with self.assertRaises(OSError):
            frozen_guidance(self.root)

    def test_undecodable_new_name_does_not_fall_back(self):
        (self.root / NEW).write_bytes(b'\xff\xfe invalid utf-8')
        self.write(OLD, 'previous guidance')
        with self.assertRaises(UnicodeDecodeError):
            frozen_guidance(self.root)

    def test_symlink_at_new_name_not_followed_and_no_fallback(self):
        self.link_to_outside(NEW)
        self.write(OLD, 'previous guidance')
        with self.assertRaisesRegex(ValueError, 'symlink') as caught:
            frozen_guidance(self.root)
        self.assertNotIn('OUTSIDE_TEXT', str(caught.exception))

    def test_symlink_at_previous_name_not_followed(self):
        self.link_to_outside(OLD)
        with self.assertRaisesRegex(ValueError, 'symlink') as caught:
            frozen_guidance(self.root)
        self.assertNotIn('OUTSIDE_TEXT', str(caught.exception))


class ResumeGuidanceTests(unittest.IsolatedAsyncioTestCase):
    """subagent_message replays frozen guidance through frozen_guidance."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        patchers = [
            mock.patch.object(server, 'RUNS', self.runs),
            mock.patch.object(server, 'supervisor', return_value='owner'),
            mock.patch.object(server.project, 'claim', lambda owner: nullcontext()),
            mock.patch.object(server, 'claim_project_work',
                              lambda owner, scope_states=None: None),
            mock.patch.object(server, 'load_execution_policy',
                              return_value={'mode': 'native'}),
            mock.patch.object(server, 'public', return_value={'ok': True}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_run(self, skills=('implement-change',)):
        directory = self.root / 'run'
        directory.mkdir(parents=True, exist_ok=True)
        cwd = self.root / 'checkout'
        cwd.mkdir(parents=True, exist_ok=True)
        state = {
            'target': 'project', 'backend': 'live', 'execution': 'native', 'image': None,
            'base': 'b' * 40, 'checkout': str(cwd), 'edit_paths': [], 'checks': [],
            'settings': {'privacy': {}}, 'limits': {'request_bytes': 100000}, 'usage': [],
            'attempts': [{'dispatched_at': 0}], 'status': 'ready_for_review', 'summary': '',
            'attention': None, 'reason': None, 'subagent_test': None, 'session': 'sess-1',
            'supervisor': 'owner', 'verification': {'passed': True, 'sha256': 'a' * 64},
        }
        if skills is not None:
            state['skills'] = list(skills)
        run = server.Run('0' * 32, directory, state)
        run.launch = mock.Mock()
        return run

    async def resume(self, run):
        with mock.patch.object(server, 'get', return_value=run):
            result = await server.subagent_message(
                run.subagent_id, 'continue the work', mock.Mock())
        self.assertEqual(result, {'ok': True})
        run.launch.assert_called_once()
        args, _kwargs = run.launch.call_args
        self.assertEqual(args[1], 'owner')
        return args[0]

    async def test_resume_with_previous_name_replays_guidance(self):
        run = self.make_run()
        (run.directory / OLD).write_text('previous guidance', encoding='utf-8')
        prompt = await self.resume(run)
        self.assertIn('previous guidance', prompt)
        self.assertIn('continue the work', prompt)

    async def test_resume_new_name_takes_precedence(self):
        run = self.make_run()
        (run.directory / NEW).write_text('new guidance', encoding='utf-8')
        (run.directory / OLD).write_text('previous guidance', encoding='utf-8')
        prompt = await self.resume(run)
        self.assertIn('new guidance', prompt)
        self.assertNotIn('previous guidance', prompt)

    async def test_resume_missing_both_with_skills_preserves_error(self):
        run = self.make_run()
        with mock.patch.object(server, 'get', return_value=run):
            with self.assertRaises(FileNotFoundError) as caught:
                await server.subagent_message(
                    run.subagent_id, 'continue the work', mock.Mock())
        self.assertEqual(Path(caught.exception.filename).name, NEW)
        run.launch.assert_not_called()

    async def test_resume_without_skills_launches_without_guidance(self):
        run = self.make_run(skills=None)
        prompt = await self.resume(run)
        self.assertEqual(
            prompt,
            'Keep the same edit scope and verification commands.\ncontinue the work')


if __name__ == '__main__':
    unittest.main()
