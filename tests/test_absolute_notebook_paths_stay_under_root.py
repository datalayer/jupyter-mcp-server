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


# GHSA-fmmw-x8rg-8rwp: cell_ids() checked the root for relative paths only, so
# an absolute notebook_path reached its raw open() outside the root.

def _cell_ids_on(monkeypatch, root: Path, notebook_path: str):
    import asyncio
    import types

    from jupyter_mcp_server import cell_ids as module
    from jupyter_mcp_server import utils
    from jupyter_mcp_server.jupyter_extension import context
    from jupyter_mcp_server.tools._base import ServerMode

    async def no_model(serverapp, path):
        return None

    monkeypatch.setattr(utils, "resolve_notebook_path", lambda *a, **k: (notebook_path, None))
    monkeypatch.setattr(utils, "get_notebook_model", no_model)
    monkeypatch.setattr(
        context, "get_server_context", lambda: types.SimpleNamespace(serverapp=_App(root))
    )
    return asyncio.run(
        module.cell_ids(mode=ServerMode.JUPYTER_SERVER, contents_manager=object())
    )


def test_cell_ids_refuses_an_absolute_path_outside_the_root(
    monkeypatch, tmp_path: Path, tmp_path_factory
) -> None:
    root = tmp_path_factory.mktemp("root")
    outside = tmp_path / "secret.ipynb"
    outside.write_text('{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}')
    with pytest.raises(ValueError, match="outside"):
        _cell_ids_on(monkeypatch, root, str(outside))


def test_cell_ids_reads_an_absolute_path_inside_the_root(monkeypatch, tmp_path: Path) -> None:
    import nbformat

    nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("1", id="a1")])
    path = tmp_path / "nb.ipynb"
    path.write_text(nbformat.writes(nb))
    assert _cell_ids_on(monkeypatch, tmp_path, str(path)) == ["a1"]
