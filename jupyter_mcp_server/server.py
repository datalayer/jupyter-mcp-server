# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""
Jupyter MCP Server Layer
"""

import asyncio
import os
import hmac
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal
from urllib.parse import urlsplit

from code_sandboxes import CodeSandboxClient
from fastapi import Request
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ResourceError, ToolError, UnexpectedToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ImageContent, ToolAnnotations
from mcp.types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field
from reactor_mcp_server import ProtocolBuild, ToolSpec
from reactor_mcp_server.extensions.tasks import TASKS_EXTENSION
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import get_route_path

from jupyter_mcp_server import cell_ids, reactive
from jupyter_mcp_server.__version__ import __version__
from jupyter_mcp_server.capabilities import (
    CAPABILITIES_RESOURCE,
    capabilities_extension,
    get_capabilities,
)
from jupyter_mcp_server.config import get_config, set_config
from jupyter_mcp_server.core_tools import REACTIVE_INSTRUCTIONS, TASK_TOOLS
from jupyter_mcp_server.enroll import auto_enroll_document
from jupyter_mcp_server.extensions import get_extension_manager
from jupyter_mcp_server.revalidation import revalidation_extension
from mcp.types import (
    INVALID_PARAMS,
    EmptyResult,
    SetLevelRequestParams,
    SubscribeRequestParams,
    UnsubscribeRequestParams,
)

from jupyter_mcp_server import client_logging, notifications, resources
from jupyter_mcp_server.results import (
    AUDIENCE_ASSISTANT,
    AUDIENCE_USER,
    CACHE_META_KEY,
    SCOPE_PRIVATE,
    audience_annotations,
)
from jupyter_mcp_server.hooks import with_hooks
from jupyter_mcp_server.jupyter_extension.context import get_server_context
from jupyter_mcp_server.identity import current_identity, identity_from_access_token
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.log import logger
from jupyter_mcp_server.models import DocumentCodeSandbox
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.results import (
    OutputsAnswer,
    TableAnswer,
    ToolAnswer,
    as_text,
    structured,
)
from jupyter_mcp_server.server_context import ServerContext
from jupyter_mcp_server.tools import (
    ClearCellOutputTool,
    ConnectJupyterTool,
    DeleteCellTool,
    DownloadFileTool,
    EditCellSourceTool,
    # Cell Execution
    ExecuteCellTool,
    # Other Tools
    ExecuteCodeTool,
    # Cell Writing
    InsertCellTool,
    # MCP Prompt
    JupyterCitePrompt,
    ListFilesTool,
    ListKernelsTool,
    # Notebook Management
    ListNotebooksTool,
    MoveCellTool,
    OverwriteCellSourceTool,
    # Cell Reading
    ReadCellTool,
    ReadNotebookTool,
    RestartNotebookTool,
    # Tool infrastructure
    ServerMode,
    UnuseNotebookTool,
    UseNotebookByNameTool,
    UseNotebookTool,
)
from jupyter_mcp_server.tools import reactive_tool
from jupyter_mcp_server.tools.download_file_tool import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    MAX_DOWNLOAD_BYTES,
)
from jupyter_mcp_server.tools.list_files_tool import MAX_GLOB_PATTERN_LENGTH
from jupyter_mcp_server.utils import (
    create_code_sandbox,
    ensure_code_sandbox_alive,
    safe_extract_outputs,
    safe_notebook_operation,
    start_code_sandbox,
    wait_for_code_sandbox_idle,
)

###############################################################################
# Globals.


class CodeSandboxTokenVerifier:
    """Verify MCP client requests against the configured code sandbox token."""

    def __init__(self, token: str):
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token, self._token):
            return None
        return AccessToken(token=token, client_id="mcp-client", scopes=[])


MANAGEMENT_ROUTE_PATHS = {"/api/connect", "/api/stop", "/api/healthz"}
AUTHENTICATED_MANAGEMENT_ROUTE_PATHS = {"/api/connect", "/api/stop"}
LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}


def _is_local_hostname(hostname: str | None) -> bool:
    return bool(hostname and hostname.lower() in LOCAL_HOSTNAMES)


def _is_local_peer(request: Request) -> bool:
    """Check the actual TCP peer, which a client-supplied Host header cannot forge."""
    client = request.client
    return bool(client and client.host in ("127.0.0.1", "::1"))


def _is_management_route(path: str) -> bool:
    return path.rstrip("/") in MANAGEMENT_ROUTE_PATHS


def _is_authenticated_management_route(path: str) -> bool:
    return path.rstrip("/") in AUTHENTICATED_MANAGEMENT_ROUTE_PATHS


def _route_path(request: Request) -> str:
    """The path the router matches, without the prefix the app is mounted under.

    ``request.url.path`` carries the mount prefix and the ``root_path``
    (``/prefix/api/connect``) while the router still dispatches
    ``/api/connect``: classifying by the full path let a prefixed request
    skip every check.
    """
    return get_route_path(request.scope)


async def enforce_management_route_security(
    request: Request, token_verifier=None, route_path: str | None = None
):
    """Run the management-route checks, returning a rejection or ``None``.

    Factored out of :class:`ManagementRouteSecurityMiddleware` so a route
    handler can enforce the same checks itself. The middleware is only
    attached by :meth:`MCPServerWithCORS.streamable_http_app`; a server built
    elsewhere — a plain ``MCPServer`` furnished with these routes by
    :func:`jupyter_mcp_server.core_tools.furnish` — mounts them without it, so
    the handler cannot rely on the middleware having run. ``route_path`` is
    the route being served (the handler names its own); it defaults to the
    path the router matches.
    """
    path = route_path or _route_path(request)

    # /api/connect and /api/stop need a token in every mode. With no verifier
    # (--insecure-mcp-noauth, or a server built without OAuth) there is nothing
    # to check one against, so they are refused. The loopback checks below are
    # a second condition, not a replacement: behind a local proxy or tunnel
    # (nginx proxy_pass, ssh -L, kubectl port-forward) every remote client has
    # a loopback peer and Host: localhost.
    if token_verifier is None and _is_authenticated_management_route(path):
        return JSONResponse(
            {
                "error": "management_token_required",
                "error_description": (
                    f"{path} requires an MCP token. Management routes "
                    "are refused when the server runs with --insecure-mcp-noauth; "
                    "start it with --mcp-token and send Authorization: Bearer <token>."
                ),
            },
            status_code=403,
        )

    if not _is_local_hostname(request.url.hostname):
        return JSONResponse({"error": "Invalid Host header"}, status_code=421)

    if not _is_local_peer(request):
        return JSONResponse(
            {"error": "Request must originate from localhost"}, status_code=421
        )

    origin = request.headers.get("origin")
    if origin:
        origin_hostname = urlsplit(origin).hostname
        if not _is_local_hostname(origin_hostname):
            return JSONResponse({"error": "Invalid Origin header"}, status_code=403)

    if token_verifier and _is_authenticated_management_route(path):
        auth_header = request.headers.get("authorization", "")
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return JSONResponse(
                {"error": "invalid_token", "error_description": "Authentication required"},
                status_code=401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer error="invalid_token", '
                        'error_description="Authentication required"'
                    )
                },
            )

        access_token = await token_verifier.verify_token(token)
        if not access_token:
            return JSONResponse(
                {"error": "invalid_token", "error_description": "Invalid token"},
                status_code=401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer error="invalid_token", ' 'error_description="Invalid token"'
                    )
                },
            )

        # A valid token is not an operator's token. A delegated one (OAuth,
        # scoped) has to carry the management scope: connecting repoints
        # every later call and its forwarded credential, and stopping ends
        # every notebook, sandbox and room (GHSA-wppc-9r2w-4xc5). An
        # unscoped token (--mcp-token) is the operator's and keeps working.
        denied = authz.scope_denial_reason(
            identity_from_access_token(access_token), authz.MANAGEMENT_ROUTE_REQUIREMENT
        )
        if denied:
            logger.warning("Refused %s: %s", path, denied)
            scope = " ".join(authz.MANAGEMENT_ROUTE_REQUIREMENT.scopes)
            return JSONResponse(
                {
                    "error": "insufficient_scope",
                    "error_description": f"{path} needs the '{scope}' scope: {denied}",
                },
                status_code=403,
                headers={
                    "WWW-Authenticate": (
                        f'Bearer error="insufficient_scope", scope="{scope}"'
                    )
                },
            )

    return None


def _guard_management_route(request: Request, route_path: str):
    """The handler-side guard for a management route.

    Enforces :func:`enforce_management_route_security` using the module
    server's token verifier (``None`` when no OAuth is configured, in which
    case only the host/peer/origin checks apply — those are what stop the
    unauthenticated reach these routes would otherwise allow on a built
    server). Returns a rejection response, or ``None`` to proceed.
    """
    return enforce_management_route_security(
        request, getattr(mcp, "_token_verifier", None), route_path
    )


class ManagementRouteSecurityMiddleware(BaseHTTPMiddleware):
    """Apply authentication and browser-origin checks to management routes."""

    def __init__(self, app, token_verifier=None):
        super().__init__(app)
        self._token_verifier = token_verifier

    async def dispatch(self, request: Request, call_next):
        if not _is_management_route(_route_path(request)):
            return await call_next(request)

        rejection = await enforce_management_route_security(
            request, self._token_verifier
        )
        if rejection is not None:
            return rejection

        return await call_next(request)


def _rows(value):
    """A tab-separated table, as rows a client can use without parsing prose.

    Several tools answer with a TSV table because that is compact for a model
    to read. An agent that wants one field out of it has to split the text and
    hope the columns did not move; this hands it the same table as data, with
    the header as keys, and leaves the text exactly as it was.
    """
    text = value if isinstance(value, str) else as_text(value)
    lines = [line for line in text.splitlines() if line.strip()]
    header_idx = next((i for i, line in enumerate(lines) if "\t" in line), None)
    if header_idx is None or header_idx + 1 >= len(lines):
        return {"result": text}
    header = [column.strip() for column in lines[header_idx].split("\t")]
    items = [
        dict(zip(header, (cell.strip() for cell in line.split("\t"))))
        for line in lines[header_idx + 1 :]
        if "\t" in line
    ]
    if not items:
        return {"result": text}
    return {"result": text, "columns": header, "items": items, "count": len(items)}


def _outputs(value):
    """Execution or cell outputs, split into what is text and what is not.

    An image is left in `content` where a client can render it; the
    structured answer says one is there rather than trying to carry it twice.
    """
    blocks = value if isinstance(value, list) else [value]
    # `result` is the answer in the form it has always had: the outputs in
    # order, text as text and an image as its own object. Both halves matter
    # and each was learned from a test. Rendering a text output as an object
    # breaks a caller reading cell sources; dropping an image breaks one
    # reading an execution's picture — and it is dropped silently, because
    # the text beside it still arrives.
    outputs = []
    images = 0
    for block in blocks:
        if isinstance(block, ImageContent):
            images += 1
            outputs.append(block.model_dump(by_alias=True, exclude_none=True))
            continue
        outputs.append(block if isinstance(block, str) else as_text(block))
    return {
        "result": outputs,
        "outputs": outputs,
        "count": len(outputs),
        "images": images,
    }


class ScopedMCPServer(MCPServer):
    """An ``MCPServer`` that checks the caller's delegated scopes itself.

    Every tool call, resource read and prompt is held to the requirement
    :mod:`~jupyter_mcp_server.jupyter_extension.authz` names for it, from the
    identity of the request (a context variable: no I/O, O(1)). Its
    application publishes that identity with
    :class:`~jupyter_mcp_server.identity.IdentityMiddleware`, so the caller's
    own forwarded credential reaches the document and sandbox servers.

    The module server is one (through :class:`MCPServerWithCORS`), and so is
    every server a host builds per toolset — the
    :class:`~jupyter_mcp_server.extensions.ExtensionManager` host makes them
    with :func:`scoped_server`. The checks therefore travel with the tools,
    resources and prompts lifted onto a built server instead of staying on the
    one class that used to carry them (GHSA-3rmq-4j45-mgfw).
    """

    #: The tools the Tasks extension of this server serves as tasks, by name,
    #: when tools are put on it after it was made
    #: (:meth:`~jupyter_mcp_server.extensions.ExtensionManager.register_tools`).
    #: A server the host builds needs none: its extension read every tool.
    task_tools: Mapping[str, str] = MappingProxyType({})

    def __init__(self, *arguments, **keywords):
        super().__init__(*arguments, **keywords)
        #: The Tasks extension this server was made with, if any: the scopes
        #: of a task are checked against the store it serves from.
        self._tasks = next(
            (
                extension
                for extension in keywords.get("extensions") or ()
                if getattr(extension, "identifier", None) == TASKS_EXTENSION
            ),
            None,
        )
        # First, so it is the outermost: the caller's scopes are checked
        # before the Tasks extension sees a request.
        self.middleware.append(self._scopes_before_tasks)

    def _holds_the_scopes_of(self, record) -> bool:
        """Whether the caller still holds the scopes of the tool of a task."""
        return not authz.missing_scope(
            current_identity(), authz.requirement_for_tool(record.tool, None).scopes
        )

    async def _scopes_before_tasks(self, ctx, call_next):
        """Hold tasks to the caller's delegated scopes (GHSA-gv2m-429j-j3v5).

        The Tasks extension answers a task to the principal that created it,
        and knows nothing of this server's scopes. Three checks are made
        around it:

        * a ``tools/call`` the caller's scopes refuse is refused here, before
          an idempotency key is looked up or a task is created: a replay
          cannot answer a task for a call that would itself be refused;
        * a task is answered only to a caller who still holds its tool's
          scopes. A credential narrowed since is told "no such task", the
          answer for one that never existed. One read of the store, by id;
        * ``tasks/list`` names only the tasks whose tool the caller still
          holds the scopes of. A caller with full authority, which is every
          caller but one with a narrowed credential, costs nothing: the tasks
          are read (one read each, together) only for a caller with scopes.

        The store is the one this server's own Tasks extension serves from:
        a server of another host is checked against that host's store.
        """
        params = ctx.params or {}
        if ctx.method == "tools/call":
            name = params.get("name")
            denied = authz.scope_denial_reason(
                current_identity(), authz.requirement_for_tool(name, params.get("arguments"))
            )
            if denied:
                logger.warning("Refused tool %r: %s", name, denied)
                refusal = {
                    "content": [{"type": "text", "text": f"Not allowed to call {name}: {denied}"}],
                    "isError": True,
                }
                if ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
                    # Revision 2026-07-28 tags every result with what it is.
                    refusal["resultType"] = "complete"
                return refusal
        elif self._tasks is None:
            pass
        elif ctx.method in _TASK_METHODS:
            task_id = params.get("taskId")
            # The store the extension answers from. reactor keeps it on the
            # extension and offers no other way to it.
            store = self._tasks._store  # noqa: SLF001
            record = await store.get(task_id) if isinstance(task_id, str) else None
            if record is not None and not self._holds_the_scopes_of(record):
                raise MCPError(code=INVALID_PARAMS, message=f"No such task: {task_id}")
        elif ctx.method == "tasks/list":
            result = await call_next(ctx)
            identity = current_identity()
            listed = result.get("tasks") if isinstance(result, dict) else None
            if listed and identity is not None and identity.scopes:
                store = self._tasks._store  # noqa: SLF001
                records = await asyncio.gather(*(store.get(task["taskId"]) for task in listed))
                result["tasks"] = [
                    task
                    for task, record in zip(listed, records, strict=True)
                    if record is not None and self._holds_the_scopes_of(record)
                ]
            return result
        return await call_next(ctx)

    async def list_tools(self, *arguments, **keywords):
        """The tools, in a deterministic order — by name.

        Registration order is deterministic for one build and nothing more.
        It moves when a tool is added, when one is moved in this file, and
        now that extensions register after configuration rather than at
        import, it moves depending on *when* an extension got its turn. A
        client that caches a tool list and compares it then sees a change
        that is not one, and re-reads a catalogue that did not move.

        Sorting by name is stable across all of that, and the specification
        recommends a deterministic order for exactly this reason.
        """
        listed = await super().list_tools(*arguments, **keywords)
        return sorted(listed, key=lambda tool: tool.name)

    async def call_tool(self, name, arguments, context=None):
        """Call a tool, keeping the reason when it fails.

        mcp 2 treats anything a tool raises other than ``ToolError`` as a crash
        and tells the client only ``Error executing tool <name>``. The tools
        here raise plain ``ValueError``/``RuntimeError`` carrying exactly what
        the agent needs in order to recover — which notebook is not connected,
        which index is out of range, what the kernel said — so that text is put
        back, in the form mcp 1 used: ``Error executing tool <name>: <reason>``.

        Every tool call passes here, so the caller's delegated scopes are
        checked here, from the table extension mode uses (GHSA-g635-4824-3mgr).
        """
        denied = authz.scope_denial_reason(
            current_identity(), authz.requirement_for_tool(name, arguments)
        )
        if denied:
            logger.warning("Refused tool %r: %s", name, denied)
            raise ToolError(f"Not allowed to call {name}: {denied}")
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            cause = exc.__cause__
            logger.debug("Tool %r failed: %s", name, cause, exc_info=cause)
            raise ToolError(f"{exc}: {cause}") from cause

    async def read_resource(self, uri, context=None):
        """Read a resource, if the caller's delegated scopes allow reading."""
        denied = authz.scope_denial_reason(current_identity(), authz.RESOURCE_READ_REQUIREMENT)
        if denied:
            logger.warning("Refused resources/read of %r: %s", str(uri), denied)
            raise ResourceError(f"Not allowed to read {uri}: {denied}")
        return await super().read_resource(uri, context)

    async def get_prompt(self, name, arguments=None, context=None):
        """Render a prompt, if the caller's delegated scopes allow it.

        ``jupyter_cite`` returns cell sources, so it needs what ``read_cell``
        needs (GHSA-3g5c-39rw-mghw). Checked before rendering, so a refused
        caller learns nothing about which notebooks are connected.
        """
        denied = authz.scope_denial_reason(current_identity(), authz.requirement_for_prompt(name))
        if denied:
            logger.warning("Refused prompts/get of %r: %s", name, denied)
            raise MCPError(
                code=INVALID_PARAMS, message=f"Not allowed to get prompt {name}: {denied}"
            )
        return await super().get_prompt(name, arguments, context)

    def streamable_http_app(
        self, *, json_response: bool = False, stateless_http: bool = True, **kwargs
    ) -> Starlette:
        """The SDK application, publishing the caller's identity per request.

        Stateless by default, so that each request runs in its own context
        and :class:`~jupyter_mcp_server.identity.IdentityMiddleware` sees the
        caller of *that* request rather than whoever opened the session.
        Authentication itself is whoever serves this application: the
        module server adds it below, a host's application (``create_mcp_app``)
        puts its OAuth in front.
        """
        app = super().streamable_http_app(
            json_response=json_response, stateless_http=stateless_http, **kwargs
        )
        # Added first, so it ends up innermost: Starlette builds the stack with
        # the last added outermost, and this has to run *after* the
        # authentication has put the verified caller in the scope.
        # Without it a tool cannot tell who it is acting for, and every request
        # uses the single credential the process was configured with.
        from jupyter_mcp_server.identity import IdentityMiddleware

        app.add_middleware(IdentityMiddleware)
        return app


