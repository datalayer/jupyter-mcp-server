#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Streamable HTTP MCP client example for pairing Jupyter MCP Server with Battle Training.

Demonstrates connecting a Python / Jupyter notebook workflow to an external
Streamable HTTP MCP server (https://api.battle.training/mcp, 21 tools) alongside
a local Jupyter MCP Server (http://127.0.0.1:4040/mcp).

By default, only read-only tools are permitted via ``READ_ONLY_TOOLS``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_BATTLE_TRAINING_MCP_URL = "https://api.battle.training/mcp"
DEFAULT_JUPYTER_MCP_URL = "http://127.0.0.1:4040/mcp"
MCP_PROTOCOL_VERSION = "2025-03-26"

# Read-only allowlist enforced by default to prevent accidental state changes
# (e.g., account creation, bot uploads, ladder enrolment, or wallet updates).
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_started",
        "controller_api",
        "get_starter",
        "get_starter_sub",
        "get_rules",
        "whoami",
        "get_bot",
        "get_ladder",
        "list_matches",
        "get_match",
        "list_ladders",
        "get_cup",
        "get_live",
    }
)

TransportFn = Callable[[str, dict[str, Any], dict[str, str], float], tuple[str, dict[str, str]]]


class MCPError(RuntimeError):
    """Raised when a Streamable HTTP MCP server returns a JSON-RPC error."""


def parse_streamable_http_body(body: str) -> dict[str, Any]:
    """Parse either a plain JSON or Server-Sent Events (SSE) MCP response body."""
    stripped = body.strip()
    if not stripped:
        raise MCPError("Empty response body from MCP server")

    # Streamable HTTP servers may reply with `text/event-stream` (`data: {...}`).
    for line in stripped.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                parsed: dict[str, Any] = json.loads(payload)
                return parsed

    parsed_json: dict[str, Any] = json.loads(stripped)
    return parsed_json


def _default_transport(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[str, dict[str, str]]:
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed_url.scheme!r}")
    req = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return raw, resp_headers


@dataclass
class BattleTrainingMCPClient:
    """Minimal stdlib Streamable HTTP MCP client with a read-only allowlist."""

    url: str = DEFAULT_BATTLE_TRAINING_MCP_URL
    timeout: float = 20.0
    allow_mutating: bool = False
    allowed_tools: frozenset[str] = READ_ONLY_TOOLS
    transport: TransportFn = field(default=_default_transport, repr=False)
    session_id: str | None = None
    _request_id: int = 0

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params if params is not None else {},
        }
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "jupyter-mcp-server-battle-training-example/1.0",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        raw_body, resp_headers = self.transport(self.url, payload, headers, self.timeout)
        if "mcp-session-id" in resp_headers:
            self.session_id = resp_headers["mcp-session-id"]

        data = parse_streamable_http_body(raw_body)
        if "error" in data and data["error"] is not None:
            err = data["error"]
            raise MCPError(f"MCP error ({err.get('code')}): {err.get('message')}")
        result: dict[str, Any] = data.get("result", {})
        return result

    def initialize(self) -> dict[str, Any]:
        """Perform the MCP initialize handshake."""
        return self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": "jupyter-mcp-server-battle-training-example",
                    "version": "0.1.0",
                },
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        """Return all tools advertised by the Streamable HTTP MCP server."""
        result = self._rpc("tools/list", {})
        tools: list[dict[str, Any]] = result.get("tools", [])
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a tool, enforcing the read-only allowlist unless opted in."""
        if not self.allow_mutating and name not in self.allowed_tools:
            raise PermissionError(
                f"Tool '{name}' is not in the read-only allowlist. "
                "Pass allow_mutating=True to explicitly opt in to mutating tools."
            )
        return self._rpc(
            "tools/call",
            {
                "name": name,
                "arguments": arguments if arguments is not None else {},
            },
        )


def build_multi_mcp_config(
    jupyter_mcp_url: str = DEFAULT_JUPYTER_MCP_URL,
    battle_training_url: str = DEFAULT_BATTLE_TRAINING_MCP_URL,
) -> dict[str, dict[str, str]]:
    """Build a dual Streamable HTTP MCP server config for notebook workflows."""
    return {
        "jupyter": {
            "transport": "streamable-http",
            "url": jupyter_mcp_url,
        },
        "battle-training": {
            "transport": "streamable-http",
            "url": battle_training_url,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Query the Battle Training Streamable HTTP MCP server."
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("BATTLE_TRAINING_MCP_URL", DEFAULT_BATTLE_TRAINING_MCP_URL),
        help="Streamable HTTP MCP endpoint URL.",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="List all tools advertised by the server.",
    )
    parser.add_argument(
        "--call",
        metavar="TOOL",
        help="Call a read-only tool by name (e.g. get_rules, list_ladders).",
    )
    parser.add_argument(
        "--args",
        default="{}",
        help="JSON object of arguments for --call (default: '{}').",
    )
    args = parser.parse_args(argv)

    client = BattleTrainingMCPClient(url=args.url)
    client.initialize()

    if args.list_tools:
        tools = client.list_tools()
        sys.stdout.write(f"Discovered {len(tools)} tools at {args.url}:\n")
        for tool in tools:
            name = tool.get("name", "")
            tag = "read-only" if name in READ_ONLY_TOOLS else "mutating"
            sys.stdout.write(f"  - {name} [{tag}]\n")
        return 0

    if args.call:
        tool_args = json.loads(args.args)
        result = client.call_tool(args.call, tool_args)
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
