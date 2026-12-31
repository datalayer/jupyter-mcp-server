# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Tasks: the long tools answer at once and the work goes on.

The protocol is the Tasks extension of `reactor_mcp_server`
(`io.modelcontextprotocol/tasks`), tested there. What is held here is this
server's part: the extension is loaded, on the module server and on every
server a host builds; the tools that run code are the ones that may be tasks;
a call as a task does not hold its request; and a client that speaks no
tasks is served as ever. In both shapes: revision 2026-07-28, where the
client declares the extension, and specification 2025-11-25, where it sends
a `task` object.

Launch the tests:
```
$ pytest tests/test_tasks.py -v
```
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS
from reactor import PluginManifest
from reactor_mcp_server import McpExtension, McpHost, parse_selection, tool
from reactor_mcp_server.extensions.tasks import TASKS_EXTENSION

from jupyter_mcp_server.core_tools import TASK_TOOLS, CoreToolsExtension
from jupyter_mcp_server.extensions import ExtensionManager, _scoped_server
from jupyter_mcp_server.server import SCAFFOLD_TOOLS, mcp, scoped_server
from tests.task_clients import (
    LEGACY,
    MODERN,
    SHAPES,
    Caller,
    Kernel,
    connected,
    run_code_on,
    text_of,
)


@pytest.fixture
def caller(monkeypatch) -> Caller:
    who = Caller(monkeypatch)
    who.is_("ada")
    return who


@pytest_asyncio.fixture
async def kernel(monkeypatch, caller) -> Kernel:
    running = Kernel()
    run_code_on(monkeypatch, running)
    return running


class TestTheExtensionIsReactors:
    def test_the_server_advertises_the_protocol_s_identifier(self):
        assert TASKS_EXTENSION == "io.modelcontextprotocol/tasks"
        assert TASKS_EXTENSION in mcp.extensions
        assert "io.datalayer/tasks" not in mcp.extensions

    def test_the_package_has_no_task_code_of_its_own(self):
        with pytest.raises(ModuleNotFoundError):
            import jupyter_mcp_server.tasks  # noqa: F401

    def test_the_tools_that_may_be_tasks_are_tools_of_this_server(self):
        """The modes are said by name: a name that is no tool would be a
        task mode nobody can call."""
        assert set(TASK_TOOLS) <= set(SCAFFOLD_TOOLS)
        assert set(TASK_TOOLS) == {
            "execute_cell",
            "execute_code",
            "insert_execute_code_cell",
            "reactive_run_cell",
            "reactive_run_code",
            "reactive_run_stale",
        }

    def test_the_tools_are_offered_with_their_task_mode(self):
        modes = {spec.name: spec.task for spec in CoreToolsExtension().tools()}
        assert {name: mode for name, mode in modes.items() if mode} == TASK_TOOLS

    @pytest.mark.asyncio
    async def test_2025_11_25_is_told_which_tools_take_a_task(self, caller):
        async with connected(mcp, LEGACY) as session:
            capabilities = session.client.session.server_capabilities
            listed = (await session.request("tools/list"))["tools"]
        assert capabilities.tasks.requests.tools.call is not None
        support = {
            item["name"]: item["execution"]["taskSupport"] for item in listed if "execution" in item
        }
        assert support == TASK_TOOLS

    @pytest.mark.asyncio
    async def test_a_server_the_host_builds_speaks_tasks_too(self, caller):
        manager = ExtensionManager()
        manager.discover()
        # Every toolset of this server, the opt-in reactive one included.
        built = manager.host.build(parse_selection("reactive"))
        assert TASKS_EXTENSION in built.server.extensions
        async with connected(built.server, LEGACY) as session:
            listed = (await session.request("tools/list"))["tools"]
        support = {
            item["name"]: item["execution"]["taskSupport"] for item in listed if "execution" in item
        }
        assert support == TASK_TOOLS

    @pytest.mark.asyncio
    async def test_an_extension_s_own_tool_may_be_a_task(self, caller):
        class Training(McpExtension):
            def manifest(self):
                return PluginManifest(name="training", version="1.0.0")

            @tool(task="required")
            async def train(self) -> str:
                """Train a model."""
                return "trained"

        manager = ExtensionManager()
        manager.register(Training())
        async with connected(manager.host.build().server) as session:
            task = await session.ended(await session.call_as_task("train"))
        assert text_of(task["result"]) == "trained"

    @pytest.mark.asyncio
    async def test_a_server_made_before_its_tools_refuses_a_tool_that_is_only_a_task(self, caller):
        """Tools put on a server after it was made are not read by its Tasks
        extension. One that is only ever a task is not served as a plain
        call; one that may be a task is."""

        class Training(McpExtension):
            def manifest(self):
                return PluginManifest(name="training", version="1.0.0")

            @tool(task="required")
            async def train(self) -> str:
                """Train a model."""
                return "trained"

            @tool(task="optional")
            async def evaluate(self) -> str:
                """Evaluate a model."""
                return "evaluated"

        manager = ExtensionManager()
        manager.register(Training())
        made_before = scoped_server("made-before", None)
        manager.register_tools(made_before)
        names = {listed.name for listed in await made_before.list_tools()}
        assert "train" not in names
        assert "evaluate" in names
        assert set(TASK_TOOLS) <= names

    def test_a_host_that_came_with_tasks_keeps_them(self):
        """Adding the extension twice adds it once."""
        from reactor_mcp_server.extensions import tasks

        host = McpHost(name="jupyter-mcp-server", server_factory=_scoped_server)
        host.add(tasks.extension(tasks.TaskSettings(poll_interval_ms=250)))
        assert ExtensionManager(host).tasks_protocol.settings.poll_interval_ms == 250


