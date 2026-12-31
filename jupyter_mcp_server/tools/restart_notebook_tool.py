# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Restart notebook tool implementation."""

import logging
from typing import Any

from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import BaseTool, ServerMode

logger = logging.getLogger(__name__)


class RestartNotebookTool(BaseTool):
    """Tool to restart the kernel for a specific notebook."""

    async def _report_restarted(self, kernel_id: str, notebook_name: str) -> None:
        """Tell the hooks a kernel restarted. Called only once one actually has."""
        # Nothing that ran is in the new kernel's memory: every cell reads as
        # not run from here on.
        from jupyter_mcp_server.reactive import ledger  # noqa: PLC0415

        ledger.forget(notebook_name)
        # Notebooks can share a kernel: the restart emptied it for all of them.
        if kernel_id:
            ledger.forget_kernel(str(kernel_id))
        await HookRegistry.get_instance().fire(
            HookEvent.KERNEL_LIFECYCLE,
            event_type="restarted",
            kernel_id=kernel_id,
            kernel_name=notebook_name,
        )

    async def _reprovision_kernel(
        self,
        kernel_manager: Any,
        notebook_manager: NotebookManager,
        notebook_name: str,
        session_manager: Any | None = None,
    ) -> str:
        """Start a fresh kernel, bind its notebook session, and rebind the manager.

        Used when the notebook's recorded kernel has been culled or was never
        created by the lazy ``use_notebook`` path, so the agent can self-heal
        instead of being stuck without an execution kernel.
        """
        try:
            notebook_path = notebook_manager.get_notebook_path(notebook_name)
            new_kernel_id = await kernel_manager.start_kernel(path=notebook_path)
            notebook_manager.add_notebook(
                notebook_name,
                {"id": new_kernel_id},
                server_url="local",
                token=None,
                path=notebook_path,
            )
        except Exception as e:
            logger.error(f"Failed to reprovision kernel for notebook '{notebook_name}': {e}")
            return (
                f"Failed to restart notebook '{notebook_name}': the kernel was no longer "
                f"available and reprovisioning failed: {e}"
            )

        session_warning = ""
        if session_manager is not None:
            try:
                session = await session_manager.create_session(
                    path=notebook_path,
                    kernel_id=new_kernel_id,
                    type="notebook",
                    name=notebook_path,
                )
                session_id = (
                    session.get("id") if isinstance(session, dict) else getattr(session, "id", None)
                )
                logger.info(
                    "Created Jupyter session '%s' for notebook '%s' with kernel '%s'",
                    session_id,
                    notebook_path,
                    new_kernel_id,
                )
            except Exception as e:
                logger.warning(
                    "Kernel %s was provisioned for notebook '%s', but its Jupyter "
                    "session could not be created: %s",
                    new_kernel_id,
                    notebook_path,
                    e,
                )
                session_warning = f" The Jupyter session could not be created: {e}"

        logger.info(f"Provisioned fresh kernel {new_kernel_id} for notebook '{notebook_name}'")
        await self._report_restarted(new_kernel_id, notebook_name)
        return (
            f"Notebook '{notebook_name}' kernel restarted successfully. No usable kernel "
            f"remained, so it was reprovisioned (new kernel '{new_kernel_id}'). Memory "
            f"state and imported packages have been cleared.{session_warning}"
        )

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
        notebook_name: str = None,
        **kwargs,
    ) -> str:
        """Execute the restart_notebook tool.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            kernel_manager: Kernel manager for JUPYTER_SERVER mode
            notebook_manager: Notebook manager instance
            notebook_name: Notebook identifier to restart
            **kwargs: Additional parameters

        Returns:
            Success message
        """
        if notebook_name not in notebook_manager:
            return f"Notebook '{notebook_name}' is not connected. All currently connected notebooks: {list(notebook_manager.list_all_notebooks().keys())}"

        if mode == ServerMode.JUPYTER_SERVER:
            # JUPYTER_SERVER mode: Use kernel_manager to restart the kernel
            if kernel_manager is None:
                return f"Failed to restart notebook '{notebook_name}': kernel_manager is required in JUPYTER_SERVER mode."

            # Get kernel ID from notebook_manager
            kernel_id = notebook_manager.get_code_sandbox_id(notebook_name)
            if not kernel_id:
                return await self._reprovision_kernel(
                    kernel_manager, notebook_manager, notebook_name, session_manager
                )

            # Self-heal a stale binding: if the recorded kernel no longer exists
            # (idle-culled on JupyterHub, or the single-user server was restarted),
            # provision a fresh kernel and rebind it instead of failing on a 404.
            if kernel_id not in kernel_manager:
                logger.info(
                    f"Kernel {kernel_id} for notebook '{notebook_name}' no longer exists; "
                    f"provisioning a fresh kernel."
                )
                return await self._reprovision_kernel(
                    kernel_manager, notebook_manager, notebook_name, session_manager
                )

            try:
                logger.info(
                    f"Restarting kernel {kernel_id} for notebook '{notebook_name}' in JUPYTER_SERVER mode"
                )
                await kernel_manager.restart_kernel(kernel_id)
            except Exception as e:
                # The kernel may have been culled between the liveness check and the
                # restart call; treat a now-missing kernel as a reprovision, not a failure.
                if kernel_id not in kernel_manager:
                    logger.info(
                        f"Kernel {kernel_id} for notebook '{notebook_name}' disappeared during "
                        f"restart; provisioning a fresh kernel."
                    )
                    return await self._reprovision_kernel(
                        kernel_manager, notebook_manager, notebook_name, session_manager
                    )
                logger.error(f"Failed to restart kernel {kernel_id}: {e}")
                return f"Failed to restart notebook '{notebook_name}': {e}"
            await self._report_restarted(kernel_id, notebook_name)
            return f"Notebook '{notebook_name}' kernel restarted successfully. Memory state and imported packages have been cleared."

        elif mode == ServerMode.MCP_SERVER:
            if notebook_manager.get_code_sandbox(notebook_name) is None:
                return (
                    f"Failed to restart notebook '{notebook_name}': it has no kernel "
                    "attached yet. Attach or start one with "
                    '`use_notebook(..., kernel_id="NEW")` or `use_sandbox`, or run a cell first.'
                )
            # MCP_SERVER mode: Use notebook_manager's restart_notebook method
            success = notebook_manager.restart_notebook(notebook_name)

            if success:
                await self._report_restarted(
                    notebook_manager.get_code_sandbox_id(notebook_name) or "unknown",
                    notebook_name,
                )
                return f"Notebook '{notebook_name}' kernel restarted successfully. Memory state and imported packages have been cleared."
            else:
                return f"Failed to restart notebook '{notebook_name}'. The kernel may not support restart operation."
        else:
            return f"Invalid mode: {mode}"
