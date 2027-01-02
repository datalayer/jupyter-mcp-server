# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`execute_code` on a selected sandbox leaves the event loop free.

A run blocks until the sandbox has answered, which may take minutes. On the
event loop it stops the whole server for as long: no other call, no ping, and no
`tasks/cancel` for the run itself. In a thread, the runs still take turns.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from jupyter_mcp_sandboxes.extension import SandboxesExtension

from jupyter_mcp_server.utils import is_code_sandbox_busy


class Client:
    """A sandbox whose runs last until `release` is set."""

    def __init__(self, name: str):
        self.name = name
        self.started = threading.Event()
        self.release = threading.Event()
        self.released: list[bool] = []
        self.running = 0
        self.most_running = 0

    def interrupt(self):
        self.release.set()
        return True

    def execute_code_streaming(self, code, timeout):
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        self.started.set()
        # Bounded, so that a blocked event loop fails the test and does not hang it.
        self.released.append(self.release.wait(timeout=2))
        self.running -= 1
        yield SimpleNamespace(line=f"{code} on {self.name}", error=False)


@pytest.fixture
def extension():
    extension = SandboxesExtension()
    extension.sandboxes._sandboxes = {"a": Client("a"), "b": Client("b")}
    extension.sandboxes.use("a")
    return extension


async def _started(client: Client) -> None:
    while not client.started.is_set():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_the_event_loop_runs_while_the_sandbox_does(extension):
    client = extension.sandboxes.get_active()
    call = asyncio.create_task(extension.intercept_execute_code("x", timeout=10))
    await _started(client)

    client.release.set()

    assert await call == ["x on a\n"]
    assert client.released == [True]


@pytest.mark.asyncio
async def test_two_runs_on_one_sandbox_take_turns(extension):
    client = extension.sandboxes.get_active()
    calls = [
        asyncio.create_task(extension.intercept_execute_code(code, timeout=10)) for code in "xy"
    ]
    await _started(client)
    await asyncio.sleep(0.1)
    client.release.set()

    assert await asyncio.gather(*calls) == [["x on a\n"], ["y on a\n"]]
    assert client.most_running == 1


@pytest.mark.asyncio
async def test_a_waiting_run_keeps_the_sandbox_it_was_sent_to(extension):
    client = extension.sandboxes.get_active()
    calls = [
        asyncio.create_task(extension.intercept_execute_code(code, timeout=10)) for code in "xy"
    ]
    await _started(client)
    extension.sandboxes.use("b")
    client.release.set()

    assert await asyncio.gather(*calls) == [["x on a\n"], ["y on a\n"]]


@pytest.mark.asyncio
async def test_a_cancelled_call_leaves_the_sandbox_busy_until_its_run_ends(extension):
    client = extension.sandboxes.get_active()
    call = asyncio.create_task(extension.intercept_execute_code("x", timeout=10))
    await _started(client)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert is_code_sandbox_busy(client)
    client.release.set()
    assert await extension.intercept_execute_code("y", timeout=10) == ["y on a\n"]
    assert client.most_running == 1


@pytest.mark.asyncio
async def test_cancelling_the_task_of_a_run_interrupts_the_sandbox(extension, monkeypatch):
    client = extension.sandboxes.get_active()
    on_cancel = []
    task = SimpleNamespace(on_cancel=on_cancel.append)
    monkeypatch.setattr("jupyter_mcp_server.utils.current_task", lambda: task)
    call = asyncio.create_task(extension.intercept_execute_code("x", timeout=10))
    await _started(client)

    await on_cancel[0]()

    await call
    assert client.released == [True]
