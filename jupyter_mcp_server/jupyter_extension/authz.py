# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Authorization of MCP tool calls.

Authentication alone is not enough here. The tools reach the server's kernel and
contents managers directly, so the Jupyter ``Authorizer`` that guards the native
``/api/kernels`` and ``/api/contents`` routes never sees those operations. A user
the Authorizer would refuse to let start a kernel could otherwise run code
through ``execute_code``.

This module names, for each built-in tool, the Jupyter permissions
(``resource``/``action`` pairs, as used by ``jupyter_server.auth.authorized``)
and the delegated MCP scopes it needs, and checks both for the current request.
A tool that is not listed (an extension tool, or a JupyterLab command routed
through ``jupyter_mcp_tools``) needs the strongest requirements, so a new tool
is denied to restricted callers until someone decides what it needs.

With Jupyter's default ``AllowAllAuthorizer`` and an unscoped identity, every
check passes and behaviour is unchanged.

The delegated scopes apply in MCP_SERVER mode too, where there is no Jupyter
``Authorizer``: :class:`~jupyter_mcp_server.server.MCPServerWithCORS` checks
them with :func:`scope_denial_reason` before every tool call, resource read
and prompt (GHSA-g635-4824-3mgr, GHSA-3g5c-39rw-mghw), from the same table.
Servers a host builds per toolset are the same class
(:class:`~jupyter_mcp_server.server.ScopedMCPServer`), so the checks travel
with the tools they lift (GHSA-3rmq-4j45-mgfw). A task is held to the
requirement of the call that created it (GHSA-gv2m-429j-j3v5), and the
management routes need :data:`SCOPE_MANAGE` (GHSA-wppc-9r2w-4xc5).

@module jupyter_mcp_server.jupyter_extension.authz
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any

from jupyter_mcp_server.identity import Identity

#: Delegated MCP scopes, as documented in docs/security/oauth.
SCOPE_READ = "notebooks:read"
SCOPE_WRITE = "notebooks:write"
SCOPE_EXECUTE = "code:execute"
#: Operating the server itself: ``PUT /api/connect`` and ``DELETE /api/stop``.
#: No tool needs it; a delegated client is given it only on purpose.
SCOPE_MANAGE = "server:manage"


@dataclass(frozen=True)
class Requirement:
    """What a tool needs: Jupyter permissions and delegated scopes."""

    #: ``(resource, action)`` pairs checked with the Jupyter ``Authorizer``.
    permissions: tuple[tuple[str, str], ...]
    #: Scopes the caller's ``Identity`` must allow.
    scopes: tuple[str, ...]


_READ_CONTENTS = Requirement((("contents", "read"),), (SCOPE_READ,))
_WRITE_CONTENTS = Requirement((("contents", "read"), ("contents", "write")), (SCOPE_WRITE,))
_EXECUTE_IN_NOTEBOOK = Requirement(
    (("contents", "read"), ("contents", "write"), ("kernels", "execute")),
    (SCOPE_WRITE, SCOPE_EXECUTE),
)

#: Requirements of the built-in tools.
TOOL_REQUIREMENTS: dict[str, Requirement] = {
    "list_files": _READ_CONTENTS,
    "download_file": _READ_CONTENTS,
    "list_notebooks": _READ_CONTENTS,
    "read_notebook": _READ_CONTENTS,
    "read_cell": _READ_CONTENTS,
    "list_kernels": Requirement((("kernels", "read"), ("kernelspecs", "read")), (SCOPE_READ,)),
    "insert_cell": _WRITE_CONTENTS,
    "overwrite_cell_source": _WRITE_CONTENTS,
    "edit_cell_source": _WRITE_CONTENTS,
    "delete_cell": _WRITE_CONTENTS,
    "clear_cell_output": _WRITE_CONTENTS,
    "move_cell": _WRITE_CONTENTS,
    "execute_cell": _EXECUTE_IN_NOTEBOOK,
    "insert_execute_code_cell": _EXECUTE_IN_NOTEBOOK,
    # The reactive tools: a run is one or more execute_cell, the graph is read
    # from the cells' sources, and removing a cell is delete_cell.
    "reactive_run_cell": _EXECUTE_IN_NOTEBOOK,
    "reactive_run_code": _EXECUTE_IN_NOTEBOOK,
    "reactive_run_stale": _EXECUTE_IN_NOTEBOOK,
    "reactive_plan": _READ_CONTENTS,
    "reactive_graph": _READ_CONTENTS,
    "reactive_remove_cell": _WRITE_CONTENTS,
    # Starts a kernel when no kernel_id is given, hence kernels:write.
    "execute_code": Requirement((("kernels", "execute"), ("kernels", "write")), (SCOPE_EXECUTE,)),
    # Connecting a notebook starts or binds a kernel and creates a session.
    "use_notebook": Requirement(
        (("contents", "read"), ("kernels", "write"), ("sessions", "write")), (SCOPE_READ,)
    ),
    "use_notebook_by_name": _READ_CONTENTS,
    "restart_notebook": Requirement((("kernels", "write"),), (SCOPE_EXECUTE,)),
    "unuse_notebook": Requirement((("kernels", "write"), ("sessions", "write")), (SCOPE_READ,)),
    # Points the server at another Jupyter deployment.
    "connect_to_jupyter": Requirement((("server", "write"),), (SCOPE_WRITE, SCOPE_EXECUTE)),
}

