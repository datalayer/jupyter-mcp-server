# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The Streamable HTTP app is built for the host the server binds to.

mcp 2 takes the bind host in `streamable_http_app(host=...)` and, when it is
left out, assumes 127.0.0.1 and limits accepted Host headers to localhost
names. A server bound to 0.0.0.0 or a LAN/tailnet address then answered every
remote request with 421 "Invalid Host header".

Launch the tests:
```
$ pytest tests/test_streamable_http_host.py -v
```
"""

from __future__ import annotations

from starlette.testclient import TestClient

from jupyter_mcp_server.server import mcp
from jupyter_mcp_server.utils import do_start

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _start_and_capture_app(monkeypatch, host: str):
    import uvicorn

    captured = {}

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.delenv("JUPYTER_MCP_STATEFUL", raising=False)
    monkeypatch.setattr(mcp, "_token_verifier", None, raising=False)
    do_start(
        transport="streamable-http",
        start_new_code_sandbox=False,
        code_sandbox_url="http://localhost:8888",
        code_sandbox_id="",
        code_sandbox_token="",
        document_url="http://localhost:8888",
        document_id="",
        document_token="",
        port=4040,
        document_provider="jupyter",
        jupyterlab=False,
        open_notebook_in_ui=False,
        allowed_jupyter_mcp_tools="",
        insecure_mcp_noauth=True,
        host=host,
    )
    assert captured["host"] == host
    return captured["app"]


def test_a_server_bound_to_all_interfaces_accepts_a_remote_host_header(monkeypatch):
    app = _start_and_capture_app(monkeypatch, "0.0.0.0")  # noqa: S104
    with TestClient(app, base_url="http://100.64.1.2:4040") as client:
        response = client.post("/mcp", json=INITIALIZE, headers=HEADERS)
    assert response.status_code != 421, response.text
    assert response.status_code == 200


def test_a_server_bound_to_localhost_still_refuses_a_foreign_host_header(monkeypatch):
    app = _start_and_capture_app(monkeypatch, "127.0.0.1")
    with TestClient(app, base_url="http://evil.example:4040") as client:
        response = client.post("/mcp", json=INITIALIZE, headers=HEADERS)
    assert response.status_code == 421
