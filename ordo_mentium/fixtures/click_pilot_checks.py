"""Frozen command-line checks for the Click 8.2.1 trial."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
import click
from click.testing import CliRunner


class ErrorHintTests(unittest.TestCase):
    def error_output(self, *, show_envvar, envvar=None, auto_envvar_prefix=None):
        @click.command(context_settings={'auto_envvar_prefix': auto_envvar_prefix})
        @click.option('--pilot-port', type=int, show_envvar=show_envvar, envvar=envvar)
        def cli(pilot_port):
            pass

        result = CliRunner().invoke(cli, ['--pilot-port', 'invalid'])
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("Invalid value for '--pilot-port'", result.output)
        return result.output

    def test_no_configured_envvar(self):
        self.assertNotIn('env var:', self.error_output(show_envvar=True))

    def test_configured_envvar(self):
        self.assertIn("env var: 'PILOT_CLICK_PORT'", self.error_output(
            show_envvar=True, envvar='PILOT_CLICK_PORT'))

    def test_show_envvar_disabled(self):
        self.assertNotIn('env var:', self.error_output(
            show_envvar=False, envvar='PILOT_CLICK_PORT'))

    def test_auto_envvar_does_not_appear_in_error(self):
        self.assertNotIn('env var:', self.error_output(
            show_envvar=True, auto_envvar_prefix='PILOT_CLICK'))
