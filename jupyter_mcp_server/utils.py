# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

import asyncio
import contextlib
import json
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast

from code_sandboxes import CodeSandboxClient
from jupyter_nbmodel_client import NotebookModel
from mcp.types import ImageContent

# The capability name is declared once, where the registry declares it: two
# spellings would drift, and the one that drifted would silently govern
# nothing.
from jupyter_mcp_server.capabilities import KERNEL_AUTO_RESTART
from jupyter_mcp_server.capabilities import enabled as capabilities_enabled
from jupyter_mcp_server.config import ALLOW_IMG_OUTPUT
from jupyter_mcp_server.hooks import HookEvent, HookRegistry

# Let the tool interrupt at its deadline before the backend stops waiting for
# the reply. This grace period does not extend the tool's execution budget.
KERNEL_TIMEOUT_GRACE_SECONDS = 5

#: MIME types that carry readable text, richest first. ``text/plain`` is the
#: universal fallback. ``text/html`` is intentionally absent: it is markup
#: rather than readable text, and results that emit both an ASCII ``text/plain``
#: table and a ``text/html`` table (a pandas ``DataFrame``, for instance) should
#: surface the plain table to a text consumer.
RICH_TEXT_MIMETYPES = ("text/markdown", "text/latex", "application/json", "text/plain")


def _coerce_bundle_text(value: Any) -> str:
    """Coerce a MIME bundle text value to ``str``.

    nbformat allows a multi-line text representation to be stored either as a
    single string or as a list of strings (one per line, newlines included);
    join the list form so the caller always gets a single string.
    """
    if isinstance(value, list):
        return "".join(str(part) for part in value)
    return str(value)


def get_mimebundle_text(bundle: dict[str, Any] | None, default: str | None = None) -> str | None:
    """Pick the richest readable text representation from a MIME bundle.

    A cell output MIME bundle (the ``data`` dictionary of an ``execute_result``
    or ``display_data`` output) may carry several representations of one value.
    For ``IPython.display`` objects the ``text/plain`` key is only the bare
    object repr while the readable content lives in a richer key. This returns
    the richest readable text so a text consumer never sees the repr
    placeholder when real text is present.

    The preference order is ``text/markdown``, ``text/latex``,
    ``application/json``, then ``text/plain`` (see :data:`RICH_TEXT_MIMETYPES`);
    ``application/json`` is pretty-printed when it is not already a string.
    ``text/html`` is deliberately not consulted.
    """
    if not bundle:
        return default

    for mimetype in RICH_TEXT_MIMETYPES:
        if mimetype not in bundle:
            continue
        value = bundle[mimetype]
        if mimetype == "application/json" and not isinstance(value, str):
            try:
                return json.dumps(value, indent=2, ensure_ascii=False)
            except (TypeError, ValueError):
                return _coerce_bundle_text(value)
        return _coerce_bundle_text(value)

    return default


def get_current_notebook_context(notebook_manager=None):
    """
    Get the current notebook path and kernel ID for JUPYTER_SERVER mode.

    Args:
        notebook_manager: NotebookManager instance (optional)

    Returns:
        Tuple of (notebook_path, kernel_id)
        Falls back to config values if notebook_manager not provided
    """
    from .config import get_config

    notebook_path = None
    kernel_id = None

    if notebook_manager:
        # Try to get current notebook info from manager
        notebook_path = notebook_manager.get_current_notebook_path()
        current_notebook = notebook_manager.get_current_notebook() or "default"
        kernel_id = notebook_manager.get_code_sandbox_id(current_notebook)

    # Fallback to config if not found in manager
    if not notebook_path or not kernel_id:
        config = get_config()
        if not notebook_path:
            notebook_path = config.document_id
        if not kernel_id:
            kernel_id = config.code_sandbox_id

    return notebook_path, kernel_id


def resolve_notebook_path(notebook_manager=None, notebook_name: str | None = None):
    """
    Resolve a notebook's file path and kernel ID for JUPYTER_SERVER mode, optionally
    targeting an explicit notebook instead of the currently activated one.

    Args:
        notebook_manager: NotebookManager instance (optional)
        notebook_name: Explicit notebook identifier to target. When None, falls back
            to the currently activated notebook (get_current_notebook_context).

    Returns:
        Tuple of (notebook_path, kernel_id)

    Raises:
        ValueError: When notebook_name is given but is not a connected notebook.
    """
    if notebook_name is None:
        return get_current_notebook_context(notebook_manager)

    if notebook_manager is None or notebook_name not in notebook_manager:
        raise ValueError(f"Notebook '{notebook_name}' is not connected.")

    return notebook_manager.get_notebook_path(notebook_name), notebook_manager.get_code_sandbox_id(
        notebook_name
    )


def resolve_notebook_connection(notebook_manager, notebook_name: str | None = None):
    """
    Resolve a NotebookConnection context manager for MCP_SERVER mode, optionally
    targeting an explicit notebook instead of the currently activated one.

    Args:
        notebook_manager: NotebookManager instance
        notebook_name: Explicit notebook identifier to target. When None, falls back
            to the currently activated notebook (get_current_connection).

    Returns:
        NotebookConnection context manager

    Raises:
        ValueError: When notebook_name is given but is not a connected notebook.
    """
    if notebook_name is None:
        return notebook_manager.get_current_connection()

    if notebook_name not in notebook_manager:
        raise ValueError(f"Notebook '{notebook_name}' is not connected.")

    return notebook_manager.get_notebook_connection(notebook_name)


def _normalize_local_url(url: str) -> str:
    """Normalize trailing slashes and loopback host aliases for local server matching."""
    cleaned = url.strip().rstrip("/")
    return cleaned.replace("://127.0.0.1:", "://localhost:")


def discover_local_jupyter_server(
    target_url: str | None = None,
) -> tuple[str | None, str | None]:
    """Discover a running local Jupyter Server URL and token via ``jupyter_server``.

    Uses :func:`jupyter_server.serverapp.list_running_servers` (the same
    runtime inspection behind ``jupyter server list``). When ``target_url`` is
    given, only a running server matching that URL is returned; otherwise the
    first running local server is returned.
    """
    try:
        from jupyter_server.serverapp import list_running_servers

        servers = list(list_running_servers())
    except Exception:
        return None, None

    norm_target = _normalize_local_url(target_url) if target_url else None
    for info in servers:
        if not isinstance(info, dict):
            continue
        raw_url = (info.get("url") or "").strip().rstrip("/")
        if not raw_url:
            continue
        if norm_target and _normalize_local_url(raw_url) != norm_target:
            continue
        token = info.get("token")
        return raw_url, (str(token) if token else None)

    return None, None


def resolve_url_and_token_variables(
    jupyter_url,
    jupyter_token,
    document_url,
    document_token,
    code_sandbox_url,
    code_sandbox_token,
    autodiscover: bool = False,
) -> tuple[str | None, str | None, str, str | None]:
    """Resolve merged URL/token settings with per-field precedence.

    ``resolved_document_url`` may be ``None`` when neither ``document_url``
    nor ``jupyter_url`` is given; callers (and JupyterMCPConfig) fall back to
    the code sandbox URL in that case rather than hardcoding localhost.

    When ``autodiscover`` is ``True`` and the URL or token was not explicitly
    provided, inspects locally running Jupyter servers (equivalent to
    ``jupyter server list``) to fill in the missing URL and/or token.
    """

    if document_url is not None:
        resolved_document_url = document_url
    elif jupyter_url is not None:
        resolved_document_url = jupyter_url
    else:
        resolved_document_url = None

    if code_sandbox_url is not None:
        resolved_code_sandbox_url = code_sandbox_url
    elif jupyter_url is not None:
        resolved_code_sandbox_url = jupyter_url
    else:
        resolved_code_sandbox_url = "http://localhost:8888"

    resolved_document_token = document_token or jupyter_token
    resolved_code_sandbox_token = code_sandbox_token or jupyter_token

    if autodiscover and (
        (code_sandbox_url is None and jupyter_url is None)
        or resolved_code_sandbox_token is None
    ):
        explicit_url = code_sandbox_url or jupyter_url
        disc_url, disc_token = discover_local_jupyter_server(target_url=explicit_url)
        if disc_url and explicit_url is None:
            resolved_code_sandbox_url = disc_url
        if disc_token:
            if resolved_code_sandbox_token is None:
                resolved_code_sandbox_token = disc_token
            if resolved_document_token is None and document_url is None:
                resolved_document_token = disc_token

    return (
        resolved_document_url,
        resolved_document_token,
        resolved_code_sandbox_url,
        resolved_code_sandbox_token,
    )


def mcp_auth_headers(mcp_token: str | None) -> dict[str, str]:
    """Build optional bearer auth header for MCP management endpoints."""
    if not mcp_token:
        return {}
    return {"Authorization": f"Bearer {mcp_token}"}


_TRUE_VALUES = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSE_VALUES = frozenset({"0", "false", "f", "no", "n", "off"})


def _env_flag(name: str) -> bool | None:
    """A three-state environment flag: on, off, or not set.

    Three rather than two because "not set" is a real answer here — it means
    *use the default for this way of running* — and collapsing it into
    `False` would make an unset variable indistinguishable from one somebody
    set to `false` on purpose.
    """
    import os

    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return None
    return raw in ("1", "true", "yes", "on")


def parse_bool_option(value, option_name: str) -> bool:
    """Parse a CLI boolean option that accepts explicit True/False values."""
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"{option_name} expects a boolean value (true/false), got {value!r}.")


