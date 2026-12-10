# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression tests confirming execute_code_local does not orphan other clients.

Previously, ``execute_code_local`` created a raw ZMQ client via
``KernelManager.client()``, which cloned the kernel's ``Session`` id and triggered
ipykernel's ``ROUTER_HANDOVER``, silently disconnecting long-lived clients on
the same kernel. Now ``execute_code_local`` connects over the server's loopback
HTTP/WebSocket API via a borrowed ``jupyter-server`` sandbox client, so each
connection gets independent server-managed channels and never touches
``kernel_manager.client()`` or disrupts other clients.
"""

from __future__ import annotations

import time

import pytest
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.sandbox_client import create_jupyter_sandbox_client
from jupyter_mcp_server.utils import execute_code_local

from .conftest import JUPYTER_TOKEN


class _ServerAppNoKernelManager:
    def __init__(self, connection_url: str, token: str):
        self.connection_url = connection_url
        self.token = token

    @property
    def kernel_manager(self):
        raise AssertionError("execute_code_local must not access kernel_manager directly")


def _wait_kernel_idle(server_client: JupyterServerClient, kernel_id: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while server_client.kernels.get_kernel(kernel_id).execution_state != "idle":
        if time.monotonic() > deadline:
            raise AssertionError(f"kernel {kernel_id} was not idle within {timeout}s")
        time.sleep(0.1)


@pytest.mark.asyncio
async def test_execute_code_local_does_not_orphan_a_long_lived_client(jupyter_server):
    """A long-lived client on the same kernel keeps working after execute_code_local."""
    server_client = JupyterServerClient(base_url=jupyter_server, token=JUPYTER_TOKEN)
    long_lived = create_jupyter_sandbox_client(
        server_url=jupyter_server,
        token=JUPYTER_TOKEN,
    )
    try:
        kernel_id = long_lived.id
        assert kernel_id
        _wait_kernel_idle(server_client, kernel_id)

        first = long_lived.execute("x = 10")
        assert first["status"] == "ok"

        local_outputs = await execute_code_local(
            serverapp=_ServerAppNoKernelManager(jupyter_server, JUPYTER_TOKEN),
            notebook_path="",
            code="y = 32\nprint('from-local')",
            kernel_id=kernel_id,
            timeout=30,
        )
        assert local_outputs == ["from-local\n"]

        # The long-lived client is still connected and the kernel is still alive.
        follow_up = long_lived.execute("print(x + y)")
        assert follow_up["status"] == "ok"
        assert "42" in "".join(
            output.get("text", "") for output in follow_up["outputs"]
        )
    finally:
        long_lived.stop()
