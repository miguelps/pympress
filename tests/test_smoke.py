"""Smoke tests that do not need a display or the Gtk/Poppler stack.

The full application needs system libraries (PyGObject, Gtk3, Poppler);
these tests only check that the package itself is importable and sane,
so they can run anywhere `uv sync` works.
"""

import importlib.util
import re

import pympress


def test_version():
    """The single-sourced version in pympress/__init__.py looks like a release version."""
    assert re.fullmatch(r"\d+(\.\d+)*", pympress.__version__)


def test_submodules_exist():
    """Every module listed in pympress.__all__ can be located."""
    for name in pympress.__all__:
        assert importlib.util.find_spec(f"pympress.{name}") is not None, name
