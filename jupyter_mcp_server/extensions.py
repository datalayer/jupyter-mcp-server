# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Extension mechanism for Jupyter MCP Server.

Extensions are standalone Python packages that plug additional capabilities
into the server — extra MCP tools, alternative kernel factories, or custom
``execute_code`` routing — without the core needing to know about them.

Discovery, registration and lifecycle are :mod:`reactor_mcp_server`'s, the
extensible MCP server foundation built on :mod:`reactor`. What that gives this
server, and what this module used to do by hand:

* **a tool is a contribution.** An extension declares its tools with
  :func:`~reactor_mcp_server.tool` and the host collects them, rather than
  being handed the server and registering functions on it;
* **a tool can be extended.** An extension narrows, wraps or re-describes a
  tool *another* extension declared, by name and in a declared order. Before
  this the only lever was to register a tool of the same name and be loaded
  second — the SDK keeps the first registration — so which extension won
  depended on how the entry point names happened to sort;
* **toolsets.** Tools belong to a named set, and a deployment that serves this
  through ``reactor_mcp_server``'s application lets a client pick them in the
  URL (``/mcp?sandboxes``). An extension whose toolset nobody asked for is not
  registered at all.

* **MCP extensions.** What goes beyond the core protocol is a reactor
  extension the host loads. This server loads Tasks
  (``io.modelcontextprotocol/tasks``), so a tool declared with ``task=`` may
  outlive the request that called it; the others are loaded by being named.

What stays here is what is *Jupyter's*: making a code sandbox, intercepting
``execute_code``, and declaring capabilities.

Each extension:

* is published on the ``reactor.mcp.extensions`` entry-point group,
* subclasses :class:`JupyterMCPExtension`,
* describes itself with a :class:`~reactor.PluginManifest`.

The group is shared with every ``reactor_mcp_server`` host, so a package
installed beside this server may publish extensions that were not written for
it: plain :class:`~reactor_mcp_server.McpExtension` subclasses. Those are
registered only when ``JUPYTER_MCP_EXTENSIONS`` names them (see
:meth:`ExtensionManager.discover`); a :class:`JupyterMCPExtension` needs no
naming.

