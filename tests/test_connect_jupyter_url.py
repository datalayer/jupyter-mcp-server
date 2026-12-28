# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Unit tests for query-string URL handling in connect_to_jupyter."""

from unittest.mock import MagicMock, patch

import pytest

from jupyter_mcp_server.capabilities import JUPYTER_CONNECT
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.connect_jupyter_tool import (
    ConnectJupyterTool,
    _check_jupyter_server,
    _normalize_jupyter_url,
)


def test_normalize_jupyter_url_extracts_query_token_and_strips_query() -> None:
    clean_url, extracted = _normalize_jupyter_url("http://127.0.0.1:8888/?token=SECRET123", None)
    assert clean_url == "http://127.0.0.1:8888/"
    assert extracted == "SECRET123"


def test_normalize_jupyter_url_preserves_path_without_query() -> None:
    clean_url, extracted = _normalize_jupyter_url("http://localhost:8889/", "TOK")
    assert clean_url == "http://localhost:8889/"
    assert extracted == "TOK"


def test_normalize_jupyter_url_keeps_explicit_token_and_subpath() -> None:
    clean_url, extracted = _normalize_jupyter_url(
        "http://127.0.0.1:8888/user/alice/?token=URLTOK#lab", "EXPLICIT"
    )
    assert clean_url == "http://127.0.0.1:8888/user/alice/"
    assert extracted == "EXPLICIT"


def test_check_jupyter_server_probes_clean_api_status_url() -> None:
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {}
    with patch(
        "jupyter_mcp_server.tools.connect_jupyter_tool.requests.get",
        return_value=fake_resp,
    ) as mock_get:
        _check_jupyter_server("http://127.0.0.1:8888/?token=TOK42", None)

    mock_get.assert_called_once_with(
        "http://127.0.0.1:8888/api/status",
        headers={"Authorization": "token TOK42"},
        timeout=10.0,
        allow_redirects=False,
    )


@pytest.mark.asyncio
async def test_connect_to_jupyter_stores_clean_url_and_extracted_token() -> None:
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {}
    tool = ConnectJupyterTool()
    with (
        patch(
            "jupyter_mcp_server.tools.connect_jupyter_tool.capabilities_enabled",
            side_effect=lambda cap: cap == JUPYTER_CONNECT,
        ),
        patch(
            "jupyter_mcp_server.tools.connect_jupyter_tool.requests.get",
            return_value=fake_resp,
        ),
        patch("jupyter_mcp_server.tools.connect_jupyter_tool.set_config") as mock_set_config,
        patch("jupyter_mcp_server.server_context.ServerContext.reset"),
    ):
        result = await tool.execute(
            mode=ServerMode.MCP_SERVER,
            jupyter_url="http://127.0.0.1:8888/?token=TOK99",
            jupyter_token=None,
        )

    assert "Authentication: Token-based" in result
    mock_set_config.assert_called_once_with(
        document_provider="jupyter",
        code_sandbox_url="http://127.0.0.1:8888/",
        code_sandbox_token="TOK99",
        document_url="http://127.0.0.1:8888/",
        document_token="TOK99",
    )
