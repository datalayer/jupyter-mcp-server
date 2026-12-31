# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""This server's own tools, offered the way an extension offers tools.

Every tool in :mod:`jupyter_mcp_server.server` is registered by a decorator on
one module-level server. That works for the process that serves *that* server
and for nothing else:

* **an extension cannot narrow one.** Extending a tool is declared by name
  against a contribution, and a decorated function is not a contribution — so
  a deployment that addresses notebooks by uid rather than by path had to
  reach into the live server's tool manager, take ``use_notebook`` off and put
  a replacement on, which is a patch on somebody's internals dressed up as a
  feature;
* **a host cannot build a server that has them.** A host builds a server per
  set of toolsets, from what was contributed. Built from contributions alone,
  such a server would have every extension's tools and none of this server's
  own — the notebook tools missing from the notebook server.

So they are contributed here, by one extension that is registered like any
other. Nothing about how they are written changes: the decorators stay, the
names stay, and this reads what they registered.

The same is true of everything else the module-level server holds — its
resources, its prompt, the request handlers for `resources/subscribe`,
`logging/setLevel`, and the management routes — but none
of that is a contribution and some of it could not be one. A built server is
*furnished* with them instead, on `on_server`, which is the hook for what a
tool list cannot express. Leaving them out is worse than losing the tools:
`initialize` would tell a client this server does not do subscriptions, and a
client that reads the capability does not then ask.

@module jupyter_mcp_server.core_tools
"""

from __future__ import annotations

import logging
from typing import Any

from reactor import PluginCompatibility, PluginManifest
from reactor_mcp_server import McpExtension, ToolSpec, Toolset

logger = logging.getLogger(__name__)

#: The tools whose call may outlive the request that made it, and how:
#: ``"optional"`` gives a task to a client that speaks tasks and the plain
#: call to any other. The tools that run code: a cell can take ten minutes,
#: and a client should not have to hold a connection open for them.
#:
#: Said by name, in one place, because the tools are registered by a
#: decorator on a server that is made before them: the module server and
#: every server a host builds read this.
TASK_TOOLS: dict[str, str] = {
    "execute_cell": "optional",
    "execute_code": "optional",
    "insert_execute_code_cell": "optional",
    # A reactive run is as many cells as read from the one that ran.
    "reactive_run_cell": "optional",
    "reactive_run_code": "optional",
    "reactive_run_stale": "optional",
}

#: The toolset of the reactive tools, which is also the prefix of their names.
REACTIVE_TOOLSET = "reactive"


def core_toolset() -> str:
    """The toolset this server's own tools belong to: ``notebooks`` or
    ``notebooks-yjs``, the one this server is set to (``--notebook-toolset``,
    ``JUPYTER_MCP_NOTEBOOK_TOOLSET``; ``notebooks`` when nothing says).

    The name is the choice of how the shared notebooks are opened, so a
    server offers the one that is true of it and not the other: the document
    server holds a notebook in Loro or in Yjs, and tools offered under the
    other name would be refused the room on their first call.

    A client that wants nothing else asks for it by name —
    ``/mcp?only=notebooks`` — and one that says nothing gets it, because
    a Jupyter MCP server without the notebook tools is not what anybody
    connected for.
    """
    from jupyter_mcp_server.config import get_config  # noqa: PLC0415

    return get_config().notebook_toolset


#: What each toolset says of itself to a client choosing one.
_DESCRIPTIONS = {
    "notebooks": (
        "Read, edit and run notebooks on a Jupyter server or a code sandbox. "
        "The shared notebooks are opened in Loro rooms."
    ),
    "notebooks-yjs": (
        "Read, edit and run notebooks on a Jupyter server or a code sandbox. "
        "The shared notebooks are opened in the Yjs rooms of jupyter-collaboration."
    ),
}


#: What the reactive toolset says of itself, and what a model should know to
#: use it well: sent with the server's instructions when the toolset is on.
_REACTIVE_DESCRIPTION = (
    "Run a notebook's cells reactively: running a cell runs again the cells that "
    "read what it defines, in order, and the tools say which outputs are stale."
)
REACTIVE_INSTRUCTIONS = (
    "**REACTIVE CELLS**: to change a value other cells read, run its cell with "
    "`reactive_run_cell` rather than `execute_cell`: the cells that read what it "
    "defines run again after it, in dependency order, so no output is left computed "
    "from an old value. `reactive_graph` says which outputs are stale and why; "
    "`reactive_run_stale` runs them again. One cell defines a name: a name two cells "
    "define is refused, as are cells that read from each other in a circle."
)


def toolset_of(name: str) -> str:
    """The toolset one of this server's own tools belongs to."""
    return REACTIVE_TOOLSET if name.startswith(f"{REACTIVE_TOOLSET}_") else core_toolset()


