# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Use notebook tool implementation."""

import importlib.metadata
import inspect
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import nbformat
from jupyter_core.utils import ensure_async
from jupyter_server_client import JupyterServerClient, NotFoundError

from jupyter_mcp_server.config import NOTEBOOKS_YJS
from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.models import Notebook, NotebookWindow
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import BaseTool, ServerMode

logger = logging.getLogger(__name__)

COLLABORATION_EXTENSION = "jupyter-collaboration-extension"

# Verdict per document server URL, so the extension list is fetched once rather
# than on every use_notebook call. Only a verdict the probe actually reached is
# stored: a server does not change its installed extensions while it runs, but a
# probe that failed says nothing, and caching that silence would retire the
# warning for the rest of the process over one timeout.
_COLLABORATION_VERDICTS: dict[str, str | None] = {}


def _field(record: Any, name: str) -> Any:
    """Read a field from either a dict model or an object model."""
    if isinstance(record, dict):
        return record.get(name)
    return getattr(record, name, None)


#: The ``kernel_id`` a caller passes to ask for a fresh, isolated kernel
#: rather than attaching to (or adopting) one that already runs.
NEW_KERNEL_ID = "NEW"


def is_new_kernel_request(kernel_id: str | None) -> bool:
    """Whether ``kernel_id`` asks for a new kernel instead of naming one."""
    return isinstance(kernel_id, str) and kernel_id.strip().upper() == NEW_KERNEL_ID


async def _list_sessions(session_source: Any) -> list[Any]:
    """Every session a client can see, or nothing when it cannot say.

    A client without ``list_sessions`` says nothing about the server, which is
    not the same as saying the server has no sessions: the empty answer is
    returned as an empty list and every caller here treats it as silence. A
    probe that fails answers the same way, for the same reason.
    """
    list_sessions = getattr(session_source, "list_sessions", None)
    if list_sessions is None:
        return []
    try:
        sessions = list_sessions()
        if inspect.isawaitable(sessions):
            sessions = await sessions
    except Exception as error:
        # A probe that fails says nothing about the server, so it answers the
        # same way a missing API does: "nothing known".
        logger.warning("Could not inspect existing Jupyter sessions: %s", error)
        return []
    return list(sessions or ())


def _session_kernel_id_for_path(sessions: Iterable[Any], notebook_path: str) -> str | None:
    """The kernel id of the session already bound to ``notebook_path``, if any."""
    wanted = str(notebook_path).lstrip("/")
    for session in sessions or ():
        path = str(_field(session, "path") or "").lstrip("/")
        if path != wanted:
            continue
        kernel_id = _field(_field(session, "kernel"), "id")
        if kernel_id:
            return str(kernel_id)
    return None


def _active_code_sandbox(config: Any) -> Any | None:
    """The execution backend already selected with ``use_sandbox``, if any."""
    try:
        from jupyter_mcp_server.extensions import get_extension_manager

        get_active = getattr(get_extension_manager(), "get_active_code_sandbox", None)
        if get_active is None:
            return None
        return get_active(config, logger)
    except Exception as error:
        # An extension that cannot answer does not make use_notebook fail: the
        # notebook can still open without a backend, which is the same state
        # as no sandbox having been selected.
        logger.warning("Could not inspect the active code sandbox: %s", error)
        return None


async def _create_mcp_session(
    session_source: Any, notebook_path: str, kernel_id: str
) -> str | None:
    """Create the Jupyter session binding ``notebook_path`` to ``kernel_id``."""
    create_session = getattr(session_source, "create_session", None)
    if create_session is None:
        return None
    session = create_session(
        path=notebook_path,
        kernel={"id": kernel_id},
        session_type="notebook",
        name=notebook_path,
    )
    if inspect.isawaitable(session):
        session = await session
    return str(_field(session, "id") or "created")


def _major(version: str | None) -> int | None:
    """Leading integer of a version string, or None when it does not start with one."""
    head = str(version).split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _outdated_collaboration_warning(
    server_client: JupyterServerClient, server_url: str
) -> str | None:
    """Warn when the document server's collaboration stack predates ours.

    Returns None when the remote is current or its version could not be read: a
    probe that fails is not evidence of a match, so the caller stays silent
    rather than reporting a healthy server.

    The answer is cached under `server_url` after the first successful read. The
    lookup and the store sit either side of a synchronous request, so no other
    coroutine runs in between and a plain dict needs no lock here.
    """
    if server_url in _COLLABORATION_VERDICTS:
        return _COLLABORATION_VERDICTS[server_url]
    try:
        local = importlib.metadata.version("jupyter-collaboration")
        extensions = server_client.http_client.request(
            "GET", "/lab/api/extensions", timeout=10
        )
        remote = next(
            entry.get("installed_version")
            for entry in extensions
            if entry.get("name") == COLLABORATION_EXTENSION
        )
    except Exception as error:
        logger.debug("Could not read the document server's collaboration version: %s", error)
        return None
    local_major, remote_major = _major(local), _major(remote)
    if local_major is None or remote_major is None or remote_major >= local_major:
        _COLLABORATION_VERDICTS[server_url] = None
        return None
    warning = (
        f"[WARNING] The document server runs {COLLABORATION_EXTENSION} {remote}, older than "
        f"this MCP server's jupyter-collaboration {local}. Cell metadata written in place is "
        f"dropped before it reaches the saved notebook, so an executed cell loses its "
        f"execution_count and the file stops validating against nbformat. "
        f"See https://github.com/datalayer/jupyter-mcp-server/issues/263."
    )
    _COLLABORATION_VERDICTS[server_url] = warning
    return warning