The first bundled extension is ``jupyter_mcp_sandboxes`` (see
``extensions/sandboxes``), which contributes the sandbox lifecycle tools and
sandbox-backed execution.
"""

from __future__ import annotations

import logging
import math
import os
import typing
from collections.abc import Iterator, Sequence
from importlib import metadata
from typing import Any

from reactor import PluginManifest, ReactorExtension
from reactor_mcp_server import (
    ENTRY_POINT_GROUP,
    McpExtension,
    McpHost,
    ToolSpec,
)
from reactor_mcp_server.extensions import tasks

from jupyter_mcp_server import identity
from jupyter_mcp_server.__version__ import __version__
from jupyter_mcp_server.jupyter_extension import authz

logger = logging.getLogger(__name__)

#: Entry-point group used to discover installed extensions.
#:
#: The foundation's group, not one of this server's own: an extension written
#: for any ``reactor_mcp_server`` host works here, and one written for this
#: server works in any other.
EXTENSION_ENTRY_POINT_GROUP = ENTRY_POINT_GROUP

#: Comma-separated entry-point names to load, to the exclusion of everything
#: else on the group, and whatever kind of extension they are. Unset or empty
#: means every installed :class:`JupyterMCPExtension`, which is what a server
#: should normally do: an extension written for another host is on the same
#: group, and only loads here by being named.
EXTENSIONS_ENV = "JUPYTER_MCP_EXTENSIONS"

#: Seconds a call of a tool that may be a task is given to end and answer its
#: plain result, to a client that declared the Tasks extension; still running
#: then, it answers a task. ``0``: every such call answers a task at once.
#: Unset: the extension's own bound (5 seconds).
TASK_INLINE_SECONDS_ENV = "JUPYTER_MCP_TASK_INLINE_SECONDS"


def task_settings() -> tasks.TaskSettings:
    """The settings of the Tasks extension this server loads: the
    extension's own, with the inline bound the environment names
    (:data:`TASK_INLINE_SECONDS_ENV`). Read when a host is made.

    :raises ValueError: when the variable is not a number of seconds, 0 or
        more.
    """
    asked = (os.environ.get(TASK_INLINE_SECONDS_ENV) or "").strip()
    if not asked:
        return tasks.TaskSettings()
    try:
        seconds = float(asked)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"{TASK_INLINE_SECONDS_ENV} is {asked!r}: a number of seconds, 0 or more"
        )
    return tasks.TaskSettings(inline_seconds=seconds)


class JupyterMCPExtension(McpExtension):
    """Base class for Jupyter MCP Server extensions.

    Everything :class:`~reactor_mcp_server.McpExtension` offers — tools,
    extensions of other extensions' tools, toolsets, resources, prompts — plus
    the three hooks that are about *this* server rather than about MCP.

    Subclasses override what they need; every hook has a safe default.
    """

    def get_active_code_sandbox(self, config: Any, logger: logging.Logger) -> Any | None:
        """Return the execution backend the caller selected, if any.

        ``use_sandbox`` is owned by an extension, but ``use_notebook`` needs to
        know whether the caller already chose a backend before it opens a
        notebook. Return the live selected sandbox, or ``None`` when this
        extension has no active selection.
        """
        return None

    def create_code_sandbox(self, config: Any, logger: logging.Logger) -> Any | None:
        """Optionally build a kernel for the current configuration.

        Return a kernel-like object (exposing the ``JupyterKernelClient``
        interface) to take over kernel creation, or ``None`` to let the core /
        other extensions handle it.
        """
        return None

    def create_new_code_sandbox(self, config: Any, logger: logging.Logger) -> Any | None:
        """Build a fresh backend, bypassing any active ``use_sandbox`` selection."""
        return None

    async def intercept_execute_code(
        self, code: str, timeout: int
    ) -> list[Any] | None:
        """Optionally handle an ``execute_code`` call.

        Return a list of outputs to short-circuit execution, or ``None`` to let
        the core kernel-backed path run.
        """
        return None

    def capabilities(self) -> list[Any]:
        """Declare what this extension lets the server do.

        Return :class:`jupyter_mcp_server.capabilities.Capability` values. An
        extension that genuinely adds an ability says so here rather than the
        core guessing from what is installed — and a client then sees the same
        named thing whether it came from the core, a flag or a plugin.
        """
        return []


def _declared_extension_class(published: Any) -> type | None:
    """The extension class an entry point's object promises, without building it.

    A class is its own answer; a factory function answers with its return
    annotation: a plugin class, or a reactor extension grouping plugins, which
    is never this server's own kind. ``None`` when neither says, and the only
    way to know is to call it: a factory annotated ``Any``, or with the base
    class every extension has, has not said which kind it returns.
    """
    if isinstance(published, type):
        return published
    try:
        returned = typing.get_type_hints(published).get("return")
    except Exception:  # noqa: BLE001 - an annotation that does not resolve says nothing
        return None
    if (
        isinstance(returned, type)
        and issubclass(returned, (McpExtension, ReactorExtension))
        and returned is not McpExtension
    ):
        return returned
    return None


def _installed_extensions(
    named: Sequence[str],
) -> Iterator[McpExtension | ReactorExtension]:
    """The extensions this server registers, of the ones installed.

    With ``named``, exactly those entry points, whatever they are: a plugin,
    or a reactor extension grouping several (the MCP extensions of
    ``reactor_mcp_server`` are published that way). Without, the
    :class:`JupyterMCPExtension` ones: an extension that says it is another
    kind is passed over before it is built, since building one can reach for
    a backend this server does not have.

    Read in one pass over the group, sorted by entry-point name so two runs on
    two machines build the same server. One extension failing to load costs
    that extension, not the server.
    """
    wanted = set(named)
    for entry_point in sorted(
        metadata.entry_points(group=EXTENSION_ENTRY_POINT_GROUP), key=lambda point: point.name
    ):
        if wanted and entry_point.name not in wanted:
            continue
        try:
            published = entry_point.load()
            if not wanted:
                declared = _declared_extension_class(published)
                if declared is not None and not issubclass(declared, JupyterMCPExtension):
                    logger.debug(
                        "Extension '%s' is not a JupyterMCPExtension: name it in %s to load it",
                        entry_point.name,
                        EXTENSIONS_ENV,
                    )
                    continue
            extension = published() if callable(published) else published
        except Exception:  # noqa: BLE001 - one plugin never breaks the rest
            logger.exception("Extension '%s' could not be loaded", entry_point.name)
            continue
        if not isinstance(extension, (McpExtension, ReactorExtension)):
            logger.error(
                "Extension '%s' is not an McpExtension: %r", entry_point.name, extension
            )
            continue
        if not wanted and not isinstance(extension, JupyterMCPExtension):
            logger.debug(
                "Extension '%s' is not a JupyterMCPExtension: name it in %s to load it",
                entry_point.name,
                EXTENSIONS_ENV,
            )
            continue
        yield extension


def _scoped_server(name: str, instructions: str | None, extensions: Sequence[Any]) -> Any:
    """Build each toolset's server as a
    :class:`~jupyter_mcp_server.server.ScopedMCPServer`, never a plain one,
    with the MCP extensions the host speaks.

    Imported here, not at the top: the server module reads this module's
    manager while it is being imported.
    """
    from jupyter_mcp_server.server import scoped_server

    return scoped_server(name, instructions, extensions)


def holds_the_scopes_of(record: tasks.TaskRecord) -> bool:
    """Whether the caller of this request still holds the delegated scopes of
    the tool a task was made by (GHSA-gv2m-429j-j3v5).

    The guard this server contributes to the Tasks extension
    (:data:`~reactor_mcp_server.extensions.tasks.TASK_GUARDS`). The extension
    asks it on the record it has already read — for ``tasks/get``,
    ``tasks/result``, ``tasks/update`` and ``tasks/cancel``, for each entry
    of ``tasks/list`` and before each notification of a change of status —
    and answers "no such task" when it says no. A credential narrowed since
    the task was made is refused there. Nothing is read or awaited: a caller
    with full authority, which is every caller but one with a narrowed
    credential, costs one lookup.
    """
    return not authz.missing_scope(
        identity.current_identity(), authz.requirement_for_tool(record.tool, None).scopes
    )


class TaskScopes(McpExtension):
    """Holds every task to its tool's delegated scopes, on each server of a
    host: contributes :func:`holds_the_scopes_of` to the Tasks extension."""

    def manifest(self) -> PluginManifest:
        return PluginManifest(
            name="jupyter-mcp-task-scopes",
            version=__version__,
            description="A task answers only to a caller who still holds its tool's scopes",
        )

    def contributions(self) -> Sequence[tuple[Any, Any]]:
        return ((tasks.TASK_GUARDS, holds_the_scopes_of),)


class ExtensionManager:
    """Discover, register and coordinate :class:`JupyterMCPExtension` plugins.

    A thin layer over :class:`reactor_mcp_server.McpHost`, which owns the
    reactor platform: manifests, compatibility, activation events, enablement
    and disposal are all its. What is added here is the three Jupyter hooks,
    which are dispatched to the extensions directly.
    """

    def __init__(self, host: McpHost | None = None) -> None:
        if host is None:
            host = McpHost(name="jupyter-mcp-server", server_factory=_scoped_server)
        elif host.server_factory is not _scoped_server:
            # A server this host builds serves the notebook tools, resources
            # and prompts lifted from the module server. Built as a plain
            # `MCPServer` it would serve them with no delegated-scope check
            # and no caller identity (GHSA-3rmq-4j45-mgfw): refuse the host.
            raise ValueError(
                "An ExtensionManager host builds its servers with "
                "jupyter_mcp_server.extensions._scoped_server; this host has "
                f"another server_factory ({host.server_factory!r})"
            )
        self._host = host
        # Tasks, on every server this host builds and on the module server:
        # the long tools are declared with `task=`, and a host that does not
        # load the extension refuses to build a server with such a tool.
        # Adding it twice adds it once, so a host that came with it keeps its
        # own settings. A short call answers inline, within the bound the
        # environment names (`task_settings`).
        host.add(tasks.extension(task_settings()))
        # And each of its tasks held to the delegated scopes of its tool.
        host.add(TaskScopes())
        self._tasks: tasks.TasksProtocol | None = None
        self._extensions: dict[str, McpExtension] = {}
        self._started = False
        self._discovered = False
        self._tools_registered = False
        self._capabilities_collected: set[str] = set()

    @property
    def host(self) -> McpHost:
        """The MCP host. What a caller reaches for to build a server."""
        return self._host

    @property
    def tasks_protocol(self) -> tasks.TasksProtocol:
        """The Tasks extension of this host: its settings, and where its
        tasks are kept (:meth:`~reactor_mcp_server.extensions.tasks.TasksProtocol.store`).

        Read once and kept: the host has one.
        """
        if self._tasks is None:
            self._tasks = next(
                protocol
                for protocol in self._host.protocol_extensions()
                if isinstance(protocol, tasks.TasksProtocol)
            )
        return self._tasks

    def register(self, extension: McpExtension | ReactorExtension) -> None:
        """Register one extension with the platform.

        Any :class:`~reactor_mcp_server.McpExtension` is welcome, not only a
        :class:`JupyterMCPExtension`: an extension written for another
        ``reactor_mcp_server`` host contributes tools that are valid here, and
        whoever registers one, or names it in ``JUPYTER_MCP_EXTENSIONS``, has
        asked for it. The three Jupyter hooks are asked for by name below, so
        an extension that has none simply has none.
        """
        if isinstance(extension, ReactorExtension):
            # A group of plugins, registered under the group's name: each
            # plugin is one of this server's extensions, by its own name.
            self._host.add(extension)
            for manifest, plugin in extension.plugins:
                self._extensions[manifest.name] = plugin
            self._tools_registered = False
            return
        if not isinstance(extension, McpExtension):
            raise TypeError(
                f"{extension!r} is not an McpExtension; an extension declares "
                "its tools so a host can collect them"
            )
        name = self._host.add(extension)
        self._extensions[name] = extension
        self._tools_registered = False

    def get(self, name: str) -> McpExtension | None:
        """One registered extension by name, for extensions built on others.

        ``None`` for a name that is not registered, because "the extension you
        build on is not installed" is an ordinary configuration, not an error:
        the caller degrades — leaving its tool off the list — rather than
        failing the whole server's startup.
        """
        return self._extensions.get(name)

    def discover(self) -> None:
        """Discover extensions published on the entry-point group.

        Unset, ``JUPYTER_MCP_EXTENSIONS`` leaves this to the extensions
        themselves: every installed :class:`JupyterMCPExtension` is
        registered, and nothing else. The group is the foundation's, so a
        dependency may publish extensions written for another host on it —
        ``loro-sync`` publishes four, whose tools need a room server this one
        does not have — and those would otherwise land on every Jupyter MCP
        server that merely has the package installed.

        Set, it is the whole answer: exactly the entry-point names it lists
        are registered, whatever their class, and nothing else. That is how a
        plain :class:`~reactor_mcp_server.McpExtension` is asked for, and how
        a tool surface is pinned where it has to be reproducible, as for the
        generated reference in ``docs/sourcey``.

        Load order no longer decides anything: an extension that acts on
        another's tool says so with
        :meth:`~reactor_mcp_server.McpExtension.tool_extensions` and is applied
        in a declared order whichever way the names sort.
        """
        if self._discovered:
            return
        self._discovered = True
        # This server's own tools first, so an extension that narrows one is
        # narrowing something the host already knows about. Registered here
        # rather than published on the entry-point group: it contributes what
        # this distribution ships, and a distribution cannot be missing
        # itself.
        from jupyter_mcp_server.core_tools import CoreToolsExtension  # noqa: PLC0415

        try:
            self.register(CoreToolsExtension())
        except Exception:  # pragma: no cover - defensive
            logger.exception("This server could not offer its own tools")
        allowed = [
            part.strip()
            for part in (os.environ.get(EXTENSIONS_ENV) or "").split(",")
            if part.strip()
        ]
        for extension in _installed_extensions(allowed):
            try:
                self.register(extension)
            except Exception:
                logger.exception("Failed to register extension %r", extension)

    def tools(self) -> Sequence[ToolSpec]:
        """Every tool the registered extensions offer, extensions applied."""
        self.discover()
        return self._host.offered_tools()

    def collect_capabilities(self, registry: Any) -> None:
        """Ask every extension what it adds, and record it.

        One extension raising must not cost the others their declarations, so
        each is asked on its own: a plugin with a broken `capabilities()`
        loses only its own, and says so in the log.

        Each extension is asked once. `registry.declare` applies the
        extension's own `enabled` value, so asking a second time re-imposes it
        over whatever the operator has set since, and this runs on a resource
        read: any client could turn a capability back on by looking at it.
        """
        self.discover()
        for name, extension in self._extensions.items():
            if name in self._capabilities_collected:
                continue
            self._capabilities_collected.add(name)
            declare = getattr(extension, "capabilities", None)
            if declare is None:
                continue
            try:
                declared = declare() or []
            except Exception:
                logger.exception("Extension %s could not declare its capabilities", name)
                continue
            for capability in declared:
                try:
                    registry.declare(capability)
                except Exception:
                    logger.exception(
                        "Extension %s declared something that is not a capability: %r",
                        name, capability,
                    )

    def register_tools(self, mcp: Any, *, once: bool = False) -> None:
        """Put every extension's tools on this server.

        The tools are read from the contributions with every extension of them
        already applied, so what lands on the server is the resolved tool — not
        one tool per extension of it, and not whichever one registered first.

        Args:
            once: Do nothing if tools have already been registered on this
                manager. What makes it safe to call this from every entry
                point — the CLI after it has configured the server, the
                Jupyter Server extension, a test — without any of them having
                to know whether another got there first.
        """
        if once and self._tools_registered:
            return
        self.discover()
        self._tools_registered = True
        # The tools this server serves as tasks were fixed when it was made
        # (`ScopedMCPServer.task_tools`). A server the host builds honours
        # every `task=`; on this one, a tool that is only ever a task and is
        # not among them is refused, not served as a plain call.
        as_tasks = getattr(mcp, "task_tools", {})
        for spec in self._host.offered_tools():
            if spec.task and spec.name not in as_tasks:
                if spec.task == "required":
                    logger.error(
                        "Tool '%s' is only ever a task and this server was not made "
                        "with it: it is not registered. Serve it from a server the "
                        "host builds (ExtensionManager.host.build())",
                        spec.name,
                    )
                    continue
                logger.warning(
                    "Tool '%s' may be a task and this server was not made with it: "
                    "it is served as a plain call",
                    spec.name,
                )
            try:
                # Off first, on second. The SDK keeps the tool that was
                # registered first and warns, so a name already on the server
                # — every one of this server's own, and any tool an extension
                # narrowed — would keep the unextended version and say so in
                # a log nobody reads. What the host resolved is what a client
                # should get.
                remove = getattr(mcp, "remove_tool", None)
                if callable(remove):
                    try:
                        remove(spec.name)
                    except Exception:  # noqa: BLE001 - it was not there
                        pass
                mcp.add_tool(
                    spec.handler,
                    name=spec.name,
                    title=spec.title or None,
                    description=spec.documentation or None,
                    annotations=spec.annotations,
                )
            except Exception:
                logger.exception("Tool '%s' could not be registered", spec.name)
        # Started here, which is what fires `on_start`: an extension with work
        # to do once — registering a hook, opening a client — does it where
        # its tools have just been put on a server, and every entry point
        # reaches this. Idempotent, so calling it again starts nothing again.
        self.start()
        # What an extension does to the server itself, once its tools are on
        # it: take one off, add a resource, read what else was offered. A
        # host building a server per toolset does this too, and an entry
        # point that serves this one server would otherwise be the only place
        # where it silently did not happen.
        for name, extension in self._extensions.items():
            act = getattr(extension, "on_server", None)
            if act is None:
                continue
            try:
                act(mcp)
            except Exception:
                logger.exception("Extension '%s' failed acting on the server", name)

    def start(self) -> None:
        """Start the platform and notify extensions."""
        self.discover()
        if self._started:
            return
        self._started = True
        # Starting the host is what reaches every extension's `on_start`:
        # since reactor_mcp_server 1.0.3 the platform delivers it through
        # pluggy (`on_reactor_start`). Calling `on_start` here as well started
        # every extension twice.
        try:
            self._host.start()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Reactor platform failed to start")

    def stop(self) -> None:
        """Stop the platform, which reaches every extension's `on_stop`."""
        try:
            self._host.stop()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Reactor platform failed to stop")
        self._started = False

    def get_active_code_sandbox(self, config: Any, log: logging.Logger) -> Any | None:
        """Return the first execution backend an extension has selected."""
        self.discover()
        for name, extension in self._extensions.items():
            get_active = getattr(extension, "get_active_code_sandbox", None)
            if get_active is None:
                continue
            code_sandbox = get_active(config, log)
            if code_sandbox is not None:
                log.debug("Extension '%s' provided the active code sandbox", name)
                return code_sandbox
        return None

    def create_new_code_sandbox(self, config: Any, log: logging.Logger) -> Any | None:
        """Ask extensions to build a fresh backend, bypassing active selections."""
        self.discover()
        for name, extension in self._extensions.items():
            make = getattr(extension, "create_new_code_sandbox", None)
            if make is None:
                continue
            code_sandbox = make(config, log)
            if code_sandbox is not None:
                log.debug("Extension '%s' provided a fresh code sandbox", name)
                return code_sandbox
        return None

    def create_code_sandbox(self, config: Any, log: logging.Logger) -> Any | None:
        """Ask extensions to build a code sandbox; return the first non-None result."""
        self.discover()
        for name, extension in self._extensions.items():
            make = getattr(extension, "create_code_sandbox", None)
            if make is None:
                continue
            code_sandbox = make(config, log)
            if code_sandbox is not None:
                # The caller's logger, as for the warning above: one method,
                # one logging configuration.
                log.debug("Extension '%s' provided a code sandbox", name)
                return code_sandbox
        return None

    async def intercept_execute_code(
        self, code: str, timeout: int
    ) -> list[Any] | None:
        """Give extensions a chance to handle ``execute_code``."""
        self.discover()
        for extension in self._extensions.values():
            intercept = getattr(extension, "intercept_execute_code", None)
            if intercept is None:
                continue
            result = await intercept(code, timeout)
            if result is not None:
                return result
        return None


_EXTENSION_MANAGER: ExtensionManager | None = None


def get_extension_manager() -> ExtensionManager:
    """Return the process-wide :class:`ExtensionManager` singleton."""
    global _EXTENSION_MANAGER
    if _EXTENSION_MANAGER is None:
        _EXTENSION_MANAGER = ExtensionManager()
    return _EXTENSION_MANAGER
