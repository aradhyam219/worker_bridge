"""The root setup.py wrapper must build in a fresh, empty temp directory."""
import runpy
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


SETUP_PY = Path(__file__).resolve().parents[1] / 'setup.py'


def _run(seen, fail=False):
    fake = types.ModuleType('setuptools')

    def fake_setup(**kwargs):
        build_base = Path(kwargs['options']['build']['build_base'])
        seen.append((build_base, build_base.is_dir() and not any(build_base.iterdir())))
        if fail:
            raise RuntimeError('boom')

    fake.setup = fake_setup
    with mock.patch.dict(sys.modules, setuptools=fake):
        runpy.run_path(str(SETUP_PY), run_name='__main__')


class CleanBuildTests(unittest.TestCase):
    def test_fresh_empty_temporary_build_dir_is_cleaned_up(self):
        seen = []
        _run(seen)
        _run(seen)
        (first, first_empty), (second, second_empty) = seen
        self.assertNotEqual(first, second)
        self.assertTrue(first_empty and second_empty)
        self.assertFalse(first.exists() or second.exists())

    def test_temporary_build_dir_is_cleaned_up_on_failure(self):
        seen = []
        with self.assertRaises(RuntimeError):
            _run(seen, fail=True)
        self.assertFalse(seen[0][0].exists())


if __name__ == '__main__':
    unittest.main()