def _create_suffix_error(notebook_path: str, mode: str) -> str | None:
    """Refuse to create a notebook at a path that is not a .ipynb file."""
    if mode == "create" and not notebook_path.endswith(".ipynb"):
        return (
            f"'{notebook_path}' is not a notebook path: a notebook to create "
            "must end in .ipynb."
        )
    return None


def _path_check_error(notebook_path: str, mode: str, entry_type: str | None) -> str | None:
    """Judge the directory entry the path names (None when it is absent).

    The parent directory listing already carries each entry's contents type
    (notebook, file, directory), so a directory or a plain file is refused
    without another request.
    """
    if mode == "connect":
        if entry_type is None:
            return (
                f"'{notebook_path}' not found in jupyter server, please check "
                "the notebook already exists."
            )
        if entry_type != "notebook":
            return (
                f"'{notebook_path}' is a {entry_type}, not a notebook: "
                "use_notebook opens .ipynb notebooks only."
            )
    elif mode == "create" and entry_type is not None:
        return (
            f"'{notebook_path}' already exists in jupyter server, please use a "
            "different path or use_mode='connect' to open it."
        )
    return None


class UseNotebookTool(BaseTool):
    """Tool to use (connect to or create) a notebook file."""

    async def _start_kernel_local(self, kernel_manager: Any, path: str | None = None):
        # Start a new kernel using local API
        kernel_id = await kernel_manager.start_kernel(path=path)
        logger.info(f"Started kernel '{kernel_id}', waiting for it to be ready...")

        # CRITICAL: Wait for the kernel to actually start and be ready
        # The start_kernel() call returns immediately, but kernel takes time to start
        import asyncio

        max_wait_time = 30  # seconds
        wait_interval = 0.5  # seconds
        elapsed = 0
        kernel_ready = False

        while elapsed < max_wait_time:
            try:
                # Get kernel model to check its state
                kernel_model = kernel_manager.get_kernel(kernel_id)
                if kernel_model is not None:
                    # Kernel exists, check if it's ready
                    # In Jupyter, we can try to get connection info which indicates readiness
                    try:
                        kernel_manager.get_connection_info(kernel_id)
                        kernel_ready = True
                        logger.info(f"Kernel '{kernel_id}' is ready (took {elapsed:.1f}s)")
                        break
                    except:
                        # Connection info not available yet, kernel still starting
                        pass
            except Exception as e:
                logger.debug(f"Waiting for kernel to start: {e}")

            await asyncio.sleep(wait_interval)
            elapsed += wait_interval

        if not kernel_ready:
            logger.warning(
                f"Kernel '{kernel_id}' may not be fully ready after {max_wait_time}s wait"
            )

        return {"id": kernel_id}

    async def _check_path_http(
        self, sandbox_server_client: JupyterServerClient, notebook_path: str, mode: str
    ) -> tuple[bool, str | None]:
        """Check the path names a notebook (connect) or a free .ipynb path (create), over HTTP."""
        suffix_error = _create_suffix_error(notebook_path, mode)
        if suffix_error is not None:
            return False, suffix_error
        path = Path(notebook_path)
        try:
            parent_path = path.parent.as_posix() if path.parent.as_posix() != "." else ""
            dir_contents = sandbox_server_client.contents.list_directory(parent_path)
            entry_type = next(
                (file.type for file in dir_contents if file.name == path.name), None
            )
            error = _path_check_error(notebook_path, mode, entry_type)
            return error is None, error
        except NotFoundError:
            parent_dir = (
                path.parent.as_posix() if path.parent.as_posix() != "." else "root directory"
            )
            return (
                False,
                f"'{parent_dir}' not found in jupyter server, please check the directory path already exists.",
            )
        except Exception as e:
            return False, f"Failed to check the path '{notebook_path}': {e}"

    async def _check_path_local(
        self, contents_manager: Any, notebook_path: str, mode: str
    ) -> tuple[bool, str | None]:
        """Check the path names a notebook (connect) or a free .ipynb path (create), in-process."""
        suffix_error = _create_suffix_error(notebook_path, mode)
        if suffix_error is not None:
            return False, suffix_error
        path = Path(notebook_path)
        try:
            parent_path = str(path.parent) if str(path.parent) != "." else ""

            # Get directory contents using local API
            model = await ensure_async(
                contents_manager.get(parent_path, content=True, type="directory")
            )

            entry_type = next(
                (
                    item.get("type")
                    for item in model.get("content", [])
                    if item["name"] == path.name
                ),
                None,
            )
            error = _path_check_error(notebook_path, mode, entry_type)
            return error is None, error
        except Exception as e:
            parent_dir = str(path.parent) if str(path.parent) != "." else "root directory"
            return False, f"'{parent_dir}' not found in jupyter server: {e}"

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        session_manager: Any | None = None,
        notebook_manager: NotebookManager | None = None,
        # Tool-specific parameters
        notebook_name: str | None = None,
        notebook_path: str | None = None,
        use_mode: Literal["connect", "create"] = "connect",
        kernel_id: str | None = None,
        code_sandbox_url: str | None = None,
        code_sandbox_token: str | None = None,
        auth_headers: dict[str, str] | None = None,
        **kwargs,
    ) -> str:
        """Execute the use_notebook tool.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            sandbox_server_client: HTTP client for MCP_SERVER mode
            contents_manager: Direct API access for JUPYTER_SERVER mode
            kernel_manager: Direct kernel manager for JUPYTER_SERVER mode
            session_manager: Session manager for creating kernel-notebook associations
            notebook_manager: Notebook manager instance
            notebook_name: Optional unique identifier for the notebook (defaults to notebook_path)
            notebook_path: Path to the notebook file
            use_mode: "connect" or "create"
            kernel_id: Optional specific kernel ID
            code_sandbox_url: Code sandbox URL for HTTP mode
            code_sandbox_token: Code sandbox token for HTTP mode
            **kwargs: Additional parameters

        Returns:
            Success message with notebook information
        """
        if not notebook_path:
            return (
                "notebook_path is required for use_notebook. "
                "Use 'use_notebook_by_name' to activate an already-connected notebook by name."
            )

        if not notebook_name:
            if notebook_manager is not None:
                for existing_name, _ in notebook_manager:
                    if notebook_manager.get_notebook_path(existing_name) == notebook_path:
                        notebook_name = existing_name
                        break
            if not notebook_name:
                notebook_name = notebook_path
        # Check server connectivity (HTTP mode only).
        #
        # Only when a Jupyter server is actually what holds the documents.
        # `get_status()` asks for `/api/status`, which exists on a Jupyter
        # server and nowhere else — so when the documents come from another
        # provider, or code runs in a sandbox that is not a Jupyter, this
        # precheck fails against a URL that was never meant to answer it and
        # the tool reports "Failed to connect the Jupyter server" for a server
        # it does not need. Nothing downstream uses that client in those
        # setups: the document goes over the provider's own collaboration
        # endpoint, and execution through the sandbox.
        from jupyter_mcp_server.config import get_config

        config = get_config()
        needs_jupyter = (
            config.document_provider == "jupyter" and not config.uses_sandbox_variant()
        )
        if (
            mode == ServerMode.MCP_SERVER
            and sandbox_server_client is not None
            and needs_jupyter
        ):
            try:
                sandbox_server_client.get_status()
            except Exception as e:
                return f"Failed to connect the Jupyter server: {e}"

        # In split setups, contents operations use the document server and its auth.
        # When the URLs match, sandbox_server_client already targets the document server.
        document_server_client = sandbox_server_client
        document_auth_headers = auth_headers
        if mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
            from jupyter_mcp_server.config import get_config

            config = get_config()
            if config.document_url and config.document_url != config.code_sandbox_url:
                from jupyter_mcp_server.server_context import ServerContext

                context = ServerContext.get_instance()
                document_server_client = context.document_server_client
                document_auth_headers = context.document_auth_headers

        # Check the path exists.
        #
        # Only on a Jupyter server, where a notebook is a file inside a
        # directory and both can be listed. A document provider that addresses
        # notebooks by identifier has neither: the check lists the "parent
        # directory" of an identifier, gets a 404, and reports "'root
        # directory' not found in jupyter server" for a notebook that exists
        # and is about to open perfectly well. The provider answers whether
        # the document exists when the collaboration session is requested,
        # which is the authoritative check anyway.
        if config.document_provider != "jupyter":
            path_ok, error_msg = True, None
        elif mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
            path_ok, error_msg = await self._check_path_local(
                contents_manager, notebook_path, use_mode
            )
        elif mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
            path_ok, error_msg = await self._check_path_http(
                document_server_client, notebook_path, use_mode
            )
        else:
            return f"Invalid mode or missing required clients: mode={mode}"

        if not path_ok:
            return error_msg

        info_list = []

        # A pre-5 collaboration server applies an in-place scalar write to a cell
        # as a deletion of that key, so execute_cell's execution_count never
        # reaches the saved notebook and nbformat then rejects it. That is
        # about Yjs rooms: a notebook opened in a Loro room does not go through
        # jupyter-collaboration, whatever version the document server has.
        if (
            mode == ServerMode.MCP_SERVER
            and document_server_client is not None
            and config.document_provider == "jupyter"
            and config.notebook_toolset == NOTEBOOKS_YJS
        ):
            outdated = _outdated_collaboration_warning(
                document_server_client, config.document_url or config.code_sandbox_url
            )
            if outdated is not None:
                info_list.append(outdated)

        # Check if notebook already in notebook_manager (Cober all cases)
        if notebook_name in notebook_manager:
            if use_mode == "create":
                if notebook_manager.get_notebook_path(notebook_name) == notebook_path:
                    return f"Notebook '{notebook_name}'(path: {notebook_path}) is already created. DO NOT CREATE AGAIN."
                else:
                    return f"Notebook '{notebook_name}' is already used. Use different notebook_name to create a new notebook on {notebook_path}."
            else:
                if notebook_manager.get_notebook_path(notebook_name) == notebook_path:
                    bound = notebook_manager.get_code_sandbox_id(notebook_name)
                    wants_kernel_switch = (
                        kernel_id is not None
                        and not config.uses_sandbox_variant()
                        and (is_new_kernel_request(kernel_id) or kernel_id != bound)
                    )
                    if not wants_kernel_switch:
                        if notebook_name == notebook_manager.get_current_notebook():
                            # Answer the question the caller is really asking —
                            # "what is this notebook running on?" — instead of
                            # only refusing. Agents that were told nothing here
                            # went on to detach and reconnect just to find out.
                            state = (
                                f"It runs on execution backend '{bound}'."
                                if bound
                                else "No execution backend is attached yet; the first execution attaches one"
                                " (the active sandbox, if one is selected with 'use_sandbox')."
                            )
                            ignored = ""
                            if kernel_id and config.uses_sandbox_variant():
                                ignored = (
                                    f" The kernel_id '{kernel_id}' you passed was not applied — a"
                                    " connected notebook keeps its backend. To run on a specific"
                                    " sandbox, select it with 'use_sandbox' instead; re-attaching"
                                    " is not required."
                                )
                            return (
                                f"Notebook '{notebook_name}' is already connected — no need to"
                                f" call use_notebook again. {state}{ignored}"
                            )
                        else:
                            # the only correct case.
                            info_list.append(
                                f"[INFO] Reactivating notebook '{notebook_name}' and deactivating '{notebook_manager.get_current_notebook()}'."
                            )
                            notebook_manager.set_current_notebook(notebook_name)
                    else:
                        # Switch the connected notebook to the requested kernel (#329).
                        request_new_kernel = is_new_kernel_request(kernel_id)
                        target_kernel_id = None if request_new_kernel else kernel_id

                        if mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
                            from jupyter_mcp_server.utils import create_code_sandbox

                            if target_kernel_id is not None:
                                kernels = sandbox_server_client.kernels.list_kernels()
                                kernel_exists = any(
                                    kernel.id == target_kernel_id for kernel in kernels
                                )
                                if not kernel_exists:
                                    return (
                                        f"Kernel '{target_kernel_id}' not found in jupyter server, please "
                                        "check whether the kernel already exists using 'list_kernels' tool."
                                    )
                                kernel = create_code_sandbox(
                                    config,
                                    logger,
                                    path=notebook_path,
                                    code_sandbox_id=target_kernel_id,
                                )
                                bound_kernel_id = str(getattr(kernel, "id", target_kernel_id))
                                info_list.append(
                                    f"[INFO] Switched notebook '{notebook_name}' to kernel '{bound_kernel_id}'."
                                )
                            else:
                                kernel = create_code_sandbox(
                                    config,
                                    logger,
                                    path=notebook_path,
                                    code_sandbox_id=None,
                                    ignore_active=True,
                                )
                                bound_kernel_id = str(getattr(kernel, "id", "new"))
                                info_list.append(
                                    f"[INFO] Switched notebook '{notebook_name}' to a new isolated kernel '{bound_kernel_id}'."
                                )

                            session_source = getattr(sandbox_server_client, "sessions", None)
                            if session_source is not None:
                                sessions = await _list_sessions(session_source)
                                session_kernel_id = _session_kernel_id_for_path(
                                    sessions, notebook_path
                                )
                                if session_kernel_id is None:
                                    try:
                                        created_session = await _create_mcp_session(
                                            session_source, notebook_path, bound_kernel_id
                                        )
                                    except Exception as error:
                                        info_list.append(
                                            f"[WARNING] Kernel connected, but its Jupyter session "
                                            f"could not be created: {error}"
                                        )
                                    else:
                                        if created_session is not None:
                                            info_list.append(
                                                f"[INFO] Created Jupyter session '{created_session}' "
                                                f"for notebook '{notebook_path}'."
                                            )

                            notebook_manager.set_code_sandbox(notebook_name, kernel)

                        elif mode == ServerMode.JUPYTER_SERVER and kernel_manager is not None:
                            if target_kernel_id is not None:
                                kernel_exists = False
                                get_kernel = getattr(kernel_manager, "get_kernel", None)
                                if callable(get_kernel):
                                    kernel_exists = get_kernel(target_kernel_id) is not None
                                if not kernel_exists and hasattr(
                                    kernel_manager, "__contains__"
                                ):
                                    kernel_exists = target_kernel_id in kernel_manager
                                if not kernel_exists:
                                    return f"Kernel '{target_kernel_id}' not found in local kernel manager."
                                kernel = {"id": target_kernel_id}
                                bound_kernel_id = target_kernel_id
                                info_list.append(
                                    f"[INFO] Switched notebook '{notebook_name}' to kernel '{bound_kernel_id}'."
                                )
                            else:
                                kernel = await self._start_kernel_local(
                                    kernel_manager, path=notebook_path
                                )
                                bound_kernel_id = kernel["id"]
                                info_list.append(
                                    f"[INFO] Switched notebook '{notebook_name}' to a new isolated kernel '{bound_kernel_id}'."
                                )

                            notebook_manager.set_code_sandbox(notebook_name, kernel)

                            if session_manager is not None:
                                sessions = await _list_sessions(session_manager)
                                session_kernel_id = _session_kernel_id_for_path(
                                    sessions, notebook_path
                                )
                                if session_kernel_id is None:
                                    try:
                                        session_dict = await session_manager.create_session(
                                            path=notebook_path,
                                            kernel_id=bound_kernel_id,
                                            type="notebook",
                                            name=notebook_path,
                                        )
                                        info_list.append(
                                            f"[INFO] Created Jupyter session "
                                            f"'{session_dict.get('id')}' for notebook '{notebook_path}'."
                                        )
                                    except Exception as error:
                                        info_list.append(
                                            f"[WARNING] Kernel connected, but its Jupyter session "
                                            f"could not be created: {error}"
                                        )

                        if notebook_name != notebook_manager.get_current_notebook():
                            info_list.append(
                                f"[INFO] Reactivating notebook '{notebook_name}' and deactivating '{notebook_manager.get_current_notebook()}'."
                            )
                            notebook_manager.set_current_notebook(notebook_name)
                else:
                    return f"The path '{notebook_path}' is not the correct path for notebook '{notebook_name}'. Do you mean connect to '{notebook_manager.get_notebook_path(notebook_name)}'?"
        # add new notebook to notebook_manager
        else:
            # `kernel_id=NEW` is a request, not an id: it names no kernel to
            # look up but asks for an isolated one.
            request_new_kernel = is_new_kernel_request(kernel_id)
            if request_new_kernel:
                kernel_id = None

            # Reject an unknown kernel_id before anything is created, so a
            # refused call does not leave a notebook file behind that blocks
            # the retry with "already exists" (#532).
            if (
                mode == ServerMode.MCP_SERVER
                and sandbox_server_client is not None
                and kernel_id is not None
                # The Jupyter kernel list can only vouch for a Jupyter
                # kernel; another variant's sandbox is resolved below.
                and not config.uses_sandbox_variant()
            ):
                kernels = sandbox_server_client.kernels.list_kernels()
                if not any(kernel.id == kernel_id for kernel in kernels):
                    return (
                        f"Kernel '{kernel_id}' not found in jupyter server, please "
                        "check whether the kernel already exists using 'list_kernels' tool."
                    )
            elif mode == ServerMode.JUPYTER_SERVER and kernel_manager is not None and kernel_id:
                kernel_exists = False
                get_kernel = getattr(kernel_manager, "get_kernel", None)
                if callable(get_kernel):
                    kernel_exists = get_kernel(kernel_id) is not None
                if not kernel_exists and hasattr(kernel_manager, "__contains__"):
                    kernel_exists = kernel_id in kernel_manager
                if not kernel_exists:
                    return f"Kernel '{kernel_id}' not found in local kernel manager."

            # Create notebook if needed
            # This runs before the kernel and the Jupyter session below, which are
            # both pointed at notebook_path and so need the file to exist already.
            if use_mode == "create":
                # Build the notebook with nbformat's constructors rather than a
                # raw dict so the format version and the per-cell `id` stay
                # consistent: nbformat 4.5 requires a unique `id` on every cell,
                # and new_markdown_cell()/new_notebook() assign the id and stamp
                # the matching nbformat_minor for us. Hand-writing the dict is how
                # a cell ended up without an `id` under nbformat_minor 5 (see #338)
                # and, on main, a downgrade to nbformat_minor 4 that drops cell ids
                # entirely. This also matches insert_cell, which already uses
                # nbformat.v4.new_code_cell().
                content = nbformat.v4.new_notebook(
                    cells=[
                        nbformat.v4.new_markdown_cell(
                            "New Notebook Created by Jupyter MCP Server"
                        )
                    ]
                )
                if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
                    # Use local API to create notebook
                    await ensure_async(
                        contents_manager.new(
                            model={"type": "notebook", "content": content, "format": "json"},
                            path=notebook_path,
                        )
                    )
                elif mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
                    # Creating a notebook is a state-changing PUT to /api/contents,
                    # which Jupyter's XSRF protection guards. Under password auth the
                    # injected session carries the _xsrf cookie but not the matching
                    # X-XSRFToken header, and the cookie alone fails the check
                    # ("'_xsrf' argument missing from POST"). Echo the token the
                    # caller just read from the live cookie jar, so a rotated cookie
                    # cannot go stale. Token auth has no _xsrf cookie and satisfies
                    # XSRF via its own header, so nothing happens there.
                    xsrf_token = (document_auth_headers or {}).get("X-XSRFToken")
                    session = getattr(
                        getattr(document_server_client, "http_client", None), "session", None
                    )
                    if xsrf_token and session is not None:
                        session.headers["X-XSRFToken"] = xsrf_token
                    document_server_client.contents.create_notebook(notebook_path, content=content)

            # Which client can answer "what is running here?".
            #
            # Only Jupyter exposes sessions; a non-Jupyter sandbox variant
            # resolves its own backend, so it is left out and the checks below
            # find nothing to object to.
            session_source = None
            if (
                mode == ServerMode.MCP_SERVER
                and sandbox_server_client is not None
                and not config.uses_sandbox_variant()
            ):
                session_source = getattr(sandbox_server_client, "sessions", None)
            elif mode == ServerMode.JUPYTER_SERVER:
                session_source = session_manager

            sessions: list[Any] = []
            if use_mode == "connect" and session_source is not None:
                sessions = await _list_sessions(session_source)
            session_kernel_id = _session_kernel_id_for_path(sessions, notebook_path)

            # A caller who already ran `use_sandbox` has named the notebook's
            # execution backend. Bind that exact client before anything can
            # create a second kernel.
            active_sandbox = None
            if kernel_id is None and not request_new_kernel:
                active_sandbox = _active_code_sandbox(config)

            # Create/connect the backend according to the server mode.
            if mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
                if kernel_id is not None:
                    from jupyter_mcp_server.utils import create_code_sandbox

                    kernel = create_code_sandbox(
                        config, logger, path=notebook_path, code_sandbox_id=kernel_id
                    )
                    bound_kernel_id = str(getattr(kernel, "id", kernel_id))
                    info_list.append(f"[INFO] Connected to kernel '{bound_kernel_id}'.")

                    # A session is what lets JupyterLab find this kernel for the
                    # notebook. The caller named the kernel, so the session is
                    # part of honouring that choice; an existing binding is left
                    # alone.
                    if not config.uses_sandbox_variant():
                        if session_kernel_id is None:
                            if session_source is not None:
                                try:
                                    created_session = await _create_mcp_session(
                                        session_source, notebook_path, bound_kernel_id
                                    )
                                except Exception as error:
                                    info_list.append(
                                        f"[WARNING] Kernel connected, but its Jupyter session "
                                        f"could not be created: {error}"
                                    )
                                else:
                                    if created_session is not None:
                                        info_list.append(
                                            f"[INFO] Created Jupyter session '{created_session}' "
                                            f"for notebook '{notebook_path}'."
                                        )
                        elif session_kernel_id == bound_kernel_id:
                            info_list.append(
                                f"[INFO] Existing Jupyter session already binds "
                                f"'{notebook_path}' to kernel '{bound_kernel_id}'."
                            )
                        else:
                            info_list.append(
                                f"[WARNING] Existing Jupyter session for '{notebook_path}' uses "
                                f"kernel '{session_kernel_id}', not requested kernel "
                                f"'{bound_kernel_id}'."
                            )
                elif request_new_kernel:
                    from jupyter_mcp_server.utils import create_code_sandbox

                    kernel = create_code_sandbox(
                        config,
                        logger,
                        path=notebook_path,
                        code_sandbox_id=None,
                        ignore_active=True,
                    )
                    info_list.append(
                        f"[INFO] Started a new isolated kernel '{kernel.id}'."
                    )
                elif active_sandbox is not None:
                    kernel = active_sandbox
                    label = (
                        getattr(kernel, "id", None)
                        or getattr(kernel, "name", None)
                        or type(kernel).__name__
                    )
                    info_list.append(
                        f"[INFO] Notebook execution will use the active code sandbox "
                        f"'{label}' selected with 'use_sandbox'."
                    )
                elif session_kernel_id is not None and use_mode == "connect":
                    # The notebook is already open on a live kernel. Trigger
                    # use_sandbox as part of opening it, so the MCP side and
                    # JupyterLab share one execution state instead of starting
                    # a second kernel.
                    from jupyter_mcp_server.utils import create_code_sandbox

                    kernel = create_code_sandbox(
                        config, logger, path=notebook_path, code_sandbox_id=session_kernel_id
                    )
                    info_list.append(
                        f"[INFO] Triggered 'use_sandbox' for the existing Jupyter session; "
                        f"notebook execution will use kernel '{session_kernel_id}'."
                    )
                elif config.code_sandbox_id:
                    from jupyter_mcp_server.utils import create_code_sandbox

                    kernel = create_code_sandbox(
                        config,
                        logger,
                        path=notebook_path,
                        code_sandbox_id=config.code_sandbox_id,
                    )
                    info_list.append(f"[INFO] Connected to kernel '{kernel.id}'.")
                elif config.start_new_code_sandbox:
                    from jupyter_mcp_server.utils import create_code_sandbox

                    kernel = create_code_sandbox(config, logger, path=notebook_path)
                    info_list.append(f"[INFO] Connected to kernel '{kernel.id}'.")
                else:
                    kernel = None
                    info_list.append(
                        "[INFO] Notebook opened. No active sandbox or Jupyter session was "
                        "found, so no kernel was created; a kernel can be attached on first "
                        "execution."
                    )
            elif mode == ServerMode.JUPYTER_SERVER and kernel_manager is not None:
                # JUPYTER_SERVER mode: use the local kernel/session managers.
                if kernel_id:
                    # Existence was already verified before the notebook was created.
                    kernel = {"id": kernel_id}
                    info_list.append(f"[INFO] Connected to kernel '{kernel_id}'.")

                    if session_kernel_id is None and session_manager is not None:
                        try:
                            session_dict = await session_manager.create_session(
                                path=notebook_path,
                                kernel_id=kernel_id,
                                type="notebook",
                                name=notebook_path,
                            )
                            info_list.append(
                                f"[INFO] Created Jupyter session "
                                f"'{session_dict.get('id')}' for notebook '{notebook_path}'."
                            )
                        except Exception as error:
                            info_list.append(
                                f"[WARNING] Kernel connected, but its Jupyter session "
                                f"could not be created: {error}"
                            )
                    elif session_kernel_id == kernel_id:
                        info_list.append(
                            f"[INFO] Existing Jupyter session already binds "
                            f"'{notebook_path}' to kernel '{kernel_id}'."
                        )
                    elif session_kernel_id is not None:
                        info_list.append(
                            f"[WARNING] Existing Jupyter session for '{notebook_path}' uses "
                            f"kernel '{session_kernel_id}', not requested kernel '{kernel_id}'."
                        )
                elif request_new_kernel:
                    kernel = await self._start_kernel_local(kernel_manager, path=notebook_path)
                    kernel_id = kernel["id"]
                    info_list.append(
                        f"[INFO] Started a new isolated kernel '{kernel_id}'."
                    )
                    if session_manager is not None:
                        try:
                            session_dict = await session_manager.create_session(
                                path=notebook_path,
                                kernel_id=kernel_id,
                                type="notebook",
                                name=notebook_path,
                            )
                            info_list.append(
                                f"[INFO] Created Jupyter session "
                                f"'{session_dict.get('id')}' for notebook '{notebook_path}'."
                            )
                        except Exception as error:
                            info_list.append(
                                f"[WARNING] Kernel started, but its Jupyter session "
                                f"could not be created: {error}"
                            )
                elif active_sandbox is not None:
                    kernel = active_sandbox
                    label = (
                        getattr(kernel, "id", None)
                        or getattr(kernel, "name", None)
                        or type(kernel).__name__
                    )
                    info_list.append(
                        f"[INFO] Notebook execution will use the active code sandbox "
                        f"'{label}' selected with 'use_sandbox'."
                    )
                elif session_kernel_id is not None and use_mode == "connect":
                    kernel = {"id": session_kernel_id}
                    kernel_id = session_kernel_id
                    info_list.append(
                        f"[INFO] Triggered 'use_sandbox' for the existing Jupyter session; "
                        f"notebook execution will use kernel '{session_kernel_id}'."
                    )
                elif use_mode == "create":
                    # Creating a notebook is already an explicit request for a
                    # fresh local kernel; connect mode remains lazy.
                    kernel = await self._start_kernel_local(kernel_manager, path=notebook_path)
                    kernel_id = kernel["id"]
                    info_list.append(f"[INFO] Connected to kernel '{kernel_id}'.")
                    if session_manager is not None:
                        try:
                            session_dict = await session_manager.create_session(
                                path=notebook_path,
                                kernel_id=kernel_id,
                                type="notebook",
                                name=notebook_path,
                            )
                            logger.info(
                                "Created Jupyter session '%s' for notebook '%s' with kernel '%s'",
                                session_dict.get("id"),
                                notebook_path,
                                kernel_id,
                            )
                        except Exception as error:
                            info_list.append(
                                f"[WARNING] Kernel started, but its Jupyter session "
                                f"could not be created: {error}"
                            )
                else:
                    kernel = None
                    info_list.append(
                        "[INFO] Notebook opened. No active sandbox or Jupyter session was "
                        "found, so no kernel was created; a kernel can be attached on first "
                        "execution."
                    )

            # Add notebook to notebook_manager
            if mode == ServerMode.MCP_SERVER and code_sandbox_url:
                from jupyter_mcp_server.config import get_config

                # The notebook and its collaboration session live on the
                # document server.
                config = get_config()
                notebook_manager.add_notebook(
                    notebook_name,
                    kernel,
                    server_url=config.document_url,
                    token=config.document_token,
                    path=notebook_path,
                )
            elif mode == ServerMode.JUPYTER_SERVER and kernel_manager is not None:
                notebook_manager.add_notebook(
                    notebook_name, kernel, server_url="local", token=None, path=notebook_path
                )
            else:
                return f"Invalid configuration: mode={mode}, code_sandbox_url={code_sandbox_url}, kernel_manager={kernel_manager is not None}"

            notebook_manager.set_current_notebook(notebook_name)
            info_list.append(f"[INFO] Successfully activate notebook '{notebook_name}'.")

        # Every refusal above has returned by now, so the notebook is active.
        await HookRegistry.get_instance().fire(
            HookEvent.KERNEL_LIFECYCLE,
            event_type="started",
            kernel_id=notebook_manager.get_code_sandbox_id(notebook_name) or "unknown",
            kernel_name=notebook_name,
        )

        await append_notebook_preview_and_open_ui(
            mode=mode,
            info_list=info_list,
            notebook_path=notebook_path,
            contents_manager=contents_manager,
            notebook_manager=notebook_manager,
            code_sandbox_url=code_sandbox_url,
            code_sandbox_token=code_sandbox_token,
            auth_headers=auth_headers,
        )
        return "\n".join(info_list)


