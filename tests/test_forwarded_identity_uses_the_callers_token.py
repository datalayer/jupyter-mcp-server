# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A forwarded caller credential is the one presented upstream (GHSA-g635-4824-3mgr).

A server configured with a privileged ``code_sandbox_token`` whose verifier
forwards the caller's bearer (``FORWARD_CLAIM``) must present that bearer to
Jupyter, never the configured token, and must refuse tools the caller's
delegated scopes do not cover. Without a forwarded credential (``--mcp-token``,
an unauthenticated endpoint) the configured token is used, as before.

The upstream Jupyter server here is a stub HTTP server recording the
``Authorization`` header of every request it receives.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ResourceError, ToolError

from jupyter_mcp_server.config import get_config, reset_config, set_config
from jupyter_mcp_server.identity import (
    FORWARD_CLAIM,
    Identity,
    identity_from_access_token,
    reset_current_identity,
    set_current_identity,
)
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.notebook_manager import NotebookConnection, NotebookManager
from jupyter_mcp_server.server_context import ServerContext

ADMIN_TOKEN = "configured-admin-token"  # noqa: S105
ALICE_TOKEN = "alice-readonly-token"  # noqa: S105
BOB_TOKEN = "bob-token"  # noqa: S105
_STAMP = "2026-01-01T00:00:00Z"


class _Upstream(BaseHTTPRequestHandler):
    """A Jupyter server that lists one file and records who asked."""

    seen: list[tuple[str, str]] = []

    def log_message(self, *args):  # silence the default stderr log
        return None

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("Authorization", "")))
        if self.path.startswith("/api/contents"):
            body = {
                "name": "",
                "path": "",
                "type": "directory",
                "writable": True,
                "created": _STAMP,
                "last_modified": _STAMP,
                "format": "json",
                "content": [
                    {
                        "name": "admin-only-canary.txt",
                        "path": "admin-only-canary.txt",
                        "type": "file",
                        "writable": True,
                        "created": _STAMP,
                        "last_modified": _STAMP,
                        "size": 1,
                    }
                ],
            }
        else:
            body = {}
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def upstream():
    _Upstream.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    reset_config()
    set_config(
        code_sandbox_url=f"http://127.0.0.1:{server.server_address[1]}",
        code_sandbox_token=ADMIN_TOKEN,
    )
    # Other tests drop the singleton (`ServerContext._instance = None`), which
    # strands the instance the server module holds: reset that one, or it keeps
    # a client pointed at an upstream that is gone.
    import jupyter_mcp_server.server as server_module

    ServerContext._instance = server_module.server_context
    ServerContext.reset()
    try:
        yield _Upstream
    finally:
        ServerContext.reset()
        reset_config()
        server.shutdown()
        server.server_close()


def _forwarded(token: str, scopes: tuple[str, ...]) -> Identity:
    """What a forwarding verifier's AccessToken becomes."""
    return identity_from_access_token(
        AccessToken(
            token=token, client_id="agent", scopes=list(scopes), claims={FORWARD_CLAIM: True}
        )
    )


def _mcp_token_identity() -> Identity:
    """What ``--mcp-token`` produces: unscoped, nothing forwarded."""
    return identity_from_access_token(
        AccessToken(token="mcp-token", client_id="mcp-client", scopes=[])
    )


async def _call_as(identity: Identity, tool: str, arguments: dict):
    from jupyter_mcp_server.server import mcp

    token = set_current_identity(identity)
    try:
        return await mcp.call_tool(tool, arguments)
    finally:
        reset_current_identity(token)


class TestScopesAreEnforcedAtDispatch:
    @pytest.mark.asyncio
    async def test_a_read_only_caller_cannot_execute_code(self, upstream):
        alice = _forwarded(ALICE_TOKEN, (authz.SCOPE_READ,))
        with pytest.raises(ToolError, match="code:execute"):
            await _call_as(alice, "execute_code", {"code": "print(1)"})
        assert upstream.seen == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("insert_cell", {"cell_index": 0, "cell_type": "code", "cell_source": "1"}),
            ("execute_cell", {"cell_index": 0}),
            ("connect_to_jupyter", {"jupyter_url": "http://elsewhere.test"}),
            ("some_unlisted_tool", {}),
        ],
    )
    async def test_a_read_only_caller_cannot_write_or_execute(self, upstream, tool, arguments):
        alice = _forwarded(ALICE_TOKEN, (authz.SCOPE_READ,))
        with pytest.raises(ToolError, match="Not allowed to call"):
            await _call_as(alice, tool, arguments)
        assert upstream.seen == []

    @pytest.mark.asyncio
    async def test_a_caller_without_the_read_scope_cannot_list_files(self, upstream):
        executor = _forwarded(ALICE_TOKEN, (authz.SCOPE_EXECUTE,))
        with pytest.raises(ToolError, match="notebooks:read"):
            await _call_as(executor, "list_files", {})
        assert upstream.seen == []

    @pytest.mark.asyncio
    async def test_a_caller_without_the_read_scope_cannot_read_resources(self, upstream):
        from jupyter_mcp_server.server import mcp

        token = set_current_identity(_forwarded(ALICE_TOKEN, (authz.SCOPE_EXECUTE,)))
        try:
            with pytest.raises(ResourceError, match="notebooks:read"):
                await mcp.read_resource("capabilities://")
        finally:
            reset_current_identity(token)

    def test_an_unscoped_identity_keeps_full_authority(self):
        for identity in (_mcp_token_identity(), _forwarded(BOB_TOKEN, ())):
            for tool in [*authz.TOOL_REQUIREMENTS, "some_unlisted_tool"]:
                requirement = authz.requirement_for_tool(tool, {"mode": "create"})
                assert authz.scope_denial_reason(identity, requirement) is None


