# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Unuse notebook tool implementation."""

import logging
from typing import Any

from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import BaseTool, ServerMode

logger = logging.getLogger(__name__)


class UnuseNotebookTool(BaseTool):
    """Tool to unuse from a notebook and release its resources"""

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        notebook_manager: NotebookManager | None = None,
        # Tool-specific parameters
        notebook_name: str = None,
        **kwargs,
    ) -> str:
        """Execute the unuse_notebook tool.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            kernel_manager: Kernel manager for JUPYTER_SERVER mode (optional kernel shutdown)
            notebook_manager: Notebook manager instance
            notebook_name: Notebook identifier to disconnect
            **kwargs: Additional parameters

        Returns:
            Success message
        """
        if notebook_name not in notebook_manager:
            return f"Notebook '{notebook_name}' is not connected. All currently connected notebooks: {list(notebook_manager.list_all_notebooks().keys())}"
        # Removing stops its kernel through the connection it was bound with.
        notebook_manager.ensure_bound_to_caller(notebook_name)

        # Get info about which notebook was current
        current_notebook = notebook_manager.get_current_notebook()
        was_current = current_notebook == notebook_name
        released_id = notebook_manager.get_code_sandbox_id(notebook_name) or "unknown"

        if mode == ServerMode.JUPYTER_SERVER:
            # JUPYTER_SERVER mode: Optionally shutdown kernel before removing
            # Note: In JUPYTER_SERVER mode, kernel lifecycle is managed by kernel_manager
            # We only remove the reference in notebook_manager, the actual kernel
            # continues to run unless explicitly shutdown

            kernel_id = notebook_manager.get_code_sandbox_id(notebook_name)
            if kernel_id and kernel_manager:
                try:
                    logger.info(
                        f"Notebook '{notebook_name}' is being unused in JUPYTER_SERVER mode. Kernel {kernel_id} remains running."
                    )
                    # Optional: Uncomment to shutdown kernel when unused
                    # await kernel_manager.shutdown_kernel(kernel_id)
                    # logger.info(f"Kernel {kernel_id} shutdown successfully")
                except Exception as e:
                    logger.warning(f"Note: Could not access kernel {kernel_id}: {e}")

            success = notebook_manager.remove_notebook(notebook_name)

        elif mode == ServerMode.MCP_SERVER:
            # MCP_SERVER mode: Use notebook_manager's remove_notebook method
            # which handles JupyterKernelClient cleanup automatically
            success = notebook_manager.remove_notebook(notebook_name)
        else:
            return f"Invalid mode: {mode}"

        if success:
            still_in_use = released_id != "unknown" and any(
                notebook_manager.get_code_sandbox_id(other_name) == released_id
                for other_name in notebook_manager.list_all_notebooks()
            )
            if not still_in_use:
                await HookRegistry.get_instance().fire(
                    HookEvent.KERNEL_LIFECYCLE,
                    event_type="stopped",
                    kernel_id=released_id,
                    kernel_name=notebook_name,
                )
            message = f"Notebook '{notebook_name}' unused successfully."

            if was_current:
                new_current = notebook_manager.get_current_notebook()
                if new_current:
                    message += f" Current notebook switched to '{new_current}'."
                else:
                    message += " No notebooks remaining."

            return message
        else:
            return f"Notebook '{notebook_name}' was not found."
