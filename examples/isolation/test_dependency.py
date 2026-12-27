"""Example check for the pinned six dependency."""
import unittest

import six


class SixDependencyTests(unittest.TestCase):
    def test_pinned_version(self):
        self.assertEqual(six.__version__, "1.17.0")

    def test_string_types(self):
        self.assertTrue(six.string_types)
        self.assertIsInstance(six.text_type("example"), str)
        self.assertIsInstance(six.b("example"), bytes)


if __name__ == "__main__":
    unittest.main()