def scoped_server(name: str, instructions: str | None, extensions=()) -> ScopedMCPServer:
    """The ``server_factory`` of the extension manager's host: a server made
    with the MCP extensions the host speaks (Tasks among them)."""
    return ScopedMCPServer(
        name=name, version=__version__, instructions=instructions, extensions=extensions
    )


class MCPServerWithCORS(ScopedMCPServer):
    def streamable_http_app(
        self, *, json_response: bool = False, stateless_http: bool = True, **kwargs
    ) -> Starlette:
        """Return StreamableHTTP server app with CORS and auth middleware.

        The transport options were set on the server at construction in
        mcp 1; mcp 2 takes them here. The defaults are what this server
        needs: stateless, so that each request runs in its own context and
        :class:`~jupyter_mcp_server.identity.IdentityMiddleware` sees the
        caller of *that* request rather than whoever opened the session.

        See: https://github.com/modelcontextprotocol/python-sdk/issues/187
        """
        # Get the original Starlette app (includes RequireAuthMiddleware
        # when _token_verifier is set, but NOT the AuthenticationMiddleware
        # that actually validates Bearer tokens — that requires settings.auth
        # which we don't use). Add it here directly.
        # IdentityMiddleware is added by ScopedMCPServer, innermost.
        app = super().streamable_http_app(
            json_response=json_response, stateless_http=stateless_http, **kwargs
        )

        app.add_middleware(
            ManagementRouteSecurityMiddleware,
            token_verifier=self._token_verifier,
        )

        if self._token_verifier:
            from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
            from starlette.middleware.authentication import AuthenticationMiddleware

            # Inside the authentication, which is added next: the verified
            # caller is published for the request. A task belongs to the
            # subject and client of that token, so without it every caller
            # would be the same one and could read any task.
            app.add_middleware(AuthContextMiddleware)
            app.add_middleware(
                AuthenticationMiddleware,
                backend=BearerAuthBackend(self._token_verifier),
            )

        # Add CORS middleware.
        #
        # `allow_origins=["*"]` together with `allow_credentials=True` is not the
        # permissive-but-harmless combination it looks like: Starlette then echoes the
        # request's Origin back and adds Access-Control-Allow-Credentials, so any site a
        # browser visits can read authenticated responses from this server. Credentials are
        # therefore only allowed for origins the operator names explicitly.
        cors_origins = [
            origin.strip()
            for origin in os.environ.get("JUPYTER_MCP_CORS_ORIGINS", "").split(",")
            if origin.strip()
        ]
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins or ["*"],
            allow_credentials=bool(cors_origins),
            allow_methods=["*"],
            allow_headers=["*"],
        )
        return app


class _InitializeCapabilities:
    """Add to the answer of ``initialize`` the capabilities an extension is
    named by in a revision before extensions (``tasks``, in 2025-11-25)."""

    def __init__(self, capabilities) -> None:
        self._capabilities = dict(capabilities)

    async def __call__(self, ctx, call_next):
        result = await call_next(ctx)
        if ctx.method == "initialize" and isinstance(result, dict):
            result["capabilities"] = {**self._capabilities, **(result.get("capabilities") or {})}
        return result


class _TaskStoreOfTheHost:
    """The task store of a host, asked for at each use.

    Every method of a task store is answered by the store the host has at
    that moment: the one an extension contributed, or the process's own. The
    lookup reads the host's contributions and makes no call.
    """

    def __init__(self, protocol, build) -> None:
        self._protocol = protocol
        self._build = build

    def __getattr__(self, name):
        return getattr(self._protocol.store(self._build), name)


#: The requests about one task, which a caller must still hold its scopes for.
_TASK_METHODS = frozenset({"tasks/get", "tasks/result", "tasks/cancel", "tasks/update"})

#: What the server tells a client it is for. Sent in `initialize`, so an agent
#: reads it before choosing a tool — worth saying what the tools operate on
#: and what is unusual about them, rather than restating the name.
INSTRUCTIONS = (
    "Read, edit and run Jupyter notebooks. Cells are addressed by index within "
    "a notebook you have opened with use_notebook, and execution happens on the "
    "server, so a long computation keeps running after this session ends.\n"
    "\n"
    "**ALWAYS MCP**: All operations on the Notebook, such as creating, editing, "
    "and code execution, MUST be performed via tools provided by Jupyter MCP. "
    "**NEVER Directly create or modify the Notebook Source File Content**. A "
    "notebook open in JupyterLab or another agent's session is a live "
    "collaborative document: a write straight to the file is silently discarded "
    "or silently overwrites unsaved edits.\n"
    "\n"
    "**MULTI-NOTEBOOK & MULTI-AGENT SAFETY**: `use_notebook` and "
    "`use_notebook_by_name` set the server's default active notebook globally. "
    "When working with multiple notebooks or running concurrent "
    "subagents/sessions against a shared MCP server, pass `notebook_name` "
    "explicitly on cell and execution tools (`read_cell`, `insert_cell`, "
    "`edit_cell_source`, `overwrite_cell_source`, `execute_cell`, "
    "`insert_execute_code_cell`, `delete_cell`, `move_cell`, `clear_cell_output`) "
    "to avoid racing the shared active-notebook pointer.\n"
    "\n"
    # The module server serves every toolset, the reactive one included; a
    # server a host builds gets the same words from the toolset when it is on.
    + REACTIVE_INSTRUCTIONS
)

