# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Startup auto-enrollment kernel selection (live session first, new kernel otherwise)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jupyter_mcp_server.config import reset_config, set_config
from jupyter_mcp_server.enroll import auto_enroll_document
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.use_notebook_tool import UseNotebookTool

SANDBOX_URL = "http://sandbox.example"
SESSION_KERNEL = "kernel-live-session"
NB_PATH = "nb.ipynb"


class FakeContents:
    def __init__(self, names=(NB_PATH,)):
        self._names = list(names)

    def list_directory(self, path):
        return [SimpleNamespace(name=n, type="notebook") for n in self._names]

    def get(self, path, content=True, type="directory"):
        if type == "directory":
            return {"content": [{"name": n, "type": "notebook"} for n in self._names]}
        return {"content": {"cells": []}}


class FakeKernels:
    def __init__(self, ids=()):
        self._ids = list(ids)

    def list_kernels(self):
        return [SimpleNamespace(id=kernel_id) for kernel_id in self._ids]


class FakeSessions:
    def __init__(self, sessions=()):
        self._sessions = list(sessions)
        self.created: list[dict] = []

    def list_sessions(self):
        return self._sessions

    async def create_session(self, **kwargs):
        self.created.append(kwargs)
        return {"id": "session-created"}


class FakeServerClient:
    def __init__(self, *, kernels=(), sessions=(), names=(NB_PATH,)):
        self.contents = FakeContents(names=names)
        self.kernels = FakeKernels(kernels)
        self.sessions = FakeSessions(sessions)

    @staticmethod
    def get_status():
        return {}


class FakeExtensionManager:
    def __init__(self):
        self.created_with: list[str | None] = []
        self.created_new = 0

    def get_active_code_sandbox(self, config, logger):
        return None

    def create_code_sandbox(self, config, logger):
        self.created_with.append(config.code_sandbox_id)
        return SimpleNamespace(id=config.code_sandbox_id or "kernel-new")

    def create_new_code_sandbox(self, config, logger):
        self.created_new += 1
        return SimpleNamespace(id="kernel-new")


class FakeKernelManager:
    def __init__(self):
        self.started: list[str | None] = []

    async def start_kernel(self, path=None):
        self.started.append(path)
        return "kernel-local-new"

    def get_kernel(self, kernel_id):
        return {"id": kernel_id}

    def get_connection_info(self, kernel_id):
        return {"shell_port": 12345}


def _session(path: str, kernel_id: str):
    return SimpleNamespace(path=path, kernel=SimpleNamespace(id=kernel_id))


@pytest.fixture(autouse=True)
def _clean_config():
    reset_config()
    yield
    reset_config()


@pytest.mark.asyncio
async def test_auto_enroll_starts_startup_kernel_when_enabled_mcp_server():
    """With start_new_code_sandbox=True and no live session, startup enrollment starts a kernel."""
    config = set_config(
        document_id=NB_PATH,
        document_url=SANDBOX_URL,
        code_sandbox_url=SANDBOX_URL,
        start_new_code_sandbox=True,
    )
    ext = FakeExtensionManager()
    client = FakeServerClient(sessions=())
    ctx = SimpleNamespace(
        mode=ServerMode.MCP_SERVER,
        sandbox_server_client=client,
        contents_manager=None,
        kernel_manager=None,
        session_manager=None,
        code_sandbox_auth_headers=None,
    )
    notebooks = NotebookManager()

    with patch("jupyter_mcp_server.extensions.get_extension_manager", return_value=ext):
        await auto_enroll_document(config, notebooks, UseNotebookTool(), ctx)

    assert "default" in notebooks
    sandbox = notebooks.get_code_sandbox("default")
    assert sandbox is not None
    assert sandbox.id == "kernel-new"
    assert ext.created_new == 1


@pytest.mark.asyncio
async def test_auto_enroll_reuses_live_session_before_starting_kernel_mcp_server():
    """With start_new_code_sandbox=True and a live session on the notebook, reuse that session."""
    config = set_config(
        document_id=NB_PATH,
        document_url=SANDBOX_URL,
        code_sandbox_url=SANDBOX_URL,
        start_new_code_sandbox=True,
    )
    ext = FakeExtensionManager()
    client = FakeServerClient(
        kernels=(SESSION_KERNEL,),
        sessions=(_session(NB_PATH, SESSION_KERNEL),),
    )
    ctx = SimpleNamespace(
        mode=ServerMode.MCP_SERVER,
        sandbox_server_client=client,
        contents_manager=None,
        kernel_manager=None,
        session_manager=None,
        code_sandbox_auth_headers=None,
    )
    notebooks = NotebookManager()

    with patch("jupyter_mcp_server.extensions.get_extension_manager", return_value=ext):
        await auto_enroll_document(config, notebooks, UseNotebookTool(), ctx)

    assert "default" in notebooks
    sandbox = notebooks.get_code_sandbox("default")
    assert sandbox is not None
    assert sandbox.id == SESSION_KERNEL
    assert ext.created_new == 0
    assert ext.created_with == [SESSION_KERNEL]


@pytest.mark.asyncio
async def test_auto_enroll_jupyter_server_reuses_live_session_and_starts_when_absent():
    """In JUPYTER_SERVER mode, startup enrollment also reuses a live session first, else starts one."""
    config = set_config(
        document_id=NB_PATH,
        document_url="local",
        code_sandbox_url="local",
        start_new_code_sandbox=True,
    )

    # 1) Live session present -> reuse it without starting a new kernel.
    km_live = FakeKernelManager()
    ctx_live = SimpleNamespace(
        mode=ServerMode.JUPYTER_SERVER,
        sandbox_server_client=None,
        contents_manager=FakeContents(),
        kernel_manager=km_live,
        session_manager=FakeSessions(sessions=(_session(NB_PATH, SESSION_KERNEL),)),
        code_sandbox_auth_headers=None,
    )
    nb_live = NotebookManager()
    await auto_enroll_document(config, nb_live, UseNotebookTool(), ctx_live)
    assert nb_live.get_code_sandbox("default") == {"id": SESSION_KERNEL}
    assert km_live.started == []

    # 2) No live session -> start a fresh startup kernel.
    km_new = FakeKernelManager()
    ctx_new = SimpleNamespace(
        mode=ServerMode.JUPYTER_SERVER,
        sandbox_server_client=None,
        contents_manager=FakeContents(),
        kernel_manager=km_new,
        session_manager=FakeSessions(sessions=()),
        code_sandbox_auth_headers=None,
    )
    nb_new = NotebookManager()
    await auto_enroll_document(config, nb_new, UseNotebookTool(), ctx_new)
    assert nb_new.get_code_sandbox("default") == {"id": "kernel-local-new"}
    assert km_new.started == [NB_PATH]
