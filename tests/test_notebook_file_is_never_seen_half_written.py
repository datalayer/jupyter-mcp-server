# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A notebook file is never read half-written, and no read is retried.

`overwrite_cell_source` once read an empty notebook ("Notebook does not appear
to be JSON: ''") because the test session's Jupyter servers all served one
directory: a notebook room of one server polled the file another server had
written, merged it and saved it back, and Jupyter saves by rewriting the file
in place. Each server now serves its own copy of the notebooks.

Inside one server, a tool reads and writes a notebook file synchronously, on
the event loop's thread: no other call of the server runs in between, so none
sees a write half-done, and nothing has to read twice. The file is written in
place, so it keeps its inode: owner, group, ACLs and the read-only bit hold.
"""

import ast
import inspect
import json
import os
import sys
from pathlib import Path

import nbformat
import pytest
from nbformat.reader import NotJSONError

from jupyter_mcp_server import utils
from jupyter_mcp_server.tools import execute_cell_tool, overwrite_cell_source_tool
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from jupyter_mcp_server.tools.overwrite_cell_source_tool import OverwriteCellSourceTool
from jupyter_mcp_server.utils import read_notebook_file, write_notebook_file

PACKAGE = Path(utils.__file__).parent


def _notebook(source: str):
    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(source))
    return notebook


def _sources(path: Path) -> list[str]:
    return [cell.source for cell in read_notebook_file(path).cells]


def test_reading_and_writing_never_hand_the_loop_to_another_call():
    """Synchronous: no other coroutine of the server runs while a notebook
    file is read or written, so none can see it half-written."""
    assert not inspect.iscoroutinefunction(read_notebook_file)
    assert not inspect.iscoroutinefunction(write_notebook_file)


def test_nothing_else_writes_a_notebook():
    """`nbformat.write` is called in one place: `write_notebook_file`."""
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


@pytest.mark.asyncio
async def test_execute_cell_reads_a_notebook_once(monkeypatch):
    calls = []

    def unreadable(path):
        calls.append(path)
        raise NotJSONError("Notebook does not appear to be JSON: ''")

    monkeypatch.setattr(execute_cell_tool, "read_notebook_file", unreadable)
    with pytest.raises(NotJSONError):
        await ExecuteCellTool()._read_notebook_file("notebook.ipynb")
    assert calls == ["notebook.ipynb"]


@pytest.mark.asyncio
async def test_overwrite_cell_source_reads_a_notebook_once(monkeypatch):
    calls = []

    def unreadable(path):
        calls.append(path)
        raise NotJSONError("Notebook does not appear to be JSON: ''")

    monkeypatch.setattr(overwrite_cell_source_tool, "read_notebook_file", unreadable)
    with pytest.raises(NotJSONError):
        await OverwriteCellSourceTool()._overwrite_cell_file("notebook.ipynb", 0, "x")
    assert calls == ["notebook.ipynb"]


def test_the_notebook_is_written_in_place(tmp_path):
    """The same file, so its owner, group and ACLs are untouched."""
    path = tmp_path / "notebook.ipynb"
    write_notebook_file(path, _notebook("old"))
    before = os.stat(path)

    write_notebook_file(path, _notebook("new"))

    after = os.stat(path)
    assert (after.st_ino, after.st_dev) == (before.st_ino, before.st_dev)
    assert _sources(path) == ["new"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notebook.ipynb"]


@pytest.mark.skipif(
    sys.platform != "win32" and os.geteuid() == 0, reason="root writes read-only files"
)
def test_a_read_only_notebook_is_refused_and_left_unchanged(tmp_path):
    path = tmp_path / "notebook.ipynb"
    write_notebook_file(path, _notebook("old"))
    os.chmod(path, 0o444)
    try:
        with pytest.raises(PermissionError):
            write_notebook_file(path, _notebook("new"))
        assert _sources(path) == ["old"]
    finally:
        os.chmod(path, 0o644)


@pytest.mark.asyncio
async def test_a_notebook_that_cannot_be_encoded_is_left_unchanged(tmp_path):
    """Half an emoji in an output is valid JSON but has no UTF-8 form. An edit
    of another cell raises, and must not leave an empty file behind."""
    path = tmp_path / "notebook.ipynb"
    notebook = _notebook("old")
    notebook.cells[0].outputs = [nbformat.v4.new_output("stream", text="cut \ud83d")]
    notebook.cells.append(nbformat.v4.new_markdown_cell("notes"))
    path.write_text(json.dumps(notebook), encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(UnicodeEncodeError):
        await OverwriteCellSourceTool()._overwrite_cell_file(str(path), 1, "new")

    assert path.read_bytes() == before


def test_a_notebook_that_cannot_be_serialized_is_left_unchanged(tmp_path):
    path = tmp_path / "notebook.ipynb"
    write_notebook_file(path, _notebook("old"))
    unserializable = _notebook("new")
    unserializable.metadata["value"] = object()

    with pytest.raises(TypeError):
        write_notebook_file(path, unserializable)

    assert _sources(path) == ["old"]


@pytest.mark.skipif(sys.platform == "win32", reason="MAX_PATH under the pytest temp root")
def test_a_notebook_with_a_long_name_is_written(tmp_path):
    path = tmp_path / ("n" * 243 + ".ipynb")
    assert len(path.name.encode()) == 249
    write_notebook_file(path, _notebook("old"))

    write_notebook_file(path, _notebook("new"))

    assert _sources(path) == ["new"]


def test_each_jupyter_server_of_the_session_has_its_own_notebooks(content_roots):
    """Two servers on one directory write each other's files: a notebook room
    of one polls the file, merges what the other wrote and saves it again."""
    roots = list(content_roots.values())
    assert len({root.resolve() for root in roots}) == len(roots)
    for root in roots:
        assert (root / "notebook.ipynb").is_file()
