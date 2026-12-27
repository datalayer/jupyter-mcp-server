#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Typer-based config and option tests mirroring the Click config test suite."""

import json
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from jupyter_mcp_server.cli.cli import DocumentProvider, app, connect_command, stop_command
from jupyter_mcp_server.config import JupyterMCPConfig, get_config, reset_config, set_config
from jupyter_mcp_server.utils import mcp_auth_headers, resolve_url_and_token_variables


class _Response:
    def raise_for_status(self):
        return None


def test_mcp_auth_headers_include_bearer_token():
    """Management CLI requests include the MCP bearer token when configured."""
    assert mcp_auth_headers("client-token") == {
        "Authorization": "Bearer client-token",
    }


def test_mcp_auth_headers_empty_without_token():
    """Management CLI requests stay unauthenticated in explicit no-auth mode."""
    assert mcp_auth_headers(None) == {}


def test_resolve_url_and_token_variables_document_url_none_when_all_unset():
    """Resolve document_url to None (not localhost) when nothing is given."""
    (
        resolved_document_url,
        resolved_document_token,
        resolved_code_sandbox_url,
        resolved_code_sandbox_token,
    ) = resolve_url_and_token_variables(
        jupyter_url=None,
        jupyter_token=None,
        document_url=None,
        document_token=None,
        code_sandbox_url=None,
        code_sandbox_token=None,
    )

    assert resolved_document_url is None
    assert resolved_document_token is None
    assert resolved_code_sandbox_url == "http://localhost:8888"
    assert resolved_code_sandbox_token is None


def test_resolve_url_and_token_variables_autodiscovers_running_local_server():
    """When autodiscover=True and no URL/token is passed, discover from list_running_servers."""
    running = [{"url": "http://localhost:8889/", "token": "68b13e2e"}]
    with patch(
        "jupyter_server.serverapp.list_running_servers",
        return_value=running,
    ):
        (
            resolved_document_url,
            resolved_document_token,
            resolved_code_sandbox_url,
            resolved_code_sandbox_token,
        ) = resolve_url_and_token_variables(
            jupyter_url=None,
            jupyter_token=None,
            document_url=None,
            document_token=None,
            code_sandbox_url=None,
            code_sandbox_token=None,
            autodiscover=True,
        )

    assert resolved_document_url is None
    assert resolved_document_token == "68b13e2e"
    assert resolved_code_sandbox_url == "http://localhost:8889"
    assert resolved_code_sandbox_token == "68b13e2e"


def test_resolve_url_and_token_variables_autodiscovers_token_for_matching_url():
    """When an explicit localhost URL is given without a token, autodiscover matches that server."""
    running = [
        {"url": "http://localhost:8888/", "token": "wrong-token"},
        {"url": "http://127.0.0.1:8890/", "token": "right-token"},
    ]
    with patch(
        "jupyter_server.serverapp.list_running_servers",
        return_value=running,
    ):
        (
            resolved_document_url,
            resolved_document_token,
            resolved_code_sandbox_url,
            resolved_code_sandbox_token,
        ) = resolve_url_and_token_variables(
            jupyter_url="http://localhost:8890",
            jupyter_token=None,
            document_url=None,
            document_token=None,
            code_sandbox_url=None,
            code_sandbox_token=None,
            autodiscover=True,
        )

    assert resolved_document_url == "http://localhost:8890"
    assert resolved_document_token == "right-token"
    assert resolved_code_sandbox_url == "http://localhost:8890"
    assert resolved_code_sandbox_token == "right-token"


def test_connect_command_sends_mcp_token():
    """The Typer connect command remains compatible with protected routes."""
    reset_config()
    seen = {}

    def fake_put(url, headers=None, content=None):
        seen["headers"] = headers
        return _Response()

    with patch("jupyter_mcp_server.cli.commands.connect.httpx.put", fake_put):
        connect_command(
            jupyter_mcp_server_url="http://localhost:4040",
            document_provider=DocumentProvider.jupyter,
            jupyterlab=True,
            open_notebook_in_ui=False,
            code_sandbox_url=None,
            code_sandbox_id="kernel-id",
            code_sandbox_token=None,
            mcp_token="client-token",
            document_url=None,
            document_id="notebook.ipynb",
            document_token=None,
            jupyter_url="http://localhost:8888",
            jupyter_token="jupyter-token",
        )

    assert seen["headers"]["Authorization"] == "Bearer client-token"