class TestUpstreamSeesTheCallersToken:
    @pytest.mark.asyncio
    async def test_list_files_presents_the_forwarded_token(self, upstream):
        alice = _forwarded(ALICE_TOKEN, (authz.SCOPE_READ,))
        await _call_as(alice, "list_files", {})
        headers = {header for path, header in upstream.seen if path.startswith("/api/contents")}
        assert headers == {f"Bearer {ALICE_TOKEN}"}

    @pytest.mark.asyncio
    async def test_without_a_forwarded_credential_the_configured_token_is_used(self, upstream):
        await _call_as(_mcp_token_identity(), "list_files", {})
        headers = {header for path, header in upstream.seen if path.startswith("/api/contents")}
        assert headers == {f"Bearer {ADMIN_TOKEN}"}

    @pytest.mark.asyncio
    async def test_an_unscoped_forwarded_caller_is_still_itself(self, upstream):
        await _call_as(_forwarded(BOB_TOKEN, ()), "list_files", {})
        headers = {header for path, header in upstream.seen if path.startswith("/api/contents")}
        assert headers == {f"Bearer {BOB_TOKEN}"}

    def test_the_cached_client_never_serves_another_caller(self, upstream):
        context = ServerContext.get_instance()
        configured = context.sandbox_server_client
        assert configured.http_client.token == ADMIN_TOKEN

        clients = {}
        for name, token in (("alice", ALICE_TOKEN), ("bob", BOB_TOKEN)):
            reset = set_current_identity(Identity(username=name, token=token))
            try:
                clients[name] = context.sandbox_server_client
                assert context.document_server_client.http_client.token == token
                # The configured session's cookies must not authenticate the
                # caller's requests either.
                assert context.code_sandbox_auth_headers == {}
                assert context.document_auth_headers == {}
            finally:
                reset_current_identity(reset)

        assert clients["alice"].http_client.token == ALICE_TOKEN
        assert clients["bob"].http_client.token == BOB_TOKEN
        assert context.sandbox_server_client is configured

    def test_a_new_kernel_connection_presents_the_forwarded_token(self, upstream, monkeypatch):
        import jupyter_mcp_server.sandbox_client as sandbox_client
        from jupyter_mcp_server.log import logger
        from jupyter_mcp_server.utils import create_code_sandbox

        seen = {}

        class _StopError(Exception):
            pass

        def capture(**kwargs):
            seen.update(kwargs)
            raise _StopError

        monkeypatch.setattr(sandbox_client, "create_jupyter_sandbox_client", capture)
        reset = set_current_identity(_forwarded(ALICE_TOKEN, (authz.SCOPE_EXECUTE,)))
        try:
            with pytest.raises(_StopError):
                create_code_sandbox(get_config(), logger)
        finally:
            reset_current_identity(reset)
        assert seen["token"] == ALICE_TOKEN


class TestManagedNotebooksStayWithTheirCredential:
    def _manager(self) -> NotebookManager:
        manager = NotebookManager()
        # Bound at startup (auto-enroll): no caller, the configured token.
        manager.add_notebook("default", {"id": "k1"}, server_url="http://upstream.test")
        return manager

    def test_a_forwarded_caller_cannot_use_a_notebook_bound_with_the_configured_token(
        self, upstream
    ):
        manager = self._manager()
        reset = set_current_identity(_forwarded(ALICE_TOKEN, (authz.SCOPE_READ,)))
        try:
            with pytest.raises(PermissionError):
                manager.get_code_sandbox("default")
            with pytest.raises(PermissionError):
                manager.set_code_sandbox("default", {"id": "k9"})
            with pytest.raises(PermissionError):
                manager.restart_notebook("default")
            # The document itself is opened afresh, with the caller's token.
            manager.get_notebook_connection("default")
        finally:
            reset_current_identity(reset)

    def test_the_configured_caller_still_can(self, upstream):
        manager = self._manager()
        reset = set_current_identity(_mcp_token_identity())
        try:
            assert manager.get_code_sandbox("default") == {"id": "k1"}
        finally:
            reset_current_identity(reset)

    def test_a_notebook_is_handed_back_to_the_caller_that_bound_it(self, upstream):
        manager = NotebookManager()
        reset = set_current_identity(_forwarded(ALICE_TOKEN, (authz.SCOPE_READ,)))
        try:
            manager.add_notebook("mine", {"id": "k2"}, server_url="http://upstream.test")
            assert manager.get_code_sandbox("mine") == {"id": "k2"}
        finally:
            reset_current_identity(reset)
        reset = set_current_identity(_forwarded(BOB_TOKEN, (authz.SCOPE_READ,)))
        try:
            with pytest.raises(PermissionError):
                manager.get_code_sandbox("mine")
        finally:
            reset_current_identity(reset)

    @pytest.mark.asyncio
    async def test_the_document_connection_presents_the_forwarded_token(
        self, upstream, monkeypatch
    ):
        seen = {}

        class _StopError(Exception):
            pass

        def capture(self, server_url, token, path, config, auth_headers):
            seen["token"] = token
            seen["auth_headers"] = auth_headers
            raise _StopError

        monkeypatch.setattr(NotebookConnection, "_get_ws_url", capture)
        connection = NotebookConnection(
            {"server_url": "http://upstream.test", "token": ADMIN_TOKEN, "path": "a.ipynb"}
        )
        reset = set_current_identity(_forwarded(ALICE_TOKEN, (authz.SCOPE_READ,)))
        try:
            with pytest.raises(_StopError):
                await connection.__aenter__()
        finally:
            reset_current_identity(reset)
        assert seen == {"token": ALICE_TOKEN, "auth_headers": {}}