class CoreToolsExtension(McpExtension):
    """The server's own tools, as contributions.

    Registered by the extension manager itself rather than through an entry
    point: it contributes what this distribution ships, so a deployment
    cannot end up without it by not installing something.
    """

    def __init__(self) -> None:
        self._lifted: tuple[ToolSpec, ...] | None = None

    def manifest(self) -> PluginManifest:
        from jupyter_mcp_server.__version__ import __version__  # noqa: PLC0415

        return PluginManifest(
            name="jupyter-mcp-server",
            version=__version__,
            description="The notebook and reactive tools this server ships itself.",
            author="Datalayer",
            tags=["jupyter", "notebooks"],
            compatibility=PluginCompatibility(api_version="v1"),
        )

    def toolsets(self) -> tuple[Toolset, ...]:
        name = core_toolset()
        return (
            Toolset(name=name, description=_DESCRIPTIONS[name]),
            # Opt-in where a client chooses its toolsets in the URL
            # (`/mcp?reactive`): one that came for the notebook tools does
            # not read six more descriptions. A server that serves one tool
            # list (stdio, streamable HTTP, the Jupyter extension) has them.
            Toolset(
                name=REACTIVE_TOOLSET,
                title="Reactive cells",
                description=_REACTIVE_DESCRIPTION,
                instructions=REACTIVE_INSTRUCTIONS,
                default=False,
            ),
        )

    def tools(self) -> tuple[ToolSpec, ...]:
        """Every tool the server registered on itself, as a `ToolSpec`.

        Lifted once and kept. Twice would read a server that extensions have
        since registered their resolved tools on — including this
        extension's own, already narrowed by whoever narrows them — and offer
        each of those again, extended a second time.
        """
        if self._lifted is None:
            self._lifted = tuple(self._lift())
        return self._lifted

    def on_server(self, server: Any) -> None:
        """Furnish a built server with everything else this one registers."""
        from jupyter_mcp_server.server import ScopedMCPServer, mcp  # noqa: PLC0415

        if server is mcp:
            # The module server already has its own; putting them back would
            # be a no-op at best and a duplicate-registration warning at worst.
            return
        if not isinstance(server, ScopedMCPServer):
            # The notebook resources and `jupyter_cite` read contents. On a
            # server that checks no delegated scope they would be served to
            # any caller (GHSA-3rmq-4j45-mgfw), so they are not put there.
            raise TypeError(
                f"Refusing to furnish {type(server).__name__}: a built server must be "
                "a ScopedMCPServer, which checks the caller's delegated scopes"
            )
        furnish(server, mcp)

    def _lift(self) -> list[ToolSpec]:
        from jupyter_mcp_server.server import SCAFFOLD_TOOLS, mcp  # noqa: PLC0415

        manager = mcp._tool_manager
        specs: list[ToolSpec] = []
        for name in SCAFFOLD_TOOLS:
            tool: Any = manager.get_tool(name)
            if tool is None:  # pragma: no cover - a tool cannot leave the module
                logger.warning("This server no longer registers '%s'", name)
                continue
            specs.append(
                ToolSpec(
                    name=name,
                    handler=tool.fn,
                    description=tool.description or "",
                    title=tool.title or "",
                    annotations=tool.annotations,
                    toolset=toolset_of(name),
                    task=TASK_TOOLS.get(name),
                )
            )
        return specs


def furnish(target: Any, source: Any) -> None:
    """Give `target` what `source` holds besides its tools.

    Resources, templates, prompts, the request handlers registered on the
    low-level server, and the management routes. Each is copied only where
    the target has nothing under that name: an extension that put its own
    `capabilities://` on the server it was handed meant that one.

    Reaching into the SDK's registries, deliberately and in one place. There
    is no public "register what that server registered", and the alternative
    — every deployment that builds its own server rediscovering which
    internals to copy — is the same reach, spread out and unversioned.

    Never raises: a server without the notebook resources still serves
    notebooks, and failing the build over the furniture would take the tools
    with it.
    """
    try:
        registry = target._resource_manager
        held = source._resource_manager
        for uri, resource in held._resources.items():
            registry._resources.setdefault(uri, resource)
        for uri, template in held._templates.items():
            registry._templates.setdefault(uri, template)
    except Exception:  # noqa: BLE001 - the SDK moved its registry
        logger.exception("The built server has none of this server's resources")

    try:
        for name, prompt in source._prompt_manager._prompts.items():
            target._prompt_manager._prompts.setdefault(name, prompt)
    except Exception:  # noqa: BLE001
        logger.exception("The built server has none of this server's prompts")

    try:
        handlers = target._lowlevel_server._request_handlers
        for method, entry in source._lowlevel_server._request_handlers.items():
            # Not `tasks/*`: a built server speaks tasks through the
            # extension it was made with, and its own tools' modes.
            if not method.startswith("tasks/"):
                handlers.setdefault(method, entry)
    except Exception:  # noqa: BLE001
        logger.exception(
            "The built server serves none of this server's extra methods; "
            "subscriptions will be missing from what it advertises"
        )

    try:
        known = {getattr(route, "path", None) for route in target._custom_starlette_routes}
        for route in source._custom_starlette_routes:
            if getattr(route, "path", None) not in known:
                target._custom_starlette_routes.append(route)
    except Exception:  # noqa: BLE001
        logger.exception("The built server serves none of this server's own routes")
