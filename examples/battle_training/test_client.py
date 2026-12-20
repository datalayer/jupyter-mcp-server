# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Deterministic offline unit tests for the Battle Training MCP client example."""

from __future__ import annotations

import json
from typing import Any

import pytest
from client import (
    DEFAULT_BATTLE_TRAINING_MCP_URL,
    DEFAULT_JUPYTER_MCP_URL,
    READ_ONLY_TOOLS,
    BattleTrainingMCPClient,
    MCPError,
    build_multi_mcp_config,
    parse_streamable_http_body,
)


def _make_mock_transport(
    responses: list[tuple[str, dict[str, str]]],
    recorded: list[dict[str, Any]],
) -> Any:
    queue = list(responses)

    def _transport(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[str, dict[str, str]]:
        recorded.append({"url": url, "payload": payload, "headers": headers, "timeout": timeout})
        return queue.pop(0)

    return _transport


def test_parse_streamable_http_body_json() -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    assert parse_streamable_http_body(body)["result"] == {"ok": True}


def test_parse_streamable_http_body_sse() -> None:
    sse = 'event: message\ndata: {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}\n\n'
    assert parse_streamable_http_body(sse)["result"] == {"tools": []}


def test_parse_streamable_http_body_empty_raises() -> None:
    with pytest.raises(MCPError):
        parse_streamable_http_body("   ")


def test_initialize_and_list_tools_with_session() -> None:
    recorded: list[dict[str, Any]] = []
    init_body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}}
    )
    tools_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"tools": [{"name": "get_rules"}, {"name": "list_ladders"}]},
        }
    )
    transport = _make_mock_transport(
        [
            (init_body, {"mcp-session-id": "sess-123"}),
            (f"data: {tools_payload}\n", {}),
        ],
        recorded,
    )

    client = BattleTrainingMCPClient(transport=transport)
    init_res = client.initialize()
    assert init_res["protocolVersion"] == "2025-03-26"
    assert client.session_id == "sess-123"

    tools = client.list_tools()
    assert [t["name"] for t in tools] == ["get_rules", "list_ladders"]
    assert recorded[1]["headers"]["Mcp-Session-Id"] == "sess-123"


def test_read_only_allowlist_blocks_mutating_tools_by_default() -> None:
    recorded: list[dict[str, Any]] = []
    transport = _make_mock_transport([], recorded)
    client = BattleTrainingMCPClient(transport=transport)

    for mutating_tool in ("create_account", "upload_version", "set_payout_wallet", "scrimmage"):
        assert mutating_tool not in READ_ONLY_TOOLS
        with pytest.raises(PermissionError):
            client.call_tool(mutating_tool, {})

    assert recorded == []


def test_read_only_tool_succeeds_and_opt_in_allows_mutating() -> None:
    recorded: list[dict[str, Any]] = []
    rules_body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"text": "rules"}]}}
    )
    ok_body = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"text": "ok"}]}})
    transport = _make_mock_transport(
        [(rules_body, {}), (ok_body, {})],
        recorded,
    )
    client = BattleTrainingMCPClient(transport=transport)
    res = client.call_tool("get_rules", {})
    assert res["content"][0]["text"] == "rules"

    opt_in_client = BattleTrainingMCPClient(transport=transport, allow_mutating=True)
    res2 = opt_in_client.call_tool("scrimmage", {"bot_id": "demo"})
    assert res2["content"][0]["text"] == "ok"


def test_jsonrpc_error_raises_mcp_error() -> None:
    recorded: list[dict[str, Any]] = []
    err_body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Not found"}}
    )
    transport = _make_mock_transport([(err_body, {})], recorded)
    client = BattleTrainingMCPClient(transport=transport)
    with pytest.raises(MCPError, match="Not found"):
        client.list_tools()


def test_build_multi_mcp_config() -> None:
    cfg = build_multi_mcp_config()
    assert cfg["jupyter"]["url"] == DEFAULT_JUPYTER_MCP_URL
    assert cfg["battle-training"]["url"] == DEFAULT_BATTLE_TRAINING_MCP_URL
    assert cfg["jupyter"]["transport"] == "streamable-http"
    assert cfg["battle-training"]["transport"] == "streamable-http"
