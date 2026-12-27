# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Authorization of tool calls in Jupyter Server extension mode.

The extension handlers must apply the request's Jupyter ``Authorizer`` and the
caller's delegated scopes before a tool runs, because the tools reach the kernel
and contents managers directly and the native routes' checks never see them.
"""

import pytest

from jupyter_mcp_server.identity import Identity
from jupyter_mcp_server.jupyter_extension import authz


class _Authorizer:
    """Allows only the listed ``(resource, action)`` pairs."""

    def __init__(self, allowed):
        self.allowed = set(allowed)
        self.asked = []

    def is_authorized(self, handler, user, action, resource):
        self.asked.append((resource, action))
        return (resource, action) in self.allowed


class _AsyncAuthorizer(_Authorizer):
    async def is_authorized(self, handler, user, action, resource):
        return super().is_authorized(handler, user, action, resource)


class _Handler:
    def __init__(self, authorizer):
        self.authorizer = authorizer
        self.current_user = object()


READ_ONLY = [("contents", "read"), ("kernels", "read"), ("kernelspecs", "read")]
EVERYTHING = [
    (resource, action)
    for resource in ("contents", "kernels", "kernelspecs", "sessions", "server")
    for action in ("read", "write", "execute")
]


def test_every_builtin_tool_has_an_explicit_requirement():
    """A new built-in tool must be given a requirement, not fall to the default."""
    # The server's own tools, as they stood before any extension contributed:
    # an extension's tools take the unlisted requirement, the strictest one.
    from jupyter_mcp_server.server import SCAFFOLD_TOOLS

    missing = sorted(name for name in SCAFFOLD_TOOLS if name not in authz.TOOL_REQUIREMENTS)
    assert not missing, f"tools without an authorization requirement: {missing}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("execute_code", {"code": "print(1)"}),
        ("execute_cell", {"cell_index": 0}),
        ("insert_cell", {"cell_index": 0, "cell_type": "code", "cell_source": "1"}),
        ("use_notebook", {"notebook_path": "x.ipynb", "mode": "create"}),
        ("restart_notebook", {"notebook_name": "x"}),
        ("some_extension_tool", {}),
    ],
)
async def test_read_only_jupyter_user_is_refused_writes_and_execution(tool, arguments):
    handler = _Handler(_Authorizer(READ_ONLY))
    reason = await authz.denial_reason(
        handler, Identity(username="viewer"), authz.requirement_for_tool(tool, arguments)
    )
    assert reason is not None
    assert "Jupyter does not authorize" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", ["read_notebook", "read_cell", "list_files", "list_notebooks", "list_kernels"]
)
async def test_read_only_jupyter_user_may_read(tool):
    handler = _Handler(_Authorizer(READ_ONLY))
    assert (
        await authz.denial_reason(
            handler, Identity(username="viewer"), authz.requirement_for_tool(tool, {})
        )
        is None
    )


@pytest.mark.asyncio
async def test_delegated_read_scope_does_not_allow_code_execution():
    handler = _Handler(_Authorizer(EVERYTHING))
    identity = Identity(username="owner", scopes=("notebooks:read",))
    reason = await authz.denial_reason(
        handler, identity, authz.requirement_for_tool("execute_code", {"code": "print(1)"})
    )
    assert reason is not None
    assert "code:execute" in reason


@pytest.mark.asyncio
async def test_delegated_read_scope_allows_reading():
    handler = _Handler(_Authorizer(EVERYTHING))
    identity = Identity(username="owner", scopes=("notebooks:read",))
    assert (
        await authz.denial_reason(
            handler, identity, authz.requirement_for_tool("read_notebook", {})
        )
        is None
    )


@pytest.mark.asyncio
async def test_unscoped_identity_with_permissive_authorizer_is_unchanged():
    """The default deployment: full token, AllowAll authorizer, nothing refused."""
    handler = _Handler(_Authorizer(EVERYTHING))
    identity = Identity(username="owner")
    for tool in [*authz.TOOL_REQUIREMENTS, "some_extension_tool"]:
        assert (
            await authz.denial_reason(
                handler, identity, authz.requirement_for_tool(tool, {"mode": "create"})
            )
            is None
        ), tool


@pytest.mark.asyncio
async def test_async_authorizer_is_awaited():
    handler = _Handler(_AsyncAuthorizer(READ_ONLY))
    reason = await authz.denial_reason(
        handler, Identity(username="viewer"), authz.requirement_for_tool("execute_code", {})
    )
    assert reason is not None


def test_creating_a_notebook_needs_write():
    connect = authz.requirement_for_tool("use_notebook", {"mode": "connect"})
    create = authz.requirement_for_tool("use_notebook", {"mode": "create"})
    assert ("contents", "write") not in connect.permissions
    assert ("contents", "write") in create.permissions
    assert "notebooks:write" in create.scopes
