# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A server a host builds checks scopes like the module server (GHSA-3rmq-4j45-mgfw).

The delegated-scope checks lived on `MCPServerWithCORS` alone, and the
servers `McpHost.build()` makes per toolset were plain `MCPServer`s furnished
with the lifted tools, resources and prompts: no scope check, no
`IdentityMiddleware`, so a `code:execute` token ran `list_files` with the
configured admin token. The extension manager's host now builds every server
as a `ScopedMCPServer`, whose `call_tool`, `read_resource` and `get_prompt`
check the scopes and whose application publishes the caller's identity — the
same pattern e87b047 used for the management routes: the protection travels
with what is served, not with one class.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server import MCPServer
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from reactor import PluginCompatibility, PluginManifest
from reactor_mcp_server import McpExtension, McpHost, ToolSpec
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.testclient import TestClient

from jupyter_mcp_server.core_tools import CoreToolsExtension, core_toolset
from jupyter_mcp_server.extensions import ExtensionManager
from jupyter_mcp_server.identity import (
    FORWARD_CLAIM,
    Identity,
    IdentityMiddleware,
    current_identity,
    reset_current_identity,
    set_current_identity,
)
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.server import ScopedMCPServer

EXECUTE_ONLY = Identity(username="alice", client_id="c", scopes=(authz.SCOPE_EXECUTE,))
EVERYTHING = (authz.SCOPE_READ, authz.SCOPE_WRITE, authz.SCOPE_EXECUTE)


class WhoAmI(McpExtension):
    """A tool that answers with the credential the request carries."""

    def manifest(self) -> Any:
        return PluginManifest(
            name="who-am-i", version="0.0.1", compatibility=PluginCompatibility(api_version="v1")
        )

    def tools(self):
        async def who_am_i() -> str:
            identity = current_identity()
            return f"{identity.username}:{identity.token}" if identity else "nobody"

        return (ToolSpec(name="who_am_i", handler=who_am_i, toolset=core_toolset()),)


@pytest.fixture(scope="module")
def built():
    manager = ExtensionManager()
    manager.discover()
    manager.register(WhoAmI())
    return manager.host.build()


async def _as(identity, factory):
    token = set_current_identity(identity)
    try:
        return await factory()
    finally:
        reset_current_identity(token)


def test_the_built_server_is_a_scoped_server(built):
    assert isinstance(built.server, ScopedMCPServer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_files", {}),
        ("read_cell", {"cell_index": 0}),
        (
            "use_notebook",
            {"notebook_name": "intruder", "notebook_path": "i.ipynb", "mode": "create"},
        ),
        ("insert_cell", {"cell_index": 0, "cell_type": "code", "cell_source": "1"}),
    ],
)
async def test_a_low_scope_caller_is_refused_the_lifted_tools(built, tool, arguments):
    with pytest.raises(ToolError, match=f"Not allowed to call {tool}"):
        await _as(EXECUTE_ONLY, lambda: built.server.call_tool(tool, arguments))


@pytest.mark.asyncio
async def test_an_extension_tool_on_a_built_server_is_checked_too(built):
    """Unlisted, so it needs the strongest requirement."""
    reader = Identity(username="alice", scopes=(authz.SCOPE_READ,))
    with pytest.raises(ToolError, match="Not allowed to call who_am_i"):
        await _as(reader, lambda: built.server.call_tool("who_am_i", {}))


@pytest.mark.asyncio
async def test_a_low_scope_caller_is_refused_the_furnished_resources(built):
    with pytest.raises(ResourceError, match="notebooks:read"):
        await _as(EXECUTE_ONLY, lambda: built.server.read_resource("capabilities://"))


@pytest.mark.asyncio
async def test_a_low_scope_caller_is_refused_the_furnished_prompt(built):
    with pytest.raises(MCPError, match="Not allowed to get prompt jupyter_cite"):
        await _as(
            EXECUTE_ONLY,
            lambda: built.server.get_prompt(
                "jupyter_cite", {"prompt": "x", "cell_indices": "0", "notebook_name": "intruder"}
            ),
        )


def test_the_built_application_publishes_the_identity(built):
    app = built.server.streamable_http_app()
    assert IdentityMiddleware in [middleware.cls for middleware in app.user_middleware]


class _Verifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        scopes = {"tok-exec": [authz.SCOPE_EXECUTE], "tok-all": list(EVERYTHING)}.get(token)
        if scopes is None:
            return None
        return AccessToken(
            token=token, client_id="c", subject="alice", scopes=scopes, claims={FORWARD_CLAIM: True}
        )


def _rpc(client, token, method, params, request_id):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "mcp-protocol-version": "2025-11-25",
    }
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return client.post("/mcp", json=body, headers=headers).json()


def test_over_http_the_caller_is_checked_and_its_own_token_forwarded():
    """The host's application puts authentication in front of the built one
    (here the SDK's, as `create_mcp_app` does with OAuth). What reaches the
    tool is that caller, with its own forwarded credential — not the
    configured admin token — and its scopes are the boundary."""
    manager = ExtensionManager()
    manager.discover()
    manager.register(WhoAmI())
    app = manager.host.build().server.streamable_http_app(json_response=True)
    app.add_middleware(AuthenticationMiddleware, backend=BearerAuthBackend(_Verifier()))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        refused = _rpc(client, "tok-exec", "tools/call", {"name": "list_files", "arguments": {}}, 1)
        assert refused["result"]["isError"] is True
        assert "notebooks:read" in refused["result"]["content"][0]["text"]

        prompt = _rpc(
            client,
            "tok-exec",
            "prompts/get",
            {"name": "jupyter_cite", "arguments": {"prompt": "x", "cell_indices": "0"}},
            2,
        )
        assert "Not allowed to get prompt jupyter_cite" in prompt["error"]["message"]

        allowed = _rpc(client, "tok-all", "tools/call", {"name": "who_am_i", "arguments": {}}, 3)
        assert allowed["result"].get("isError") is not True
        assert "alice:tok-all" in allowed["result"]["content"][0]["text"]


def test_a_host_that_builds_plain_servers_is_refused():
    with pytest.raises(ValueError, match="server_factory"):
        ExtensionManager(McpHost(name="plain"))


def test_a_plain_server_is_not_furnished():
    """Defence in depth: the notebook resources and `jupyter_cite` are never
    put on a server that checks no scope."""
    with pytest.raises(TypeError, match="ScopedMCPServer"):
        CoreToolsExtension().on_server(MCPServer(name="plain"))
