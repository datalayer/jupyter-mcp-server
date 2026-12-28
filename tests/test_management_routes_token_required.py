# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Management routes (GHSA-7mw6-qj8c-mjw2).

/api/connect and /api/stop need the MCP token in every mode. With
--insecure-mcp-noauth there is no token to check, so they are refused. A
loopback peer with a local Host header is not proof of a local user (nginx
proxy_pass, ssh -L and kubectl port-forward all produce one), so the
loopback checks are a second condition, not a replacement for the token.
/api/healthz stays open and returns one fixed body.
"""

from http import HTTPStatus

import pytest
from starlette.testclient import TestClient

from jupyter_mcp_server import server
from jupyter_mcp_server.server import CodeSandboxTokenVerifier, mcp

TOKEN = "right-token"  # noqa: S105 (test fixture, not a real secret)
WRONG = "wrong-token"  # noqa: S105
CONNECT_BODY = {
    "document_provider": "jupyter",
    "document_id": "nb.ipynb",
    "document_token": "x",
    "code_sandbox_url": "http://localhost:8888",
    "code_sandbox_id": "sb",
    "code_sandbox_token": "x",
}
HEALTH_BODY = {"status": "healthy"}


class _Notebooks:
    """Stands in for the notebook manager, so a request that gets through changes nothing."""

    def get_current_notebook(self):
        return None

    def __contains__(self, name):
        return False

    async def close_rooms(self):
        pass


class _Extension:
    def stop(self):
        pass


class _Context:
    @staticmethod
    def reset():
        pass


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    monkeypatch.setattr(server, "notebook_manager", _Notebooks())
    monkeypatch.setattr(server, "extension_manager", _Extension())
    monkeypatch.setattr(server, "ServerContext", _Context)
    monkeypatch.setattr(server, "set_config", lambda **kwargs: None)
    monkeypatch.setattr(server, "__start_code_sandbox", lambda: None)


def _client(peer="127.0.0.1", host="localhost"):
    return TestClient(
        mcp.streamable_http_app(),
        base_url=f"http://{host}",
        client=(peer, 50000),
        raise_server_exceptions=False,
    )


def _call(c, route, token):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if route == "connect":
        return c.put("/api/connect", json=CONNECT_BODY, headers=headers)
    if route == "stop":
        return c.delete("/api/stop", headers=headers)
    return c.get("/api/healthz", headers=headers)


# Token mode: the verifier is set.

@pytest.mark.parametrize("route", ["connect", "stop"])
@pytest.mark.parametrize(
    "token,expected",
    [(None, HTTPStatus.UNAUTHORIZED), (WRONG, HTTPStatus.UNAUTHORIZED), (TOKEN, HTTPStatus.OK)],
    ids=["no_token", "wrong_token", "right_token"],
)
def test_management_routes_in_token_mode(monkeypatch, route, token, expected):
    monkeypatch.setattr(mcp, "_token_verifier", CodeSandboxTokenVerifier(TOKEN))
    assert _call(_client(), route, token).status_code == expected


# No-auth mode: no verifier. The token, right or wrong, cannot help, because there is none to check.

@pytest.mark.parametrize("route", ["connect", "stop"])
@pytest.mark.parametrize("token", [None, WRONG, TOKEN], ids=["no_token", "wrong_token", "right_token"])
def test_management_routes_refused_in_noauth_mode(monkeypatch, route, token):
    monkeypatch.setattr(mcp, "_token_verifier", None)
    # A loopback peer with Host: localhost, as seen behind a proxy or tunnel.
    r = _call(_client(), route, token)
    assert r.status_code == HTTPStatus.FORBIDDEN
    assert r.json()["error"] == "management_token_required"
    assert "--insecure-mcp-noauth" in r.json()["error_description"]
    assert "requires an MCP token" in r.json()["error_description"]


# Healthz: open in both modes, one fixed body whatever the token.

@pytest.mark.parametrize("verifier", [None, CodeSandboxTokenVerifier(TOKEN)], ids=["noauth", "token_mode"])
@pytest.mark.parametrize("token", [None, WRONG, TOKEN], ids=["no_token", "wrong_token", "right_token"])
def test_healthz_returns_only_a_fixed_status(monkeypatch, verifier, token):
    monkeypatch.setattr(mcp, "_token_verifier", verifier)
    r = _call(_client(), "healthz", token)
    assert r.status_code == HTTPStatus.OK
    assert r.json() == HEALTH_BODY
    assert r.text.replace(" ", "") == '{"status":"healthy"}'


# The loopback checks stay as a second condition, even with the right token.

@pytest.mark.parametrize("route", ["connect", "stop", "healthz"])
def test_right_token_does_not_bypass_local_peer_and_host(monkeypatch, route):
    monkeypatch.setattr(mcp, "_token_verifier", CodeSandboxTokenVerifier(TOKEN))
    assert _call(_client(peer="203.0.113.5"), route, TOKEN).status_code == HTTPStatus.MISDIRECTED_REQUEST
    assert _call(_client(host="attacker.example"), route, TOKEN).status_code == HTTPStatus.MISDIRECTED_REQUEST


# Under a path prefix (GHSA-8xmr-9rx3-x94g): an app mounted at /prefix, or
# served with a root_path, sees /prefix/api/connect while the router still
# dispatches /api/connect. The checks classify the route path, so the prefix
# skips none of them.

def _prefixed_client(peer="127.0.0.1", host="localhost", mount=True):
    from starlette.applications import Starlette
    from starlette.routing import Mount

    if mount:
        app = Starlette(routes=[Mount("/prefix", app=mcp.streamable_http_app())])
        return TestClient(app, base_url=f"http://{host}", client=(peer, 50000), raise_server_exceptions=False)
    return TestClient(
        mcp.streamable_http_app(),
        base_url=f"http://{host}",
        client=(peer, 50000),
        root_path="/prefix",
        raise_server_exceptions=False,
    )


@pytest.mark.parametrize("mount", [True, False], ids=["mount", "root_path"])
@pytest.mark.parametrize("route", ["connect", "stop"])
def test_a_prefix_does_not_skip_the_checks(monkeypatch, mount, route):
    monkeypatch.setattr(mcp, "_token_verifier", CodeSandboxTokenVerifier(TOKEN))
    path = "/prefix/api/connect" if route == "connect" else "/prefix/api/stop"
    method = "PUT" if route == "connect" else "DELETE"
    body = {"json": CONNECT_BODY} if route == "connect" else {}

    def call(client, token):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return client.request(method, path, headers=headers, **body)

    assert call(_prefixed_client(mount=mount), None).status_code == HTTPStatus.UNAUTHORIZED
    assert call(_prefixed_client(mount=mount), WRONG).status_code == HTTPStatus.UNAUTHORIZED
    remote = _prefixed_client(peer="203.0.113.9", host="attacker.example", mount=mount)
    assert call(remote, TOKEN).status_code == HTTPStatus.MISDIRECTED_REQUEST
    assert call(_prefixed_client(mount=mount), TOKEN).status_code == HTTPStatus.OK


@pytest.mark.parametrize("mount", [True, False], ids=["mount", "root_path"])
def test_a_prefix_does_not_skip_the_noauth_refusal(monkeypatch, mount):
    monkeypatch.setattr(mcp, "_token_verifier", None)
    r = _prefixed_client(mount=mount).request("PUT", "/prefix/api/connect", json=CONNECT_BODY)
    assert r.status_code == HTTPStatus.FORBIDDEN
    assert r.json()["error"] == "management_token_required"


# Delegated tokens (GHSA-wppc-9r2w-4xc5): a valid token is not an operator's
# token. A scoped one needs the management scope; an unscoped one (--mcp-token,
# a platform's personal access token) is the operator's and keeps working.

class _ScopedVerifier:
    """Issues delegated tokens, one per scope set."""

    TOKENS = {
        "read-only": ["notebooks:read"],
        "write-execute": ["notebooks:write", "code:execute"],
        "operator": ["server:manage"],
        "unscoped": [],
    }

    async def verify_token(self, token):
        from mcp.server.auth.provider import AccessToken

        scopes = self.TOKENS.get(token)
        if scopes is None:
            return None
        return AccessToken(token=token, client_id="agent", subject="alice", scopes=scopes)


@pytest.mark.parametrize("route", ["connect", "stop"])
@pytest.mark.parametrize("token", ["read-only", "write-execute"])
def test_a_delegated_token_without_the_manage_scope_is_refused(monkeypatch, route, token):
    from jupyter_mcp_server.jupyter_extension import authz

    monkeypatch.setattr(mcp, "_token_verifier", _ScopedVerifier())
    r = _call(_client(), route, token)
    assert r.status_code == HTTPStatus.FORBIDDEN
    assert r.json()["error"] == "insufficient_scope"
    assert authz.SCOPE_MANAGE in r.json()["error_description"]
    assert f'scope="{authz.SCOPE_MANAGE}"' in r.headers["www-authenticate"]


@pytest.mark.parametrize("route", ["connect", "stop"])
@pytest.mark.parametrize("token", ["operator", "unscoped"])
def test_the_manage_scope_or_an_unscoped_token_is_let_through(monkeypatch, route, token):
    monkeypatch.setattr(mcp, "_token_verifier", _ScopedVerifier())
    assert _call(_client(), route, token).status_code == HTTPStatus.OK


@pytest.mark.parametrize("route", ["connect", "stop"])
def test_the_manage_scope_does_not_bypass_local_peer_and_host(monkeypatch, route):
    monkeypatch.setattr(mcp, "_token_verifier", _ScopedVerifier())
    response = _call(_client(peer="203.0.113.5"), route, "operator")
    assert response.status_code == HTTPStatus.MISDIRECTED_REQUEST


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/connect", "/api/stop"])
async def test_the_handler_guard_refuses_a_read_only_token_without_the_middleware(route):
    """The check is in `enforce_management_route_security`, which the
    handlers call themselves, so a built server's routes enforce it too."""
    from starlette.requests import Request

    from jupyter_mcp_server.server import enforce_management_route_security

    scope = {
        "type": "http",
        "method": "PUT",
        "path": route,
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"authorization", b"Bearer read-only")],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
        "scheme": "http",
    }
    rejection = await enforce_management_route_security(Request(scope), _ScopedVerifier(), route)
    assert rejection is not None and rejection.status_code == HTTPStatus.FORBIDDEN
