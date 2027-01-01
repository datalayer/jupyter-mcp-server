# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A short execution answers at once, to a client that speaks tasks.

At revision 2026-07-28 the server decides call by call whether a call of a
tool that may be a task answers one. A call that ends within the bound
answers the plain result and no task is created; one still running at the
bound answers a task whose work is the run already started.

The rest of the suite runs with the bound at 0 (tests/conftest.py), so that
a call that ends at once still answers the task it follows. Here the servers
are made with the bound a deployment has: the extension's own when nothing is
set, and the one `JUPYTER_MCP_TASK_INLINE_SECONDS` names.

Launch the tests:
```
$ pytest tests/test_tasks_answer_inline.py -v
```
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import pytest_asyncio
from reactor_mcp_server.extensions.tasks import MemoryTaskStore, TaskRecord

from jupyter_mcp_server.extensions import (
    TASK_INLINE_SECONDS_ENV,
    ExtensionManager,
    task_settings,
)
from jupyter_mcp_server.jupyter_extension import authz
from tests.task_clients import LEGACY, Caller, Kernel, connected, run_code_on, text_of

EVERYTHING = (authz.SCOPE_READ, authz.SCOPE_WRITE, authz.SCOPE_EXECUTE)


class Kept(MemoryTaskStore):
    """A store that says which tasks were ever created in it."""

    def __init__(self) -> None:
        super().__init__()
        self.created: list[str] = []

    async def create(self, record: TaskRecord) -> TaskRecord:
        self.created.append(record.tool)
        return await super().create(record)


@pytest.fixture
def caller(monkeypatch) -> Caller:
    who = Caller(monkeypatch)
    who.is_("ada", *EVERYTHING)
    return who


@pytest_asyncio.fixture
async def kernel(monkeypatch, caller) -> Kernel:
    running = Kernel()
    run_code_on(monkeypatch, running)
    return running


def served_with(monkeypatch, bound: str | None) -> tuple[Any, Kept]:
    """A server a host of its own builds, as a deployment whose environment
    names `bound` (or nothing) gets it, and where its tasks are kept."""
    if bound is None:
        monkeypatch.delenv(TASK_INLINE_SECONDS_ENV, raising=False)
    else:
        monkeypatch.setenv(TASK_INLINE_SECONDS_ENV, bound)
    manager = ExtensionManager()
    manager.discover()
    kept = Kept()
    monkeypatch.setattr(manager.tasks_protocol, "store", lambda build: kept)
    return manager.host.build().server, kept


def test_the_bound_is_the_extensions_own_unless_the_environment_names_one(monkeypatch):
    monkeypatch.delenv(TASK_INLINE_SECONDS_ENV, raising=False)
    assert task_settings().inline_seconds == 5
    assert ExtensionManager().tasks_protocol.settings.inline_seconds == 5
    monkeypatch.setenv(TASK_INLINE_SECONDS_ENV, "0")
    assert ExtensionManager().tasks_protocol.settings.inline_seconds == 0
    monkeypatch.setenv(TASK_INLINE_SECONDS_ENV, " 2.5 ")
    assert ExtensionManager().tasks_protocol.settings.inline_seconds == 2.5


@pytest.mark.parametrize("asked", ["soon", "-1", "nan", "inf"])
def test_a_bound_that_is_not_seconds_stops_the_server(monkeypatch, asked):
    monkeypatch.setenv(TASK_INLINE_SECONDS_ENV, asked)
    with pytest.raises(ValueError, match=TASK_INLINE_SECONDS_ENV):
        ExtensionManager()


@pytest.mark.asyncio
async def test_a_short_execution_answers_the_plain_result_and_makes_no_task(
    kernel, monkeypatch
):
    """Nothing set: the server a deployment gets. The code ends at once."""
    served, kept = served_with(monkeypatch, None)
    kernel.finish()
    async with connected(served) as session:
        # Within the 5 seconds after which a run becomes a task, with room for
        # the first call on a slow Windows runner.
        answered = await asyncio.wait_for(session.call("execute_code", {"code": "x = 1"}), 4)
    assert answered["resultType"] == "complete"
    assert "x = 1 printed" in text_of(answered)
    assert "taskId" not in answered and "task" not in answered
    assert kept.created == []
    assert kernel.ran == ["x = 1"]


@pytest.mark.asyncio
async def test_an_execution_that_outlasts_the_bound_is_a_task_of_the_same_run(
    kernel, monkeypatch
):
    served, kept = served_with(monkeypatch, "0.05")
    async with connected(served) as session:
        task_id = await session.call_as_task("execute_code", {"code": "train()"})
        assert kept.created == ["execute_code"]
        assert (await session.get(task_id))["status"] == "working"
        kernel.finish()
        task = await session.ended(task_id)
    assert task["status"] == "completed"
    assert "train() printed" in text_of(task["result"])
    # The run that was waited for is the task's: the code ran once.
    assert kernel.ran == ["train()"]
    assert kernel.interrupts == 0


@pytest.mark.asyncio
async def test_with_the_bound_at_zero_a_short_execution_is_a_task(kernel, monkeypatch):
    served, kept = served_with(monkeypatch, "0")
    kernel.finish()
    async with connected(served) as session:
        task = await session.ended(await session.call_as_task("execute_code", {"code": "a()"}))
    assert "a() printed" in text_of(task["result"])
    assert kept.created == ["execute_code"]


@pytest.mark.asyncio
async def test_in_2025_11_25_a_call_that_asks_for_a_task_gets_one(kernel, monkeypatch):
    """No bound there: the client asked, whatever the time the code takes."""
    served, kept = served_with(monkeypatch, None)
    kernel.finish()
    async with connected(served, LEGACY) as session:
        task = await session.ended(await session.call_as_task("execute_code", {"code": "a()"}))
    assert "a() printed" in text_of(task["result"])
    assert kept.created == ["execute_code"]