def do_start(
    transport: str,
    start_new_code_sandbox: bool,
    code_sandbox_url: str,
    code_sandbox_id: str,
    code_sandbox_token: str,
    document_url: str | None,
    document_id: str,
    document_token: str,
    port: int,
    document_provider: str,
    jupyterlab: bool,
    open_notebook_in_ui: bool,
    allowed_jupyter_mcp_tools: str,
    otel_file: str = "",
    mcp_token: str = None,
    insecure_mcp_noauth: bool = False,
    host: str = "127.0.0.1",
    reconnect_interval: int = 0,
    execution_timeout: int = 120,
    max_execution_timeout: int = 3600,
    sandbox_variant: str = "jupyter-server",
    code_sandbox_proxy_token: str | None = None,
    code_sandbox_channels_url: str | None = None,
    sandbox_environment: str | None = None,
    sandbox_gpu: str | None = None,
    code_sandbox_password: str | None = None,
    document_password: str | None = None,
):
    """Shared startup routine used by Typer CLI surfaces."""

    import asyncio

    import uvicorn

    from jupyter_mcp_server.config import set_config
    from jupyter_mcp_server.identity import TOKEN_VERIFIER_CLASS_ENV
    from jupyter_mcp_server.log import logger
    from jupyter_mcp_server.server import (
        __auto_enroll_document,
        __start_code_sandbox,
        mcp,
        register_extension_tools,
    )
    from jupyter_mcp_server.server_context import ServerContext

    has_custom_verifier = bool((os.environ.get(TOKEN_VERIFIER_CLASS_ENV) or "").strip())
    if (
        transport == "streamable-http"
        and not mcp_token
        and not insecure_mcp_noauth
        and not has_custom_verifier
    ):
        raise ValueError(
            "streamable-http transport requires MCP client authentication. "
            "Set --mcp-token / MCP_TOKEN, name a verifier in "
            f"{TOKEN_VERIFIER_CLASS_ENV}, or pass --insecure-mcp-noauth to "
            "explicitly allow unauthenticated access."
        )

    logger.info(
        f"Start command received - code_sandbox_url: {code_sandbox_url!r}, "
        f"document_url: {document_url!r}, document_provider: {document_provider}, "
        f"transport: {transport}"
    )

    config = set_config(
        transport=transport,
        document_provider=document_provider,
        code_sandbox_url=code_sandbox_url,
        start_new_code_sandbox=start_new_code_sandbox,
        code_sandbox_id=code_sandbox_id,
        code_sandbox_token=code_sandbox_token,
        code_sandbox_password=code_sandbox_password,
        document_url=document_url,
        document_id=document_id,
        document_token=document_token,
        document_password=document_password,
        port=port,
        jupyterlab=jupyterlab,
        open_notebook_in_ui=open_notebook_in_ui,
        allowed_jupyter_mcp_tools=allowed_jupyter_mcp_tools,
        reconnect_interval=reconnect_interval,
        execution_timeout=execution_timeout,
        max_execution_timeout=max_execution_timeout,
        sandbox_variant=sandbox_variant,
        code_sandbox_proxy_token=code_sandbox_proxy_token,
        code_sandbox_channels_url=code_sandbox_channels_url,
        sandbox_environment=sandbox_environment,
        sandbox_gpu=sandbox_gpu,
    )

    ServerContext.reset()

    # After `set_config`, deliberately. An extension asked at import time what
    # this server is pointed at was told "jupyter" however it had been
    # invoked, because the command line had not been read yet — which is why
    # the Datalayer spaces extension had to go and read `sys.argv` for itself.
    register_extension_tools()

    try:
        from jupyter_mcp_server.jupyter_extension.context import get_server_context

        extension_context = get_server_context()
        extension_context.update(
            context_type="MCP_SERVER",
            serverapp=None,
            document_url=config.document_url,
            code_sandbox_url=config.code_sandbox_url,
            jupyterlab=config.jupyterlab,
        )
        logger.info(f"Updated jupyter_extension ServerContext with jupyterlab={config.jupyterlab}")
    except Exception as e:
        logger.warning(f"Failed to update jupyter_extension ServerContext: {e}")

    if config.document_id:
        try:
            asyncio.run(__auto_enroll_document())
        except Exception as e:
            logger.error(f"Failed to auto-enroll document '{config.document_id}': {e}")
            if config.start_new_code_sandbox or config.code_sandbox_id:
                try:
                    __start_code_sandbox()
                except Exception as e2:
                    logger.error(f"Failed to start kernel on startup: {e2}")
    elif config.start_new_code_sandbox or config.code_sandbox_id:
        try:
            __start_code_sandbox()
        except Exception as e:
            logger.error(f"Failed to start kernel on startup: {e}")

    from jupyter_mcp_server.otel_hook import maybe_register_otel

    maybe_register_otel(otel_file or None)

    # Where this deployment sends its record of who asked for what. Nothing
    # is registered unless JUPYTER_MCP_AUDIT_SINK_CLASS names something; a
    # name that cannot be loaded stops the server rather than running without
    # the auditing somebody deliberately configured.
    from jupyter_mcp_server.audit import register_audit_sink

    register_audit_sink()

    if transport == "streamable-http":
        # A deployment can supply its own verifier — an OAuth resource server,
        # a platform identity — by naming it in
        # JUPYTER_MCP_TOKEN_VERIFIER_CLASS. Falling back to the shared secret
        # of --mcp-token when it does not.
        from jupyter_mcp_server.identity import resolve_token_verifier

        token_verifier = resolve_token_verifier(mcp_token)
        if token_verifier is not None:
            mcp._token_verifier = token_verifier
        elif insecure_mcp_noauth:
            logger.warning(
                "MCP endpoint authentication DISABLED (--insecure-mcp-noauth). "
                "Any client can connect without credentials. Not recommended for production."
            )
        else:
            assert False, "early validation should have caught missing MCP auth config"

    logger.info(f"Starting Jupyter MCP Server with transport: {transport}")

    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "streamable-http":
        # Stateless unless the deployment says otherwise.
        #
        # Stateless is right for a server many people reach: each request runs
        # in its own context, so `IdentityMiddleware` sees the caller of
        # *that* request rather than whoever opened the session. The cost is
        # that no `Mcp-Session-Id` is issued, because there is no session to
        # name — and a Streamable HTTP client that expects one gets nothing.
        #
        # It is the wrong default for a worker the Datalayer gateway starts,
        # where there is one process per user: every request on it is the same
        # caller by construction, so the reason for statelessness does not
        # apply. `JUPYTER_MCP_STATEFUL=true` turns sessions on for that case.
        stateless = _env_flag("JUPYTER_MCP_STATEFUL") is not True
        logger.info(
            "Streamable HTTP transport is %s: %s",
            "stateless" if stateless else "stateful",
            "no Mcp-Session-Id is issued"
            if stateless
            else "each client is given an Mcp-Session-Id",
        )
        uvicorn.run(
            mcp.streamable_http_app(stateless_http=stateless),
            host=host,
            port=port,
        )
    else:
        raise Exception("Transport should be `stdio` or `streamable-http`.")


def extract_output(output: dict | Any) -> str | ImageContent:
    """
    Extracts readable output from a Jupyter cell output dictionary.
    Handles both traditional and CRDT-based Jupyter formats.

    Args:
        output: The output from a Jupyter cell (dict or CRDT object).

    Returns:
        str: A string representation of the output.
    """
    # Handle pycrdt._text.Text objects
    if hasattr(output, "source"):
        return str(output.source)

    # Handle CRDT YText objects
    if hasattr(output, "__str__") and "Text" in str(type(output)):
        text_content = str(output)
        return strip_ansi_codes(text_content)

    # Handle lists (common in error tracebacks)
    if isinstance(output, list):
        return "\n".join(extract_output(item) for item in output)

    # Handle traditional dictionary format
    if not isinstance(output, dict):
        return strip_ansi_codes(str(output))

    output_type = output.get("output_type")

    if output_type == "stream":
        text = output.get("text", "")
        if isinstance(text, list):
            text = "".join(text)
        elif hasattr(text, "source"):
            text = str(text.source)
        return strip_ansi_codes(str(text))

    elif output_type in ["display_data", "execute_result"]:
        data = output.get("data", {})

        if "image/png" in data:
            if ALLOW_IMG_OUTPUT:
                try:
                    return ImageContent(type="image", data=data["image/png"], mime_type="image/png")
                except Exception:
                    # Fallback to text placeholder on error
                    return "[Image Output (PNG) - Error processing image]"
            else:
                return "[Image Output (PNG) - Image display disabled]"

        # Pick the richest readable text from the bundle. For IPython.display.*
        # objects the kernel emits a bundle whose text/plain is only the bare
        # object repr (e.g. "<IPython.core.display.Markdown object>") while the
        # real content lives in a richer key; get_mimebundle_text prefers
        # text/markdown, text/latex, application/json (pretty-printed) over an
        # object-repr text/plain, and falls back to text/plain otherwise. It
        # lives in the shared kernel helper layer so every consumer shares
        # the same selection. Unwrap CRDT YText values to their source first,
        # matching how the other branches here read bundle values.
        text_bundle = {
            mime: str(value.source) if hasattr(value, "source") else value
            for mime, value in data.items()
        }
        rich_text = get_mimebundle_text(text_bundle)
        if rich_text is not None:
            return strip_ansi_codes(rich_text)

        if "text/html" in data:
            return "[HTML Output]"
        else:
            return f"[{output_type} Data: keys={list(data.keys())}]"

    elif output_type == "error":
        traceback = output.get("traceback", [])
        if isinstance(traceback, list):
            clean_traceback = []
            for line in traceback:
                if hasattr(line, "source"):
                    line = str(line.source)
                clean_traceback.append(strip_ansi_codes(str(line)))
            rendered = "\n".join(clean_traceback)
        else:
            if hasattr(traceback, "source"):
                traceback = str(traceback.source)
            rendered = strip_ansi_codes(str(traceback))
        if rendered.strip():
            return rendered
        # An error with no traceback still carries a name and a message, and
        # safe_extract_outputs drops an empty rendering, so returning "" makes
        # the cell read back as though it had never failed.
        parts = []
        for field in ("ename", "evalue"):
            value = output.get(field)
            if hasattr(value, "source"):
                value = value.source
            value = strip_ansi_codes(str(value or "")).strip()
            if value:
                parts.append(value)
        return ": ".join(parts) or "[Error output with no details]"

    else:
        return f"[Unknown output type: {output_type}]"


# Every escape a kernel can write, not only the CSI sequences: an OSC string
# carries a hyperlink or a window title, DCS and friends carry device control,
# and the two character forms move the cursor or select a charset.
_ANSI_ESCAPE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"              # CSI, e.g. colour or cursor movement
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC, terminated by BEL or ST
    r"|[P^_X][^\x1b]*\x1b\\"           # DCS, PM, APC and SOS strings
    r"|[ -/]*[0-~]"                    # two character and charset sequences
    r")"
)


def strip_ansi_codes(text: str) -> str:
    """Remove ANSI escape sequences from text."""
    return _ANSI_ESCAPE.sub("", text)


def clean_notebook_outputs(notebook):
    """Remove transient fields from all cell outputs.

    The 'transient' field is part of the Jupyter kernel messaging protocol
    but is NOT part of the nbformat schema. This causes validation errors.

    Args:
        notebook: nbformat notebook object to clean (modified in place)
    """
    for cell in notebook.cells:
        if cell.cell_type == "code" and hasattr(cell, "outputs"):
            for output in cell.outputs:
                if isinstance(output, dict) and "transient" in output:
                    del output["transient"]


def safe_extract_outputs(outputs: Any) -> list[str | ImageContent]:
    """
    Safely extract all outputs from a cell, handling CRDT structures.

    Args:
        outputs: Cell outputs (could be CRDT YArray or traditional list)

    Returns:
        list[Union[str, ImageContent]]: List of outputs (strings or image content)
    """
    if not outputs:
        return []

    result = []

    # Handle CRDT YArray or list of outputs
    if hasattr(outputs, "__iter__") and not isinstance(outputs, (str, dict)):
        try:
            for output in outputs:
                extracted = extract_output(output)
                if extracted:
                    result.append(extracted)
        except Exception as e:
            result.append(f"[Error extracting output: {e!s}]")
    else:
        # Handle single output
        extracted = extract_output(outputs)
        if extracted:
            result.append(extracted)

    return result


