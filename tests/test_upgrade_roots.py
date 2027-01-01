"""Upgrade compatibility: v1.2.7 [tool.worker_bridge] python_import_roots."""
import tempfile
import unittest
from pathlib import Path

from ordo_mentium import python_checks


class LegacyRootsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'candidate'
        self.root.mkdir()

    def write(self, relative, contents='VALUE = 1\n'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        return path

    def test_legacy_roots_used_when_new_section_absent(self):
        self.write('src/mypkg/__init__.py')
        self.write('pyproject.toml',
                   '[tool.worker_bridge]\npython_import_roots = ["src"]\n')
        expected = [(self.root / 'src').resolve()]
        self.assertEqual(python_checks.explicit_import_roots(self.root), expected)
        self.assertEqual(python_checks.detect_import_roots(self.root), expected)

    def test_new_key_wins_over_legacy_when_both_present(self):
        self.write('src/newpkg/__init__.py')
        self.write('legacy_src/oldpkg/__init__.py')
        self.write('pyproject.toml',
                   '[tool.ordo_mentium]\npython_import_roots = ["src"]\n'
                   '[tool.worker_bridge]\npython_import_roots = ["legacy_src"]\n')
        self.assertEqual(python_checks.detect_import_roots(self.root),
                         [(self.root / 'src').resolve()])

    def test_legacy_ignored_when_new_section_present_without_key(self):
        self.write('src/mypkg/__init__.py')
        self.write('pyproject.toml',
                   '[tool.ordo_mentium]\n'
                   '[tool.worker_bridge]\npython_import_roots = ["src"]\n')
        self.assertIsNone(python_checks.explicit_import_roots(self.root))

    def test_empty_new_roots_are_authoritative_over_legacy(self):
        self.write('src/mypkg/__init__.py')
        self.write('pyproject.toml',
                   '[tool.ordo_mentium]\npython_import_roots = []\n'
                   '[tool.worker_bridge]\npython_import_roots = ["src"]\n')
        with self.assertRaisesRegex(ValueError, 'must not be empty'):
            python_checks.explicit_import_roots(self.root)

    def test_legacy_root_outside_project_rejected(self):
        outside = Path(self.directory.name) / 'outside'
        (outside / 'outsidepkg').mkdir(parents=True)
        (outside / 'outsidepkg' / '__init__.py').write_text('', encoding='utf-8')
        self.write('pyproject.toml',
                   '[tool.worker_bridge]\npython_import_roots = ["../outside"]\n')
        with self.assertRaisesRegex(ValueError, 'outside the candidate'):
            python_checks.explicit_import_roots(self.root)

    def test_legacy_missing_root_rejected(self):
        self.write('pyproject.toml',
                   '[tool.worker_bridge]\npython_import_roots = ["missing"]\n')
        with self.assertRaisesRegex(ValueError, 'does not exist'):
            python_checks.explicit_import_roots(self.root)


if __name__ == '__main__':
    unittest.main()
