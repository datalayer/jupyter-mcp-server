# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression tests for GHSA-wm9g-55r6-qgxx.

LLM-supplied notebook_path values used to bypass the ``Path(root_dir) /
notebook_path`` containment join whenever they were absolute (a POSIX-absolute
right operand replaces the left one), letting the raw file-operation fallbacks
read and write anywhere on disk. absolutize_under_root() now refuses anything
that resolves outside serverapp.root_dir.
"""

from pathlib import Path

import pytest

from jupyter_mcp_server.utils import absolutize_under_root


class _App:
    def __init__(self, root: Path) -> None:
        self.root_dir = str(root)


def test_relative_paths_join_under_root(tmp_path: Path) -> None:
    nb = tmp_path / "nb.ipynb"
    nb.write_text("{}")
    out = absolutize_under_root(_App(tmp_path), "nb.ipynb")
    assert Path(out).resolve() == nb.resolve()


def test_absolute_path_inside_root_is_allowed(tmp_path: Path) -> None:
    nb = tmp_path / "deep" / "nb.ipynb"
    out = absolutize_under_root(_App(tmp_path), str(nb))
    assert Path(out).is_absolute()


def test_absolute_path_outside_root_is_rejected(
    tmp_path: Path, tmp_path_factory
) -> None:
    other = tmp_path_factory.mktemp("outside")
    secret = other / "secret.ipynb"
    with pytest.raises(ValueError):
        absolutize_under_root(_App(tmp_path), str(secret))


def test_parent_traversal_escape_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        absolutize_under_root(_App(tmp_path), "../../etc/passwd")


def test_root_itself_is_allowed(tmp_path: Path) -> None:
    out = absolutize_under_root(_App(tmp_path), ".")
    assert Path(out).resolve() == tmp_path.resolve()


def test_no_serverapp_is_a_passthrough() -> None:
    assert absolutize_under_root(None, "/anywhere") == "/anywhere"