def normalize_cell_source(source: Any) -> list[str]:
    """
    Normalize cell source to a list of strings (lines).

    In Jupyter notebooks, source can be either:
    - A string (single or multi-line with \n)
    - A list of strings (each element is a line)
    - CRDT text objects

    Args:
        source: The source from a Jupyter cell

    Returns:
        list[str]: List of source lines
    """
    if not source:
        return []

    # Handle CRDT text objects
    if hasattr(source, "source"):
        source = str(source.source)
    elif hasattr(source, "__str__") and "Text" in str(type(source)):
        source = str(source)

    # If it's already a list, return as is
    if isinstance(source, list):
        return [str(line) for line in source]

    if not isinstance(source, str):
        source = str(source)

    # Split on "\n" and nothing else. str.splitlines also breaks on \v, \f,
    # \x1c-\x1e, \x85, \u2028 and \u2029, none of which ends a line in a
    # notebook, so a cell holding one came back with a line break in it.
    lines = source.split("\n")
    # A trailing "\n" ends the last line, it does not start a new one.
    if lines[-1] == "":
        lines.pop()
    return [line + "\n" for line in lines[:-1]] + lines[-1:]


def format_TSV(headers: list[str], rows: list[list[str]]) -> str:
    """
    Format data as TSV (Tab-Separated Values)

    Args:
        headers: The list of headers
        rows: The list of data rows, each row is a list of strings

    Returns:
        The formatted TSV string
    """
    if not headers or not rows:
        return "No data to display"

    result = []

    header_row = "\t".join(headers)
    result.append(header_row)

    for row in rows:
        data_row = "\t".join(str(cell) for cell in row)
        result.append(data_row)

    return "\n".join(result)


###############################################################################
# Code sandbox and notebook operation helpers
###############################################################################


def create_code_sandbox(
    config,
    logger,
    path: str | None = None,
    code_sandbox_id: str | None = None,
    ignore_active: bool = False,
) -> CodeSandboxClient:
    """Create a new code sandbox using current configuration.

    Creation is resolved in this order:

     1. An installed extension (for example ``jupyter_mcp_sandboxes``) may take
         over creation for a non-'jupyter-server' sandbox variant.
     2. Otherwise the sandbox is created through the ``code_sandboxes`` package
         using the ``jupyter-server`` variant — a Jupyter kernel behind a
         variant-neutral ``CodeSandboxClient``.

    This routes all execution through ``code_sandboxes`` instead of calling a
    legacy direct kernel client package.

    ``path`` is the root-relative path of the notebook the sandbox belongs to.
    Jupyter Server derives the kernel's working directory from it, so relative
    file access inside a notebook resolves against the notebook's own directory.

    ``code_sandbox_id`` attaches to that existing backend (a Jupyter kernel, or a
    sandbox for another variant) instead of starting one. It overrides the
    configured ``code_sandbox_id`` so extensions see it too.

    ``ignore_active`` asks extensions for a fresh backend even when ``use_sandbox``
    has selected one, which is how ``kernel_id=NEW`` stays isolated. New
    Jupyter-backed kernels are registered as notebook sessions so JupyterLab can
    find the same kernel instead of starting a second one (#478).
    """
    from jupyter_mcp_server.extensions import get_extension_manager
    from jupyter_mcp_server.sandbox_client import create_jupyter_sandbox_client

    existing_kernel_id = code_sandbox_id or config.code_sandbox_id
    if code_sandbox_id:
        config = config.model_copy(update={"code_sandbox_id": code_sandbox_id})

    extension_manager = get_extension_manager()
    if ignore_active:
        make_new = getattr(extension_manager, "create_new_code_sandbox", None)
        extension_code_sandbox = (
            make_new(config, logger) if callable(make_new) else None
        )
    else:
        extension_code_sandbox = extension_manager.create_code_sandbox(config, logger)
    if extension_code_sandbox is not None:
        return extension_code_sandbox

    if ignore_active and not code_sandbox_id:
        # `kernel_id=NEW` must not attach to the kernel CODE_SANDBOX_ID names
        # either: that is the shared kernel the caller asked to get away from.
        existing_kernel_id = None
        config = config.model_copy(update={"code_sandbox_id": None})

    from jupyter_mcp_server.server_context import ServerContext

    context = ServerContext.get_instance()

    # Password auth carries credentials as cookie/XSRF headers; drop the token
    # when they are present so it cannot override them.
    auth_headers = context.code_sandbox_auth_headers

    try:
        code_sandbox = create_jupyter_sandbox_client(
            server_url=config.code_sandbox_url,
            token=None if auth_headers else config.code_sandbox_token,
            kernel_id=config.code_sandbox_id,
            path=path,
            timeout=getattr(config, "execution_timeout", None),
            reconnect_interval=getattr(config, "reconnect_interval", 0) or 0,
            headers=auth_headers or None,
            logger=logger,
        )
        if not existing_kernel_id and path:
            server_client = getattr(context, "sandbox_server_client", None)
            sessions = getattr(server_client, "sessions", None)
            create_session = getattr(sessions, "create_session", None)
            if create_session is not None:
                try:
                    session = create_session(
                        path=path,
                        kernel={"id": code_sandbox.id},
                        session_type="notebook",
                        name=path,
                    )
                    logger.info(
                        "Created Jupyter session '%s' for notebook '%s' with kernel '%s'",
                        getattr(session, "id", None),
                        path,
                        code_sandbox.id,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to create Jupyter session for notebook '%s': %s",
                        path,
                        e,
                    )
        logger.info("Code sandbox created and started successfully")
        return cast(CodeSandboxClient, code_sandbox)
    except Exception as e:
        logger.error(f"Failed to create code sandbox: {e}")
        raise


def start_code_sandbox(notebook_manager, config, logger):
    """Start the default notebook's code sandbox with error handling."""
    try:
        # Remove existing default notebook if any
        if "default" in notebook_manager:
            notebook_manager.remove_notebook("default")

        code_sandbox = create_code_sandbox(config, logger)
        notebook_manager.add_notebook("default", code_sandbox)
        logger.info("Default notebook code sandbox started successfully")
    except Exception as e:
        logger.error(f"Failed to start code sandbox: {e}")
        raise


def code_sandbox_is_alive(code_sandbox: Any) -> bool:
    """Whether `code_sandbox` can still run code.

    `CodeSandboxClient.is_alive()` returns `is_started`, a flag set when this
    process called `start()`, so it stays True after the kernel goes away on the
    server side. For a Jupyter-backed sandbox the server's kernel list is the
    authority, the same check `use_notebook` and `execute_code` already make
    before they accept a caller-supplied kernel id.
    """
    if not hasattr(code_sandbox, "is_alive") or not code_sandbox.is_alive():
        return False
    if getattr(code_sandbox, "variant", None) != "jupyter-server":
        return True

    from jupyter_mcp_server.server_context import ServerContext

    kernel_id = getattr(code_sandbox, "id", None)
    sandbox_server_client = ServerContext.get_instance().sandbox_server_client
    if not kernel_id or sandbox_server_client is None:
        return True
    try:
        kernels = sandbox_server_client.kernels.list_kernels()
    except Exception:
        # A failed lookup says nothing about the kernel, so keep the sandbox
        # rather than discarding a working one on a transient error.
        return True
    return any(kernel.id == kernel_id for kernel in kernels)


class KernelGoneError(RuntimeError):
    """The kernel this notebook was using is gone, and nothing replaced it.

    Raised instead of quietly starting another, unless the
    ``kernel.auto-restart`` capability is on. A replacement kernel is empty:
    every variable, import and definition of the session has gone with the
    old one. Doing that without saying so leaves the caller — a person or an
    agent — believing in a session that no longer exists, and the next
    execution behaves as if there had never been one (#398).
    """


def ensure_code_sandbox_alive(
    notebook_manager,
    current_notebook,
    create_code_sandbox_fn: Callable[[], CodeSandboxClient],
    *,
    allow_restart: bool | None = None,
) -> CodeSandboxClient:
    """Ensure the notebook's code sandbox is running, restarting it if allowed.

    Attaching a sandbox for the first time is never a restart and always
    happens: there was no state to lose. Replacing one that has *died* is the
    surprising case, and it is what ``kernel.auto-restart`` governs.

    Args:
        allow_restart: Overrides the capability, for a caller that has
            already decided — ``restart_notebook`` is a caller asking for
            exactly this, and must not be refused by a switch about doing it
            behind somebody's back.
    """
    if allow_restart is None:
        allow_restart = capabilities_enabled(KERNEL_AUTO_RESTART)
    if not allow_restart:
        existing = notebook_manager.get_code_sandbox(current_notebook)
        if existing is not None and not code_sandbox_is_alive(existing):
            raise KernelGoneError(
                f"The kernel of {current_notebook!r} is gone, and its session — every "
                "variable, import and definition — went with it. Call restart_notebook "
                "to start a fresh one, or enable the 'kernel.auto-restart' capability "
                "to have replacements started automatically."
            )
    return cast(
        CodeSandboxClient,
        notebook_manager.ensure_code_sandbox_alive(
            current_notebook, create_code_sandbox_fn, is_alive_fn=code_sandbox_is_alive
        ),
    )


def cell_execution_client(code_sandbox):
    """The client a notebook cell executes on, so its outputs stream.

    The notebook model writes each output into the shared document from the
    ``output_hook`` it hands to ``execute_interactive``. A
    ``CodeSandboxClient`` is variant-neutral: its ``execute_interactive`` runs
    the code to the end and only then replays the outputs to that hook, so
    nothing reaches the notebook — or anyone reading it — until the cell
    finishes. A cell run from JupyterLab shows each output as it comes.

    A sandbox backed by a Jupyter kernel exposes the kernel client it executes
    on as ``sandbox.kernel_client``, documented for exactly this. Its
    ``execute_interactive`` calls the hook on every IOPub message, so the
    notebook fills in live, as it did before cells went through the wrapper.
    Any other sandbox has no such client and keeps the wrapper.

    Interrupt through the client returned here, not the wrapper: the
    sandbox's own ``interrupt()`` acts only while its ``run_code`` is running,
    and a cell executed on the kernel client is not. Keep tracking the
    execution on the wrapper (``track_pending_execution``), which is what
    ``is_code_sandbox_busy`` reads.
    """
    if isinstance(code_sandbox, CodeSandboxClient):
        kernel_client = getattr(code_sandbox.sandbox, "kernel_client", None)
        if callable(getattr(kernel_client, "execute_interactive", None)) and callable(
            getattr(kernel_client, "interrupt", None)
        ):
            return kernel_client
    return code_sandbox


def track_pending_execution(code_sandbox, task):
    """Remember a background execute_cell task on the code sandbox so
    is_code_sandbox_busy can see it, and forget it once the task actually finishes.

    asyncio.Task.cancel() on a task wrapping asyncio.to_thread() cannot stop the
    underlying OS thread: the thread keeps running notebook.execute_cell() (and
    mutating the shared notebook/sandbox state) until it returns on its own,
    regardless of the cancellation request. Recording the task here lets a
    later call see that a previous execution is still in flight instead of
    assuming the sandbox is free the moment a timeout is raised.
    """
    code_sandbox._mcp_pending_execution = task

    def _clear(finished_task, code_sandbox=code_sandbox):
        if getattr(code_sandbox, "_mcp_pending_execution", None) is finished_task:
            code_sandbox._mcp_pending_execution = None

    task.add_done_callback(_clear)


