# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`prompts/get` is authorized like `tools/call` (GHSA-3g5c-39rw-mghw).

`jupyter_cite` renders cell sources, so it needs what `read_cell` needs: the
`notebooks:read` delegated scope in both modes, and Jupyter's `contents:read`
permission in extension mode. The check runs before the prompt renders, so a
refused caller is not told which notebooks are connected either.
"""

from __future__ import annotations

import pytest
from mcp.shared.exceptions import MCPError

from jupyter_mcp_server.identity import Identity, reset_current_identity, set_current_identity
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.jupyter_extension.handlers import MCPSSEHandler

CITE = {"prompt": "x", "cell_indices": "0-", "notebook_name": "secret"}
EXECUTE_ONLY = Identity(username="alice", client_id="c", scopes=(authz.SCOPE_EXECUTE,))
READER = Identity(username="alice", client_id="c", scopes=(authz.SCOPE_READ,))


class _Notebooks:
    """Records whether the prompt reached the notebooks at all."""

    def __init__(self) -> None:
        self.touched = False
        self._current_notebook = "secret-current"

    def __contains__(self, name):
        self.touched = True
        return False

    def list_all_notebooks(self):
        self.touched = True
        return {"secret": {}, "private-analysis": {}}


@pytest.fixture
def notebooks(monkeypatch):
    from jupyter_mcp_server import server

    fake = _Notebooks()
    monkeypatch.setattr(server, "notebook_manager", fake)
    return fake


async def _as(identity, factory):
    token = set_current_identity(identity)
    try:
        return await factory()
    finally:
        reset_current_identity(token)


def test_jupyter_cite_needs_what_read_cell_needs():
    assert authz.requirement_for_prompt("jupyter_cite") == authz.TOOL_REQUIREMENTS["read_cell"]


def test_an_unlisted_prompt_needs_the_strongest_requirement():
    assert authz.requirement_for_prompt("some_extension_prompt") == authz.UNLISTED_TOOL_REQUIREMENT


class TestModuleMode:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("notebook_name", ["secret", ""])
    async def test_a_caller_without_the_read_scope_is_refused(self, notebooks, notebook_name):
        from jupyter_mcp_server.server import mcp

        refusal = r"Not allowed to get prompt jupyter_cite.*notebooks:read"
        with pytest.raises(MCPError, match=refusal) as caught:
            await _as(
                EXECUTE_ONLY,
                lambda: mcp.get_prompt("jupyter_cite", {**CITE, "notebook_name": notebook_name}),
            )
        # Refused before rendering: no notebook read, no connected names leaked.
        assert notebooks.touched is False
        assert "private-analysis" not in str(caught.value)

    @pytest.mark.asyncio
    async def test_a_reader_reaches_the_prompt(self, notebooks):
        from jupyter_mcp_server.server import mcp

        # The fake has no notebook connected, so rendering fails — after the
        # authorization let it through.
        with pytest.raises(ValueError, match="Error rendering prompt jupyter_cite"):
            await _as(READER, lambda: mcp.get_prompt("jupyter_cite", CITE))
        assert notebooks.touched is True


class _Authorizer:
    def __init__(self, allowed):
        self.allowed = set(allowed)

    def is_authorized(self, handler, user, action, resource):
        return (resource, action) in self.allowed


class _Handler:
    """What `_get_prompt` reads off the Tornado handler."""

    def __init__(self, allowed):
        self.authorizer = _Authorizer(allowed)
        self.current_user = object()


def _cite() -> dict:
    return {"name": "jupyter_cite", "arguments": CITE}


class TestExtensionMode:
    @pytest.mark.asyncio
    async def test_the_authorizer_refusing_contents_read_refuses_the_prompt(self, notebooks):
        viewer = _Handler({("kernels", "read"), ("kernelspecs", "read")})
        answer = await _as(
            Identity(username="viewer"),
            lambda: MCPSSEHandler._get_prompt(viewer, 7, _cite()),
        )
        assert answer["id"] == 7
        assert "Not allowed to get prompt jupyter_cite" in answer["error"]["message"]
        assert "'read' on 'contents'" in answer["error"]["message"]
        assert notebooks.touched is False

    @pytest.mark.asyncio
    async def test_a_scoped_jupyter_user_without_read_is_refused(self, notebooks):
        everything = _Handler({("contents", "read")})
        answer = await _as(
            EXECUTE_ONLY,
            lambda: MCPSSEHandler._get_prompt(everything, 8, _cite()),
        )
        assert "notebooks:read" in answer["error"]["message"]
        assert notebooks.touched is False

    @pytest.mark.asyncio
    async def test_an_authorized_user_reaches_the_prompt(self, notebooks):
        reader = _Handler({("contents", "read")})
        answer = await _as(
            Identity(username="alice"),
            lambda: MCPSSEHandler._get_prompt(reader, 9, _cite()),
        )
        # Past the authorization: the fake connects no notebook.
        assert "Not allowed" not in answer["error"]["message"]
        assert notebooks.touched is True