extension_manager = get_extension_manager()

#: What the Tasks extension reads to serve the module server: its host, and
#: which of its tools may be tasks. The tools are registered below, by
#: decorators that need the server made first, so each is named here with a
#: handler that stands for it; a call is served by the tool on the server.
_MODULE_BUILD = ProtocolBuild(
    host=extension_manager.host,
    tenant_id=None,
    tools=tuple(
        ToolSpec(name=name, handler=lambda: None, task=mode) for name, mode in TASK_TOOLS.items()
    ),
)
_TASKS = extension_manager.tasks_protocol.extension(_MODULE_BUILD)
# The module server is made here, at import, before a deployment's extensions
# are discovered: the store its Tasks extension was just given is the one of
# that moment. It is replaced by one that asks the host at each use, so a
# store an extension contributes at `TASK_STORES` is the one tasks are kept
# in, and the one their scopes are checked against. reactor keeps the store
# on the extension and offers no later binding.
_TASKS._store = _TaskStoreOfTheHost(extension_manager.tasks_protocol, _MODULE_BUILD)  # noqa: SLF001

mcp = MCPServerWithCORS(
    name="Jupyter MCP Server",
    version=__version__,
    instructions=INSTRUCTIONS,
    # The capability registry, advertised where a client will find it
    # rather than only at `capabilities://`, which a client has to know to
    # ask for. See `jupyter_mcp_server.capabilities`. Tasks
    # (`io.modelcontextprotocol/tasks`) are reactor's, as on every server
    # the host builds.
    extensions=[capabilities_extension(), _TASKS, revalidation_extension()],
    # No `middleware=` here on purpose. mcp 2 installs its own
    # `OpenTelemetryMiddleware` by default, which is the span per inbound
    # message — `tools/list`, `tools/call`, the `gen_ai.*` attributes, the
    # client's `traceparent` continued. Passing one as well appends a second
    # instance and every message is traced twice, which reads as double the
    # traffic on every dashboard built from it. The hook-based OTel handler
    # beside it traces what happens *inside* a call, which the protocol layer
    # cannot see.
)
# What the Tasks extension does beside its methods, as the host does for a
# server it builds: the `task` object of a 2025-11-25 `tools/call`, and the
# `tasks` capability that revision names in `initialize`.
extension_manager.tasks_protocol.on_server(mcp, _MODULE_BUILD, _TASKS)
mcp.task_tools = TASK_TOOLS
mcp.middleware.append(
    _InitializeCapabilities(extension_manager.tasks_protocol.capabilities(_MODULE_BUILD))
)
notebook_manager = NotebookManager()
server_context = ServerContext.get_instance()


async def _on_subscribe_resource(ctx, params) -> EmptyResult:
    """`resources/subscribe`, the 2025-11-25 way to ask.

    Registered even though the modern wire cannot dispatch it, because this
    server answers both eras and most clients today are on the older one. At
    2026-07-28 the same intent arrives as a `subscriptions/listen` filter and
    the SDK handles it; here it is a method call this has to remember.

    Registering it is also what makes `resources.subscribe` true in the
    2025-11-25 handshake — the SDK derives that capability from whether this
    handler exists.
    """
    notifications.legacy_subscribe(getattr(ctx, "session", None), str(params.uri))
    return EmptyResult()


async def _on_unsubscribe_resource(ctx, params) -> EmptyResult:
    """`resources/unsubscribe`. Never refuses.

    Unsubscribing from something never subscribed is not an error: the
    client's intent — *stop telling me about this* — is satisfied either way,
    and refusing it teaches a client to retry something already true.
    """
    notifications.legacy_unsubscribe(getattr(ctx, "session", None), str(params.uri))
    return EmptyResult()


async def _on_set_logging_level(ctx, params) -> EmptyResult:
    """`logging/setLevel`: how much this client wants to be told.

    Served because a client that cannot turn the volume down turns the
    connection off instead. The floor is remembered per session — two agents
    of the same user share this worker, and one debugging a notebook wants
    more than one running a pipeline.
    """
    client_logging.set_level(getattr(ctx, "session", None), str(params.level))
    return EmptyResult()


mcp._lowlevel_server.add_request_handler(
    "logging/setLevel", SetLevelRequestParams, _on_set_logging_level
)


mcp._lowlevel_server.add_request_handler(
    "resources/subscribe", SubscribeRequestParams, _on_subscribe_resource
)
mcp._lowlevel_server.add_request_handler(
    "resources/unsubscribe", UnsubscribeRequestParams, _on_unsubscribe_resource
)


@mcp.resource(
    resources.NOTEBOOK_RESOURCE,
    name="notebook",
    description="A notebook in use, as nbformat JSON. Cells and outputs are resources of their own.",
    mime_type=resources.NOTEBOOK_MIME,
    annotations=audience_annotations(AUDIENCE_ASSISTANT, AUDIENCE_USER),
    meta={CACHE_META_KEY: {"ttlMs": resources.NOTEBOOK_TTL_MS, "cacheScope": SCOPE_PRIVATE}},
)
async def notebook_resource(name: str) -> str:
    """The whole notebook, for an agent that wants the document.

    `private` rather than `session`: the notebook is one caller's, and a
    proxy that shared this answer would hand somebody else's work to whoever
    asked next.
    """
    if not resources.serves(resources.NOTEBOOK_RESOURCE):
        raise resources.ResourceWithheld(
            "This deployment does not serve {}".format(resources.NOTEBOOK_RESOURCE)
        )
    notebook = await resources.read_notebook(notebook_manager, name)
    return notebook.model_dump_json(indent=2)


@mcp.resource(
    resources.CELL_RESOURCE,
    name="notebook-cell",
    description="One cell by its nbformat id, with its outputs listed rather than inlined.",
    mime_type="application/json",
    annotations=audience_annotations(AUDIENCE_ASSISTANT, AUDIENCE_USER),
    meta={CACHE_META_KEY: {"ttlMs": resources.NOTEBOOK_TTL_MS, "cacheScope": SCOPE_PRIVATE}},
)
async def cell_resource(name: str, cell_id: str) -> str:
    """One cell, addressed by id rather than by index.

    An index is a position in a document somebody else is editing: between
    reading the notebook and reading "cell 4", cell 4 may be a different
    cell. The nbformat 4.5 id is not.
    """
    if not resources.serves(resources.CELL_RESOURCE):
        raise resources.ResourceWithheld(
            "This deployment does not serve {}".format(resources.CELL_RESOURCE)
        )
    notebook = await resources.read_notebook(notebook_manager, name)
    index, cell = resources.find_cell(notebook, cell_id)
    return resources.cell_document(name, index, cell)


@mcp.resource(
    resources.OUTPUT_RESOURCE,
    name="notebook-cell-output",
    description="One output of one cell, with its own MIME type. Read it only if you need the bytes.",
    annotations=audience_annotations(AUDIENCE_ASSISTANT),
    meta={CACHE_META_KEY: {"ttlMs": resources.OUTPUT_TTL_MS, "cacheScope": SCOPE_PRIVATE}},
)
async def cell_output_resource(name: str, cell_id: str, index: str) -> str:
    """One output, which is the point of all three.

    A tool result says an output exists, how big it is and what type it is.
    An agent that needs the bytes asks for them here; an agent that only
    needed to know the cell succeeded does not pay for them. A cell that
    printed a megabyte otherwise spends a megabyte of context every time
    anybody reads it.

    The audience is the assistant alone: a person reads outputs in their
    notebook, where they are rendered, not through a URI.

    Held longer than the notebook because an output does not change — a
    re-run *replaces* a cell's outputs rather than editing one, and the new
    ones are at new positions.
    """
    if not resources.serves(resources.OUTPUT_RESOURCE):
        raise resources.ResourceWithheld(
            "This deployment does not serve {}".format(resources.OUTPUT_RESOURCE)
        )
    notebook = await resources.read_notebook(notebook_manager, name)
    _, cell = resources.find_cell(notebook, cell_id)
    outputs = list(getattr(cell, "outputs", []) or [])
    try:
        position = int(index)
    except ValueError:
        raise resources.ResourceNotFound(f"{index!r} is not an output index")
    if position < 0 or position >= len(outputs):
        raise resources.ResourceNotFound(
            f"Cell {cell_id} has {len(outputs)} output(s); there is no {position}"
        )
    return resources.output_text(outputs[position])


@mcp.resource(CAPABILITIES_RESOURCE)
def capabilities_resource() -> dict:
    """What this server can do, and where each answer came from.

    A server does things a client cannot see and did not ask for — replacing
    a dead kernel with an empty one is the clearest case. Reading this is how
    a client finds out which of those are on, and an operator finds out *why*
    a capability is on, which is the first question asked when one surprises
    somebody.

    A resource as well as a `server/discover` field, because a client may
    want to re-read it without re-discovering the server, and because a
    person can open a resource and look.
    """
    registry = get_capabilities()
    extension_manager.collect_capabilities(registry)
    return registry.advertise()


def __start_code_sandbox():
    """Start the Jupyter kernel with error handling (for backward compatibility)."""
    config = get_config()
    start_code_sandbox(notebook_manager, config, logger)


async def __auto_enroll_document():
    """Wrapper for auto_enroll_document that uses server context."""
    await auto_enroll_document(
        config=get_config(),
        notebook_manager=notebook_manager,
        use_notebook_tool=UseNotebookTool(),
        server_context=server_context,
    )


def __ensure_code_sandbox_alive(notebook_name: str | None = None) -> CodeSandboxClient:
    """Ensure kernel is running, restart if needed."""
    target_notebook = notebook_name or notebook_manager.get_current_notebook() or "default"

    def __create_code_sandbox() -> CodeSandboxClient:
        """Create a new kernel instance using current configuration."""
        config = get_config()
        path = (
            notebook_manager.get_notebook_path(target_notebook)
            if notebook_name
            else notebook_manager.get_current_notebook_path()
        )
        return create_code_sandbox(config, logger, path=path)

    return ensure_code_sandbox_alive(notebook_manager, target_notebook, __create_code_sandbox)


def __make_execution_progress_callback(ctx: Context | None):
    """Build an MCP progress/log keepalive callback for long-running executions.

    Many MCP clients idle-timeout tool calls after a few minutes when the server
    is silent. ``report_progress`` and ``info`` keep protocol traffic flowing so
    a long cell (with ``--execution-timeout`` / tool ``timeout`` raised) can
    finish without the client abandoning the call while notebook outputs still
    land afterwards (issue #298).
    """

    async def progress_callback(
        *,
        elapsed: float,
        timeout_seconds: float,
        output_count: int = 0,
        message: str | None = None,
    ):
        if ctx is None:
            return
        msg = message or (
            f"Execution in progress: {elapsed:.0f}s / {timeout_seconds}s"
            + (f", {output_count} outputs" if output_count else "")
        )
        try:
            total = float(timeout_seconds) if timeout_seconds else None
            progress_value = min(elapsed, float(timeout_seconds)) if timeout_seconds else elapsed
            await ctx.report_progress(progress=progress_value, total=total, message=msg)
        except Exception:
            pass
        try:
            await ctx.info(msg)
        except Exception:
            pass

    return progress_callback


async def _stale_note(notebook_name: str | None, cell_index: int | None = None) -> str:
    """What a read adds when an output it shows is stale: one line, or nothing.

    Asked of the reactive ledger first, which is a dictionary lookup: a
    notebook no cell ran on, on this kernel, is read exactly as before. Only
    a notebook with runs has its cells read for the graph, from the shared
    document, and their analyses are kept. A read never fails for it.
    """
    try:
        name, kernel = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
        if not reactive.ledger.runs(name, kernel):
            return ""
        cells = await reactive_tool.read_cells(
            mode=server_context.mode,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            notebook_name=notebook_name,
        )
        return reactive_tool.stale_note(cells, name, kernel, cell_index)
    except Exception:  # noqa: BLE001 - the read is the answer; this is a note on it
        logger.debug("Could not say which outputs are stale", exc_info=True)
        return ""