#: What any tool not listed above needs.
UNLISTED_TOOL_REQUIREMENT = Requirement(
    (
        ("contents", "write"),
        ("kernels", "execute"),
        ("kernels", "write"),
        ("server", "write"),
    ),
    (SCOPE_WRITE, SCOPE_EXECUTE),
)

#: Reading an MCP resource (notebook contents and outputs).
RESOURCE_READ_REQUIREMENT = _READ_CONTENTS

#: Requirements of the built-in prompts. ``jupyter_cite`` renders cell sources,
#: which is reading contents exactly as ``read_cell`` does.
PROMPT_REQUIREMENTS: dict[str, Requirement] = {
    "jupyter_cite": _READ_CONTENTS,
}

#: The management routes that change what the server is connected to or stop
#: it. The loopback, ``Host`` and ``Origin`` checks still apply on top.
MANAGEMENT_ROUTE_REQUIREMENT = Requirement((("server", "write"),), (SCOPE_MANAGE,))


def requirement_for_tool(tool_name: str, arguments: dict[str, Any] | None) -> Requirement:
    """The requirement of one call, taking arguments that widen it into account."""
    requirement = TOOL_REQUIREMENTS.get(tool_name, UNLISTED_TOOL_REQUIREMENT)
    if tool_name == "use_notebook" and (arguments or {}).get("mode") == "create":
        requirement = Requirement(
            (*requirement.permissions, ("contents", "write")),
            (*requirement.scopes, SCOPE_WRITE),
        )
    return requirement


def requirement_for_prompt(prompt_name: str) -> Requirement:
    """The requirement of one prompt. A prompt not listed (an extension's)
    needs the strongest requirements, as an unlisted tool does."""
    return PROMPT_REQUIREMENTS.get(prompt_name, UNLISTED_TOOL_REQUIREMENT)


def missing_scope(identity: Identity | None, scopes: tuple[str, ...]) -> str | None:
    """The first of ``scopes`` the caller lacks, or ``None``. O(len(scopes))."""
    if identity is None or not identity.scopes:
        return None
    for scope in scopes:
        if not identity.has_scope(scope):
            return scope
    return None


def scope_denial_reason(identity: Identity | None, requirement: Requirement) -> str | None:
    """Which delegated scope the caller lacks, or ``None`` when it has them all.

    An unscoped identity (a Jupyter token, ``--mcp-token``) and no identity at
    all keep full authority: nothing was delegated.
    """
    scope = missing_scope(identity, requirement.scopes)
    if scope is not None:
        return f"the credential does not grant the '{scope}' scope"
    return None


async def denial_reason(handler, identity: Identity | None, requirement: Requirement) -> str | None:
    """Why the current request may not do this, or ``None`` when it may.

    ``handler`` is the Jupyter request handler; its ``authorizer`` and
    ``current_user`` are those of the request, exactly as the native routes use
    them.
    """
    denied = scope_denial_reason(identity, requirement)
    if denied:
        return denied

    authorizer = getattr(handler, "authorizer", None)
    if authorizer is None:
        # No Authorizer configured means Jupyter itself would not restrict.
        return None
    user = handler.current_user
    for resource, action in requirement.permissions:
        allowed = authorizer.is_authorized(handler, user, action, resource)
        if inspect.isawaitable(allowed):
            allowed = await allowed
        if not allowed:
            return f"Jupyter does not authorize '{action}' on '{resource}' for this user"
    return None