# After a timeout + interrupt, the background to_thread work can still mutate
# notebook outputs for a short window. Wait briefly before snapshotting so the
# tool response matches what lands in the notebook (issue #298).
TIMEOUT_OUTPUT_SETTLE_SECONDS = 1.0


async def settle_timed_out_execution(
    execution_task,
    settle_seconds: float = TIMEOUT_OUTPUT_SETTLE_SECONDS,
):
    """Briefly await a still-running background execution before reading outputs.

    Callers should interrupt the kernel first and must not cancel the asyncio
    Task beforehand: cancelling a Task wrapping ``asyncio.to_thread`` marks the
    Task done without stopping the OS thread, which clears
    ``track_pending_execution`` and makes this settle a no-op.

    Uses ``asyncio.shield`` so a settle timeout does not cancel the underlying
    Task either (``wait_for`` would otherwise cancel it and clear the busy flag).
    """
    if execution_task is None or execution_task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(execution_task), timeout=settle_seconds)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pass
    except Exception:
        pass


def ensure_execution_completed(reply) -> None:
    """Raise unless ``reply`` is the reply of a cell the kernel actually ran.

    A reply without an ``execution_count`` means the kernel never ran the
    code: no reply arrived, or the request was aborted (e.g. queued behind an
    error or an interrupt). Reporting that as completed would hide it.
    """
    if not reply:
        raise RuntimeError("Execution did not complete: no reply from the kernel")
    if reply.get("execution_count") is None:
        status = reply.get("status") or "unknown"
        raise RuntimeError(
            f"Execution did not complete: the kernel reply (status: {status}) "
            "has no execution_count"
        )


async def emit_execution_progress(
    progress_callback,
    *,
    elapsed: float,
    timeout_seconds: float,
    output_count: int = 0,
    message: str | None = None,
):
    """Invoke an optional progress callback; never let callback errors abort execution."""
    if progress_callback is None:
        return
    try:
        await progress_callback(
            elapsed=elapsed,
            timeout_seconds=timeout_seconds,
            output_count=output_count,
            message=message,
        )
    except Exception as e:
        from jupyter_mcp_server.log import logger

        logger.debug(f"Execution progress callback failed: {e}")


async def execute_cell_with_forced_sync(
    notebook,
    cell_index,
    kernel,
    timeout_seconds=300,
    progress_callback=None,
    progress_interval: int = 5,
):
    """Execute cell with forced real-time synchronization."""
    from jupyter_mcp_server.log import logger

    # High-res monotonic clock: see execute_cell_tool streaming monitor.
    start_time = time.perf_counter()

    # Start execution on the client that streams outputs into the notebook as
    # they come (see cell_execution_client). Its output-hook messages and
    # reply envelopes are Jupyter-shaped, so the notebook model consumes them
    # as-is. Interrupts go to the same client; tracking stays on the sandbox.
    runner = cell_execution_client(kernel)
    execution_future = asyncio.create_task(
        asyncio.to_thread(
            notebook.execute_cell,
            cell_index,
            runner,
            timeout=timeout_seconds + KERNEL_TIMEOUT_GRACE_SECONDS,
        )
    )
    track_pending_execution(kernel, execution_future)

    last_output_count = 0
    last_progress_emit = 0.0

    # How to stop the cell, as opposed to stopping the wait for it. Cancelling
    # the task cancels this loop; the kernel would keep running the cell, keep
    # holding the sandbox and keep costing money while the task said
    # `cancelled`. Registered here because this is the frame that holds the
    # kernel — a no-op for a synchronous call, which has no task.
    if hasattr(runner, "interrupt"):
        try:
            from jupyter_mcp_server.tasks import register_interrupt

            await register_interrupt(runner.interrupt)
        except Exception as error:  # noqa: BLE001 - never in the way of the cell
            logger.debug("The interrupt could not be registered: %s", error)

    while not execution_future.done():
        elapsed = time.perf_counter() - start_time

        if elapsed >= timeout_seconds:
            try:
                if hasattr(runner, "interrupt"):
                    runner.interrupt()
            except Exception:
                pass
            # Do not cancel the asyncio Task: cancel completes the wrapper
            # without stopping the OS thread, which clears
            # track_pending_execution early and skips real notebook settles.
            # Interrupt the kernel, briefly wait for the thread, then raise.
            await settle_timed_out_execution(execution_future)
            raise asyncio.TimeoutError(f"Cell execution timed out after {timeout_seconds} seconds")

        # Check for new outputs and try to trigger sync
        try:
            ydoc = notebook._doc
            current_outputs = ydoc._ycells[cell_index].get("outputs", [])

            if len(current_outputs) > last_output_count:
                last_output_count = len(current_outputs)
                logger.info(
                    f"Cell {cell_index} progress: {len(current_outputs)} outputs after {elapsed:.1f}s"
                )
                # Into the task, where a reader can see them. A cell cancelled
                # at minute nine of ten has no result and may have printed
                # five hundred lines; without this the task answers with
                # nothing, which reads as "it produced nothing".
                try:
                    from jupyter_mcp_server.tasks import record_output

                    await record_output(safe_extract_outputs(current_outputs))
                except Exception as error:  # noqa: BLE001 - never in the way
                    logger.debug("Progress could not be recorded: %s", error)

                # Try different sync methods
                try:
                    # Method 1: Force Y-doc update
                    if hasattr(ydoc, "observe") and hasattr(ydoc, "unobserve"):
                        # Trigger observers by making a tiny change
                        pass

                    # Method 2: Force websocket message
                    if hasattr(notebook, "_websocket") and notebook._websocket:
                        # The websocket should automatically sync on changes
                        pass

                except Exception as sync_error:
                    logger.debug(f"Sync method failed: {sync_error}")

        except Exception as e:
            logger.debug(f"Output check failed: {e}")

        # MCP clients often idle-timeout around a few minutes with no protocol
        # traffic. Emit keepalive progress even when stream=False.
        if (
            progress_interval > 0
            and elapsed > 0
            and (elapsed - last_progress_emit) >= progress_interval
        ):
            last_progress_emit = elapsed
            await emit_execution_progress(
                progress_callback,
                elapsed=elapsed,
                timeout_seconds=timeout_seconds,
                output_count=last_output_count,
            )

        remaining = timeout_seconds - elapsed
        await asyncio.sleep(min(1.0, max(remaining, 0.0)))

    # Get final result
    try:
        ensure_execution_completed(await execution_future)
    except asyncio.CancelledError:
        pass

    return None


def is_code_sandbox_busy(kernel):
    """Check if kernel is currently executing something.

    Reflects the task recorded by track_pending_execution, not
    kernel._client.is_alive(): JupyterKernelClient has no
    _client attribute, so that check always fell through to `return False`
    and a timed-out execution's orphaned background thread was never seen
    as "busy" by wait_for_code_sandbox_idle.
    """
    task = getattr(kernel, "_mcp_pending_execution", None)
    return task is not None and not task.done()


async def wait_for_code_sandbox_idle(kernel, max_wait_seconds=60):
    """Wait for kernel to become idle before proceeding."""
    from jupyter_mcp_server.log import logger

    start_time = time.time()
    while is_code_sandbox_busy(kernel):
        elapsed = time.time() - start_time
        if elapsed > max_wait_seconds:
            logger.warning(f"Kernel still busy after {max_wait_seconds}s, proceeding anyway")
            break
        logger.info(f"Waiting for kernel to become idle... ({elapsed:.1f}s)")
        await asyncio.sleep(1)