###############################################################################
# Custom Routes.


@mcp.custom_route("/api/connect", ["PUT"])
async def connect(request: Request):
    """Connect to a document and a code sandbox from the Jupyter MCP Server."""

    rejection = await _guard_management_route(request, "/api/connect")
    if rejection is not None:
        return rejection

    data = await request.json()

    # Log the received data for diagnostics
    # Note: set_config() will automatically normalize string "None" values
    logger.info(
        f"Connect endpoint received - code_sandbox_url: {data.get('code_sandbox_url')!r}, "
        f"document_url: {data.get('document_url')!r}, "
        f"document_provider: {data.get('document_provider')}"
    )

    document_code_sandbox = DocumentCodeSandbox(**data)

    # Clean up existing default notebook if any
    if "default" in notebook_manager:
        try:
            notebook_manager.remove_notebook("default")
        except Exception as e:
            logger.warning(f"Error stopping existing notebook during connect: {e}")

    # Update configuration with new values
    # String "None" values will be automatically normalized by set_config()
    set_config(
        document_provider=document_code_sandbox.document_provider,
        code_sandbox_url=document_code_sandbox.code_sandbox_url,
        code_sandbox_id=document_code_sandbox.code_sandbox_id,
        code_sandbox_token=document_code_sandbox.code_sandbox_token,
        document_url=document_code_sandbox.document_url,
        document_id=document_code_sandbox.document_id,
        document_token=document_code_sandbox.document_token,
        allowed_jupyter_tools=document_code_sandbox.allowed_jupyter_tools
        or "notebook_run-all-cells,notebook_get-selected-cell",
    )

    # Reset ServerContext to pick up new configuration
    ServerContext.reset()

    try:
        __start_code_sandbox()
        return JSONResponse({"success": True})
    except Exception as e:
        logger.error(f"Failed to connect: {e}")
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@mcp.custom_route("/api/stop", ["DELETE"])
async def stop(request: Request):
    rejection = await _guard_management_route(request, "/api/stop")
    if rejection is not None:
        return rejection

    try:
        current_notebook = notebook_manager.get_current_notebook() or "default"
        if current_notebook in notebook_manager:
            notebook_manager.remove_notebook(current_notebook)
        extension_manager.stop()
        try:
            from jupyter_mcp_server.watchers import watchers  # noqa: PLC0415

            watchers.stop_all()
        except Exception:  # noqa: BLE001
            pass
        await notebook_manager.close_rooms()
        return JSONResponse({"success": True})
    except Exception as e:
        logger.error(f"Error stopping notebook: {e}")
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@mcp.custom_route("/api/healthz", ["GET"])
async def health_check(request: Request):
    """Readiness probe. Open without a token, so it returns one fixed body and nothing about server state."""
    return JSONResponse({"status": "healthy"})


###############################################################################
# Tools.
###############################################################################

