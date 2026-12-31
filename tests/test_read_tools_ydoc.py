# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""
Tests for YDoc-first reads and the non-collaborative file fallback path.

Regression tests for #297: in JUPYTER_SERVER mode, read_cell/read_notebook
unconditionally read the notebook file from disk, so a write that already
landed in the live YDoc (via overwrite_cell_source or any other mutation
tool, which all check the YDoc first through get_notebook_model()) is
invisible to a read until the autosave debounce flushes it to disk.

Follows this repo's own pattern (see test_clear_cell_output.py) of driving
the tool's execute() directly with a NotebookModel-shaped fake, rather than
requiring a live collaborative session.

Launch the tests:
```
$ pytest tests/test_read_tools_ydoc.py -v
```
"""

import contextlib
from types import SimpleNamespace

import nbformat
import pytest

import jupyter_mcp_server.tools.jupyter_cite_prompt as jupyter_cite_prompt_module
import jupyter_mcp_server.tools.read_cell_tool as read_cell_tool_module
import jupyter_mcp_server.tools.read_notebook_tool as read_notebook_tool_module
from jupyter_mcp_server.jupyter_extension.context import get_server_context
from jupyter_mcp_server.tools import (
    overwrite_cell_source_tool as overwrite_cell_source_tool_module,
)
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.jupyter_cite_prompt import JupyterCitePrompt
from jupyter_mcp_server.tools.overwrite_cell_source_tool import OverwriteCellSourceTool
from jupyter_mcp_server.tools.read_cell_tool import ReadCellTool
from jupyter_mcp_server.tools.read_notebook_tool import ReadNotebookTool


def _write_notebook(path, sources):
    nb = nbformat.v4.new_notebook()
    for source in sources:
        nb.cells.append(nbformat.v4.new_code_cell(source=source))
    with open(path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)


class _FakeNotebookModel:
    """Minimal stand-in for jupyter_nbmodel_client.NotebookModel: only the
    as_dict() surface the read tools consume."""

    def __init__(self, sources):
        self._sources = sources

    def as_dict(self):
        return {
            "cells": [
                {
                    "cell_type": "code",
                    "source": source,
                    "metadata": {},
                    "execution_count": None,
                    "outputs": [],
                }
                for source in self._sources
            ],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        }


class _NoContentsManager:
    """contents_manager stand-in that fails the test if it is ever called,
    proving the YDoc branch short-circuits the file read entirely."""

    async def get(self, *args, **kwargs):
        raise AssertionError(
            "contents_manager.get() must not run when the live YDoc has an open room"
        )


class _FileContentsManager:
    """contents_manager stand-in that reads the real file under tmp_path,
    for the no-YDoc-room fallback path."""

    def __init__(self, root):
        self._root = root

    async def get(self, path, content=True, type="notebook"):
        with open(str(self._root / path), encoding="utf-8") as f:
            nb = nbformat.read(f, as_version=4)
        return {"content": nb}


def _fake_get_notebook_model(nb_model):
    async def _fake(serverapp, notebook_path):
        return nb_model

    return _fake


class _FakeServerApp:
    def __init__(self, root_dir):
        self.root_dir = root_dir


@pytest.fixture(autouse=True)
def _reset_context():
    yield
    get_server_context().reset()


class TestReadCellToolYDocFirst:
    def setup_method(self):
        self.tool = ReadCellTool()

    @pytest.mark.asyncio
    async def test_reads_live_ydoc_over_stale_file(self, tmp_path, monkeypatch):
        """A write already in the YDoc must be visible, not the stale file."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["OLD_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            read_cell_tool_module, "resolve_notebook_path", lambda nm, name: ("nb.ipynb", None)
        )
        monkeypatch.setattr(
            read_cell_tool_module,
            "get_notebook_model",
            _fake_get_notebook_model(_FakeNotebookModel(["NEW_SOURCE"])),
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_NoContentsManager(),
            notebook_manager=None,
            cell_index=0,
        )

        joined = "\n".join(result)
        assert "NEW_SOURCE" in joined
        assert "OLD_SOURCE" not in joined

    @pytest.mark.asyncio
    async def test_falls_back_to_file_when_no_ydoc_room(self, tmp_path, monkeypatch):
        """No collaborative session open -> unchanged fallback to the on-disk file."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["FILE_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            read_cell_tool_module, "resolve_notebook_path", lambda nm, name: ("nb.ipynb", None)
        )
        monkeypatch.setattr(
            read_cell_tool_module, "get_notebook_model", _fake_get_notebook_model(None)
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_FileContentsManager(tmp_path),
            notebook_manager=None,
            cell_index=0,
        )

        assert "FILE_SOURCE" in "\n".join(result)

    @pytest.mark.asyncio
    async def test_out_of_range_negative_cell_index_returns_message(self, tmp_path, monkeypatch):
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            read_cell_tool_module, "resolve_notebook_path", lambda nm, name: ("nb.ipynb", None)
        )
        monkeypatch.setattr(
            read_cell_tool_module,
            "get_notebook_model",
            _fake_get_notebook_model(_FakeNotebookModel(["ONLY_CELL"])),
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_NoContentsManager(),
            notebook_manager=None,
            cell_index=-999,
        )

        assert result == "Cell index -999 is out of range. Notebook has 1 cells."


class TestCellMutationFileFallback:
    """Exercise cell mutation against a notebook with no collaborative room."""

    def setup_method(self):
        self.tool = OverwriteCellSourceTool()

    @pytest.mark.asyncio
    async def test_overwrite_cell_updates_file_without_ydoc(self, tmp_path, monkeypatch):
        notebook_path = tmp_path / "nb.ipynb"
        _write_notebook(str(notebook_path), ["FILE_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            overwrite_cell_source_tool_module,
            "get_notebook_model",
            _fake_get_notebook_model(None),
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_FileContentsManager(tmp_path),
            notebook_manager=_FakeNotebookManager("nb", "nb.ipynb"),
            cell_index=0,
            cell_source="UPDATED_SOURCE",
            notebook_name="nb",
        )

        assert "UPDATED_SOURCE" in result
        with open(notebook_path, encoding="utf-8") as f:
            notebook = nbformat.read(f, as_version=4)
        assert notebook.cells[0].source == "UPDATED_SOURCE"


class _FakeNotebookManager:
    """Minimal stand-in covering only what read_notebook needs: membership
    and path lookup for one fixed notebook name."""

    def __init__(self, name, path):
        self._name = name
        self._path = path

    def __contains__(self, name):
        return name == self._name

    def get_notebook_path(self, name):
        return self._path

    def get_code_sandbox_id(self, name):
        return None


class TestReadNotebookToolYDocFirst:
    def setup_method(self):
        self.tool = ReadNotebookTool()

    @pytest.mark.asyncio
    async def test_reads_live_ydoc_over_stale_file(self, tmp_path, monkeypatch):
        """Same staleness regression as read_cell, for the whole-notebook read."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["OLD_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            read_notebook_tool_module,
            "get_notebook_model",
            _fake_get_notebook_model(_FakeNotebookModel(["NEW_SOURCE"])),
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_NoContentsManager(),
            notebook_manager=_FakeNotebookManager("nb", "nb.ipynb"),
            notebook_name="nb",
            limit=100,
        )

        assert "NEW_SOURCE" in result
        assert "OLD_SOURCE" not in result

    @pytest.mark.asyncio
    async def test_falls_back_to_file_when_no_ydoc_room(self, tmp_path, monkeypatch):
        """No collaborative session open -> unchanged fallback to the on-disk file."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["FILE_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            read_notebook_tool_module, "get_notebook_model", _fake_get_notebook_model(None)
        )

        result = await self.tool.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_FileContentsManager(tmp_path),
            notebook_manager=_FakeNotebookManager("nb", "nb.ipynb"),
            notebook_name="nb",
            limit=100,
        )

        assert "FILE_SOURCE" in result


class TestJupyterCitePromptYDocFirst:
    def setup_method(self):
        self.prompt = JupyterCitePrompt()

    @pytest.mark.asyncio
    async def test_cites_live_ydoc_over_stale_file(self, tmp_path, monkeypatch):
        """An edited cell and one not yet saved are both cited from the YDoc."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["OLD_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            jupyter_cite_prompt_module,
            "get_notebook_model",
            _fake_get_notebook_model(_FakeNotebookModel(["NEW_SOURCE", "UNSAVED_CELL"])),
        )

        [message] = await self.prompt.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_NoContentsManager(),
            notebook_manager=_FakeNotebookManager("nb", "nb.ipynb"),
            cell_indices="0-1",
            notebook_name="nb",
            prompt="explain",
        )

        assert "NEW_SOURCE" in message.content.text
        assert "UNSAVED_CELL" in message.content.text
        assert "OLD_SOURCE" not in message.content.text

    @pytest.mark.asyncio
    async def test_falls_back_to_file_when_no_ydoc_room(self, tmp_path, monkeypatch):
        """No collaborative session open -> unchanged fallback to the on-disk file."""
        _write_notebook(str(tmp_path / "nb.ipynb"), ["FILE_SOURCE"])
        get_server_context().update(
            context_type="JUPYTER_SERVER", serverapp=_FakeServerApp(str(tmp_path))
        )
        monkeypatch.setattr(
            jupyter_cite_prompt_module,
            "get_notebook_model",
            _fake_get_notebook_model(None),
        )

        [message] = await self.prompt.execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_FileContentsManager(tmp_path),
            notebook_manager=_FakeNotebookManager("nb", "nb.ipynb"),
            cell_indices="0",
            notebook_name="nb",
            prompt="explain",
        )

        assert "FILE_SOURCE" in message.content.text