async def safe_notebook_operation(operation_func, max_retries=3):
    """Safely execute notebook operations with connection recovery."""
    from jupyter_mcp_server.log import logger

    for attempt in range(max_retries):
        try:
            return await operation_func()
        except Exception as e:
            error_msg = str(e).lower()
            if any(
                err in error_msg
                for err in [
                    "websocketclosederror",
                    "connection is already closed",
                    "connection closed",
                ]
            ):
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Connection lost, retrying... (attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(1 + attempt)  # Increasing delay
                    continue
                else:
                    logger.error(f"Failed after {max_retries} attempts: {e}")
                    raise Exception(f"Connection failed after {max_retries} retries: {e}")
            else:
                # Non-connection error, don't retry
                raise e

    raise Exception("Unexpected error in retry logic")


###############################################################################
# Local code execution helpers (JUPYTER_SERVER mode)
###############################################################################


class MissingKernelError(RuntimeError):
    """The kernel an execution request targeted no longer exists on the server.

    Callers that can start a replacement kernel and retry need this failure as an
    exception; every other request-level failure stays a formatted output.
    """


def is_missing_kernel_message(message: Any) -> bool:
    """Whether *message* reads as the server reporting an unknown kernel.

    ExecutionStack reports this as free text rather than a code, so this matches
    the same two words ``execute_cell`` already looks for before it starts a
    replacement kernel.
    """
    text = str(message).lower()
    return "kernel" in text and "not found" in text


def document_id_from_ws_url(ws_url: str | None) -> str | None:
    """The RTC room id the runtime writes outputs into, parsed from a ws_url.

    An ``NbModelClient`` connects to a room whose id is the last path segment
    of its websocket url — ``json:notebook:<fileId>`` on a Jupyter server, or a
    bare room id on a Datalayer runtime's documents endpoint. The runtime's
    ``/execute`` route wants the ``json:notebook:<fileId>`` form (the same one
    the in-process path builds), so a bare id is wrapped and an already
    fully-qualified one is kept.

    Returns ``None`` when no id can be read. The caller treats that as "cannot
    persist server-side" and stays on the WebSocket path rather than POSTing a
    run whose outputs would land in no document — the exact failure routing
    through the runtime exists to prevent.
    """
    from urllib.parse import unquote, urlparse  # noqa: PLC0415

    if not ws_url:
        return None
    path = urlparse(ws_url).path.rstrip("/")
    if not path:
        return None
    segment = unquote(path.split("/")[-1])
    if not segment:
        return None
    # A fully-qualified room id (`format:type:fileId`) is used as-is; a bare
    # file id is wrapped the way the in-process path builds document_id.
    if segment.count(":") >= 2:
        return segment
    return f"json:notebook:{segment}"


async def _finish_execution_stack_result(
    result: dict,
    *,
    code: str,
    kernel_id: str,
    metadata: dict,
    logger,
    raw_outputs: list | None,
    execution_count_out: list | None,
    hook_ctx,
) -> list[str | ImageContent]:
    """Turn a terminal ExecutionStack result into formatted outputs.

    Shared by the in-process driver (``execute_via_execution_stack``, which
    gets the result straight off the extension's ``ExecutionStack``) and the
    HTTP one (``execute_via_execution_stack_http``, which polls the runtime's
    ``/api/kernels/{id}/execute`` route). The transport differs; the result
    shape does not — the HTTP route serializes ``ExecutionStack.get(...)``
    verbatim, so the same dict reaches here either way. Fires exactly one
    ``AFTER_EXECUTE`` for the ``hook_ctx`` the caller already opened, and
    raises :class:`MissingKernelError` for a gone kernel so the caller's
    one-shot retry can run (its ``AFTER_EXECUTE`` is the caller's to fire).
    """
    # The kernel's reply carries the real execution_count for both the error
    # and success cases (a kernel increments it whether or not the cell
    # raised); capture it before the branches below return.
    if execution_count_out is not None and "execution_count" in result:
        execution_count_out.append(result["execution_count"])

    # Check for errors
    if "error" in result:
        error_info = result["error"]
        if not isinstance(error_info, dict):
            # ExecutionStack reports a request-level failure as a plain string:
            # the kernel it could not connect to, a request superseded by a
            # newer one for the same cell, a request cancelled after an earlier
            # one failed. Only an exception raised inside the kernel arrives as
            # a mapping with ename/evalue/traceback. Wrap the string so the
            # reason reaches the caller instead of being lost to an attribute
            # error on the lines below.
            error_info = {
                "ename": "ExecutionError",
                "evalue": str(error_info),
                "traceback": [],
            }
        logger.error(f"Execution error: {error_info}")
        if is_missing_kernel_message(error_info.get("evalue", "")):
            # execute_cell starts a replacement kernel and retries once when
            # this happens, and it looks for the failure in an exception. Leave
            # it as one so that path can run; the caller fires the single
            # AFTER_EXECUTE this execution owes and re-raises.
            raise MissingKernelError(error_info.get("evalue", ""))
        error_output = [
            f"[ERROR: {error_info.get('ename', 'Unknown')}: {error_info.get('evalue', '')}]"
        ]
        if raw_outputs is not None:
            raw_outputs.append(
                {
                    "output_type": "error",
                    "ename": error_info.get("ename", "Unknown"),
                    "evalue": error_info.get("evalue", ""),
                    "traceback": error_info.get("traceback", []),
                }
            )
        await HookRegistry.get_instance().fire(
            HookEvent.AFTER_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata=metadata,
            outputs=error_output,
            error=error_info,
            context=hook_ctx,
        )
        return error_output

    # Check for pending input (shouldn't happen with allow_stdin=False)
    if "input_request" in result:
        logger.warning("Unexpected input request during execution")
        input_request_output = ["[ERROR: Unexpected input request]"]
        await HookRegistry.get_instance().fire(
            HookEvent.AFTER_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata=metadata,
            outputs=input_request_output,
            error=RuntimeError("Unexpected input request during execution"),
            context=hook_ctx,
        )
        return input_request_output

    # Extract outputs
    outputs = result.get("outputs", [])

    # Parse JSON string if needed (ExecutionStack returns JSON string)
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError as decode_err:
            logger.error(f"Failed to parse outputs JSON: {outputs}")
            decode_error_output = ["[ERROR: Invalid output format]"]
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata=metadata,
                outputs=decode_error_output,
                error=decode_err,
                context=hook_ctx,
            )
            return decode_error_output

    if outputs:
        formatted = safe_extract_outputs(outputs)
        if raw_outputs is not None:
            raw_outputs.extend(outputs)
        logger.info(
            f"Execution completed with {len(formatted)} formatted outputs: {formatted}"
        )
    else:
        formatted = []
        logger.info("Execution completed with no outputs")
    await HookRegistry.get_instance().fire(
        HookEvent.AFTER_EXECUTE,
        code=code,
        kernel_id=kernel_id,
        metadata=metadata,
        outputs=formatted,
        error=None,
        context=hook_ctx,
    )
    return formatted if formatted else ["[No output generated]"]


async def execute_via_execution_stack(
    serverapp: Any,
    kernel_id: str,
    code: str,
    document_id: str = None,
    cell_id: str = None,
    timeout: int = 300,
    poll_interval: float = 0.1,
    logger=None,
    raw_outputs: list | None = None,
    execution_count_out: list | None = None,
    progress_callback=None,
    progress_interval: int = 5,
) -> list[str | ImageContent]:
    """Execute code using ExecutionStack (JUPYTER_SERVER mode with jupyter-server-nbmodel).

    This uses the ExecutionStack from jupyter-server-nbmodel extension directly,
    avoiding the reentrant HTTP call issue. This is the preferred method for code
    execution in JUPYTER_SERVER mode.

    Args:
        serverapp: Jupyter server application instance
        kernel_id: Kernel ID to execute in
        code: Code to execute
        document_id: Optional document ID for RTC integration (format: json:notebook:<file_id>)
        cell_id: Optional cell ID for RTC integration
        timeout: Maximum time to wait for execution (seconds)
        poll_interval: Time between polling for results (seconds)
        logger: Logger instance (optional)
        raw_outputs: Optional list. When provided, the nbformat-shaped outputs
            reported by the kernel are appended to it, so callers that persist
            outputs to disk can keep each output's real ``output_type`` instead
            of re-deriving it from the formatted strings. The formatted return
            value is unaffected.
        execution_count_out: Optional list. When provided, the kernel's own
            reply execution_count is appended to it (once), so callers that
            persist the cell to disk can use the kernel's real counter instead
            of re-deriving it by scanning the notebook's existing cells.
        progress_callback: Optional async callback for MCP progress/keepalive
        progress_interval: Seconds between progress callback invocations

    Returns:
        List of formatted outputs (strings or ImageContent)

    Raises:
        RuntimeError: If jupyter-server-nbmodel extension is not installed
        TimeoutError: If execution exceeds timeout
        MissingKernelError: If the request failed because ``kernel_id`` is gone
    """
    import logging as default_logging

    if logger is None:
        logger = default_logging.getLogger(__name__)

    # hook_ctx is set once BEFORE_EXECUTE has fired; every exit past that point
    # owes exactly one AFTER_EXECUTE carrying this context back to the handlers.
    # The cancellation handler re-raises into the outer one, hence the flag.
    hook_ctx = None
    after_execute_fired = False

    try:
        # Get the ExecutionStack from the jupyter_server_nbmodel extension
        nbmodel_extensions = serverapp.extension_manager.extension_apps.get(
            "jupyter_server_nbmodel", set()
        )
        if not nbmodel_extensions:
            raise RuntimeError("jupyter_server_nbmodel extension not found. Please install it.")

        nbmodel_ext = next(iter(nbmodel_extensions))
        execution_stack = nbmodel_ext._Extension__execution_stack

        # Build metadata for RTC integration if available
        metadata = {}
        if document_id and cell_id:
            metadata = {"document_id": document_id, "cell_id": cell_id}

        # Submit execution request
        logger.info(f"Submitting execution request to kernel {kernel_id}")
        hook_ctx = await HookRegistry.get_instance().fire(
            HookEvent.BEFORE_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata=metadata,
        )
        request_id = execution_stack.put(kernel_id, code, metadata)
        logger.info(f"Execution request {request_id} submitted")

        # Poll for results with proper cleanup on cancellation.
        # If the polling loop is interrupted (e.g. by asyncio.CancelledError
        # from an MCP user-cancel), the request_id would remain orphaned in
        # ExecutionStack, causing subsequent execute_cell calls to hang.
        # The try/except ensures we cancel the kernel execution on any
        # abnormal exit.
        start_time = asyncio.get_event_loop().time()
        last_progress_emit = 0.0
        try:
            while True:
                elapsed = asyncio.get_event_loop().time() - start_time
                if elapsed > timeout:
                    raise TimeoutError(f"Execution timed out after {timeout} seconds")

                # Get result (returns None if pending, result dict if complete)
                result = execution_stack.get(kernel_id, request_id)

                # Recent jupyter-server-nbmodel versions expose rich progress
                # snapshots instead of returning None while an execution is
                # queued or running. These are not terminal results: keep
                # polling until request_status becomes complete. Input requests
                # remain actionable and are handled by the branch below.
                if (
                    isinstance(result, dict)
                    and result.get("pending") is True
                    and "input_request" not in result
                ):
                    result = None

                if result is not None:
                    # Execution complete
                    logger.info(f"Execution request {request_id} completed")
                    return await _finish_execution_stack_result(
                        result,
                        code=code,
                        kernel_id=kernel_id,
                        metadata=metadata,
                        logger=logger,
                        raw_outputs=raw_outputs,
                        execution_count_out=execution_count_out,
                        hook_ctx=hook_ctx,
                    )

                if (
                    progress_interval > 0
                    and elapsed > 0
                    and (elapsed - last_progress_emit) >= progress_interval
                ):
                    last_progress_emit = elapsed
                    await emit_execution_progress(
                        progress_callback,
                        elapsed=elapsed,
                        timeout_seconds=timeout,
                    )

                # Still pending, wait before next poll
                await asyncio.sleep(poll_interval)

        except (asyncio.CancelledError, TimeoutError) as interrupt_err:
            # Clean up the orphaned execution request to prevent subsequent
            # execute_cell calls from hanging on stale state.
            logger.warning(
                f"Execution request {request_id} interrupted, "
                f"cancelling kernel {kernel_id} execution"
            )
            try:
                execution_stack.cancel(kernel_id)
            except Exception as cancel_err:
                logger.error(f"Failed to cancel execution on kernel {kernel_id}: {cancel_err}")
            # CancelledError does not reach the handler below (it is not an
            # Exception), so this execution's AFTER_EXECUTE has to be fired here.
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata=metadata,
                outputs=[],
                error=interrupt_err,
                context=hook_ctx,
            )
            after_execute_fired = True
            raise

    except Exception as e:
        logger.error(f"Error executing via ExecutionStack: {e}", exc_info=True)
        if hook_ctx is not None and not after_execute_fired:
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata=metadata,
                outputs=[],
                error=e,
                context=hook_ctx,
            )
        if isinstance(e, MissingKernelError):
            raise
        return [f"[ERROR: {e!s}]"]


class _HttpxExecuteTransport:
    """The default transport for :func:`execute_via_execution_stack_http`.

    A thin async wrapper over httpx that answers ``(status_code, body,
    headers)`` for ``post``/``get`` — the shape the poll loop needs, because it
    turns on the HTTP *status code* and the convenience clients that raise on a
    non-2xx would hide the 202/300/500 the runtime uses to mean pending, input
    and error. Built lazily so importing this module needs no HTTP client.
    """

    def __init__(self, base_url: str, token: str | None, auth_headers: dict | None = None):
        import httpx  # noqa: PLC0415 - optional, only when no transport is injected

        headers = dict(auth_headers or {})
        if token:
            headers.setdefault("Authorization", f"token {token}")
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=None)

    async def _send(self, method: str, path: str, json=None):
        response = await self._client.request(method, path, json=json)
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - a non-JSON body is not a result
            body = {}
        return response.status_code, body, dict(response.headers)

    async def post(self, path: str, json=None):
        return await self._send("POST", path, json=json)

    async def get(self, path: str):
        return await self._send("GET", path)

    async def delete(self, path: str):
        return await self._send("DELETE", path)

    async def aclose(self):
        await self._client.aclose()


