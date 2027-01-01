# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A sandbox its provider deleted, found out by running code on it.

A provider ends a sandbox on its own, when it is idle or at the end of its life.
`SandboxNotFoundError` on an execution is how this server learns it: the code is
not sent again, since it may have run, and the next call follows
`kernel.auto-restart` instead of reaching for the deleted sandbox once more.

The client is the real `CodeSandboxClient` on a stand-in engine, so this holds
for any provider that raises the error. Nothing remote is reached.
"""

import contextlib
import threading

import pytest
from code_sandboxes import CodeSandboxClient, SandboxNotFoundError
from code_sandboxes.models import ExecutionResult, Logs, OutputMessage

from jupyter_mcp_server.capabilities import (
    KERNEL_AUTO_RESTART,
    get_capabilities,
    reset_capabilities,
)
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.server_context import ServerContext
from jupyter_mcp_server.tools import ServerMode, execute_cell_tool
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from jupyter_mcp_server.tools.execute_code_tool import ExecuteCodeTool
from jupyter_mcp_server.utils import (
    KernelGoneError,
    code_sandbox_is_alive,
    ensure_code_sandbox_alive,
    safe_extract_outputs,
    wait_for_code_sandbox_idle,
)


class Engine:
    """A provider's sandbox, which can be deleted while this process holds it."""

    variant = "anything"

    def __init__(self, name, *, deleted=False):
        self.sandbox_id = name
        self.name = name
        self.deleted = deleted
        self.is_started = True
        self.runs = []
        self.alive_checks = 0
        self.hold = None

    def start(self):
        self.is_started = True
        self.deleted = False

    def stop(self):
        self.is_started = False

    def is_alive(self):
        self.alive_checks += 1
        return self.is_started

    def interrupt(self):
        return True

    def run_code(self, code, **kwargs):
        self.runs.append(code)
        if self.hold is not None:
            self.hold.wait(5)
        if self.deleted:
            raise SandboxNotFoundError(self.name, f"The sandbox {self.name} was deleted.")
        return ExecutionResult(
            logs=Logs(stdout=[OutputMessage(line=f"ran on {self.name}", timestamp=0.0)]),
            execution_ok=True,
            execution_count=len(self.runs),
        )


class Notebook:
    """The one cell `execute_cell` runs, as a notebook model runs it."""

    def __init__(self):
        self.cell = {"id": "c1", "cell_type": "code", "source": "x = 1", "outputs": []}

    def __len__(self):
        return 1

    def __getitem__(self, index):
        return self.cell

    def execute_cell(self, index, client, timeout=None):
        reply = client.execute_interactive(
            self.cell["source"],
            output_hook=lambda message: self.cell["outputs"].append(message["content"]),
            timeout=timeout,
        )
        return {"execution_count": reply["execution_count"], "status": reply["status"]}


class Server:
    """A notebook bound to a deleted sandbox, and the tools that run on it."""

    def __init__(self, monkeypatch):
        self.dead = Engine("old", deleted=True)
        self.fresh = Engine("new")
        self.started = 0
        self.manager = NotebookManager()
        self.manager.add_notebook("nb", CodeSandboxClient(self.dead, owns_sandbox=True))
        self.manager.set_current_notebook("nb")

        @contextlib.asynccontextmanager
        async def connection(manager, name):
            yield Notebook()

        monkeypatch.setattr(execute_cell_tool, "resolve_notebook_connection", connection)

    def ensure(self, notebook_name=None):
        def create():
            self.started += 1
            return CodeSandboxClient(self.fresh, owns_sandbox=True)

        return ensure_code_sandbox_alive(self.manager, notebook_name or "nb", create)

    async def execute_code(self, timeout=10):
        return await ExecuteCodeTool().execute(
            mode=ServerMode.MCP_SERVER,
            notebook_manager=self.manager,
            code="x = 1",
            timeout=timeout,
            ensure_code_sandbox_alive_fn=self.ensure,
            wait_for_code_sandbox_idle_fn=wait_for_code_sandbox_idle,
            safe_extract_outputs_fn=safe_extract_outputs,
        )

    async def execute_cell(self, *, stream=False):
        return await ExecuteCellTool().execute(
            mode=ServerMode.MCP_SERVER,
            notebook_manager=self.manager,
            cell_index=0,
            timeout_seconds=10,
            stream=stream,
            progress_interval=0,
            ensure_code_sandbox_alive_fn=self.ensure,
            notebook_name="nb",
        )

    async def execute_cell_streaming(self):
        return await self.execute_cell(stream=True)

    async def said(self, path):
        """What the client is told, as text, whether the tool raised or answered."""
        try:
            return "\n".join(str(output) for output in await getattr(self, path)())
        except KernelGoneError as error:
            return str(error)


