import subprocess
import sys
import unittest

from filter_lines import select


class FilterTests(unittest.TestCase):
    def test_default_and_empty_input(self):
        self.assertEqual(select(['cat\n', 'Cat\n'], 'cat'), ['cat\n'])
        self.assertEqual(select([], 'cat'), [])

    def test_unicode_casefold_and_original_text(self):
        self.assertEqual(select(['Straße\n', 'ROAD\n'], 'STRASSE', ignore_case=True), ['Straße\n'])

    def test_invert_combines_with_ignore_case(self):
        self.assertEqual(select(['CAT\n', 'Dog\n'], 'cat', True, True), ['Dog\n'])

    def test_cli(self):
        result = subprocess.run([sys.executable, 'filter_lines.py', '--ignore-case', '--invert-match', 'cat'],
            input='CAT\nDog\n', capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, 'Dog\n')