async def _cancel_http_execution(transport, request_url: str, request_id: str, logger) -> None:
    """Ask the runtime to stop a run whose wait was cancelled or timed out.

    A DELETE on the request's URL; the runtime interrupts the cell and records
    the interrupt as the request's terminal result. Best effort on purpose: a
    transport without ``delete`` (an older injected one) or a runtime without
    the route (answers 404) leaves the run going, which is the behaviour before
    the route existed — so it is logged, never raised, and never masks the
    cancellation that triggered it.
    """
    delete = getattr(transport, "delete", None)
    if delete is None:
        logger.warning(
            f"HTTP execution request {request_id or request_url} interrupted; "
            "the transport cannot cancel it, so the runtime keeps running it"
        )
        return
    try:
        # Shielded so a *second* cancellation cannot strand the run. One
        # `cancel()` is delivered once, and this await then completes normally,
        # so the plain form is enough for the ordinary case; but a caller that
        # cancels again while the cleanup is in flight (a `wait_for` giving up,
        # a task group tearing down) would cancel the DELETE before it leaves,
        # and the run it was stopping would keep going with its outputs still
        # landing in the document. The shield lets the request finish on its
        # own even when we can no longer wait for it.
        status, body, _ = await asyncio.shield(delete(request_url))
    except asyncio.CancelledError:
        logger.info(
            f"cancelling HTTP execution {request_id or request_url} was itself "
            "cancelled; the DELETE is already on its way to the runtime"
        )
        return
    except Exception as err:
        # Cancel is best effort: a transport error here must not mask the
        # cancellation that triggered it.
        logger.warning(
            f"could not cancel HTTP execution {request_id or request_url} on the runtime: {err}"
        )
        return
    if status in (200, 202, 204):
        logger.info(f"HTTP execution request {request_id or request_url} cancelled on the runtime")
    else:
        logger.warning(
            f"the runtime answered {status} cancelling {request_id or request_url}; "
            f"it may keep running: {body}"
        )


async def execute_via_execution_stack_http(
    *,
    server_url: str | None = None,
    token: str | None = None,
    kernel_id: str,
    code: str,
    document_id: str | None = None,
    cell_id: str | None = None,
    timeout: int = 300,
    poll_interval: float = 0.1,
    logger=None,
    raw_outputs: list | None = None,
    execution_count_out: list | None = None,
    progress_callback=None,
    progress_interval: int = 5,
    transport=None,
    auth_headers: dict | None = None,
) -> list[str | ImageContent]:
    """Execute code through the runtime's own HTTP ``/execute`` route.

    The counterpart to :func:`execute_via_execution_stack` for ``MCP_SERVER``
    mode, where the worker is a separate process from the runtime and cannot
    reach the in-process ``ExecutionStack``. It POSTs to
    ``/api/kernels/{kernel_id}/execute`` and polls the request URL the runtime
    hands back. **The runtime runs the cell and writes its outputs into the
    collaborative document server-side**, so the outputs — and the rest of the
    run — survive the loss of *this* worker; what the worker loses when it dies
    is only the ability to keep reporting progress, not the run.

    The result shape the route serializes is exactly what ``ExecutionStack.get``
    returns, so the terminal handling is shared with the in-process driver via
    :func:`_finish_execution_stack_result`. The difference is the transport and
    that the runtime encodes the state in the HTTP status code: ``202`` pending
    or running, ``200`` complete, ``300`` input-required, ``500`` error.

    Args:
        server_url: Base URL of the runtime's Jupyter server (used only to
            build the default transport).
        token: The runtime token, presented as ``Authorization: token <…>`` by
            the default transport.
        kernel_id: The kernel the runtime should run the code in. A kernel the
            runtime does not know makes the POST ``404`` and raises
            :class:`MissingKernelError`, the same signal the in-process path
            gives so ``execute_cell`` can start a replacement and retry once.
        document_id: RTC room id (``json:notebook:<file_id>``) the runtime
            writes outputs into; with ``cell_id`` it is what puts the outputs on
            the far side of this worker's death. Without both, the runtime runs
            the code but writes no cell — so a caller that wants the durability
            must pass both.
        transport: Async HTTP client with ``post(path, json)`` and ``get(path)``
            both answering ``(status_code, body, headers)``. Injected for tests;
            defaults to httpx over ``server_url``/``token``.

    Returns:
        List of formatted outputs (strings or ImageContent).

    Raises:
        TimeoutError: If execution exceeds ``timeout``.
        MissingKernelError: If the runtime does not know ``kernel_id``.
    """
    import logging as default_logging

    if logger is None:
        logger = default_logging.getLogger(__name__)

    owns_transport = transport is None
    if transport is None:
        if not server_url:
            raise ValueError(
                "execute_via_execution_stack_http needs a server_url when no transport is injected"
            )
        transport = _HttpxExecuteTransport(server_url, token, auth_headers)

    metadata = {}
    if document_id and cell_id:
        metadata = {"document_id": document_id, "cell_id": cell_id}

    hook_ctx = None
    after_execute_fired = False
    try:
        logger.info(f"Submitting HTTP execution request to kernel {kernel_id}")
        hook_ctx = await HookRegistry.get_instance().fire(
            HookEvent.BEFORE_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata=metadata,
        )

        submit_status, submit_body, submit_headers = await transport.post(
            f"/api/kernels/{kernel_id}/execute",
            json={"code": code, "metadata": metadata},
        )
        if submit_status == 404:
            # The runtime does not know this kernel — the HTTP equivalent of the
            # in-process "kernel not found" the retry path looks for.
            raise MissingKernelError(f"kernel not found: {kernel_id}")
        if submit_status not in (200, 201, 202):
            raise RuntimeError(
                f"the runtime refused the execution request ({submit_status}): {submit_body}"
            )
        # The request to poll: the route hands back a request_url (preferred)
        # or a Location header; fall back to the documented path only if both
        # are absent, so a route rename is followed rather than guessed past.
        request_url = (
            (submit_body or {}).get("request_url")
            or submit_headers.get("Location")
            or submit_headers.get("location")
        )
        request_id = (submit_body or {}).get("request_id", "")
        if not request_url:
            if not request_id:
                raise RuntimeError(
                    f"the runtime accepted the request but named no request to poll: {submit_body}"
                )
            request_url = f"/api/kernels/{kernel_id}/requests/{request_id}"
        logger.info(f"HTTP execution request {request_id or request_url} submitted")

        start_time = asyncio.get_event_loop().time()
        last_progress_emit = 0.0
        try:
            while True:
                elapsed = asyncio.get_event_loop().time() - start_time
                if elapsed > timeout:
                    raise TimeoutError(f"Execution timed out after {timeout} seconds")

                poll_status, poll_body, _ = await transport.get(request_url)

                # 202 is pending or running — the runtime is still working and
                # the body, if any, is a progress snapshot, never a result. Only
                # 200 (complete), 300 (input-required) and 500 (error) are
                # terminal, and each carries the dict the shared handler reads.
                if poll_status == 202:
                    if (
                        progress_interval > 0
                        and elapsed > 0
                        and (elapsed - last_progress_emit) >= progress_interval
                    ):
                        last_progress_emit = elapsed
                        await emit_execution_progress(
                            progress_callback,
                            elapsed=elapsed,
                            timeout_seconds=timeout,
                        )
                    await asyncio.sleep(poll_interval)
                    continue

                # 200 complete, 300 input-required, 500 error each carry the
                # result dict the shared handler reads. Anything else — a 401/
                # 403 the token lost, a 404 for a request that expired, a 429 —
                # is not a result, and passing its body on would surface as a
                # quiet "[No output generated]". Raise so it reaches the caller
                # as the error it is.
                if poll_status not in (200, 300, 500):
                    raise RuntimeError(
                        f"the runtime answered {poll_status} polling "
                        f"{request_id or request_url}: {poll_body}"
                    )

                logger.info(f"HTTP execution request {request_id or request_url} completed")
                return await _finish_execution_stack_result(
                    poll_body if isinstance(poll_body, dict) else {},
                    code=code,
                    kernel_id=kernel_id,
                    metadata=metadata,
                    logger=logger,
                    raw_outputs=raw_outputs,
                    execution_count_out=execution_count_out,
                    hook_ctx=hook_ctx,
                )
        except (asyncio.CancelledError, TimeoutError) as interrupt_err:
            # Stop the server-side run too. The runtime now has a cancel route
            # (jupyter-server-nbmodel >= 0.2.9): a DELETE on the request
            # interrupts the cell, so a cancelled wait no longer leaves it
            # running with its outputs still landing in the document. Best
            # effort — an older runtime without the route answers 404, and a
            # failure to reach it must not mask the cancellation — then fire the
            # AFTER_EXECUTE this owes. CancelledError is not an Exception, so it
            # would not reach the outer handler — fire here.
            await _cancel_http_execution(transport, request_url, request_id, logger)
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata=metadata,
                outputs=[],
                error=interrupt_err,
                context=hook_ctx,
            )
            after_execute_fired = True
            raise
    except Exception as e:
        logger.error(f"Error executing via HTTP ExecutionStack: {e}", exc_info=True)
        if hook_ctx is not None and not after_execute_fired:
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata=metadata,
                outputs=[],
                error=e,
                context=hook_ctx,
            )
        if isinstance(e, MissingKernelError):
            raise
        return [f"[ERROR: {e!s}]"]
    finally:
        if owns_transport:
            with contextlib.suppress(Exception):
                await transport.aclose()


def create_isolated_kernel_client(kernel: Any) -> Any:
    """Create a kernel client that does not inherit the kernel's ZMQ identity.

    ``KernelManager.client()`` hands the new client a *clone* of the manager's
    ``Session``, and the clone keeps the session id. jupyter_client uses that id
    as the ZMQ socket identity on shell, stdin and control
    (``connect_shell(identity=self.session.bsession)``), and ipykernel sets
    ``ROUTER_HANDOVER``, so a client connecting with an identity that is already
    in use takes it over — the previous owner keeps its sockets but stops
    reaching the kernel, silently and permanently.

    Anything holding a long-lived client on the same kernel is orphaned that way
    by a single short-lived client created here. jupyter-server-nbmodel keeps one
    per kernel to serve ``execute_cell``, so without this every ``execute_cell``
    after an ``execute_code`` on that kernel hangs until its timeout.

    Giving each client its own session id keeps the identities distinct. The
    signing key is shared, so the kernel still accepts the messages. Clients that
    expose no ``Session`` (remote/websocket backed) are returned unchanged.
    """
    client = kernel.client()
    session = getattr(client, "session", None)
    if session is not None and hasattr(session, "session"):
        session.session = str(uuid.uuid4())
    return client


