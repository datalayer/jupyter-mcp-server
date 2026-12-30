# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""execute_cell writes the outputs to the cell it ran, wherever that cell is now.

In JUPYTER_SERVER mode, a notebook nobody has open is read from its file, its
cell is run, and the outputs are written back to the file. Other tool calls are
served while the cell runs, so by then the cell may have another index, or be
gone.
"""

import asyncio
import json
from types import SimpleNamespace

import nbformat
import pytest

from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.delete_cell_tool import DeleteCellTool
from jupyter_mcp_server.tools.edit_cell_source_tool import EditCellSourceTool
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from jupyter_mcp_server.tools.insert_cell_tool import InsertCellTool


class _SlowStack:
    """An execution that stays pending until *finished* is set."""

    def __init__(self):
        self.started = asyncio.Event()
        self.finished = False

    def put(self, kernel_id, code, metadata):
        self.started.set()
        return "request-id"

    def get(self, kernel_id, request_id):
        if not self.finished:
            return None
        return {
            "status": "ok",
            "execution_count": 7,
            "outputs": json.dumps([{"output_type": "stream", "name": "stdout", "text": "ran\n"}]),
        }


class _KernelManager:
    def list_kernels(self):
        return [{"id": "kernel-1"}]


@pytest.fixture
def run_while(monkeypatch, tmp_path):
    """Run cell 1 of a notebook, and *edit* the notebook before the cell ends."""

    async def _run_while(edit, nbformat_minor=5):
        path = tmp_path / "notebook.ipynb"
        cells = [nbformat.v4.new_code_cell(source) for source in ("first", "slow", "last")]
        if nbformat_minor < 5:
            for cell in cells:
                del cell["id"]
        notebook = nbformat.v4.new_notebook(cells=cells, nbformat_minor=nbformat_minor)
        nbformat.write(notebook, path)

        stack = _SlowStack()
        serverapp = SimpleNamespace(
            root_dir=str(tmp_path),
            web_app=SimpleNamespace(
                settings={"file_id_manager": SimpleNamespace(get_id=lambda _path: "file-id")}
            ),
            extension_manager=SimpleNamespace(
                extension_apps={"jupyter_server_nbmodel": [SimpleNamespace(_execution_stack=stack)]}
            ),
        )
        monkeypatch.setattr(
            "jupyter_mcp_server.jupyter_extension.context.get_server_context",
            lambda: SimpleNamespace(serverapp=serverapp),
        )
        manager = NotebookManager()
        manager.add_notebook("nb", {"id": "kernel-1"}, server_url="local", path="notebook.ipynb")
        manager.set_current_notebook("nb")
        common = {
            "mode": ServerMode.JUPYTER_SERVER,
            "contents_manager": object(),
            "notebook_manager": manager,
        }

        execution = asyncio.create_task(
            ExecuteCellTool().execute(**common, kernel_manager=_KernelManager(), cell_index=1)
        )
        await stack.started.wait()
        await edit(common)
        stack.finished = True

        assert await execution == ["ran\n"]
        return {
            cell.source: (cell.execution_count, [output.text for output in cell.outputs])
            for cell in nbformat.read(path, as_version=4).cells
        }

    return _run_while


RAN = (7, ["ran\n"])
UNTOUCHED = (None, [])


async def _insert_above(common):
    await InsertCellTool().execute(**common, cell_index=0, cell_type="code", cell_source="new")


async def _delete_it(common):
    await DeleteCellTool().execute(**common, cell_indices=[1])


async def _edit_it(common):
    await EditCellSourceTool().execute(
        **common, cell_index=1, old_string="slow", new_string="edited"
    )


async def _leave_it(common):
    pass


@pytest.mark.asyncio
async def test_a_cell_inserted_above_does_not_receive_the_outputs(run_while):
    assert await run_while(_insert_above) == {
        "new": UNTOUCHED,
        "first": UNTOUCHED,
        "slow": RAN,
        "last": UNTOUCHED,
    }


@pytest.mark.asyncio
async def test_the_outputs_of_a_deleted_cell_go_nowhere(run_while):
    assert await run_while(_delete_it) == {"first": UNTOUCHED, "last": UNTOUCHED}


@pytest.mark.asyncio
async def test_a_cell_edited_while_it_runs_keeps_its_outputs(run_while):
    assert await run_while(_edit_it) == {"first": UNTOUCHED, "edited": RAN, "last": UNTOUCHED}


@pytest.mark.asyncio
async def test_a_notebook_without_cell_ids_still_gets_its_outputs(run_while):
    """nbformat 4.4 and older have no cell ids: the index is all there is."""
    assert await run_while(_leave_it, nbformat_minor=4) == {
        "first": UNTOUCHED,
        "slow": RAN,
        "last": UNTOUCHED,
    }


@pytest.mark.asyncio
async def test_without_cell_ids_another_cell_does_not_receive_the_outputs(run_while):
    outputs = await run_while(_insert_above, nbformat_minor=4)
    assert outputs["first"] == UNTOUCHED