PATHS = ["execute_code", "execute_cell", "execute_cell_streaming"]


@pytest.fixture(autouse=True)
def clean_state():
    reset_capabilities()
    ServerContext.reset()
    yield
    reset_capabilities()
    ServerContext.reset()


@pytest.fixture
def server(monkeypatch):
    return Server(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_the_call_that_finds_it_deleted_fails_and_sends_the_code_once(server, path):
    get_capabilities().set(KERNEL_AUTO_RESTART, True, source="cli")

    said = await server.said(path)

    assert "The sandbox old was deleted." in said
    assert "not sent again" in said
    assert "may have run" in said
    assert "The next call starts a fresh one" in said
    # Neither on the deleted sandbox nor on a replacement.
    assert server.dead.runs == ["x = 1"]
    assert server.fresh.runs == []
    assert server.started == 0
    assert server.manager.list_all_notebooks()["nb"]["kernel_status"] == "dead"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_the_next_call_starts_a_fresh_one_when_allowed(server, path):
    get_capabilities().set(KERNEL_AUTO_RESTART, True, source="cli")
    await server.said(path)

    assert "ran on new" in await server.said(path)
    assert "ran on new" in await server.said(path)

    assert server.dead.runs == ["x = 1"]
    assert server.started == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_the_next_call_is_refused_by_default(server, path):
    assert "Call restart_notebook" in await server.said(path)

    with pytest.raises(KernelGoneError, match="restart_notebook"):
        await getattr(server, path)()

    assert server.dead.runs == ["x = 1"]
    assert server.started == 0


@pytest.mark.asyncio
async def test_restart_notebook_brings_it_back(server):
    """The same client, on a sandbox of its own again."""
    await server.said("execute_code")

    assert server.manager.restart_notebook("nb")

    assert "ran on old" in await server.said("execute_code")
    assert server.manager.list_all_notebooks()["nb"]["kernel_status"] == "alive"


@pytest.mark.asyncio
async def test_a_deletion_found_after_the_call_timed_out_counts(server):
    """The caller has stopped waiting; the execution goes on and finds out."""
    server.dead.hold = threading.Event()
    assert "TIMEOUT" in (await server.execute_code(timeout=0))[0]
    client = server.manager.get_code_sandbox("nb")
    assert code_sandbox_is_alive(client)

    pending = client._mcp_pending_execution
    server.dead.hold.set()
    with pytest.raises(KernelGoneError):
        await pending

    assert not code_sandbox_is_alive(client)


@pytest.mark.asyncio
async def test_a_healthy_execution_asks_nothing_more(server):
    server.dead.deleted = False

    assert "ran on old" in await server.said("execute_code")

    assert server.dead.runs == ["x = 1"]
    assert server.dead.alive_checks == 0


@pytest.mark.asyncio
async def test_any_other_failure_leaves_the_sandbox_in_use(server):
    server.dead.deleted = False

    def fails(code, **kwargs):
        raise RuntimeError("network hiccup")

    server.dead.run_code = fails

    assert "network hiccup" in await server.said("execute_code")
    assert code_sandbox_is_alive(server.manager.get_code_sandbox("nb"))