async def execute_code_local(
    serverapp, notebook_path: str, code: str, kernel_id: str, timeout: int = 300, logger=None
) -> list[str | ImageContent]:
    """Execute code in a kernel and return outputs (JUPYTER_SERVER mode).

    This is a centralized code execution function for JUPYTER_SERVER mode that:
    1. Gets the kernel from kernel_manager
    2. Creates a client and sends execute_request
    3. Polls for response messages with timeout
    4. Collects and formats outputs
    5. Cleans up resources

    Args:
        serverapp: Jupyter ServerApp instance
        notebook_path: Path to the notebook (for context)
        code: Code to execute
        kernel_id: ID of the kernel to execute in
        timeout: Timeout in seconds (default: 300)
        logger: Logger instance (optional)

    Returns:
        List of formatted outputs (strings or ImageContent)
    """
    from inspect import isawaitable

    import zmq.asyncio

    if logger is None:
        import logging

        logger = logging.getLogger(__name__)

    client: Any = None

    # Set once BEFORE_EXECUTE has fired; every exit past that point owes
    # exactly one AFTER_EXECUTE carrying this context back to the handlers.
    hook_ctx = None

    try:
        # Get kernel manager
        kernel_manager = serverapp.kernel_manager

        # Get the kernel using pinned_superclass pattern (like KernelUsageHandler)
        lkm = kernel_manager.pinned_superclass.get_kernel(kernel_manager, kernel_id)
        session = lkm.session
        client = create_isolated_kernel_client(lkm)

        # Ensure channels are started (critical for receiving IOPub messages!)
        if not client.channels_running:
            client.start_channels()
            # Wait for channels to be ready
            await asyncio.sleep(0.1)

        # Fire before-execute hook
        hook_ctx = await HookRegistry.get_instance().fire(
            HookEvent.BEFORE_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata={},
        )

        # Send execute request on shell channel
        shell_channel = client.shell_channel
        msg_id = session.msg(
            "execute_request",
            {
                "code": code,
                "silent": False,
                "store_history": True,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": False,
            },
        )
        shell_channel.send(msg_id)

        # Give a moment for messages to start flowing
        await asyncio.sleep(0.01)

        # Prepare to collect outputs
        outputs = []
        execution_done = False
        grace_period_ms = 100  # Wait 100ms after shell reply for remaining IOPub messages
        execution_done_time = None

        # Poll for messages with timeout
        poller = zmq.asyncio.Poller()
        iopub_socket = client.iopub_channel.socket
        shell_socket = shell_channel.socket
        poller.register(iopub_socket, zmq.POLLIN)
        poller.register(shell_socket, zmq.POLLIN)

        timeout_ms = timeout * 1000
        start_time = asyncio.get_event_loop().time()

        while not execution_done or (
            execution_done_time
            and (asyncio.get_event_loop().time() - execution_done_time) * 1000 < grace_period_ms
        ):
            elapsed_ms = (asyncio.get_event_loop().time() - start_time) * 1000
            remaining_ms = max(0, timeout_ms - elapsed_ms)

            # If execution is done and grace period expired, exit
            if (
                execution_done
                and execution_done_time
                and (asyncio.get_event_loop().time() - execution_done_time) * 1000
                >= grace_period_ms
            ):
                break

            if remaining_ms <= 0:
                client.stop_channels()
                logger.warning(
                    f"Code execution timeout after {timeout}s, collected {len(outputs)} outputs"
                )
                timeout_output = [f"[TIMEOUT ERROR: Code execution exceeded {timeout} seconds]"]
                await HookRegistry.get_instance().fire(
                    HookEvent.AFTER_EXECUTE,
                    code=code,
                    kernel_id=kernel_id,
                    metadata={},
                    outputs=timeout_output,
                    error=asyncio.TimeoutError(),
                    context=hook_ctx,
                )
                return timeout_output

            # Use shorter poll timeout during grace period
            poll_timeout = (
                min(remaining_ms, grace_period_ms / 2) if execution_done else remaining_ms
            )
            events = dict(await poller.poll(poll_timeout))

            if not events:
                continue  # No messages, continue polling

            # IMPORTANT: Process IOPub messages BEFORE shell to collect outputs before marking done
            # Check for IOPub messages (outputs)
            if iopub_socket in events:
                msg = client.iopub_channel.get_msg(timeout=0)
                # Handle async get_msg (like KernelUsageHandler)
                if isawaitable(msg):
                    msg = await msg

                if msg and msg.get("parent_header", {}).get("msg_id") == msg_id["header"]["msg_id"]:
                    msg_type = msg.get("msg_type")
                    content = msg.get("content", {})

                    logger.debug(f"IOPub message: {msg_type}")

                    # Collect output messages
                    if msg_type == "stream":
                        outputs.append(
                            {
                                "output_type": "stream",
                                "name": content.get("name", "stdout"),
                                "text": content.get("text", ""),
                            }
                        )
                        logger.debug(
                            f"Collected stream output: {len(content.get('text', ''))} chars"
                        )
                    elif msg_type == "execute_result":
                        outputs.append(
                            {
                                "output_type": "execute_result",
                                "data": content.get("data", {}),
                                "metadata": content.get("metadata", {}),
                                "execution_count": content.get("execution_count"),
                            }
                        )
                        logger.debug(
                            f"Collected execute_result, count: {content.get('execution_count')}"
                        )
                    elif msg_type == "display_data":
                        # Note: 'transient' field from kernel messages is NOT part of nbformat schema
                        # Only include 'output_type', 'data', and 'metadata' fields
                        outputs.append(
                            {
                                "output_type": "display_data",
                                "data": content.get("data", {}),
                                "metadata": content.get("metadata", {}),
                            }
                        )
                        logger.debug("Collected display_data")
                    elif msg_type == "error":
                        outputs.append(
                            {
                                "output_type": "error",
                                "ename": content.get("ename", ""),
                                "evalue": content.get("evalue", ""),
                                "traceback": content.get("traceback", []),
                            }
                        )
                        logger.debug(f"Collected error: {content.get('ename')}")

            # Check for shell reply (execution complete) - AFTER processing IOPub
            if shell_socket in events:
                reply = client.shell_channel.get_msg(timeout=0)
                # Handle async get_msg (like KernelUsageHandler)
                if isawaitable(reply):
                    reply = await reply

                if (
                    reply
                    and reply.get("parent_header", {}).get("msg_id") == msg_id["header"]["msg_id"]
                ):
                    logger.debug(
                        f"Execution complete, reply status: {reply.get('content', {}).get('status')}"
                    )
                    execution_done = True
                    execution_done_time = asyncio.get_event_loop().time()

        # Clean up
        client.stop_channels()

        # Extract and format outputs
        if outputs:
            result = safe_extract_outputs(outputs)
            logger.info(f"Code execution completed with {len(result)} outputs")
        else:
            result = ["[No output generated]"]

        await HookRegistry.get_instance().fire(
            HookEvent.AFTER_EXECUTE,
            code=code,
            kernel_id=kernel_id,
            metadata={},
            outputs=result,
            error=None,
            context=hook_ctx,
        )
        return result

    except asyncio.CancelledError as interrupt_err:
        # CancelledError is not an Exception, so the handler below never sees
        # it — the AFTER this exit owes has to be fired here.
        logger.warning(f"Code execution on kernel {kernel_id} was cancelled")
        if hook_ctx is not None:
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata={},
                outputs=[],
                error=interrupt_err,
                context=hook_ctx,
            )
        raise

    except Exception as e:
        logger.error(f"Error executing code locally: {e}")
        if hook_ctx is not None:
            await HookRegistry.get_instance().fire(
                HookEvent.AFTER_EXECUTE,
                code=code,
                kernel_id=kernel_id,
                metadata={},
                outputs=[],
                error=e,
                context=hook_ctx,
            )
        return [f"[ERROR: {e!s}]"]

    finally:
        # lkm.client() hands back a fresh client per call, so channels left
        # running here are never reclaimed.
        if client is not None and client.channels_running:
            client.stop_channels()


async def execute_cell_local(
    serverapp, notebook_path: str, cell_index: int, kernel_id: str, timeout: int = 300, logger=None
) -> list[str | ImageContent]:
    """Execute a cell in a notebook and return outputs (JUPYTER_SERVER mode).

    This function:
    1. Reads the cell source from the notebook (YDoc or file)
    2. Executes the code using execute_code_local
    3. Writes the outputs back to the notebook (YDoc or file)
    4. Returns the formatted outputs

    Args:
        serverapp: Jupyter ServerApp instance
        notebook_path: Path to the notebook
        cell_index: Index of the cell to execute
        kernel_id: ID of the kernel to execute in
        timeout: Timeout in seconds (default: 300)
        logger: Logger instance (optional)

    Returns:
        List of formatted outputs (strings or ImageContent)
    """
    import nbformat

    if logger is None:
        import logging

        logger = logging.getLogger(__name__)

    try:
        # Try to get YDoc first (for collaborative editing)
        file_id_manager = serverapp.web_app.settings.get("file_id_manager")
        ydoc = None

        if file_id_manager:
            file_id = file_id_manager.get_id(notebook_path)
            yroom_manager = serverapp.web_app.settings.get("yroom_manager")

            if yroom_manager:
                room_id = f"json:notebook:{file_id}"
                if yroom_manager.has_room(room_id):
                    try:
                        yroom = yroom_manager.get_room(room_id)
                        ydoc = await yroom.get_jupyter_ydoc()
                        logger.info(f"Using YDoc for cell {cell_index} execution")
                    except Exception as e:
                        logger.debug(f"Could not get YDoc: {e}")

        # Execute using YDoc or file
        if ydoc:
            # YDoc path - read from collaborative document
            if cell_index < 0 or cell_index >= len(ydoc.ycells):
                raise ValueError(
                    f"Cell index {cell_index} out of range. Notebook has {len(ydoc.ycells)} cells."
                )

            cell = ydoc.ycells[cell_index]

            # Only execute code cells
            cell_type = cell.get("cell_type", "")
            if cell_type != "code":
                return [f"[Cell {cell_index} is not a code cell (type: {cell_type})]"]

            source_raw = cell.get("source", "")
            if isinstance(source_raw, list):
                source = "".join(source_raw)
            else:
                source = str(source_raw)

            if not source:
                return ["[Cell is empty]"]

            logger.info(f"Cell {cell_index} source from YDoc: {source[:100]}...")

            # Execute the code
            outputs = await execute_code_local(
                serverapp=serverapp,
                notebook_path=notebook_path,
                code=source,
                kernel_id=kernel_id,
                timeout=timeout,
                logger=logger,
            )

            logger.info(f"Execution completed with {len(outputs)} outputs: {outputs}")

            # Update execution count in YDoc
            max_count = 0
            for c in ydoc.ycells:
                if c.get("cell_type") == "code" and c.get("execution_count"):
                    max_count = max(max_count, c["execution_count"])

            cell["execution_count"] = max_count + 1

            # Update outputs in YDoc (simplified - just store formatted strings)
            # YDoc outputs should match nbformat structure
            cell["outputs"] = []
            for output in outputs:
                if isinstance(output, str):
                    cell["outputs"].append(
                        {"output_type": "stream", "name": "stdout", "text": output}
                    )

            return outputs
        else:
            # File path - original logic
            # Read notebook as version 4 (latest) for consistency
            with open(notebook_path, encoding="utf-8") as f:
                notebook = nbformat.read(f, as_version=4)

            # Clean transient fields from outputs
            clean_notebook_outputs(notebook)

            # Validate cell index
            if cell_index < 0 or cell_index >= len(notebook.cells):
                raise ValueError(
                    f"Cell index {cell_index} out of range. Notebook has {len(notebook.cells)} cells."
                )

            cell = notebook.cells[cell_index]

            # Only execute code cells
            if cell.cell_type != "code":
                return [f"[Cell {cell_index} is not a code cell (type: {cell.cell_type})]"]

            # Get cell source
            source = cell.source
            if not source:
                return ["[Cell is empty]"]

            # Execute the code
            logger.info(f"Executing cell {cell_index} from {notebook_path}")
            outputs = await execute_code_local(
                serverapp=serverapp,
                notebook_path=notebook_path,
                code=source,
                kernel_id=kernel_id,
                timeout=timeout,
                logger=logger,
            )

            # Write outputs back to notebook (update execution_count and outputs)
            # Get the last execution count
            max_count = 0
            for c in notebook.cells:
                if c.cell_type == "code" and c.execution_count:
                    max_count = max(max_count, c.execution_count)

            cell.execution_count = max_count + 1

            # Convert formatted outputs back to nbformat structure
            # Note: outputs is already formatted, so we need to reconstruct
            # For simplicity, we'll store a simple representation
            cell.outputs = []
            for output in outputs:
                if isinstance(output, str):
                    # Create a stream output
                    cell.outputs.append(
                        nbformat.v4.new_output(output_type="stream", name="stdout", text=output)
                    )
                elif isinstance(output, ImageContent):
                    # Create a display_data output with image
                    cell.outputs.append(
                        nbformat.v4.new_output(
                            output_type="display_data", data={"image/png": output.data}
                        )
                    )

            # Write notebook back
            with open(notebook_path, "w", encoding="utf-8") as f:
                nbformat.write(notebook, f)

            logger.info(f"Cell {cell_index} executed and notebook updated")
            return outputs

    except Exception as e:
        logger.error(f"Error executing cell locally: {e}")
        return [f"[ERROR: {e!s}]"]


