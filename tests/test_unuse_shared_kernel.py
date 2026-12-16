# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Unit tests ensuring unuse_notebook preserves kernels shared by other notebooks."""

from unittest.mock import MagicMock

import pytest

from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.unuse_notebook_tool import UnuseNotebookTool


def _make_sandbox(kernel_id: str) -> MagicMock:
    sandbox = MagicMock()
    sandbox.id = kernel_id
    sandbox.is_alive.return_value = True
    return sandbox


def test_remove_notebook_does_not_stop_shared_kernel() -> None:
    mgr = NotebookManager()
    sandbox_a = _make_sandbox("kernel-shared-1")
    sandbox_b = _make_sandbox("kernel-shared-1")

    mgr.add_notebook("a", sandbox_a, path="a.ipynb")
    mgr.add_notebook("b", sandbox_b, path="b.ipynb")

    assert mgr.remove_notebook("a") is True
    sandbox_a.stop.assert_not_called()
    assert "b" in mgr

    # Once the last notebook referencing the kernel is removed, stop() is called.
    assert mgr.remove_notebook("b") is True
    sandbox_b.stop.assert_called_once()


@pytest.mark.asyncio
async def test_unuse_notebook_tool_keeps_shared_kernel_running() -> None:
    mgr = NotebookManager()
    sandbox_a = _make_sandbox("kernel-shared-2")
    sandbox_b = _make_sandbox("kernel-shared-2")

    mgr.add_notebook("a", sandbox_a, path="a.ipynb")
    mgr.add_notebook("b", sandbox_b, path="b.ipynb")

    tool = UnuseNotebookTool()
    msg = await tool.execute(
        mode=ServerMode.MCP_SERVER,
        notebook_manager=mgr,
        notebook_name="a",
    )

    assert "unused successfully" in msg
    sandbox_a.stop.assert_not_called()
    assert "b" in mgr
