# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Auto-enrollment functionality for Jupyter MCP Server."""

import logging
from typing import Any

from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.use_notebook_tool import (
    NEW_KERNEL_ID,
    UseNotebookTool,
    _list_sessions,
    _session_kernel_id_for_path,
)

logger = logging.getLogger(__name__)


async def auto_enroll_document(
    config: Any,
    notebook_manager: NotebookManager,
    use_notebook_tool: UseNotebookTool,
    server_context: Any,
) -> None:
    """Automatically enroll the configured document_id as a managed notebook.

    Handles kernel creation/connection based on configuration:
    - If code_sandbox_id is provided: Connect to that specific kernel
    - If start_new_code_sandbox is True: Create a new kernel
    - If both are False/None: Enroll notebook WITHOUT kernel (notebook-only mode)

    Args:
        config: JupyterMCPConfig instance with configuration parameters
        notebook_manager: NotebookManager instance for managing notebooks
        use_notebook_tool: UseNotebookTool instance for enrolling notebooks
        server_context: ServerContext instance with server state
    """
    # Check if document_id is configured and not already managed
    if not config.document_id:
        logger.debug("No document_id configured, skipping auto-enrollment")
        return

    if "default" in notebook_manager:
        logger.debug("Default notebook already enrolled, skipping auto-enrollment")
        return

    # Check if we should skip kernel creation entirely
    if not config.code_sandbox_id and not config.start_new_code_sandbox:
        # Enroll notebook without kernel - just register the notebook path
        try:
            logger.info(
                f"Auto-enrolling document '{config.document_id}' without kernel (notebook-only mode)"
            )
            # Add notebook to manager without kernel
            notebook_manager.add_notebook(
                "default",
                None,  # No kernel
                server_url=config.document_url,
                token=config.document_token,
                path=config.document_id,
            )
            notebook_manager.set_current_notebook("default")
            logger.info(
                f"Auto-enrollment result: Successfully enrolled notebook 'default' at path '{config.document_id}' without kernel."
            )
            return
        except Exception as e:
            logger.warning(f"Failed to auto-enroll document without kernel: {e}")
            return

    # Otherwise, enroll with kernel
    try:
        # Determine kernel_id based on configuration
        kernel_id_to_use = None
        if config.code_sandbox_id:
            # User explicitly provided a kernel ID to connect to
            kernel_id_to_use = config.code_sandbox_id
            logger.info(
                f"Auto-enrolling document '{config.document_id}' with existing kernel '{kernel_id_to_use}'"
            )
        elif config.start_new_code_sandbox:
            # Reuse a live Jupyter session on this notebook first; otherwise ask
            # use_notebook_tool to start a new startup kernel.
            uses_sandbox = getattr(config, "uses_sandbox_variant", None)
            is_sandbox_variant = callable(uses_sandbox) and uses_sandbox()
            session_source = None
            if (
                server_context.mode == ServerMode.MCP_SERVER
                and server_context.sandbox_server_client is not None
                and not is_sandbox_variant
            ):
                session_source = getattr(server_context.sandbox_server_client, "sessions", None)
            elif server_context.mode == ServerMode.JUPYTER_SERVER:
                session_source = server_context.session_manager

            session_kernel_id = None
            if session_source is not None:
                sessions = await _list_sessions(session_source)
                session_kernel_id = _session_kernel_id_for_path(sessions, config.document_id)

            if session_kernel_id is not None:
                kernel_id_to_use = None
                logger.info(
                    f"Auto-enrolling document '{config.document_id}' reusing existing session kernel '{session_kernel_id}'"
                )
            else:
                kernel_id_to_use = NEW_KERNEL_ID
                logger.info(f"Auto-enrolling document '{config.document_id}' with new kernel")

        # Use the use_notebook_tool to properly enroll the notebook with kernel
        result = await use_notebook_tool.execute(
            mode=server_context.mode,
            sandbox_server_client=server_context.sandbox_server_client,
            notebook_name="default",
            notebook_path=config.document_id,
            use_mode="connect",
            kernel_id=kernel_id_to_use,
            contents_manager=server_context.contents_manager,
            kernel_manager=server_context.kernel_manager,
            session_manager=server_context.session_manager,
            notebook_manager=notebook_manager,
            code_sandbox_url=config.code_sandbox_url if config.code_sandbox_url != "local" else None,
            code_sandbox_token=config.code_sandbox_token,
            auth_headers=server_context.code_sandbox_auth_headers or None,
        )
        logger.info(f"Auto-enrollment result: {result}")
    except Exception as e:
        logger.warning(
            f"Failed to auto-enroll document: {e}. You can manually use it with use_notebook tool."
        )