def test_connect_command_accepts_unset_document_url():
    """Sandbox-only connect (no document/jupyter URL) must reach the request."""
    reset_config()
    seen = {}

    def fake_put(url, headers=None, content=None):
        seen["content"] = content
        return _Response()

    with patch("jupyter_mcp_server.cli.commands.connect.httpx.put", fake_put):
        connect_command(
            jupyter_mcp_server_url="http://localhost:4040",
            document_provider=DocumentProvider.jupyter,
            jupyterlab=True,
            open_notebook_in_ui=False,
            code_sandbox_url="http://localhost:8888",
            code_sandbox_id="kernel-id",
            code_sandbox_token="sandbox-token",
            mcp_token="client-token",
            document_url=None,
            document_id="notebook.ipynb",
            document_token="doc-token",
            jupyter_url=None,
            jupyter_token=None,
        )

    assert json.loads(seen["content"])["document_url"] is None


def test_stop_command_sends_mcp_token():
    """The Typer stop command remains compatible with protected routes."""
    seen = {}

    def fake_delete(url, headers=None):
        seen["headers"] = headers
        return _Response()

    with patch("jupyter_mcp_server.cli.commands.stop.httpx.delete", fake_delete):
        stop_command(
            jupyter_mcp_server_url="http://localhost:4040",
            mcp_token="client-token",
        )

    assert seen["headers"]["Authorization"] == "Bearer client-token"


def test_config():
    """Test the configuration singleton."""
    reset_config()

    config = get_config()
    assert config.code_sandbox_url == "http://localhost:8888"
    assert config.document_id is None
    assert config.document_provider == "jupyter"

    new_config = set_config(
        code_sandbox_url="http://localhost:9999",
        document_id="test_notebooks.ipynb",
        document_provider="datalayer",
        code_sandbox_token="test_token",
    )

    assert new_config.code_sandbox_url == "http://localhost:9999"
    assert new_config.document_id == "test_notebooks.ipynb"
    assert new_config.document_provider == "datalayer"

    config2 = get_config()
    assert config2.code_sandbox_url == "http://localhost:9999"
    assert config2.document_id == "test_notebooks.ipynb"

    reset_config()
    config3 = get_config()
    assert config3.code_sandbox_url == "http://localhost:8888"
    assert config3.document_id is None
    assert config3.document_provider == "jupyter"


def test_allowed_jupyter_mcp_tools_config():
    """Test the allowed_jupyter_mcp_tools configuration."""
    reset_config()

    config = get_config()
    default_tools = config.get_allowed_jupyter_mcp_tools()
    assert "notebook_run-all-cells" in default_tools
    assert "notebook_get-selected-cell" in default_tools

    new_config = set_config(allowed_jupyter_mcp_tools="custom_tool1,custom_tool2")
    custom_tools = new_config.get_allowed_jupyter_mcp_tools()
    assert custom_tools == ["custom_tool1", "custom_tool2"]

    set_config_result = set_config(allowed_jupyter_mcp_tools="env_tool1,env_tool2")
    env_tools = set_config_result.get_allowed_jupyter_mcp_tools()
    assert env_tools == ["env_tool1", "env_tool2"]

    reset_config()

    config_with_spaces = set_config(allowed_jupyter_mcp_tools=" tool1 , tool2 , tool3 ")
    tools_with_spaces = config_with_spaces.get_allowed_jupyter_mcp_tools()
    assert tools_with_spaces == ["tool1", "tool2", "tool3"]

    config_empty = set_config(allowed_jupyter_mcp_tools="tool1,,tool2,")
    tools_filtered = config_empty.get_allowed_jupyter_mcp_tools()
    assert tools_filtered == ["tool1", "tool2"]


def test_jupyter_extension_trait():
    """Test the Jupyter Server Extension trait configuration."""
    from jupyter_mcp_server.jupyter_extension.extension import JupyterMCPServerExtensionApp

    extension_app = JupyterMCPServerExtensionApp()
    assert hasattr(extension_app, "allowed_jupyter_mcp_tools")
    assert (
        extension_app.allowed_jupyter_mcp_tools
        == "notebook_run-all-cells,notebook_get-selected-cell"
    )

    extension_app.allowed_jupyter_mcp_tools = "custom_ext_tool1,custom_ext_tool2"
    assert extension_app.allowed_jupyter_mcp_tools == "custom_ext_tool1,custom_ext_tool2"


