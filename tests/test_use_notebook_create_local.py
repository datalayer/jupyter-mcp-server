# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Unit tests for use_notebook(use_mode="create") in JUPYTER_SERVER mode.

These tests drive UseNotebookTool with in-memory stand-ins for the local
contents/kernel/session managers, so no running Jupyter server is required.
They cover what the tool asks those managers to do, and in which order, not the
behaviour the managers themselves implement.
"""

import pytest

from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.use_notebook_tool import NEW_KERNEL_ID, UseNotebookTool


class RecordingContentsManager:
    """Stand-in for jupyter_server's ContentsManager that records the model it
    is asked to create instead of writing a file."""

    def __init__(self, events):
        self.events = events
        self.new_calls = []

    async def get(self, path, content=True, type=None):
        return {"content": []}

    async def new(self, model=None, path=""):
        self.events.append("new")
        self.new_calls.append((model, path))
        return {"path": path}


class RecordingKernelManager:
    """Stand-in for the local MultiKernelManager surface use_notebook touches."""

    def __init__(self, events):
        self.events = events
        self.start_kernel_calls = []

    async def start_kernel(self, path=None):
        self.events.append("start_kernel")
        self.start_kernel_calls.append(path)
        return "kernel-1"

    def get_kernel(self, kernel_id):
        return object()

    def get_connection_info(self, kernel_id):
        return {"shell_port": 1}


class RecordingSessionManager:
    """Stand-in for jupyter_server's SessionManager."""

    def __init__(self, events):
        self.events = events

    async def create_session(self, path=None, kernel_id=None, type=None, name=None):
        self.events.append("create_session")
        return {"id": "session-1"}


async def _create_notebook(kernel_id=None):
    """Create 'nb.ipynb' over the JUPYTER_SERVER path, returning the recorded
    manager events and the contents_manager that saw the create call."""
    events = []
    contents_manager = RecordingContentsManager(events)
    notebook_manager = NotebookManager()
    reply = await UseNotebookTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=contents_manager,
        kernel_manager=RecordingKernelManager(events),
        session_manager=RecordingSessionManager(events),
        notebook_manager=notebook_manager,
        notebook_name="nb",
        notebook_path="nb.ipynb",
        use_mode="create",
        kernel_id=kernel_id,
    )
    return events, contents_manager, notebook_manager, reply


@pytest.mark.asyncio
async def test_create_passes_the_skeleton_to_the_contents_manager():
    """The notebook skeleton use_notebook builds must reach the local contents
    manager, so that creating a notebook produces the same file in
    JUPYTER_SERVER mode as it does over HTTP in MCP_SERVER mode."""
    _events, contents_manager, _notebook_manager, _reply = await _create_notebook()

    assert len(contents_manager.new_calls) == 1
    model, path = contents_manager.new_calls[0]
    assert path == "nb.ipynb"
    assert model["type"] == "notebook"
    assert model["content"]["cells"][0]["cell_type"] == "markdown"


@pytest.mark.asyncio
async def test_create_without_kernel_stays_lazy():
    """In JUPYTER_SERVER mode, use_mode='create' without kernel_id or an active
    sandbox creates and registers the notebook without starting a kernel (#551)."""
    events, contents_manager, notebook_manager, reply = await _create_notebook()

    assert [path for _model, path in contents_manager.new_calls] == ["nb.ipynb"]
    assert events == ["new"]
    assert notebook_manager.get_code_sandbox("nb") is None
    assert "no kernel was created" in reply


@pytest.mark.asyncio
async def test_create_writes_the_notebook_before_starting_a_session_on_it():
    """A Jupyter session must never be created for a notebook path that does
    not exist yet, so the file is written before the kernel and session that
    point at it."""
    events, _contents_manager, _notebook_manager, _reply = await _create_notebook(
        kernel_id=NEW_KERNEL_ID
    )

    assert events.index("new") < events.index("create_session")
    assert events.index("new") < events.index("start_kernel")


@pytest.mark.asyncio
async def test_create_starts_the_kernel_in_the_notebook_directory():
    """Nested notebooks need a matching kernel working directory so relative
    paths resolve beside the notebook rather than at the server root."""
    events = []
    kernel_manager = RecordingKernelManager(events)

    await UseNotebookTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=RecordingContentsManager(events),
        kernel_manager=kernel_manager,
        session_manager=RecordingSessionManager(events),
        notebook_manager=NotebookManager(),
        notebook_name="nested",
        notebook_path="projects/demo/notebook.ipynb",
        use_mode="create",
        kernel_id=NEW_KERNEL_ID,
    )

    assert kernel_manager.start_kernel_calls == ["projects/demo/notebook.ipynb"]


@pytest.mark.asyncio
async def test_create_with_an_unknown_kernel_id_creates_no_notebook():
    """A kernel_id the kernel manager does not know is refused before the file
    is written, so no ghost notebook is left to block the retry (#532)."""
    events = []
    contents_manager = RecordingContentsManager(events)
    kernel_manager = RecordingKernelManager(events)
    kernel_manager.get_kernel = lambda kernel_id: None

    reply = await UseNotebookTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=contents_manager,
        kernel_manager=kernel_manager,
        session_manager=RecordingSessionManager(events),
        notebook_manager=NotebookManager(),
        notebook_name="nb",
        notebook_path="nb.ipynb",
        use_mode="create",
        kernel_id="does-not-exist",
    )

    assert "not found" in reply
    assert contents_manager.new_calls == []
    assert events == []


@pytest.mark.asyncio
async def test_create_with_a_known_kernel_id_still_creates_the_notebook():
    events = []
    contents_manager = RecordingContentsManager(events)

    await UseNotebookTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=contents_manager,
        kernel_manager=RecordingKernelManager(events),
        session_manager=RecordingSessionManager(events),
        notebook_manager=NotebookManager(),
        notebook_name="nb",
        notebook_path="nb.ipynb",
        use_mode="create",
        kernel_id="kernel-1",
    )

    assert [path for _model, path in contents_manager.new_calls] == ["nb.ipynb"]
