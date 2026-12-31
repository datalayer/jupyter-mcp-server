# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Every loop that waits for a cell says how to stop it, keeps what it
printed, and is woken by the end of the cell.

`execute_cell(stream=True)` runs its own monitor loop: the mode for
long-running cells, and so the one most likely to be cancelled. It once
registered no interrupt and kept no output, so cancelling there left the
kernel running and the task empty. Both loops are measured the same way here:
the same fake kernel, the same cell printing twice.

Launch the tests:
```
$ pytest tests/test_execute_records_into_the_task.py -v
```
"""

from __future__ import annotations

import contextlib
import threading
import time

import pytest

from jupyter_mcp_server import utils
from jupyter_mcp_server.cell_ids import UnknownCellId
from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from jupyter_mcp_server.utils import execute_cell_with_forced_sync

TWO_OUTPUTS = [
    {"output_type": "stream", "name": "stdout", "text": "one\n"},
    {"output_type": "stream", "name": "stdout", "text": "two\n"},
]


class FakeKernel:
    def __init__(self):
        self.interrupted = False

    def interrupt(self):
        self.interrupted = True


class FakeNotebook:
    """A cell that prints twice, a moment after it starts.

    The delay is what makes the outputs *arrive* rather than be there from
    the beginning: a loop that only ever sees a finished cell would keep
    the same thing either way, and prove nothing about streaming.
    """

    def __init__(self, cell, before=1.2, after=1.2):
        self._cell = cell
        self._before = before
        self._after = after

    def __len__(self):
        return 1

    def __getitem__(self, index):
        return self._cell

    def execute_cell(self, cell_index, kernel, timeout=None):
        time.sleep(self._before)
        self._cell["outputs"] = list(TWO_OUTPUTS)
        time.sleep(self._after)
        return {"status": "ok", "execution_count": 1}

    @property
    def _doc(self):
        return _Doc(self._cell)


class _Doc:
    def __init__(self, cell):
        self._cell = cell

    @property
    def _ycells(self):
        return [self._cell]


class FakeNotebookManager:
    def __init__(self, notebook, kernel):
        self._notebook = notebook
        self._kernel = kernel

    def get_current_notebook(self):
        return "default"

    def get_code_sandbox_id(self, notebook_name):
        return "kernel-1"

    def get_code_sandbox(self, notebook_name):
        return self._kernel

    @contextlib.asynccontextmanager
    async def _connection(self):
        yield self._notebook

    def get_current_connection(self):
        return self._connection()


class RunningTask:
    """What a tool is given by `current_task()` while it runs as a task."""

    def __init__(self):
        self.stops = []
        self.kept = None
        self.recorded = threading.Event()

    def on_cancel(self, stop):
        self.stops.append(stop)

    async def partial(self, result):
        self.kept = result
        self.recorded.set()


@pytest.fixture
def running_task(monkeypatch):
    """The task this call is running as."""
    task = RunningTask()
    monkeypatch.setattr(utils, "current_task", lambda: task)
    return task


async def _streaming(kernel, notebook):
    await ExecuteCellTool().execute(
        mode=ServerMode.MCP_SERVER,
        notebook_manager=FakeNotebookManager(notebook, kernel),
        cell_index=0,
        timeout_seconds=30,
        stream=True,
        progress_interval=1,
        ensure_code_sandbox_alive_fn=lambda: kernel,
    )


async def _non_streaming(kernel, notebook):
    await execute_cell_with_forced_sync(
        notebook, 0, kernel, timeout_seconds=30, progress_interval=1
    )


PATHS = pytest.mark.parametrize(
    "path", [_streaming, _non_streaming], ids=["streaming", "non-streaming"]
)


@pytest.mark.asyncio
@PATHS
async def test_the_loop_says_how_to_stop_the_cell_and_keeps_what_it_printed(running_task, path):
    kernel = FakeKernel()
    await path(kernel, FakeNotebook({"source": "print()", "outputs": []}))

    # Output first: a regression in keeping it is otherwise masked by the
    # interrupt assertion failing before it, and the two are separate bugs.
    assert running_task.kept == {
        "content": [{"type": "text", "text": "one\n"}, {"type": "text", "text": "two\n"}]
    }
    assert len(running_task.stops) == 1, "no way to stop the cell"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_partial_and_final_outputs_follow_the_cell(monkeypatch, running_task, stream, when):
    """A collaborator inserts a cell while the hook or the kernel is running."""

    class Notebook(list):
        @property
        def cell_ids(self):
            return [cell["id"] for cell in self]

        def execute_cell(self, cell_index, kernel, timeout=None):
            cell = self[cell_index]
            assert cell["id"] == "running"
            if when == "during":
                other = {"id": "other", "source": cell["source"], "outputs": TWO_OUTPUTS[1:]}
                self.insert(0, other)
            cell["outputs"] = TWO_OUTPUTS[:1]
            assert running_task.recorded.wait(5)
            return {"status": "ok", "execution_count": 1}

    notebook = Notebook([{"id": "running", "source": "print(x)", "outputs": []}])

    async def insert_before_execution(event, **kwargs):
        if event == HookEvent.BEFORE_EXECUTE and when == "before":
            notebook.insert(0, {"id": "other", "source": "print(y)", "outputs": TWO_OUTPUTS[1:]})
        return {}

    monkeypatch.setattr(HookRegistry.get_instance(), "fire", insert_before_execution)
    kernel = FakeKernel()
    result = await ExecuteCellTool().execute(
        mode=ServerMode.MCP_SERVER,
        notebook_manager=FakeNotebookManager(notebook, kernel),
        cell_index=0,
        stream=stream,
        ensure_code_sandbox_alive_fn=lambda: kernel,
    )

    assert running_task.kept == {"content": [{"type": "text", "text": "one\n"}]}
    assert result == ["one\n"]


def test_a_cell_replaced_during_lookup_does_not_supply_outputs():
    class Notebook(list):
        @property
        def cell_ids(self):
            ids = [cell["id"] for cell in self]
            self[1] = {"id": "replacement", "outputs": TWO_OUTPUTS}
            return ids

    notebook = Notebook([{"id": "other"}, {"id": "running"}])
    with pytest.raises(UnknownCellId, match="running"):
        utils.cell_outputs(notebook, 0, "running")


@pytest.mark.asyncio
@PATHS
async def test_what_stops_the_cell_is_the_kernel_s_interrupt(running_task, path):
    """Registering something that is not the kernel's interrupt would
    satisfy the check above and stop nothing."""
    kernel = FakeKernel()
    await path(kernel, FakeNotebook({"source": "print()", "outputs": []}))

    assert kernel.interrupted is False
    await running_task.stops[0]()
    assert kernel.interrupted is True


@pytest.mark.asyncio
@PATHS
async def test_a_plain_call_has_no_task_and_needs_none(path):
    await path(FakeKernel(), FakeNotebook({"source": "print()", "outputs": []}, 0.1, 0.1))


@pytest.mark.asyncio
@PATHS
async def test_the_loop_is_woken_by_the_end_of_the_cell(path):
    """A cell that ends is noticed at once: the wait is for the execution,
    not for the next tick of a one-second sleep."""
    started = time.perf_counter()
    await path(FakeKernel(), FakeNotebook({"source": "print()", "outputs": []}, 0.1, 0.1))
    assert time.perf_counter() - started < 0.8
