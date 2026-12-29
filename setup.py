"""Build in a fresh temporary directory.

Metadata stays in ``pyproject.toml``. Redirecting ``build_base`` away from
the checkout prevents a stale ``build/lib`` tree from leaking obsolete
modules into wheels, and leaves any existing ``build/`` untouched.
"""

import tempfile

from setuptools import setup

with tempfile.TemporaryDirectory() as build_base:
    setup(options={"build": {"build_base": build_base}})