###############################################################################
# Server Management Tools.


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Files",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("files.list", shape=_rows, ttl_ms=30000)
@with_hooks("list_files")
async def list_files(
    path: Annotated[
        str, Field(description="The starting path to list from (empty string means root directory)")
    ] = "",
    # Maximum depth to recurse into subdirectories, Set Max to 3 to avoid infinite recursion.
    max_depth: Annotated[
        int, Field(description="Maximum depth to recurse into subdirectories", ge=0, le=3)
    ] = 1,
    start_index: Annotated[
        int, Field(description="Starting index for pagination (0-based)", ge=0)
    ] = 0,
    limit: Annotated[
        int, Field(description="Maximum number of items to return (0 means no limit)", ge=0)
    ] = 25,
    pattern: Annotated[
        str, Field(description="Glob pattern to filter file paths", max_length=MAX_GLOB_PATTERN_LENGTH)
    ] = "",
) -> TableAnswer:
    """
    List all files and directories recursively in the Jupyter server's file system.
    Used to explore the file system structure of the Jupyter server or to find specific files or directories.
    """
    return await safe_notebook_operation(
        lambda: ListFilesTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            path=path,
            max_depth=max_depth,
            start_index=start_index,
            limit=limit,
            pattern=pattern if pattern else None,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Download File",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("file.download")
@with_hooks("download_file")
async def download_file(
    path: Annotated[
        str, Field(description="Path of the file, relative to the Jupyter server root")
    ],
    max_bytes: Annotated[
        int,
        Field(
            description="Largest file size to return, in bytes; larger files are refused",
            ge=1,
            le=MAX_DOWNLOAD_BYTES,
        ),
    ] = DEFAULT_MAX_DOWNLOAD_BYTES,
) -> ToolAnswer:
    """
    Return the contents of a file on the Jupyter server, so the agent can read it directly.
    Text files, notebooks included (as raw JSON), are returned as text; other files are
    base64-encoded. Files larger than max_bytes are refused. Use list_files to find paths.
    """
    return await safe_notebook_operation(
        lambda: DownloadFileTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            path=path,
            max_bytes=max_bytes,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Kernels",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("kernels.list", shape=_rows, ttl_ms=10000)
@with_hooks("list_kernels")
async def list_kernels() -> (
    TableAnswer
):
    """List all available kernels in the Jupyter server.

    This tool shows all running and available kernel sessions on the Jupyter server,
    including their IDs, names, states, connection information, and kernel specifications.
    Useful for monitoring kernel resources and identifying specific kernels for connection.
    """
    return await safe_notebook_operation(
        lambda: ListKernelsTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            kernel_manager=server_context.kernel_manager,
            kernel_spec_manager=server_context.kernel_spec_manager,
        )
    )


###############################################################################
# Multi-Notebook Management Tools.


@mcp.tool(
    annotations=ToolAnnotations(
        title="Use Notebook",
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("notebook.use")
@with_hooks("use_notebook")
async def use_notebook(
    notebook_path: Annotated[
        str,
        Field(
            description="Path to the notebook file, relative to the Jupyter server root (e.g. 'notebook.ipynb')"
        ),
    ],
    notebook_name: Annotated[
        str | None,
        Field(
            description="Optional unique identifier for the notebook. When omitted, defaults to the notebook path."
        ),
    ] = None,
    mode: Annotated[
        Literal["connect", "create"],
        Field(
            description="Notebook operation mode: 'connect' to connect to existing and activate it, 'create' to create new and activate it"
        ),
    ] = "connect",
    kernel_id: Annotated[
        str | None,
        Field(
            description="Existing kernel to use for this notebook. When provided,"
            " use_notebook verifies it is alive and creates a Jupyter session binding"
            " the notebook to it when no session exists (or switches an already-connected"
            " notebook to that kernel). When omitted, a sandbox already"
            " selected with use_sandbox is reused; otherwise, if the notebook has a live"
            " Jupyter session, use_notebook triggers use_sandbox for that session and"
            " says so in the reply. With neither, no kernel is created. Pass 'NEW' to"
            " start an isolated kernel."
        ),
    ] = None,
) -> ToolAnswer:
    """Connect to or create a notebook by path and activate it for following cell operations.
    Pass an optional notebook_name to register an alias you can later activate via
    use_notebook_by_name or pass explicitly to cell tools; when omitted, notebook_name
    defaults to notebook_path.

    Kernel selection follows the notebook's existing context. Pass kernel_id to
    use a kernel that is already running (or to switch an already-connected
    notebook to a different kernel); use_notebook verifies it is alive and
    creates a Jupyter session for the notebook when no session exists. Without
    kernel_id, a sandbox already selected with use_sandbox is reused. If none is
    selected but the notebook already has a live Jupyter session, use_notebook
    triggers use_sandbox for that session's kernel and reports that in the
    reply. With neither, no kernel is created. Pass kernel_id=NEW to start an
    isolated kernel.
    """
    config = get_config()
    # The tool reports KERNEL_LIFECYCLE "started" itself, once the notebook is
    # active; a refused or failed use_notebook must not be recorded as a start.
    result = await safe_notebook_operation(
        lambda: UseNotebookTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            notebook_name=notebook_name,
            notebook_path=notebook_path,
            use_mode=mode,
            kernel_id=kernel_id,
            ensure_code_sandbox_alive_fn=__ensure_code_sandbox_alive,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            session_manager=server_context.session_manager,
            notebook_manager=notebook_manager,
            code_sandbox_url=config.code_sandbox_url if config.code_sandbox_url != "local" else None,
            code_sandbox_token=config.resolved_code_sandbox_token(),
            auth_headers=server_context.code_sandbox_auth_headers or None,
        )
    )
    return result


@mcp.tool(
    annotations=ToolAnnotations(
        title="Use Notebook by Name",
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("notebook.use_by_name")
@with_hooks("use_notebook_by_name")
async def use_notebook_by_name(
    notebook_name: Annotated[
        str,
        Field(
            description="Identifier of an already-connected notebook to activate (registered earlier via use_notebook)."
        ),
    ],
) -> ToolAnswer:
    """Switch the active notebook to an already-connected notebook by its registered name.
    Use use_notebook first to connect a notebook by notebook_path (optionally giving it a
    notebook_name), then call use_notebook_by_name to switch back to it without repeating
    the path.
    """
    config = get_config()
    return await safe_notebook_operation(
        lambda: UseNotebookByNameTool().execute(
            mode=server_context.mode,
            notebook_name=notebook_name,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            code_sandbox_url=config.code_sandbox_url if config.code_sandbox_url != "local" else None,
            code_sandbox_token=config.resolved_code_sandbox_token(),
            auth_headers=server_context.code_sandbox_auth_headers or None,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Notebooks",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("notebooks.list", shape=_rows, ttl_ms=30000)
@with_hooks("list_notebooks")
async def list_notebooks() -> (
    TableAnswer
):
    """List all notebooks that have been used via use_notebook tool"""
    return await ListNotebooksTool().execute(
        mode=server_context.mode,
        notebook_manager=notebook_manager,
        kernel_manager=server_context.kernel_manager,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Restart Notebook",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("notebook.restart")
@with_hooks("restart_notebook")
async def restart_notebook(
    notebook_name: Annotated[str, Field(description="Notebook identifier to restart")],
) -> ToolAnswer:
    """Restart the kernel for a specific notebook."""
    # The tool reports KERNEL_LIFECYCLE "restarted" itself, only when a
    # kernel actually restarted; a failed restart must not be recorded as one.
    return await RestartNotebookTool().execute(
        mode=server_context.mode,
        notebook_name=notebook_name,
        notebook_manager=notebook_manager,
        kernel_manager=server_context.kernel_manager,
        session_manager=server_context.session_manager,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Unuse Notebook",
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("notebook.unuse")
@with_hooks("unuse_notebook")
async def unuse_notebook(
    notebook_name: Annotated[str, Field(description="Notebook identifier to disconnect")],
) -> ToolAnswer:
    """Unuse from a specific notebook and release its resources."""
    # Like restart_notebook, the tool reports KERNEL_LIFECYCLE itself, and only
    # when the notebook was actually released.
    return await UnuseNotebookTool().execute(
        mode=server_context.mode,
        notebook_name=notebook_name,
        notebook_manager=notebook_manager,
        kernel_manager=server_context.kernel_manager,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Read Notebook",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
# A read, so it carries a version a client can revalidate against. The
# TTL is short because a notebook somebody is working in changes: the
# ETag is what makes holding it worthwhile, not the seconds.
@structured("notebook.read", ttl_ms=5000, etag=True)
@with_hooks("read_notebook")
async def read_notebook(
    notebook_name: Annotated[str, Field(description="Notebook identifier to read")],
    response_format: Annotated[
        Literal["brief", "detailed"],
        Field(
            description="Response format: 'brief' will return first line and lines number, 'detailed' will return full cell source"
        ),
    ] = "brief",
    start_index: Annotated[
        int, Field(description="Starting index for pagination (0-based)", ge=0)
    ] = 0,
    limit: Annotated[
        int, Field(description="Maximum number of items to return (0 means no limit)", ge=0)
    ] = 20,
    search: Annotated[
        str,
        Field(
            description=(
                "Only return cells whose source contains this text (case-insensitive). "
                "Empty string means no filter"
            )
        ),
    ] = "",
    cell_type: Annotated[
        Literal["code", "markdown", "raw"] | None,
        Field(description="Only return cells of this type. Omit to return cells of every type"),
    ] = None,
    selector: Annotated[
        str | None,
        Field(
            description=(
                "RFC 9535 JSONPath query selecting the cells to return; cannot be combined "
                "with search or cell_type. It runs against the notebook as in the .ipynb "
                "file (each cell's source joined into one string) and must select elements "
                "of $.cells. Code cells containing read_csv: "
                "$.cells[?@.cell_type == 'code' && search(@.source, 'read_csv')]. "
                "Cells tagged mycustomtag: $.cells[?@.metadata.tags[?@ == 'mycustomtag']]. "
                "Omit for no selector"
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Read a notebook and return index, source content, type, execution count of each cell.

    Using brief format to get a quick overview of the notebook structure and it's useful for locating specific cells for operations like delete or insert.
    Using detailed format to get detailed information of the notebook and it's useful for debugging and analysis.

    It is recommended to use brief format with larger limit to get a overview of the notebook structure,
    then use detailed format with exact index and limit to get the detailed information of some specific cells.

    Use search and cell_type to read only the cells you need instead of paging through the
    whole notebook. Filtered results keep each cell's index in the notebook; start_index is
    the cell to start scanning from and limit caps the number of matching cells returned.

    For conditions search and cell_type cannot express (metadata tags, outputs, several
    conditions at once), pass selector instead: an RFC 9535 JSONPath query over the
    notebook document that selects elements of $.cells. For example
    $.cells[?@.cell_type == 'code' && search(@.source, 'read_csv')] selects the code cells
    containing read_csv, and $.cells[?@.metadata.tags[?@ == 'mycustomtag']] the cells
    tagged mycustomtag. Selected cells keep their notebook index and are paged the same way.
    search() and match() take I-Regexp patterns, so escape regex metacharacters, doubling
    the backslash inside the JSONPath string: search(@.source, 'pd\\\\.read_csv').
    """
    listing = await safe_notebook_operation(
        lambda: ReadNotebookTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            notebook_name=notebook_name,
            response_format=response_format,
            start_index=start_index,
            limit=limit,
            search=search,
            cell_type=cell_type,
            selector=selector,
        )
    )
    note = await _stale_note(notebook_name)
    return f"{listing}\n\n{note}" if note and isinstance(listing, str) else listing


###############################################################################
# Cell Tools.


@mcp.tool(
    annotations=ToolAnnotations(
        title="Insert Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("cell.insert")
@with_hooks("insert_cell")
async def insert_cell(
    cell_index: Annotated[
        int,
        Field(description="Target index for insertion (0-based), use -1 to append at end", ge=-1),
    ],
    cell_type: Annotated[
        Literal["code", "markdown", "raw"], Field(description="Type of cell to insert")
    ],
    cell_source: Annotated[str, Field(description="Source content for the cell")],
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
) -> ToolAnswer:
    """Insert a cell to specified position from the currently activated notebook."""
    return await safe_notebook_operation(
        lambda: InsertCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            cell_source=cell_source,
            cell_type=cell_type,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Overwrite Cell Source",
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("cell.overwrite")
@with_hooks("overwrite_cell_source")
async def overwrite_cell_source(
    *,
    cell_index: Annotated[
        int | None,
        Field(description="Index of the cell to overwrite (0-based). Omit when passing cell_id.", ge=0),
    ] = None,
    cell_source: Annotated[str, Field(description="New complete cell source")],
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Address the cell by its notebook cell id instead of its index. An "
                "index is a position, and a position stops being true the moment "
                "anyone inserts a cell above it; an id does not. Every result says "
                "which id it acted on, so read a cell once and address it by id "
                "afterwards. Given both, the id wins."
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Replace the entire source of a cell in the currently activated notebook.
    Returns a diff showing the changes made.

    Use this when rewriting a cell completely. For small, targeted changes,
    prefer edit_cell_source instead — it is safer for partial edits."""
    cell_index = await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    return await safe_notebook_operation(
        lambda: OverwriteCellSourceTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            cell_source=cell_source,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Edit Cell Source",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("cell.edit")
async def edit_cell_source(
    *,
    cell_index: Annotated[
        int | None,
        Field(description="Index of the cell to edit (0-based). Omit when passing cell_id.", ge=0),
    ] = None,
    old_string: Annotated[str, Field(description="Exact string to find in cell source")],
    new_string: Annotated[str, Field(description="Replacement string")],
    replace_all: Annotated[
        bool, Field(description="Replace all occurrences (default: first only)")
    ] = False,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Address the cell by its notebook cell id instead of its index. An "
                "index is a position, and a position stops being true the moment "
                "anyone inserts a cell above it; an id does not. Every result says "
                "which id it acted on, so read a cell once and address it by id "
                "afterwards. Given both, the id wins."
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Perform a surgical find-and-replace within a cell's source (like an editor's Edit tool).
    Finds `old_string` in the cell and replaces it with `new_string`. Matching is literal
    (not regex) and may span multiple lines. By default, `old_string` must appear exactly once;
    set `replace_all=True` for multiple occurrences. Returns a diff of the changes made.

    Prefer this over overwrite_cell_source for small, targeted edits — it is safer because
    unchanged parts of the cell are left untouched. Use read_cell first to see the current
    source and construct an accurate old_string."""
    cell_index = await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    return await safe_notebook_operation(
        lambda: EditCellSourceTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            old_string=old_string,
            new_string=new_string,
            replace_all=replace_all,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Execute Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("cell.execute", shape=_outputs)
@with_hooks("execute_cell")
async def execute_cell(
    *,
    cell_index: Annotated[
        int | None,
        Field(description="Index of the cell to execute (0-based). Omit when passing cell_id.", ge=0),
    ] = None,
    timeout: Annotated[
        int, Field(description="Maximum seconds to wait for execution (0 = use config default)")
    ] = 0,
    stream: Annotated[
        bool,
        Field(
            description="Enable streaming progress (including time indicator) updates for long-running cells"
        ),
    ] = True,
    progress_interval: Annotated[
        int,
        Field(description="Seconds between progress updates (MCP keepalive + optional stream log)"),
    ] = 5,
    ctx: Context | None = None,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Address the cell by its notebook cell id instead of its index. An "
                "index is a position, and a position stops being true the moment "
                "anyone inserts a cell above it; an id does not. Every result says "
                "which id it acted on, so read a cell once and address it by id "
                "afterwards. Given both, the id wins."
            )
        ),
    ] = None,
) -> OutputsAnswer:
    """Execute a cell from the currently activated notebook with timeout and return it's outputs"""
    cell_index = await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    config = get_config()
    # Use config default if timeout is 0, otherwise clamp to max
    effective_timeout = (
        config.execution_timeout if timeout == 0 else min(timeout, config.max_execution_timeout)
    )
    progress_callback = __make_execution_progress_callback(ctx)

    return await safe_notebook_operation(
        lambda: ExecuteCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            timeout_seconds=effective_timeout,
            stream=stream,
            progress_interval=progress_interval,
            ensure_code_sandbox_alive_fn=__ensure_code_sandbox_alive,
            progress_callback=progress_callback,
            notebook_name=notebook_name,
        ),
        max_retries=1,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Insert and Execute Code Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("cell.insert_execute", shape=_outputs)
@with_hooks("insert_execute_code_cell")
async def insert_execute_code_cell(
    cell_index: Annotated[
        int, Field(description="Index of the cell to insert and execute (0-based)", ge=-1)
    ],
    cell_source: Annotated[str, Field(description="Code source for the cell")],
    timeout: Annotated[
        int, Field(description="Maximum seconds to wait for execution (0 = use config default)")
    ] = 0,
    stream: Annotated[
        bool,
        Field(
            description="Enable streaming progress (including time indicator) updates for long-running cells"
        ),
    ] = True,
    progress_interval: Annotated[
        int,
        Field(description="Seconds between progress updates (MCP keepalive + optional stream log)"),
    ] = 5,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    ctx: Context | None = None,
) -> OutputsAnswer:
    """Insert a cell at specified index from the currently activated notebook and then execute it with timeout and return it's outputs
    It is a shortcut tool for insert_cell and execute_cell tools, recommended to use if you want to insert a cell and execute it at the same time"""
    config = get_config()
    effective_timeout = (
        config.execution_timeout if timeout == 0 else min(timeout, config.max_execution_timeout)
    )
    progress_callback = __make_execution_progress_callback(ctx)

    insert_result = await safe_notebook_operation(
        lambda: InsertCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            cell_source=cell_source,
            cell_type="code",
            notebook_name=notebook_name,
        )
    )

    # Execute exactly the cell that was inserted. This avoids races where an
    # append operation (-1) could execute a previously last cell if notebook
    # state visibility lags briefly between insert and execute paths.
    execute_index = cell_index
    if isinstance(insert_result, str):
        match = re.search(r"Cell inserted successfully at index (-?\d+)", insert_result)
        if match:
            execute_index = int(match.group(1))

    return await safe_notebook_operation(
        lambda: ExecuteCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=execute_index,
            timeout_seconds=effective_timeout,
            stream=stream,
            progress_interval=progress_interval,
            ensure_code_sandbox_alive_fn=__ensure_code_sandbox_alive,
            progress_callback=progress_callback,
            notebook_name=notebook_name,
        ),
        max_retries=1,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Read Cell",
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("cell.read", shape=_outputs, ttl_ms=5000, etag=True)
@with_hooks("read_cell")
async def read_cell(
    *,
    cell_index: Annotated[
        int | None,
        Field(description="Index of the cell to read (0-based). Omit when passing cell_id.", ge=0),
    ] = None,
    include_outputs: Annotated[
        bool, Field(description="Include outputs in the response (only for code cells)")
    ] = True,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Address the cell by its notebook cell id instead of its index. An "
                "index is a position, and a position stops being true the moment "
                "anyone inserts a cell above it; an id does not. Every result says "
                "which id it acted on, so read a cell once and address it by id "
                "afterwards. Given both, the id wins."
            )
        ),
    ] = None,
) -> OutputsAnswer:
    """Read a cell as readable text entries.

    Includes metadata and source, plus optional formatted output text rather
    than raw nbformat objects.
    """
    cell_index = await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    entries = await safe_notebook_operation(
        lambda: ReadCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            include_outputs=include_outputs,
            notebook_name=notebook_name,
        )
    )
    note = await _stale_note(notebook_name, cell_index)
    return [*entries, note] if note and isinstance(entries, list) else entries


@mcp.tool(
    annotations=ToolAnnotations(
        title="Delete Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("cell.delete")
@with_hooks("delete_cell")
async def delete_cell(
    *,
    cell_indices: Annotated[
        list[int] | None,
        Field(
            description="List of cell indices to delete (0-based). Omit when passing cell_ids_to_delete.",
            min_length=1,
        ),
    ] = None,
    include_source: Annotated[
        bool, Field(description="Whether to include the source of deleted cells")
    ] = True,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_ids_to_delete: Annotated[
        list[str] | None,
        Field(
            description=(
                "Address the cells by their notebook cell ids instead of their "
                "indices. Safer for a multi-cell delete than indices, which shift "
                "as earlier cells go. Given both, the ids win; every id is checked "
                "before any cell is deleted, so a bad one fails the whole call "
                "rather than half-deleting the notebook."
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Delete specific cells from the currently activated notebook and return the cell source of deleted cells (if include_source=True)."""
    cell_indices = await cell_ids.resolve_many(
        cell_indices=cell_indices,
        cell_ids_wanted=cell_ids_to_delete,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    return await safe_notebook_operation(
        lambda: DeleteCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_indices=cell_indices,
            include_source=include_source,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Clear Cell Output",
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("cell.clear_output")
@with_hooks("clear_cell_output")
async def clear_cell_output(
    *,
    cell_index: Annotated[
        int | None,
        Field(
            description="Index of the code cell to clear (0-based). Omit when passing cell_id.",
            ge=0,
        ),
    ] = None,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Address the cell by its notebook cell id instead of its index. An "
                "index is a position, and a position stops being true the moment "
                "anyone inserts a cell above it; an id does not. Every result says "
                "which id it acted on, so read a cell once and address it by id "
                "afterwards. Given both, the id wins."
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Clear the outputs and execution count of a single code cell in the currently
    activated notebook, without deleting the cell itself."""
    cell_index = await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    return await safe_notebook_operation(
        lambda: ClearCellOutputTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            cell_index=cell_index,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Move Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("cell.move")
async def move_cell(
    *,
    source_index: Annotated[
        int | None,
        Field(description="Index of the cell to move (0-based). Omit when passing source_cell_id.", ge=0),
    ] = None,
    target_index: Annotated[
        int | None,
        Field(
            description="Destination index where the cell will end up (0-based). Omit when passing target_cell_id.",
            ge=0,
        ),
    ] = None,
    notebook_name: Annotated[
        str | None,
        Field(
            description="Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook."
        ),
    ] = None,
    source_cell_id: Annotated[
        str | None,
        Field(description="Address the cell to move by its id rather than its index."),
    ] = None,
    target_cell_id: Annotated[
        str | None,
        Field(
            description=(
                "Put the moved cell where this cell is now, addressed by id rather "
                "than by an index that the move itself will shift."
            )
        ),
    ] = None,
) -> ToolAnswer:
    """Move a cell from source_index to target_index within the currently activated notebook.

    The cell is removed from source_index and placed at target_index. Cells in between shift
    to fill the gap. The cell's type, source, and outputs are preserved.
    Example: in a notebook [A, B, C, D], move_cell(1, 3) produces [A, C, D, B].

    Use this tool instead of manually deleting and re-inserting a cell — it is atomic and
    preserves cell metadata. Use read_notebook first to see cell indices if needed."""
    # Both resolved against the notebook as it is now, before anything
    # moves: resolving the target afterwards would resolve it against a
    # notebook the source had already left.
    source_index = await cell_ids.resolve(
        cell_index=source_index,
        cell_id=source_cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )
    if target_cell_id is not None:
        target_index = await cell_ids.resolve(
            cell_id=target_cell_id,
            mode=server_context.mode,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            notebook_name=notebook_name,
        )
    return await safe_notebook_operation(
        lambda: MoveCellTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            source_index=source_index,
            target_index=target_index,
            notebook_name=notebook_name,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Execute Code",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("code.execute", shape=_outputs)
@with_hooks("execute_code")
async def execute_code(
    code: Annotated[
        str,
        Field(
            description="Code to execute (supports magic commands with %, shell commands with !)"
        ),
    ],
    timeout: Annotated[
        int, Field(description="Maximum seconds to wait for execution (0 = use config default)")
    ] = 30,
    kernel_id: Annotated[
        str | None,
        Field(
            description="Target an existing kernel by ID (e.g. a raw kernel with no notebook). If omitted, uses the current notebook's kernel."
        ),
    ] = None,
    progress_interval: Annotated[
        int,
        Field(
            description="Seconds between MCP progress keepalive updates during long-running execution"
        ),
    ] = 5,
    ctx: Context | None = None,
) -> OutputsAnswer:
    """Execute code directly in a kernel (not saved to notebook).

    If `use_sandbox` selected an active sandbox, this tool executes on that
    sandbox instead of a Jupyter kernel. This allows agents to switch between
    kernel-backed and sandbox-backed execution using the same execute_code API.

    Targets the current activated notebook's kernel by default. Pass kernel_id
    to execute in a specific kernel directly — including raw kernels with no
    notebook attached.

    Recommended to use in following cases:
    1. Execute Jupyter magic commands(e.g., `%timeit`, `%pip install xxx`)
    2. Performance profiling and debugging.
    3. View intermediate variable values(e.g., `print(xxx)`, `df.head()`)
    4. Temporary calculations and quick tests(e.g., `np.mean(df['xxx'])`)
    5. Execute Shell commands in Jupyter server(e.g., `!git xxx`)

    Under no circumstances should you use this tool to:
    1. Import new modules or perform variable assignments that affect subsequent Notebook execution
    2. Execute dangerous code that may harm the Jupyter server or the user's data without permission
    """
    config = get_config()
    # Use config default if timeout is 0, otherwise clamp to max
    effective_timeout = (
        config.execution_timeout if timeout == 0 else min(timeout, config.max_execution_timeout)
    )
    progress_callback = __make_execution_progress_callback(ctx)

    intercepted = await extension_manager.intercept_execute_code(code, effective_timeout)
    if intercepted is not None:
        return intercepted

    if kernel_id is None and server_context.mode == ServerMode.JUPYTER_SERVER:
        current_notebook = notebook_manager.get_current_notebook() or "default"
        kernel_id = notebook_manager.get_code_sandbox_id(current_notebook)

    return await safe_notebook_operation(
        lambda: ExecuteCodeTool().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            kernel_manager=server_context.kernel_manager,
            notebook_manager=notebook_manager,
            code=code,
            timeout=effective_timeout,
            kernel_id=kernel_id,
            ensure_code_sandbox_alive_fn=__ensure_code_sandbox_alive,
            wait_for_code_sandbox_idle_fn=wait_for_code_sandbox_idle,
            safe_extract_outputs_fn=safe_extract_outputs,
            progress_callback=progress_callback,
            progress_interval=progress_interval,
        ),
        max_retries=1,
    )


###############################################################################
# Reactive Tools.

_NOTEBOOK_NAME = (
    "Target this specific connected notebook instead of the currently activated one. "
    "Use when multiple clients share this server, to avoid racing the shared 'current "
    "notebook' pointer. Omit to use the currently activated notebook."
)
_REACTIVE_CELL_ID = (
    "Address the cell by its notebook cell id instead of its index. Given both, the id wins."
)
_REACTIVE_TIMEOUT = (
    "Maximum seconds each cell of the run may take (0 = use config default)"
)


async def _reactive_cells(notebook_name: str | None) -> list[tuple[str, str, str]]:
    """The notebook's cells, as the reactive tools read them."""
    return await safe_notebook_operation(
        lambda: reactive_tool.read_cells(
            mode=server_context.mode,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            notebook_name=notebook_name,
        )
    )


async def _reactive_index(cell_index: int | None, cell_id: str | None, notebook_name) -> int:
    return await cell_ids.resolve(
        cell_index=cell_index,
        cell_id=cell_id,
        mode=server_context.mode,
        contents_manager=server_context.contents_manager,
        notebook_manager=notebook_manager,
        notebook_name=notebook_name,
    )


def _reactive_runner(notebook_name, timeout, stream, progress_interval, ctx):
    """Runs one cell the way ``execute_cell`` runs it."""
    config = get_config()
    effective_timeout = (
        config.execution_timeout if timeout == 0 else min(timeout, config.max_execution_timeout)
    )
    progress_callback = __make_execution_progress_callback(ctx)

    async def run_cell(index: int):
        tools: list[ExecuteCellTool] = []

        def execute():
            tools.append(ExecuteCellTool())
            return tools[-1].execute(
                mode=server_context.mode,
                sandbox_server_client=server_context.sandbox_server_client,
                contents_manager=server_context.contents_manager,
                kernel_manager=server_context.kernel_manager,
                notebook_manager=notebook_manager,
                cell_index=index,
                timeout_seconds=effective_timeout,
                stream=stream,
                progress_interval=progress_interval,
                ensure_code_sandbox_alive_fn=__ensure_code_sandbox_alive,
                progress_callback=progress_callback,
                notebook_name=notebook_name,
            )

        outputs = await safe_notebook_operation(execute, max_retries=1)
        # The status the ledger was told, and not one read from the text.
        return outputs, tools[-1].broke or reactive_tool.failed(outputs)

    return run_cell


#: One reactive run at a time on a notebook, from the read its plan is made
#: of to its last cell: a run writes a source or inserts a cell, plans, then
#: runs. The kernel runs one cell at a time anyway; without this, a second
#: run could change a cell the first is about to run on a plan made before.
_reactive_locks: dict[str, asyncio.Lock] = {}


def _reactive_lock(notebook_name: str | None) -> asyncio.Lock:
    name, _ = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
    return _reactive_locks.setdefault(name, asyncio.Lock())


async def _reactive_walk(graph, positions, notebook_name, run_cell):
    """Walk a plan, and say what is stale once it ended. Under the lock."""
    images: list[ImageContent] = []

    async def read_ids() -> list[str]:
        return await cell_ids.cell_ids(
            mode=server_context.mode,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            notebook_name=notebook_name,
        )

    ran, stopped = await reactive_tool.walk(
        graph, positions, run_cell=run_cell, read_ids=read_ids, images=images
    )
    for entry in ran:
        cell_ids.note_cell(entry["cell_id"])
    # The kernel is read again: a run that found it gone bound another.
    name, kernel = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
    # And the notebook: people edit and move cells while a run lasts, and
    # what is stale is said of the notebook as it is now. The graph the run
    # was planned on answers if it cannot be read again.
    try:
        graph, found = reactive_tool.graph_of(
            await _reactive_cells(notebook_name), name, kernel
        )
    except Exception:
        found = reactive.states(
            graph, reactive.ledger.runs(name, kernel), reactive.ledger.dropped(name, kernel)
        )
    stale = reactive_tool.stale_cells(graph, found)
    return ran, stopped, stale, images


async def _reactive_run(cell_index: int, notebook_name, react: bool, run_cell):
    """Run a cell and what reads from it; the answer of the two run tools."""
    cells = await _reactive_cells(notebook_name)
    graph = reactive.build(reactive_tool.code_cells(cells))
    position = reactive_tool.position_of(graph, cells, cell_index)
    if react:
        plan = graph.plan(position)
    else:
        graph.check({position})
        plan = []
    ran, stopped, stale, images = await _reactive_walk(
        graph, [position, *plan], notebook_name, run_cell
    )
    if not ran:
        return reactive_tool.RunAnswer(
            {
                "cell_index": cell_index,
                "cell_id": reactive_tool.cell_id_of(graph, position),
                "status": "not_run",
                "outputs": [],
                "defs": sorted(graph.cells[position].analysis.defs),
                "refs": graph.reads(position),
                "reactions": [],
                "stale": stale,
                "message": f"Nothing ran. {stopped}",
            },
            images,
        )
    first, reactions = ran[0], ran[1:]
    if first["status"] != "ok":
        message = f"Cell {first['cell_index']} failed, so nothing that reads from it was run."
    elif stopped:
        message = f"Cell {first['cell_index']} ran. {stopped}"
    elif reactions:
        indices = ", ".join(str(entry["cell_index"]) for entry in reactions)
        message = (
            f"Cell {first['cell_index']} ran, then cell{'s' if len(reactions) > 1 else ''} "
            f"{indices} ran again after it."
        )
    elif not react and graph.downstream(position):
        message = (
            f"Cell {first['cell_index']} ran alone. The cells that read from it were left "
            "stale: see `stale`."
        )
    else:
        message = f"Cell {first['cell_index']} ran; no cell reads what it defines."
    return reactive_tool.RunAnswer(
        {
            **first,
            "defs": sorted(graph.cells[position].analysis.defs),
            "refs": graph.reads(position),
            "reactions": reactions,
            "stale": stale,
            "message": message,
        },
        images,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Run Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("reactive.run", shape=reactive_tool.shape)
@with_hooks("reactive_run_cell")
async def reactive_run_cell(
    *,
    cell_index: Annotated[
        int | None,
        Field(description="Index of the cell to run (0-based). Omit when passing cell_id.", ge=0),
    ] = None,
    cell_source: Annotated[
        str | None,
        Field(
            description=(
                "New complete source for the cell, written before it runs. Omit to run "
                "the cell as it is."
            )
        ),
    ] = None,
    react: Annotated[
        bool,
        Field(
            description=(
                "Whether to run again the cells that read what this one defines. False "
                "runs this cell alone and leaves them stale."
            )
        ),
    ] = True,
    timeout: Annotated[int, Field(description=_REACTIVE_TIMEOUT)] = 0,
    stream: Annotated[
        bool, Field(description="Enable streaming progress updates for long-running cells")
    ] = True,
    progress_interval: Annotated[
        int, Field(description="Seconds between progress updates")
    ] = 5,
    ctx: Context | None = None,
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
    cell_id: Annotated[str | None, Field(description=_REACTIVE_CELL_ID)] = None,
) -> ToolAnswer:
    """Run a cell of the notebook, then every cell that reads what it defines.

    The names each code cell defines and reads are read from its source. The
    cell runs, then the cells that read a name it defines, then the cells
    that read theirs, each after the cells it reads from. A cell that fails
    stops the run: nothing after it runs on a half-made state, and what did
    not run is listed in `stale`.

    Refused, before anything runs, when the cell or a cell that would run
    after it defines a name another cell also defines, or when cells read
    from each other in a circle: reactive_graph shows both.

    The answer carries the cell's outputs, one entry in `reactions` for each
    cell that ran after it, and `stale`, the cells whose output still does
    not hold.
    """
    async with _reactive_lock(notebook_name):
        cell_index = await _reactive_index(cell_index, cell_id, notebook_name)
        if cell_source is not None:
            # Checked with the new source before it is written: a source the
            # rules refuse is not left in the notebook by a call that then fails.
            cells = await _reactive_cells(notebook_name)
            if 0 <= cell_index < len(cells):
                kind, key, _ = cells[cell_index]
                cells[cell_index] = (kind, key, cell_source)
            graph = reactive.build(reactive_tool.code_cells(cells))
            position = reactive_tool.position_of(graph, cells, cell_index)
            if react:
                graph.plan(position)
            else:
                graph.check({position})
            await safe_notebook_operation(
                lambda: OverwriteCellSourceTool().execute(
                    mode=server_context.mode,
                    sandbox_server_client=server_context.sandbox_server_client,
                    contents_manager=server_context.contents_manager,
                    kernel_manager=server_context.kernel_manager,
                    notebook_manager=notebook_manager,
                    cell_index=cell_index,
                    cell_source=cell_source,
                    notebook_name=notebook_name,
                )
            )
        return await _reactive_run(
            cell_index,
            notebook_name,
            react,
            _reactive_runner(notebook_name, timeout, stream, progress_interval, ctx),
        )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Run Code",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("reactive.run", shape=reactive_tool.shape)
@with_hooks("reactive_run_code")
async def reactive_run_code(
    code: Annotated[str, Field(description="Python source of the new code cell")],
    cell_index: Annotated[
        int,
        Field(description="Where to insert the cell (0-based); -1 appends it", ge=-1),
    ] = -1,
    react: Annotated[
        bool,
        Field(description="Whether to run again the cells that read what the new cell defines"),
    ] = True,
    timeout: Annotated[int, Field(description=_REACTIVE_TIMEOUT)] = 0,
    stream: Annotated[
        bool, Field(description="Enable streaming progress updates for long-running cells")
    ] = True,
    progress_interval: Annotated[
        int, Field(description="Seconds between progress updates")
    ] = 5,
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
    ctx: Context | None = None,
) -> ToolAnswer:
    """Insert code as a new cell of the notebook and run it reactively.

    Like reactive_run_cell for a cell that does not exist yet. The code is
    checked first: when it defines a name another cell defines, or closes a
    circle of cells reading from each other, it is refused and nothing is
    inserted. The answer names the new cell (`cell_index`, `cell_id`): use
    them with reactive_run_cell to change it later.
    """
    async with _reactive_lock(notebook_name):
        cells = await _reactive_cells(notebook_name)
        at = len(cells) if cell_index == -1 else cell_index
        if at > len(cells):
            raise ValueError(
                f"Cell index {cell_index} is out of range. Notebook has {len(cells)} cells."
            )
        planned = [*cells[:at], ("code", "", code), *cells[at:]]
        graph = reactive.build(reactive_tool.code_cells(planned))
        position = reactive_tool.position_of(graph, planned, at)
        if react:
            graph.plan(position)
        else:
            graph.check({position})
        inserted = await safe_notebook_operation(
            lambda: InsertCellTool().execute(
                mode=server_context.mode,
                sandbox_server_client=server_context.sandbox_server_client,
                contents_manager=server_context.contents_manager,
                kernel_manager=server_context.kernel_manager,
                notebook_manager=notebook_manager,
                cell_index=cell_index,
                cell_source=code,
                cell_type="code",
                notebook_name=notebook_name,
            )
        )
        if isinstance(inserted, str):
            match = re.search(r"Cell inserted successfully at index (-?\d+)", inserted)
            if match:
                at = int(match.group(1))
        return await _reactive_run(
            at,
            notebook_name,
            react,
            _reactive_runner(notebook_name, timeout, stream, progress_interval, ctx),
        )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Run Stale Cells",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@structured("reactive.run", shape=reactive_tool.shape)
@with_hooks("reactive_run_stale")
async def reactive_run_stale(
    include_not_run: Annotated[
        bool,
        Field(
            description=(
                "Also run the code cells that have not run on this kernel: after a "
                "restart, that is the whole notebook, in dependency order."
            )
        ),
    ] = False,
    timeout: Annotated[int, Field(description=_REACTIVE_TIMEOUT)] = 0,
    stream: Annotated[
        bool, Field(description="Enable streaming progress updates for long-running cells")
    ] = True,
    progress_interval: Annotated[
        int, Field(description="Seconds between progress updates")
    ] = 5,
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
    ctx: Context | None = None,
) -> ToolAnswer:
    """Run again every cell whose output is stale, each after the cells it reads from.

    A cell is stale when its source changed since it ran, when a cell it
    reads from ran after it, or when a cell it reads from is itself stale or
    failed. The run stops at the first cell that fails. The answer lists
    what ran in `ran` and what is still stale in `stale`.
    """
    async with _reactive_lock(notebook_name):
        cells = await _reactive_cells(notebook_name)
        name, kernel = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
        graph, found = reactive_tool.graph_of(cells, name, kernel)
        wanted = {reactive.STALE, reactive.FAILED}
        if include_not_run:
            wanted.add(reactive.NOT_RUN)
        targets = {position for position, state in enumerate(found) if state.status in wanted}
        if not targets:
            return reactive_tool.RunAnswer(
                {"ran": [], "stale": [], "message": "No cell is stale: nothing was run."}
            )
        graph.check(targets)
        order = graph.ordered(targets)
        ran, stopped, stale, images = await _reactive_walk(
            graph,
            order,
            notebook_name,
            _reactive_runner(notebook_name, timeout, stream, progress_interval, ctx),
        )
        message = f"{len(ran)} cell{'s' if len(ran) != 1 else ''} ran."
        if stopped:
            message += f" {stopped}"
        elif stale:
            message += (
                f" {len(stale)} still stale: they read from cells that have not run on this "
                "kernel (include_not_run runs those too)."
            )
        else:
            message += " No output is stale."
        return reactive_tool.RunAnswer({"ran": ran, "stale": stale, "message": message}, images)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Plan",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("reactive.plan")
@with_hooks("reactive_plan")
async def reactive_plan(
    *,
    cell_index: Annotated[
        int | None,
        Field(
            description="Index of the cell that would run (0-based). Omit when passing cell_id.",
            ge=0,
        ),
    ] = None,
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
    cell_id: Annotated[str | None, Field(description=_REACTIVE_CELL_ID)] = None,
) -> ToolAnswer:
    """Which cells would run after a cell, in the order they would run.

    Reads the notebook and runs nothing: ask before a costly cell to see
    what a change to it drags along. Refused for the reasons
    reactive_run_cell would refuse the run.
    """
    cell_index = await _reactive_index(cell_index, cell_id, notebook_name)
    cells = await _reactive_cells(notebook_name)
    graph = reactive.build(reactive_tool.code_cells(cells))
    position = reactive_tool.position_of(graph, cells, cell_index)
    return {
        "cell_index": cell_index,
        "cell_id": cells[cell_index][1],
        "plan": [
            {"cell_index": graph.cells[after].index, "cell_id": cells[graph.cells[after].index][1]}
            for after in graph.plan(position)
        ],
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Graph",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("reactive.graph")
@with_hooks("reactive_graph")
async def reactive_graph(
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
) -> ToolAnswer:
    """The notebook's dependency graph, and which outputs are stale.

    One entry for each code cell: the names it defines (`defs`) and reads
    (`refs`), the cells it reads from (`parents`) and that read from it
    (`children`), and its `status`: fresh, stale, failed or not_run, with
    the `reason`. Also the `conflicts` (a name two cells define) and the
    `cycles`, which is what to read when a run was refused. Runs nothing.
    """
    cells = await _reactive_cells(notebook_name)
    name, kernel = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
    return reactive_tool.graph_answer(*reactive_tool.graph_of(cells, name, kernel))


@mcp.tool(
    annotations=ToolAnnotations(
        title="Reactive: Remove Cell",
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
@structured("reactive.remove")
@with_hooks("reactive_remove_cell")
async def reactive_remove_cell(
    *,
    cell_index: Annotated[
        int | None,
        Field(
            description="Index of the cell to remove (0-based). Omit when passing cell_id.", ge=0
        ),
    ] = None,
    notebook_name: Annotated[str | None, Field(description=_NOTEBOOK_NAME)] = None,
    cell_id: Annotated[str | None, Field(description=_REACTIVE_CELL_ID)] = None,
) -> ToolAnswer:
    """Delete a code cell from the notebook and say which cells it leaves without a definition.

    The names the cell defined stay in the kernel until it restarts, and
    nothing is run. The cells that read one of those names, which no other
    cell defines, are listed in `orphans` and read as stale from then on.
    """
    async with _reactive_lock(notebook_name):
        cell_index = await _reactive_index(cell_index, cell_id, notebook_name)
        cells = await _reactive_cells(notebook_name)
        graph = reactive.build(reactive_tool.code_cells(cells))
        position = reactive_tool.position_of(graph, cells, cell_index)
        defined = graph.cells[position].analysis.defs
        orphans = []
        for child in sorted(graph.children[position]):
            lost = sorted(
                name
                for name in graph.cells[child].analysis.refs & defined
                if graph.definers.get(name) == [position]
            )
            if lost:
                orphans.append((child, lost))
        await safe_notebook_operation(
            lambda: DeleteCellTool().execute(
                mode=server_context.mode,
                sandbox_server_client=server_context.sandbox_server_client,
                contents_manager=server_context.contents_manager,
                kernel_manager=server_context.kernel_manager,
                notebook_manager=notebook_manager,
                cell_indices=[cell_index],
                include_source=False,
                notebook_name=notebook_name,
            )
        )
        name, kernel = reactive_tool.notebook_and_kernel(notebook_manager, notebook_name)
        listed = []
        for child, lost in orphans:
            node = graph.cells[child]
            names = ", ".join(f"`{one}`" for one in lost)
            reactive.ledger.invalidate(
                name, kernel, node.key, f"The cell that defined {names} was removed."
            )
            listed.append(
                {
                    # Where the cell is now that the one above it is gone.
                    "cell_index": node.index - (node.index > cell_index),
                    "cell_id": cells[node.index][1],
                    "names": lost,
                }
            )
        return {
            "removed": True,
            "cell_index": cell_index,
            "cell_id": cells[cell_index][1],
            "defs": sorted(defined),
            "orphans": listed,
            "message": (
                f"Cell {cell_index} was removed. "
                + (
                    f"{len(listed)} cell{'s' if len(listed) > 1 else ''} read"
                    f"{'s' if len(listed) == 1 else ''} a name only it defined: see `orphans`."
                    if listed
                    else "No cell read a name only it defined."
                )
            ),
        }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Connect to Jupyter Server",
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
)
@structured("jupyter.connect")
@with_hooks("connect_to_jupyter")
async def connect_to_jupyter(
    jupyter_url: Annotated[
        str, Field(description="Jupyter server URL to connect to (e.g., 'http://localhost:8888')")
    ],
    jupyter_token: Annotated[
        str | None, Field(description="Jupyter server authentication token")
    ] = None,
    document_provider: Annotated[
        str, Field(description="Which backend holds the notebook documents")
    ] = "jupyter",
) -> ToolAnswer:
    """Connect to a Jupyter server dynamically with URL and token.

    This tool allows you to connect to different Jupyter servers without needing to
    restart the MCP server or modify configuration files. Particularly useful when:
    - Working with multiple Jupyter servers with different ports/tokens
    - Jupyter server token changes dynamically
    - Need to switch between different Jupyter instances

    The server is checked first: the tool asks it for `/api/status` with the
    given token, and if it can't be reached, rejects the token or doesn't
    answer with a 200, the call fails and the previous connection stays in
    place. The `local` URL and non-Jupyter document providers are not checked.

    Example usage:
    - "Connect to http://localhost:8888 with token abc123"
    - "Connect to http://localhost:8889 without authentication"
    """
    return await safe_notebook_operation(
        lambda: ConnectJupyterTool().execute(
            mode=server_context.mode,
            jupyter_url=jupyter_url,
            jupyter_token=jupyter_token,
            document_provider=document_provider,
        )
    )


###############################################################################
# Prompt


@mcp.prompt()
async def jupyter_cite(
    prompt: Annotated[str, Field(description="User prompt for the cited cells")],
    cell_indices: Annotated[
        str,
        Field(
            description="Cell indices to cite (0-based),supporting flexible range format, e.g., '0,1,2', '0-2' or '0-2,4'"
        ),
    ],
    notebook_name: Annotated[
        str,
        Field(
            description="Name of the notebook to cite cells from, default (empty) to current activated notebook"
        ),
    ] = "",
):
    """
    Like @ or # in Coding IDE or CLI, cite specific cells from specified notebook and insert them into the prompt.
    """
    return await safe_notebook_operation(
        lambda: JupyterCitePrompt().execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            contents_manager=server_context.contents_manager,
            notebook_manager=notebook_manager,
            cell_indices=cell_indices,
            notebook_name=notebook_name,
            prompt=prompt,
        )
    )


###############################################################################
# Helper Functions for Extension.


async def _fetch_jupyter_mcp_tools(**kwargs):
    """Ask jupyter-mcp-tools for the JupyterLab commands, for the configured time at most.

    Without the configured timeout the library waits thirty seconds for a
    JupyterLab frontend, and a server with no frontend loaded has none to
    wait for. Defined at module level: the tool cache shares one in-flight
    fetch between concurrent callers of one function.
    """
    from jupyter_mcp_tools import get_tools

    return await get_tools(wait_timeout=get_config().jupyter_mcp_tools_timeout, **kwargs)


async def get_registered_tools():
    """
    Get list of all registered MCP tools with their metadata.

    This function is used by the Jupyter extension to dynamically expose
    the tool registry without hardcoding tool names and parameters.

    For JUPYTER_SERVER mode, it queries the jupyter-mcp-tools extension.
    For MCP_SERVER mode, it uses the local MCPServer registry.

    Returns:
        list: List of tool dictionaries with name, description, and inputSchema
    """
    # Last line of defence: whoever asks for the tool list gets a complete
    # one, whichever entry point started this process and whether or not it
    # remembered. Idempotent, so asking twice costs nothing.
    register_extension_tools()

    # `.mode`, not `._mode`: the property initializes the context on first
    # use, and `_mode` is still None on a server nothing else has touched yet.
    mode = ServerContext.get_instance().mode

    # For JUPYTER_SERVER mode, expose BOTH MCPServer tools AND jupyter-mcp-tools (when enabled)
    if mode == ServerMode.JUPYTER_SERVER:
        all_tools = []
        jupyter_tool_names = set()

        # Check if JupyterLab mode is enabled before loading jupyter-mcp-tools.
        # An empty allowlist enables no command, and jupyter-mcp-tools applies no filter
        # to an empty query, so asking would return every command.
        allowed_jupyter_mcp_tools = get_config().get_allowed_jupyter_mcp_tools()
        if server_context.is_jupyterlab_mode() and allowed_jupyter_mcp_tools:
            logger.info("JupyterLab mode enabled, loading selected jupyter-mcp-tools")

            # Get tools from jupyter-mcp-tools extension with caching
            try:
                from jupyter_mcp_server.tool_cache import get_tool_cache

                # Get the base_url and token from the extension context, which is the object
                # that carries the ServerApp (handlers.py reads it the same way).
                extension_context = get_server_context()
                if extension_context.serverapp is not None:
                    # Use the actual Jupyter server connection URL
                    base_url = extension_context.serverapp.connection_url
                    token = extension_context.serverapp.token
                    logger.info(f"Using Jupyter ServerApp connection URL: {base_url}")
                else:
                    # Fallback to configuration (for remote scenarios)
                    config = get_config()
                    base_url = config.code_sandbox_url if config.code_sandbox_url else "http://localhost:8888"
                    token = config.code_sandbox_token
                    logger.info(f"Using config code sandbox URL: {base_url}")

                logger.info(f"Querying jupyter-mcp-tools at {base_url}")

                # Define specific tools we want to load from jupyter-mcp-tools
                # (https://github.com/datalayer/jupyter-mcp-tools)
                # jupyter-mcp-tools exposes JupyterLab commands as MCP tools.
                # Only tools listed here will be available to MCP clients.
                # To add new tools, also update the list in handlers.py and
                # see docs/docs/reference/tools-jupyterlab/index.mdx for documentation.

                # Try querying with caching to avoid expensive repeated calls
                try:
                    search_query = ",".join(allowed_jupyter_mcp_tools)
                    logger.info(
                        f"Searching jupyter-mcp-tools with query: '{search_query}' (allowed_tools: {allowed_jupyter_mcp_tools})"
                    )

                    # Use cached get_tools to avoid expensive repeated calls
                    tool_cache = get_tool_cache()
                    tools_data = await tool_cache.get_tools(
                        base_url=base_url,
                        token=token,
                        query=search_query,
                        enabled_only=False,
                        fetch_func=_fetch_jupyter_mcp_tools,
                    )
                    logger.info(f"Query returned {len(tools_data)} tools (from cache or fresh)")

                    # Use the tools directly since query should return only what we want
                    for tool in tools_data:
                        logger.info(f"Found tool: {tool.get('id', '')}")

                except Exception as e:
                    logger.warning(f"Failed to load jupyter-mcp-tools: {e}")
                    tools_data = []

                logger.info(f"Successfully loaded {len(tools_data)} specific jupyter-mcp-tools")

                logger.info(f"Retrieved {len(tools_data)} tools from jupyter-mcp-tools extension")

                # Convert jupyter-mcp-tools format to MCP format
                for tool_data in tools_data:
                    tool_name = tool_data.get("id", "")
                    jupyter_tool_names.add(tool_name)

                    # Only include MCP protocol fields (exclude internal fields like commandId)
                    tool_dict = {
                        "name": tool_name,
                        "description": tool_data.get("caption", tool_data.get("label", "")),
                    }

                    # Convert parameters to inputSchema
                    # The parameters field contains the JSON Schema for the tool's arguments
                    params = tool_data.get("parameters", {})
                    if params and isinstance(params, dict) and params.get("properties"):
                        # Tool has parameters - use them as inputSchema
                        tool_dict["inputSchema"] = params
                        tool_dict["parameters"] = list(params["properties"].keys())
                        logger.debug(
                            f"Tool {tool_dict['name']} has parameters: {tool_dict['parameters']}"
                        )
                    else:
                        # Tool has no parameters - use empty schema
                        tool_dict["parameters"] = []
                        tool_dict["inputSchema"] = {
                            "type": "object",
                            "properties": {},
                            "description": tool_data.get("usage", ""),
                        }

                    all_tools.append(tool_dict)

                logger.info(
                    f"Converted {len(all_tools)} tool(s) from jupyter-mcp-tools with parameter schemas"
                )

            except Exception as e:
                logger.error(f"Error querying jupyter-mcp-tools extension: {e}", exc_info=True)
                # Continue to add MCPServer tools even if jupyter-mcp-tools fails
        else:
            logger.info(
                "Skipping jupyter-mcp-tools integration "
                f"(jupyterlab={server_context.is_jupyterlab_mode()}, "
                f"allowed={allowed_jupyter_mcp_tools})"
            )

        # Second, add MCPServer tools
        try:
            tools_list = await mcp.list_tools()
            logger.info(f"Retrieved {len(tools_list)} tools from MCPServer registry")

            for tool in tools_list:
                logger.info(f"Processing tool: {tool.name}, mode: {mode}")
                # Skip connect_to_jupyter tool when running as Jupyter extension
                # since it doesn't make sense to connect to a different server
                # when already running inside Jupyter
                if tool.name == "connect_to_jupyter":
                    logger.info("Skipping connect_to_jupyter tool in JUPYTER_SERVER mode")
                    continue

                # Add MCPServer tool
                tool_dict = {
                    "name": tool.name,
                    "description": tool.description,
                }

                # Extract parameter names from inputSchema
                if tool.input_schema:
                    input_schema = tool.input_schema
                    if "properties" in input_schema:
                        tool_dict["parameters"] = list(input_schema["properties"].keys())
                    else:
                        tool_dict["parameters"] = []

                    # Include full inputSchema for MCP protocol compatibility
                    tool_dict["inputSchema"] = input_schema
                else:
                    tool_dict["parameters"] = []

                all_tools.append(tool_dict)

            logger.info(
                f"Added {len(all_tools) - len(jupyter_tool_names)} MCPServer tool(s), total: {len(all_tools)}"
            )

        except Exception as e:
            logger.error(f"Error retrieving MCPServer tools: {e}", exc_info=True)

        return all_tools

    # For MCP_SERVER mode, use local MCPServer registry
    # Use MCPServer's list_tools method which returns Tool objects
    tools_list = await mcp.list_tools()

    tools = []
    for tool in tools_list:
        tool_dict = {
            "name": tool.name,
            "description": tool.description,
        }

        # Extract parameter names from inputSchema
        if tool.input_schema:
            input_schema = tool.input_schema
            if "properties" in input_schema:
                tool_dict["parameters"] = list(input_schema["properties"].keys())
            else:
                tool_dict["parameters"] = []

            # Include full inputSchema for MCP protocol compatibility
            tool_dict["inputSchema"] = input_schema
        else:
            tool_dict["parameters"] = []

        # Include full outputSchema for MCP protocol compatibility
        if tool.output_schema:
            tool_dict["outputSchema"] = tool.output_schema
        else:
            tool_dict["outputSchema"] = []

        tools.append(tool_dict)

    return tools


###############################################################################
# Extension registration.


#: The tools this server ships itself, by the name a client calls them.
#:
#: Read off the server once, here, because every one of them was put there by
#: a decorator at import time and this line runs after the last of them. What
#: it is for: :class:`~jupyter_mcp_server.core_tools.CoreToolsExtension` offers
#: these as contributions, so that an extension can narrow one by name and a
#: host serving toolsets can build a server that has them — neither of which
#: is possible for a tool that exists only as a registration on this module's
#: own server.
#:
#: Taken before any extension registers, so it names what is *ours*: an
#: extension's tools land on this same server later, and lifting those back
#: into contributions would offer each of them twice.
SCAFFOLD_TOOLS: tuple[str, ...] = tuple(mcp._tool_manager._tools)


def register_extension_tools() -> None:
    """Let installed extensions contribute their tools — after configuration.

    This used to run at module scope, which is earlier than it looks: the CLI
    imports this module in order to start the server, so extensions registered
    while the command line was still being parsed and before ``set_config``
    had been called. An extension asking "what am I pointed at?" was told
    "jupyter" however the server had been invoked, and the only way one could
    find out otherwise was to read ``sys.argv`` itself — which the
    Datalayer spaces extension had to do, and documented as a workaround
    waiting on exactly this change.

    Called after configuration by every entry point, and idempotent, so none
    of them has to know whether another got there first. Extensions are
    resolved through the ``reactor.mcp.extensions`` entry-point group and
    coordinated by the reactor plugin platform.

    What they declare goes into the registry here too, so a tool that consults
    a capability on the request path sees it. Collected only on a read of
    ``capabilities://``, it was absent until somebody happened to look.

    And **started**, which is what fires ``on_start``: this is where
    configuration has been read and the tools are on the server.
    """
    # Registering starts them, which is what fires `on_start`. Nothing
    # started the platform before, so it was a hook the documentation
    # described and no entry point ever reached; `stop()` is called on
    # shutdown, on `/api/stop`.
    extension_manager.register_tools(mcp, once=True)
    extension_manager.collect_capabilities(get_capabilities())