def test_create_kernel_passes_reconnect_interval():
    """create_code_sandbox routes through code-sandboxes (jupyter variant) and forwards
    reconnect_interval to the underlying JupyterKernelClient via client_kwargs."""
    from jupyter_mcp_server.utils import create_code_sandbox

    config = JupyterMCPConfig(
        code_sandbox_url="http://localhost:8888",
        code_sandbox_token="test_token",
        code_sandbox_id="test-kernel-id",
        reconnect_interval=5,
    )

    with patch("code_sandboxes.CodeSandboxClient.create") as mock_create:
        mock_sandbox = MagicMock()
        mock_create.return_value = mock_sandbox

        create_code_sandbox(config, MagicMock())

        mock_create.assert_called_once_with(
            variant="jupyter-server",
            server_url="http://localhost:8888",
            token="test_token",
            kernel_id="test-kernel-id",
            kernel_path=None,
            reuse_kernel=False,
            timeout=120.0,
            client_kwargs={"reconnect_interval": 5},
        )
        mock_sandbox.start.assert_called_once()


def test_create_kernel_no_reconnect_by_default():
    """create_code_sandbox omits client_kwargs when reconnect_interval=0."""
    from jupyter_mcp_server.utils import create_code_sandbox

    config = JupyterMCPConfig(
        code_sandbox_url="http://localhost:8888",
        code_sandbox_token="test_token",
        code_sandbox_id="test-kernel-id",
        reconnect_interval=0,
    )

    with patch("code_sandboxes.CodeSandboxClient.create") as mock_create:
        mock_sandbox = MagicMock()
        mock_create.return_value = mock_sandbox

        create_code_sandbox(config, MagicMock())

        mock_create.assert_called_once_with(
            variant="jupyter-server",
            server_url="http://localhost:8888",
            token="test_token",
            kernel_id="test-kernel-id",
            kernel_path=None,
            reuse_kernel=False,
            timeout=120.0,
        )
        mock_sandbox.start.assert_called_once()


def test_reconnect_interval_config():
    """Test the reconnect_interval configuration field."""
    reset_config()

    config = get_config()
    assert config.reconnect_interval == 0

    new_config = set_config(reconnect_interval=5)
    assert new_config.reconnect_interval == 5

    assert get_config().reconnect_interval == 5

    reset_config()
    assert get_config().reconnect_interval == 0


def test_execution_timeout_env_var_is_read():
    """The documented JUPYTER_MCP_EXECUTION_TIMEOUT env var reaches Typer options."""
    seen = {}

    def fake_do_start(**kwargs):
        seen.update(kwargs)

    with patch("jupyter_mcp_server.cli.commands.serve.do_start", fake_do_start):
        result = CliRunner().invoke(
            app,
            ["start"],
            env={"JUPYTER_MCP_EXECUTION_TIMEOUT": "300"},
        )

    assert result.exit_code == 0, result.output
    assert seen["execution_timeout"] == 300


def test_max_execution_timeout_env_var_is_read():
    """JUPYTER_MCP_MAX_EXECUTION_TIMEOUT reaches Typer options."""
    seen = {}

    def fake_do_start(**kwargs):
        seen.update(kwargs)

    with patch("jupyter_mcp_server.cli.commands.serve.do_start", fake_do_start):
        result = CliRunner().invoke(
            app,
            ["start"],
            env={"JUPYTER_MCP_MAX_EXECUTION_TIMEOUT": "7200"},
        )

    assert result.exit_code == 0, result.output
    assert seen["max_execution_timeout"] == 7200


def test_execution_timeout_defaults_when_env_var_unset():
    """Without env vars, Typer defaults match config defaults."""
    seen = {}

    def fake_do_start(**kwargs):
        seen.update(kwargs)

    with patch("jupyter_mcp_server.cli.commands.serve.do_start", fake_do_start):
        result = CliRunner().invoke(app, ["start"], env={})

    assert result.exit_code == 0, result.output
    assert seen["execution_timeout"] == 120
    assert seen["max_execution_timeout"] == 3600