async def append_notebook_preview_and_open_ui(
    mode: ServerMode,
    info_list: list[str],
    notebook_path: str | None,
    contents_manager: Any | None = None,
    notebook_manager: NotebookManager | None = None,
    code_sandbox_url: str | None = None,
    code_sandbox_token: str | None = None,
    auth_headers: dict[str, str] | None = None,
) -> None:
    """Append a brief cell overview and optionally open the notebook in JupyterLab UI."""
    try:
        notebook: Notebook | None = None
        if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None and notebook_path:
            model = await ensure_async(
                contents_manager.get(notebook_path, content=True, type="notebook")
            )
            if "content" in model:
                notebook = Notebook(**model["content"])
            else:
                notebook = Notebook()

        elif mode == ServerMode.MCP_SERVER and notebook_manager is not None:
            async with notebook_manager.get_current_connection() as notebook_content:
                # Only the cells shown are read.
                notebook = NotebookWindow.read(notebook_content, 0, 20)

        if notebook is not None:
            info_list.append(f"\nNotebook has {len(notebook)} cells.")
            info_list.append(f"Showing first {min(20, len(notebook))} cells:\n")
            info_list.append(
                notebook.format_output(response_format="brief", start_index=0, limit=20)
            )
    except Exception as e:
        # The notebook is active either way; the preview is a courtesy.
        # But a failure here (e.g. the collaborative document did not
        # sync) is the one every cell tool will hit next, so say so now
        # instead of reporting a silent success.
        logger.warning(f"Failed to get notebook summary: {e}")
        info_list.append(f"\n[WARNING] Could not load notebook preview: {e}")

    if not notebook_path:
        return

    # Check if we should open in JupyterLab UI (when JupyterLab mode is
    # enabled and the user opted in, since opening activates the tab)
    try:
        from jupyter_mcp_server.config import get_config
        from jupyter_mcp_server.jupyter_extension.context import get_server_context

        context = get_server_context()

        if context.is_jupyterlab_mode() and get_config().open_notebook_in_ui:
            logger.info(
                f"JupyterLab mode enabled, attempting to open notebook '{notebook_path}' in JupyterLab UI"
            )

            base_url = None
            token = None

            if mode == ServerMode.JUPYTER_SERVER and context.serverapp is not None:
                base_url = context.serverapp.connection_url
                token = context.serverapp.token
            elif mode == ServerMode.MCP_SERVER:
                config = get_config()
                if config.document_url and config.document_url != config.code_sandbox_url:
                    base_url = config.document_url
                    token = config.resolved_document_token()
                elif code_sandbox_url:
                    base_url = code_sandbox_url
                    token = code_sandbox_token

            if base_url and token:
                try:
                    from jupyter_mcp_tools.client import MCPToolsClient

                    async with MCPToolsClient(base_url=base_url, token=token) as client:
                        execution_result = await client.execute_tool(
                            tool_id="docmanager_open",
                            parameters={"path": notebook_path},
                        )

                        if execution_result.get("success"):
                            logger.info(
                                "Successfully opened notebook '%s' in JupyterLab UI",
                                notebook_path,
                            )
                        else:
                            logger.warning(
                                f"Failed to open notebook in JupyterLab UI: {execution_result}"
                            )

                except ImportError:
                    logger.warning(
                        "jupyter_mcp_tools not available, skipping JupyterLab UI opening"
                    )
                except Exception as e:
                    logger.warning(f"Failed to open notebook in JupyterLab UI: {e}")
            else:
                logger.warning(
                    "No valid base_url or token available for opening notebook in JupyterLab UI"
                )
    except Exception as e:
        logger.debug(f"Could not check JupyterLab mode: {e}")