class TestACallAsATask:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_it_answers_at_once_and_the_work_goes_on(self, kernel, shape):
        async with connected(mcp, shape) as session:
            task_id = await session.call_as_task("execute_code", {"code": "train()"})
            # Answered while the code is still running: no request is held.
            assert (await session.get(task_id))["status"] == "working"
            await asyncio.sleep(0.05)
            assert kernel.ran == ["train()"]

            kernel.finish()
            task = await session.ended(task_id)
        assert task["status"] == "completed"
        assert "train() printed" in text_of(task["result"])

    @pytest.mark.asyncio
    async def test_a_client_that_declared_nothing_gets_the_plain_call(self, kernel):
        kernel.finish()
        async with connected(mcp, MODERN, declares=False) as session:
            result = await session.call("execute_code", {"code": "1 + 1"})
        assert "resultType" not in result or result["resultType"] == "complete"
        assert "1 + 1 printed" in text_of(result)

    @pytest.mark.asyncio
    async def test_a_2025_11_25_call_without_a_task_object_is_the_plain_call(self, kernel):
        kernel.finish()
        async with connected(mcp, LEGACY) as session:
            result = await session.call("execute_code", {"code": "1 + 1"})
        assert "task" not in result
        assert "1 + 1 printed" in text_of(result)

    @pytest.mark.asyncio
    async def test_a_tool_that_is_not_long_takes_no_task(self, caller):
        async with connected(mcp, LEGACY) as session:
            with pytest.raises(MCPError, match="takes no task"):
                await session.call("list_notebooks", task={})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_a_retry_under_one_key_is_one_task(self, kernel, shape):
        async with connected(mcp, shape) as session:
            key = f"retry-{shape}"
            first = await session.call_as_task("execute_code", {"code": "train()"}, key=key)
            again = await session.call_as_task("execute_code", {"code": "train()"}, key=key)
            with pytest.raises(MCPError) as other:
                await session.call_as_task("execute_code", {"code": "other()"}, key=key)
            await asyncio.sleep(0.05)
            kernel.finish()
            await session.ended(first)
        assert again == first
        assert other.value.error.code == INVALID_PARAMS
        assert kernel.ran == ["train()"]

    @pytest.mark.asyncio
    async def test_an_unknown_task_is_no_such_task(self, caller):
        async with connected(mcp) as session:
            with pytest.raises(MCPError, match="No such task: tsk_nothing"):
                await session.get("tsk_nothing")


class TestCancellingStopsTheKernel:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_the_kernel_is_interrupted_and_what_it_printed_is_kept(self, kernel, shape):
        async with connected(mcp, shape) as session:
            task_id = await session.call_as_task("execute_code", {"code": "train()"})
            await asyncio.sleep(0.05)
            started = asyncio.get_running_loop().time()
            await session.request("tasks/cancel", {"taskId": task_id})
            took = asyncio.get_running_loop().time() - started
            task = await session.get(task_id)
            if shape == LEGACY:
                task["result"] = await session.request("tasks/result", {"taskId": task_id})
        assert kernel.interrupts == 1
        # The tool handed back what the code printed, interrupt included,
        # and well inside the two seconds it is given.
        assert task["status"] == "completed"
        assert "train() printed" in text_of(task["result"])
        assert "KeyboardInterrupt" in text_of(task["result"])
        assert took < 1.0

    @pytest.mark.asyncio
    async def test_a_kernel_that_takes_no_interrupt_is_not_waited_for(self, kernel):
        kernel.takes_interrupts = False
        async with connected(mcp) as session:
            task_id = await session.call_as_task("execute_code", {"code": "train()"})
            await asyncio.sleep(0.05)
            started = asyncio.get_running_loop().time()
            await session.request("tasks/cancel", {"taskId": task_id})
            took = asyncio.get_running_loop().time() - started
            task = await session.get(task_id)
        assert kernel.interrupts == 1
        assert task["status"] == "cancelled"
        assert took < 1.0