def test_execution_timeout_zero_is_rejected_at_startup():
    """A timeout of 0 fails at CLI validation before startup executes."""
    ran = []

    def fake_do_start(**kwargs):
        ran.append(kwargs)

    with patch("jupyter_mcp_server.cli.commands.serve.do_start", fake_do_start):
        result = CliRunner().invoke(
            app,
            ["start"],
            env={"JUPYTER_MCP_EXECUTION_TIMEOUT": "0"},
        )

    assert result.exit_code != 0
    assert not ran


def test_execution_timeout_config_rejects_non_positive():
    """The config object itself refuses a non-positive execution timeout."""
    reset_config()

    with pytest.raises(ValidationError):
        JupyterMCPConfig(execution_timeout=0)

    with pytest.raises(ValidationError):
        JupyterMCPConfig(max_execution_timeout=0)

    with pytest.raises(ValidationError):
        set_config(execution_timeout=0)

    reset_config()


def test_execution_timeout_config():
    """Test the execution_timeout configuration field."""
    reset_config()

    config = get_config()
    assert config.execution_timeout == 120
    assert config.max_execution_timeout == 3600

    new_config = set_config(execution_timeout=300)
    assert new_config.execution_timeout == 300

    assert get_config().execution_timeout == 300

    reset_config()
    assert get_config().execution_timeout == 120


def _requirements(name: str) -> list:
    import importlib.metadata as metadata

    from packaging.requirements import Requirement

    requires = [Requirement(each) for each in metadata.requires("jupyter_mcp_server") or []]
    return [each for each in requires if each.name == name]


def test_the_loro_default_needs_nothing_from_an_extra():
    """What the default toolset opens notebooks with is installed with the package.

    A plain install once left JUPYTER_SERVER mode without what its notebook
    tools needed: insert_cell, overwrite_cell_source, execute_cell and
    insert_execute_code_cell failed with "file_id_manager not available in
    serverapp" (see #259). The default is `notebooks-loro` now: the rooms of
    jupyter-server-nbmodel, which name a notebook by its path when there is no
    file id service. Those rooms have to come with a plain install.
    """
    for name in ("jupyter-server-nbmodel", "jupyter-nbmodel-client", "loro-sync", "nbmodel"):
        matching = _requirements(name)
        assert matching, f"{name} is missing from the distribution's requirements"
        assert any(each.marker is None for each in matching), (
            f"{name} must not be gated behind an extra: the default toolset needs it"
        )


def test_jupyter_collaboration_comes_with_the_yjs_extra():
    """jupyter-collaboration is what `notebooks-yjs` needs, and only that.

    The `yjs` extra carries it, since choosing that toolset is the one reason
    to want it; a plain install does not. The `test` extra carries it too, so
    both toolsets are tested.
    """
    matching = _requirements("jupyter-collaboration")

    assert matching, "jupyter-collaboration is missing from the distribution's requirements"
    assert all(each.marker is not None for each in matching), (
        "jupyter-collaboration is installed with the package: the Loro default does not need it"
    )
    assert any(each.marker.evaluate({"extra": "yjs"}) for each in matching), (
        "jupyter-collaboration must be installed by the 'yjs' extra"
    )
    assert any(each.marker.evaluate({"extra": "test"}) for each in matching), (
        "jupyter-collaboration must be installed by the 'test' extra: the Yjs toolset is tested"
    )


@pytest.mark.asyncio
async def test_the_loro_path_does_not_ask_for_a_file_id_manager(monkeypatch):
    """With Loro rooms and no file id service, the shared notebook is still found.

    `get_notebook_model` is what the editing tools of JUPYTER_SERVER mode call:
    the "file_id_manager not available in serverapp" of #259 is on its Yjs
    branch only.
    """
    from types import SimpleNamespace

    from jupyter_mcp_server.utils import get_notebook_model

    asked = []

    class _Rooms:
        def find_room_id(self, path):
            asked.append(path)
            return None

    settings = {"nbmodel_collaboration_backend": "loro", "nbmodel_loro_service": _Rooms()}
    serverapp = SimpleNamespace(web_app=SimpleNamespace(settings=settings), root_dir="/")

    monkeypatch.delenv("JUPYTER_MCP_NOTEBOOK_TOOLSET", raising=False)
    reset_config()
    assert get_config().notebook_toolset == "notebooks-loro"
    assert await get_notebook_model(serverapp, "nb.ipynb") is None
    assert asked == ["nb.ipynb"]
