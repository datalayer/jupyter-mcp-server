# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A notebook file is never seen half-written.

A tool that edits a notebook nobody has open edits its file. Written in place,
the file is empty from the moment it is opened for writing until the write
ends, and whoever reads it then (Jupyter, the file poller of a notebook room,
the next tool call) fails with "Notebook does not appear to be JSON: ''".
Every write now goes to a file beside the notebook, which takes its place in
one rename: at any moment the path holds a whole notebook, the old or the new.
"""

import ast
import os
import sys
from pathlib import Path

import nbformat
import pytest

from jupyter_mcp_server import utils
from jupyter_mcp_server.tools.overwrite_cell_source_tool import OverwriteCellSourceTool
from jupyter_mcp_server.utils import read_notebook_file, write_notebook_file

PACKAGE = Path(utils.__file__).parent


def _notebook(source: str):
    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(source))
    return notebook


def _save(notebook, path: Path) -> None:
    """Write a test's starting notebook, past any patched `nbformat.write`."""
    path.write_text(nbformat.writes(notebook), encoding="utf-8")


def _sources(path: Path) -> list[str]:
    return [cell.source for cell in read_notebook_file(path).cells]


class _Watch:
    def __init__(self):
        self.path: Path | None = None
        self.seen: list[list[str]] = []


@pytest.fixture
def watched_writes(monkeypatch):
    """Read the target path at the moment a notebook is being written, as a
    concurrent reader would."""
    watch = _Watch()
    real_write = nbformat.write

    def write(notebook, handle, *args, **kwargs):
        watch.seen.append(_sources(watch.path))
        return real_write(notebook, handle, *args, **kwargs)

    monkeypatch.setattr(utils.nbformat, "write", write)
    return watch


def test_while_it_is_written_the_path_holds_the_old_notebook(tmp_path, watched_writes):
    path = tmp_path / "notebook.ipynb"
    _save(_notebook("old"), path)
    watched_writes.path = path

    write_notebook_file(path, _notebook("new"))

    assert watched_writes.seen == [["old"]]
    assert _sources(path) == ["new"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notebook.ipynb"]


@pytest.mark.asyncio
async def test_overwrite_cell_source_writes_the_same_way(tmp_path, watched_writes):
    path = tmp_path / "notebook.ipynb"
    _save(_notebook("1 + 1"), path)
    watched_writes.path = path

    await OverwriteCellSourceTool()._overwrite_cell_file(str(path), 0, "(1 + 1) * 2")

    assert watched_writes.seen == [["1 + 1"]]
    assert _sources(path) == ["(1 + 1) * 2"]


def test_a_write_that_fails_leaves_the_notebook_and_no_stray_file(tmp_path, monkeypatch):
    path = tmp_path / "notebook.ipynb"
    _save(_notebook("old"), path)

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(utils.nbformat, "write", fail)
    with pytest.raises(OSError, match="disk full"):
        write_notebook_file(path, _notebook("new"))

    assert _sources(path) == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notebook.ipynb"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_notebook_keeps_its_permissions(tmp_path):
    path = tmp_path / "notebook.ipynb"
    _save(_notebook("old"), path)
    os.chmod(path, 0o640)

    write_notebook_file(path, _notebook("new"))

    assert os.stat(path).st_mode & 0o7777 == 0o640


def test_nothing_else_writes_a_notebook_in_place():
    """`nbformat.write` is called in one place: the rename-based writer."""
    callers = []
    for source in PACKAGE.rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "write"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "nbformat"
                ):
                    callers.append(f"{source.relative_to(PACKAGE)}:{function.name}")
    assert callers == ["utils.py:write_notebook_file"]


def test_no_notebook_read_is_retried():
    """A read that could catch a write half-done was retried; none can now."""
    for source in PACKAGE.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "does not appear to be JSON" not in text, source


def test_each_jupyter_server_of_the_session_has_its_own_notebooks(content_roots):
    """Two servers on one directory write each other's files: a notebook room
    of one polls the file, merges what the other wrote and saves it again."""
    roots = list(content_roots.values())
    assert len({root.resolve() for root in roots}) == len(roots)
    for root in roots:
        assert (root / "notebook.ipynb").is_file()
