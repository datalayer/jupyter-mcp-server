# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`tasks/cancel` interrupts the kernel, and the task keeps what the cell
printed.

Cancelling the wait for a cell the instant the interrupt is sent throws away
what the cancel was meant to keep: the interrupt makes the kernel raise, the
tool collects what the cell printed, and a cancellation racing that leaves a
task with nothing in it, which reads as "the cell produced nothing".

So the kernel is interrupted first, and the tool is given a moment to hand
back its output. The wait for the cell is woken by the end of the execution,
so that moment is short. A cell that does not stop is cancelled, and the task
answers what it had printed so far.

The loop is the real one (`execute_cell_with_forced_sync`) and so is the
Tasks extension; only the kernel is stood in for.

Launch the tests:
```
$ pytest tests/test_a_cancelled_cell_hands_back_what_it_printed.py -v
```
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from reactor import PluginManifest
from reactor_mcp_server import McpExtension, tool

from jupyter_mcp_server.extensions import ExtensionManager
from jupyter_mcp_server.utils import execute_cell_with_forced_sync, safe_extract_outputs
from tests.task_clients import SHAPES, connected, text_of

PRINTED = [
    {"output_type": "stream", "name": "stdout", "text": "tick 1\n"},
    {"output_type": "stream", "name": "stdout", "text": "tick 2\n"},
]


class Kernel:
    """A kernel running a cell that prints and then goes on, until it is
    interrupted, or for good when it takes no interrupt."""

    def __init__(self, stops: bool = True) -> None:
        self.stops = stops
        self.interrupts = 0
        self.printed = threading.Event()
        self.ended = threading.Event()

    def interrupt(self) -> None:
        self.interrupts += 1
        if self.stops:
            self.ended.set()


class Notebook:
    def __init__(self, kernel: Kernel) -> None:
        self._kernel = kernel
        self._cell: dict = {"source": "while True: tick()", "outputs": []}

    def __getitem__(self, index):
        return self._cell

    def execute_cell(self, cell_index, kernel, timeout=None):
        self._cell["outputs"] = list(PRINTED)
        self._kernel.printed.set()
        self._kernel.ended.wait(30)
        self._cell["outputs"] = [
            *PRINTED,
            {"output_type": "error", "ename": "KeyboardInterrupt", "evalue": "", "traceback": []},
        ]
        return {"status": "error", "execution_count": 1}


class Cells(McpExtension):
    """One tool that runs a cell the way `execute_cell` does."""

    def __init__(self, kernel: Kernel) -> None:
        self.kernel = kernel

    def manifest(self) -> PluginManifest:
        return PluginManifest(name="cells", version="1.0.0")

    @tool(task="optional")
    async def run_cell(self) -> list[str]:
        """Run the cell."""
        notebook = Notebook(self.kernel)
        await execute_cell_with_forced_sync(notebook, 0, self.kernel, timeout_seconds=60)
        return [str(output) for output in safe_extract_outputs(notebook[0]["outputs"])]


def _server(kernel: Kernel):
    manager = ExtensionManager()
    manager.register(Cells(kernel))
    return manager.host.build().server


async def _cancel_once_it_printed(session, kernel: Kernel) -> tuple[dict, float]:
    task_id = await session.call_as_task("run_cell")
    await asyncio.to_thread(kernel.printed.wait, 10)
    # One turn of the loop that watches the cell, so what it printed is kept.
    await asyncio.sleep(1.2)
    started = asyncio.get_running_loop().time()
    await session.request("tasks/cancel", {"taskId": task_id})
    took = asyncio.get_running_loop().time() - started
    return await session.ended(task_id) if kernel.stops else await session.get(task_id), took


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_an_interrupted_cell_hands_back_all_it_printed(shape):
    kernel = Kernel()
    async with connected(_server(kernel), shape) as session:
        task, took = await _cancel_once_it_printed(session, kernel)

    assert kernel.interrupts == 1
    # The tool returned inside the moment it was given: the task carries the
    # whole output, the interrupt included.
    assert task["status"] == "completed"
    assert "tick 1" in text_of(task["result"]) and "tick 2" in text_of(task["result"])
    assert "KeyboardInterrupt" in text_of(task["result"])
    # Woken by the end of the execution, not by the next tick of a sleep.
    assert took < 0.5


@pytest.mark.asyncio
async def test_a_cell_that_does_not_stop_is_cancelled_with_what_it_printed():
    kernel = Kernel(stops=False)
    try:
        async with connected(_server(kernel)) as session:
            task, took = await _cancel_once_it_printed(session, kernel)
    finally:
        kernel.ended.set()

    assert kernel.interrupts == 1
    assert task["status"] == "cancelled"
    assert text_of(task["result"]) == "tick 1\ntick 2\n"
    # The two seconds the tool is given, and no more.
    assert 1.5 < took < 3.5
