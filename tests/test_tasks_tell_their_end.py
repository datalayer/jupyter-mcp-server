# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A client that follows a task is told when it ends, and need not ask.

The tools that may be tasks (the execute tools and the reactive runs) are
served by the Tasks extension of `reactor_mcp_server`, which tells of every
change of status:

* in the extension's shape (revision 2026-07-28), on a `subscriptions/listen`
  stream that names the tasks: `notifications/tasks`, the whole task as
  `tasks/get` answers it, and the stream is closed once they all ended;
* in specification 2025-11-25, to the connection that created the task:
  `notifications/tasks/status`.

Checked here on the module server and on a server a host builds, for every
tool that may be a task, and over HTTP on the standalone server with a real
kernel. A caller whose credential was narrowed is told nothing.

Launch the tests:
```
$ pytest tests/test_tasks_tell_their_end.py -v
```
"""

from __future__ import annotations

import asyncio

import httpx2
import pytest
import pytest_asyncio

from jupyter_mcp_server.core_tools import TASK_TOOLS
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.server import mcp
from tests.task_clients import (
    ACKNOWLEDGED,
    LEGACY,
    MODERN,
    SHAPES,
    STATUS,
    TOLD,
    Caller,
    Hears,
    Kernel,
    connected,
    run_code_on,
    text_of,
)

EVERYTHING = (authz.SCOPE_READ, authz.SCOPE_WRITE, authz.SCOPE_EXECUTE)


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


@pytest.fixture(params=["module", "built"])
def served(request):
    """The module server, and a server a host of its own builds."""
    if request.param == "module":
        return mcp
    from jupyter_mcp_server.extensions import ExtensionManager

    manager = ExtensionManager()
    manager.discover()
    return manager.host.build().server


@pytest.mark.asyncio
async def test_a_listening_client_is_told_when_the_code_ends(kernel, served):
    hears = Hears()
    async with connected(served, hears=hears) as session:
        task_id = await session.call_as_task("execute_code", {"code": "long()"})
        stream = session.listen(task_id)
        assert (await hears.next(ACKNOWLEDGED))["notifications"] == {"taskIds": [task_id]}
        # The state it is in now, at once: nothing between the call's answer
        # and the listen is missed.
        assert (await hears.next(TOLD))["status"] == "working"
        assert hears.heard.empty()

        kernel.finish()
        ended = await hears.next(TOLD)
        asked = await session.get(task_id)
        # The stream is closed by the server once its tasks ended.
        closed = await asyncio.wait_for(stream, 5)
    assert ended["taskId"] == task_id and ended["status"] == "completed"
    assert "long() printed" in text_of(ended["result"])
    # What it is told is the task, as asking answers it.
    task = {key: value for key, value in asked.items() if key not in ("resultType", "_meta")}
    assert {key: ended[key] for key in task} == task
    assert closed["resultType"] == "complete"
    assert hears.heard.empty()


@pytest.mark.asyncio
async def test_in_2025_11_25_the_connection_that_asked_is_told(kernel, served):
    hears, other = Hears(), Hears()
    async with (
        connected(served, LEGACY, hears=hears) as session,
        connected(served, LEGACY, hears=other),
    ):
        task_id = await session.call_as_task("execute_code", {"code": "long()"})
        await asyncio.sleep(0.05)
        assert hears.heard.empty()

        kernel.finish()
        ended = await hears.next(STATUS)
        asked = await session.get(task_id)
        result = await session.request("tasks/result", {"taskId": task_id})
    assert ended["taskId"] == task_id and ended["status"] == "completed"
    assert {key: ended[key] for key in asked} == asked
    assert "long() printed" in text_of(result)
    # Another connection of the same caller was told nothing.
    assert hears.heard.empty() and other.heard.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("tool", sorted(TASK_TOOLS))
async def test_every_tool_that_may_be_a_task_tells_its_end(caller, tool, shape):
    """Each of them, called in a way that ends at once (nothing to run it
    on): the task ends `completed` with what the plain call answers, and the
    client is told."""
    hears = Hears()
    async with connected(mcp, shape, hears=hears) as session:
        task_id = await session.call_as_task(tool, {})
        if shape == MODERN:
            stream = session.listen(task_id)
            assert (await hears.next(ACKNOWLEDGED))["notifications"] == {"taskIds": [task_id]}
            ended = await hears.the_end_of(task_id, TOLD)
            assert ended["result"]["isError"] is True
            assert (await asyncio.wait_for(stream, 5))["resultType"] == "complete"
        else:
            ended = await hears.the_end_of(task_id, STATUS)
    assert ended["status"] == "completed"
    assert hears.heard.empty()


@pytest.mark.asyncio
async def test_a_narrowed_credential_is_told_nothing(kernel, caller):
    """The guard of `tasks/get` is the guard of a notification: a creator
    whose credential no longer holds the tool's scopes follows no task, and
    one narrowed while it listens is not told how the task ended."""
    hears, narrowed = Hears(), Hears()
    async with (
        connected(mcp, hears=hears) as session,
        connected(mcp, hears=narrowed) as later,
    ):
        task_id = await session.call_as_task("execute_code", {"code": "secret()"})
        stream = session.listen(task_id)
        assert (await hears.next(ACKNOWLEDGED))["notifications"] == {"taskIds": [task_id]}
        assert (await hears.next(TOLD))["status"] == "working"

        caller.is_("ada", authz.SCOPE_READ)
        # Asked now, the task is one that never was: left out, and the
        # stream has nothing to wait for.
        refused = await asyncio.wait_for(later.listen(task_id), 5)
        assert (await narrowed.next(ACKNOWLEDGED))["notifications"] == {"taskIds": []}
        assert refused["resultType"] == "complete"

        kernel.finish()
        # The stream opened before ends with the task, and says nothing of it.
        assert (await asyncio.wait_for(stream, 5))["resultType"] == "complete"
        assert hears.heard.empty() and narrowed.heard.empty()

        caller.is_("ada", *EVERYTHING)
        assert "secret() printed" in text_of((await session.ended(task_id))["result"])
    assert kernel.interrupts == 0


class _Bearer(httpx2.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


@pytest.mark.asyncio
async def test_over_http_the_standalone_server_tells_the_end_of_a_real_run(
    shared_jupyter_mcp_server,
):
    """The whole path, with nothing stood in: the standalone server over
    streamable HTTP, a kernel that runs the code, and a client that learns
    of the end on its stream, having asked nothing."""
    from tests.conftest import JUPYTER_TOKEN

    hears = Hears()
    url = f"{shared_jupyter_mcp_server}/mcp"
    async with connected(url, hears=hears, auth=_Bearer(JUPYTER_TOKEN)) as session:
        task_id = await session.call_as_task("execute_code", {"code": "print(6 * 7)"})
        stream = session.listen(task_id)
        assert (await hears.next(ACKNOWLEDGED))["notifications"] == {"taskIds": [task_id]}
        # The end is given the minute it is waited for: each notification
        # was given five seconds, less than a slow machine starts a kernel in.
        ended = await asyncio.wait_for(hears.the_end_of(task_id, TOLD, within=60), 60)
        closed = await asyncio.wait_for(stream, 5)
    assert ended["status"] == "completed", ended
    assert "42" in text_of(ended["result"])
    assert closed["resultType"] == "complete"
