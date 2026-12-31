# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Launching a sandbox for a given time.

A provider ends a sandbox after its lifetime, in use or not; on Datalayer it
is the time reserved for it. The caller's `max_lifetime` travels from the MCP
tool through `LaunchSandboxTool` and the manager to the configuration the
sandbox starts from. One the caller did not give leaves the library's default.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jupyter_mcp_server.config import JupyterMCPConfig
from jupyter_mcp_server.tools._base import ServerMode

from jupyter_mcp_sandboxes.extension import SandboxesExtension
from jupyter_mcp_sandboxes.manager import CodeSandboxManager
from jupyter_mcp_sandboxes.tools import LaunchSandboxTool


def _sandbox(seen: dict) -> MagicMock:
    """A sandbox that records the lifetime it was started with."""
    sandbox = MagicMock()
    sandbox.id = "sandbox-id"
    sandbox.info = SimpleNamespace(variant="datalayer", status="running")
    sandbox.config = SimpleNamespace(environment="python-cpu-env", gpu=None, max_lifetime=86400.0)
    sandbox.start.side_effect = lambda: seen.update(at_start=sandbox.config.max_lifetime)
    return sandbox


@pytest.mark.asyncio
async def test_the_mcp_tool_forwards_the_lifetime_it_was_given():
    fake_context = type("FakeContext", (), {"mode": ServerMode.MCP_SERVER})()
    with (
        patch("jupyter_mcp_sandboxes.extension.ServerContext.get_instance", return_value=fake_context),
        patch(
            "jupyter_mcp_sandboxes.extension.get_config",
            return_value=JupyterMCPConfig(sandbox_variant="datalayer"),
        ),
        patch(
            "jupyter_mcp_sandboxes.extension.LaunchSandboxTool.execute",
            new_callable=AsyncMock,
            return_value={"message": "ok", "sandbox": {}},
        ) as mock_execute,
    ):
        tools = {spec.name: spec.handler for spec in SandboxesExtension().tools()}
        await tools["launch_sandbox"](sandbox_name="sbx", max_lifetime=3600)
        assert mock_execute.await_args.kwargs["max_lifetime"] == 3600
        await tools["launch_sandbox"](sandbox_name="other")
        assert mock_execute.await_args.kwargs["max_lifetime"] is None


@pytest.mark.asyncio
async def test_the_tool_hands_the_lifetime_to_the_manager():
    manager = MagicMock()
    manager.launch.return_value = {"name": "sbx"}
    await LaunchSandboxTool().execute(
        mode=ServerMode.MCP_SERVER,
        code_sandbox_manager=manager,
        sandbox_name="sbx",
        variant="datalayer",
        max_lifetime=3600,
    )
    assert manager.launch.call_args.kwargs["max_lifetime"] == 3600


def test_the_sandbox_starts_with_the_lifetime_given():
    seen: dict = {}
    with patch("code_sandboxes.CodeSandboxClient.create", return_value=_sandbox(seen)):
        CodeSandboxManager().launch(sandbox_name="sbx", variant="datalayer", timeout=60.0, max_lifetime=3600)
    assert seen["at_start"] == 3600.0


def test_no_lifetime_given_leaves_the_librarys_default():
    seen: dict = {}
    with patch("code_sandboxes.CodeSandboxClient.create", return_value=_sandbox(seen)):
        CodeSandboxManager().launch(sandbox_name="sbx", variant="datalayer", timeout=60.0)
    assert seen["at_start"] == 86400.0


@pytest.mark.parametrize("lifetime", [0, -5])
def test_a_lifetime_of_nothing_is_refused_before_anything_is_created(lifetime):
    with patch("code_sandboxes.CodeSandboxClient.create") as create:
        with pytest.raises(ValueError, match="max_lifetime"):
            CodeSandboxManager().launch(
                sandbox_name="sbx", variant="datalayer", timeout=60.0, max_lifetime=lifetime
            )
    create.assert_not_called()


def test_the_datalayer_sandbox_reserves_the_lifetime_in_minutes():
    """What the library does with it: the time reserved, in minutes."""
    from code_sandboxes import SandboxConfig

    assert SandboxConfig(max_lifetime=3600).max_lifetime == 3600
    config = SandboxConfig()
    config.max_lifetime = 3600.0
    assert config.max_lifetime != SandboxConfig().max_lifetime