def _get_ydoc_app(serverapp: Any) -> Any | None:
    """Return the loaded ``jupyter_server_ydoc`` extension app, if available."""
    if not hasattr(serverapp, "extension_manager"):
        return None
    extension_points = getattr(serverapp.extension_manager, "extension_points", None)
    if not isinstance(extension_points, dict) or "jupyter_server_ydoc" not in extension_points:
        return None
    ydoc_ext_point = extension_points["jupyter_server_ydoc"]
    return getattr(ydoc_ext_point, "app", None)


async def _wait_for_room_update_lock(yroom: Any) -> None:
    """Wait for any in-flight ``DocumentRoom._update_lock`` critical section."""
    update_lock = getattr(yroom, "_update_lock", None)
    if isinstance(update_lock, asyncio.Lock):
        async with update_lock:
            pass


async def _flush_document_room_save(yroom: Any) -> None:
    """Flush pending ``DocumentRoom`` edits to disk before room cleanup can cancel them."""
    await _wait_for_room_update_lock(yroom)
    if getattr(yroom, "_save_delay", None) is None:
        return
    save_to_disc = getattr(yroom, "_save_to_disc", None)
    if not callable(save_to_disc):
        return
    saving_document = getattr(yroom, "_saving_document", None)
    has_pending_save = saving_document is not None and not saving_document.done()
    has_clients = bool(getattr(yroom, "clients", None))
    if not (has_pending_save or not has_clients):
        return
    save_task = save_to_disc()
    if save_task is not None:
        await save_task


async def get_jupyter_ydoc(serverapp: Any, file_id: str):
    """Get the YNotebook document if it's currently open in a collaborative session.

    This follows the jupyter_ai_tools pattern of accessing YDoc through the
    yroom_manager when the notebook is actively being edited.

    Args:
        serverapp: The Jupyter ServerApp instance
        file_id: The file ID for the document

    Returns:
        YNotebook instance or None if not in a collaborative session
    """
    try:
        # Access ywebsocket_server from YDocExtension via extension_manager
        # jupyter-collaboration doesn't add yroom_manager to web_app.settings
        ydoc_app = _get_ydoc_app(serverapp)
        ywebsocket_server = (
            getattr(ydoc_app, "ywebsocket_server", None) if ydoc_app is not None else None
        )
        if ywebsocket_server is None:
            return None

        room_id = f"json:notebook:{file_id}"

        # Get room and access document via room._document
        # DocumentRoom stores the YNotebook as room._document, not via get_jupyter_ydoc()
        try:
            yroom = await ywebsocket_server.get_room(room_id)
            if yroom and hasattr(yroom, "_document"):
                return yroom._document
        except Exception:
            pass

    except Exception:
        # YDoc not available, will fall back to file operations
        pass

    return None


@contextlib.asynccontextmanager
async def _hold_ydoc_room_lock(
    ydoc_app: Any, ywebsocket_server: Any, room_id: str
) -> AsyncIterator[None]:
    """Acquire ``ydoc_app._room_locks[room_id]`` when available and prune stale entries."""
    room_locks = getattr(ydoc_app, "_room_locks", None)
    room_lock: asyncio.Lock | None = None
    if isinstance(room_locks, dict):
        existing_lock = room_locks.get(room_id)
        if isinstance(existing_lock, asyncio.Lock):
            room_lock = existing_lock
        else:
            room_lock = asyncio.Lock()
            room_locks[room_id] = room_lock

    lock_cm: Any = room_lock if room_lock is not None else contextlib.nullcontext()
    try:
        async with lock_cm:
            yield
    finally:
        if (
            isinstance(room_locks, dict)
            and room_lock is not None
            and not room_lock.locked()
            and callable(getattr(ywebsocket_server, "room_exists", None))
            and not ywebsocket_server.room_exists(room_id)
        ):
            room_locks.pop(room_id, None)


async def _prepare_ydoc_room(ywebsocket_server: Any, room_id: str) -> Any | None:
    """Return the initialized ``DocumentRoom`` for ``room_id`` if currently open."""
    try:
        yroom = await ywebsocket_server.get_room(room_id)
    except Exception:
        return None
    if (
        hasattr(yroom, "ready")
        and not yroom.ready
        and callable(getattr(yroom, "initialize", None))
    ):
        await yroom.initialize()
    await _wait_for_room_update_lock(yroom)
    return yroom


@contextlib.asynccontextmanager
async def preserve_ydoc_notebook_edits(
    serverapp: Any, notebook_path: str
) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """Serialize a local YDoc mutation against RTC room cleanup and flush its file save.

    In ``JUPYTER_SERVER`` mode with ``jupyter_server_ydoc``, an unused
    ``DocumentRoom`` is evicted after ``document_cleanup_delay`` while holding
    ``ydoc_app._room_locks[room_id]``, and ``DocumentRoom.stop()`` cancels any
    debounced ``_saving_document`` task. Holding the same per-room lock across
    the YDoc lookup, mutation, and immediate save ensures either:
    - the edit is persisted to the notebook file before room cleanup runs, or
    - room cleanup finishes first and the caller cleanly falls back to file I/O.
    """

    async def _noop_flush() -> None:
        return None

    web_app = getattr(serverapp, "web_app", None)
    settings = getattr(web_app, "settings", None) if web_app is not None else None
    file_id_manager = settings.get("file_id_manager") if isinstance(settings, dict) else None
    ydoc_app = _get_ydoc_app(serverapp)
    ywebsocket_server = (
        getattr(ydoc_app, "ywebsocket_server", None) if ydoc_app is not None else None
    )
    file_id = file_id_manager.get_id(notebook_path) if file_id_manager is not None else None
    if file_id is None or ywebsocket_server is None:
        yield _noop_flush
        return

    room_id = f"json:notebook:{file_id}"
    async with _hold_ydoc_room_lock(ydoc_app, ywebsocket_server, room_id):
        yroom = await _prepare_ydoc_room(ywebsocket_server, room_id)

        async def _flush() -> None:
            active_room = yroom or await _prepare_ydoc_room(ywebsocket_server, room_id)
            if active_room is not None:
                await _flush_document_room_save(active_room)

        yield _flush


async def flush_jupyter_ydoc_room(serverapp: Any, file_id: str) -> bool | None:
    """Flush pending ``DocumentRoom`` saves for ``file_id`` after RTC execution.

    Returns:
        ``True`` if the live room was found and flushed, ``False`` if RTC is
        configured on ``serverapp`` but the room is no longer present, or
        ``None`` if ``jupyter_server_ydoc`` is not active on ``serverapp``.
    """
    ydoc_app = _get_ydoc_app(serverapp)
    ywebsocket_server = (
        getattr(ydoc_app, "ywebsocket_server", None) if ydoc_app is not None else None
    )
    if ywebsocket_server is None:
        return None

    room_id = f"json:notebook:{file_id}"
    async with _hold_ydoc_room_lock(ydoc_app, ywebsocket_server, room_id):
        try:
            yroom = await ywebsocket_server.get_room(room_id)
        except Exception:
            return False
        await _flush_document_room_save(yroom)
        return True


async def get_notebook_model(serverapp: Any, notebook_path: str):
    """Get the NotebookModel instance if it's currently open in a collaborative session."""
    # Get file_id from file_id_manager
    file_id_manager = serverapp.web_app.settings.get("file_id_manager")
    if file_id_manager is None:
        raise RuntimeError("file_id_manager not available in serverapp")

    file_id = file_id_manager.get_id(notebook_path)
    ydoc = await get_jupyter_ydoc(serverapp, file_id)
    if ydoc is None:
        return None
    nb = NotebookModel()
    nb._doc = ydoc
    return nb


def clean_mcp_response_content(content_item):
    """
    Clean MCP response content by filtering out null annotations and meta fields.

    Args:
        content_item: Dictionary representing content item (e.g., TextContent)

    Returns:
        Cleaned dictionary with null annotations and meta fields removed
    """
    if isinstance(content_item, dict):
        cleaned = content_item.copy()

        # Remove annotations and meta fields if they are None/null
        if cleaned.get("annotations") is None:
            cleaned.pop("annotations", None)
        if cleaned.get("meta") is None:
            cleaned.pop("meta", None)

        return cleaned

    return content_item


def clean_mcp_response(response_dict):
    """
    Clean MCP response by filtering out null annotations and meta fields from all content items.

    Args:
        response_dict: Dictionary representing MCP response with content list

    Returns:
        Cleaned response dictionary
    """
    if not isinstance(response_dict, dict):
        return response_dict

    cleaned_response = response_dict.copy()

    if "content" in cleaned_response and isinstance(cleaned_response["content"], list):
        cleaned_content = []
        for item in cleaned_response["content"]:
            cleaned_content.append(clean_mcp_response_content(item))
        cleaned_response["content"] = cleaned_content

    return cleaned_response