class _RemoteNotebookManager(_FakeNotebookManager):
    """The MCP_SERVER-mode manager: the notebook is reached through its
    connection, which yields *model* or raises it."""

    def __init__(self, name, path, model):
        super().__init__(name, path)
        self._model = model

    @contextlib.asynccontextmanager
    async def get_notebook_connection(self, name):
        if isinstance(self._model, Exception):
            raise self._model
        yield self._model


def _server_client_with_saved(source):
    """A JupyterServerClient stand-in whose Contents API answers the saved file."""
    saved = _FakeNotebookModel([source]).as_dict()
    return SimpleNamespace(
        contents=SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(content=saved))
    )


class TestJupyterCitePromptRemote:
    """The same in MCP_SERVER mode, where the open notebook is reached through
    the notebook connection and the file through the Contents API."""

    async def _cite(self, model):
        return await JupyterCitePrompt().execute(
            mode=ServerMode.MCP_SERVER,
            sandbox_server_client=_server_client_with_saved("OLD_SOURCE"),
            notebook_manager=_RemoteNotebookManager("nb", "nb.ipynb", model),
            cell_indices="0-",
            notebook_name="nb",
            prompt="explain",
        )

    @pytest.mark.asyncio
    async def test_cites_open_notebook_over_stale_file(self):
        """An edited cell and one not yet saved are both cited."""
        [message] = await self._cite(_FakeNotebookModel(["NEW_SOURCE", "UNSAVED_CELL"]))

        assert "NEW_SOURCE" in message.content.text
        assert "UNSAVED_CELL" in message.content.text
        assert "OLD_SOURCE" not in message.content.text

    @pytest.mark.asyncio
    async def test_unreachable_notebook_is_an_error_not_the_saved_file(self):
        """As for read_cell: the saved file may be out of date, and nothing in
        the citation would say so."""
        with pytest.raises(RuntimeError, match="did not sync"):
            await self._cite(RuntimeError("Notebook nb.ipynb failed to load: did not sync"))
