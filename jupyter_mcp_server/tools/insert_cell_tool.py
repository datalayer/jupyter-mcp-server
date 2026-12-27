# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Insert cell tool implementation."""

from pathlib import Path
from typing import Any, Literal

import nbformat
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.models import Notebook, NotebookWindow
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import BaseTool, ServerMode
from jupyter_mcp_server.utils import (
    clean_notebook_outputs,
    get_notebook_model,
    resolve_notebook_connection,
    resolve_notebook_path,
)
from jupyter_mcp_server.utils import absolutize_under_root


class InsertCellTool(BaseTool):
    """Tool to insert a cell at a specified position."""

    def _validate_cell_insertion_params(
        self, cell_index: int, total_cells: int, cell_type: str
    ) -> int:
        """Validate and normalize cell insertion parameters.

        Args:
            cell_index: Target index for insertion (-1 for append)
            total_cells: Total number of cells in the notebook
            cell_type: Type of cell to insert

        Returns:
            Normalized actual_index for insertion

        Raises:
            IndexError: When cell_index is out of valid range
            ValueError: When cell_type is invalid
        """
        if cell_type not in ("code", "markdown", "raw"):
            raise ValueError(
                f"Invalid cell type {cell_type!r}; expected 'code', 'markdown', or 'raw'."
            )

        if cell_index < -1 or cell_index > total_cells:
            raise IndexError(
                f"Index {cell_index} is outside valid range [-1, {total_cells}]. "
                f"Use -1 to append at end."
            )

        # Normalize -1 to append position
        actual_index = cell_index if cell_index != -1 else total_cells
        return actual_index

    async def _insert_cell_ydoc(
        self,
        serverapp: Any,
        notebook_path: str,
        cell_index: int,
        cell_type: Literal["code", "markdown", "raw"],
        cell_source: str,
    ) -> tuple[Notebook, int, int]:
        """Insert cell using YDoc (collaborative editing mode).

        Args:
            serverapp: Jupyter ServerApp instance
            notebook_path: Path to the notebook
            cell_index: Index to insert at (-1 for append)
            cell_type: Type of cell to insert ("code", "markdown")
            cell_source: Source content for the cell

        Returns:
            Tuple of (notebook, actual_index, total_cells_after_insertion)

        Raises:
            IndexError: When cell_index is out of range
        """
        nb = await get_notebook_model(serverapp, notebook_path)

        if nb:
            # Notebook is open in collaborative mode, use YDoc
            total_cells = len(nb)

            # Validate insertion parameters
            actual_index = self._validate_cell_insertion_params(cell_index, total_cells, cell_type)

            nb.insert_cell(actual_index, cell_source, cell_type)

            return Notebook(**nb.as_dict()), actual_index, len(nb)
        else:
            # YDoc not available, use file operations
            return await self._insert_cell_file(notebook_path, cell_index, cell_type, cell_source)

    async def _insert_cell_file(
        self,
        notebook_path: str,
        cell_index: int,
        cell_type: Literal["code", "markdown", "raw"],
        cell_source: str,
    ) -> tuple[Notebook, int, int]:
        """Insert cell using file operations (non-collaborative mode).

        Args:
            notebook_path: Absolute path to the notebook
            cell_index: Index to insert at (-1 for append)
            cell_type: Type of cell to insert ("code", "markdown")
            cell_source: Source content for the cell

        Returns:
            Tuple of (notebook, actual_index, total_cells_after_insertion)

        Raises:
            IndexError: When cell_index is out of range
            ValueError: When cell_type is invalid
        """
        # Read notebook file
        with open(notebook_path, encoding="utf-8") as f:
            # as_version converts the major version only, so nbformat_minor stays
            # whatever the file declared.
            notebook = nbformat.read(f, as_version=4)

        # Clean any transient fields from existing outputs (kernel protocol field not in nbformat schema)
        clean_notebook_outputs(notebook)

        total_cells = len(notebook.cells)

        # Validate insertion parameters
        actual_index = self._validate_cell_insertion_params(cell_index, total_cells, cell_type)

        # Create and insert the cell using unified method
        # Create and insert the cell
        if cell_type == "code":
            new_cell = nbformat.v4.new_code_cell(source=cell_source or "")
        elif cell_type == "markdown":
            new_cell = nbformat.v4.new_markdown_cell(source=cell_source or "")
        elif cell_type == "raw":
            new_cell = nbformat.v4.new_raw_cell(source=cell_source or "")

        # Cell ids arrived in nbformat 4.5 and the constructors always attach one.
        # Writing it into an older notebook produces a file that its own schema
        # rejects, so drop it rather than silently upgrading the user's notebook.
        if notebook.nbformat_minor < 5:
            new_cell.pop("id", None)

        notebook.cells.insert(actual_index, new_cell)

        # Write back to file
        with open(notebook_path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)

        notebook = Notebook(**notebook)

        return notebook, actual_index, len(notebook.cells)

    async def _insert_cell_websocket(
        self,
        notebook_manager: NotebookManager,
        cell_index: int,
        cell_type: Literal["code", "markdown", "raw"],
        cell_source: str,
        notebook_name: str | None = None,
    ) -> tuple[Notebook, int, int]:
        """Insert cell using WebSocket connection (MCP_SERVER mode).

        Args:
            notebook_manager: Notebook manager instance
            cell_index: Index to insert at (-1 for append)
            cell_type: Type of cell to insert ("code", "markdown")
            cell_source: Source content for the cell
            notebook_name: Notebook to target; the currently activated one if None

        Returns:
            Tuple of (notebook, actual_index, total_cells_after_insertion)

        Raises:
            IndexError: When cell_index is out of range
            ValueError: When cell_type is invalid
        """
        async with resolve_notebook_connection(notebook_manager, notebook_name) as notebook:
            total_cells = len(notebook)

            # Validate insertion parameters
            actual_index = self._validate_cell_insertion_params(cell_index, total_cells, cell_type)

            # Use the unified insert_cell method pattern
            # The remote notebook should have: insert_cell(index, source, cell_type)
            notebook.insert_cell(actual_index, cell_source, cell_type)

            # Only the cells shown around the insertion are read.
            total = len(notebook)
            return (
                NotebookWindow.read(notebook, self._listing_start(actual_index, total), 10),
                actual_index,
                total,
            )

    @staticmethod
    def _listing_start(actual_index: int, total_cells: int) -> int:
        """Where the listing shown after an insertion starts."""
        if total_cells - actual_index < 5:
            return max(0, total_cells - 10)
        return max(0, actual_index - 5)

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        notebook_manager: NotebookManager | None = None,
        # Tool-specific parameters
        cell_index: int = None,
        cell_type: Literal["code", "markdown", "raw"] = None,
        cell_source: str = None,
        notebook_name: str | None = None,
        **kwargs,
    ) -> str:
        """Execute the insert_cell tool.

        This tool supports three modes of operation following a unified insertion pattern:

        1. JUPYTER_SERVER mode with YDoc (collaborative):
           - Checks if notebook is open in a collaborative session
           - Uses YDoc for real-time collaborative editing
           - Changes are immediately visible to all connected users
           - Operations protected by thread locks and YDoc transactions

        2. JUPYTER_SERVER mode without YDoc (file-based):
           - Falls back to direct file operations using nbformat
           - Suitable when notebook is not actively being edited

        3. MCP_SERVER mode (WebSocket):
           - Uses WebSocket connection to remote Jupyter server
           - Delegates to remote notebook's unified insert_cell method

        Thread Safety:
        - YDoc mode: Protected by thread lock + YDoc transaction (atomic)
        - File mode: No synchronization needed (single-threaded file I/O)
        - WebSocket mode: Remote server handles synchronization

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            sandbox_server_client: HTTP client for MCP_SERVER mode
            contents_manager: Direct API access for JUPYTER_SERVER mode
            notebook_manager: Notebook manager instance
            cell_index: Target index for insertion (0-based, -1 to append)
            cell_type: Type of cell ("code", "markdown")
            cell_source: Source content for the cell
            notebook_name: Notebook to target explicitly; the currently activated one if omitted
            **kwargs: Additional parameters

        Returns:
            Success message with surrounding cells info

        Raises:
            ValueError: When mode is invalid or required clients are missing
            IndexError: When cell_index is out of range
            ValueError: When cell_type is invalid
        """
        if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
            # JUPYTER_SERVER mode: Try YDoc first, fall back to file operations
            from jupyter_mcp_server.jupyter_extension.context import get_server_context

            context = get_server_context()
            serverapp = context.serverapp
            notebook_path, _ = resolve_notebook_path(notebook_manager, notebook_name)

            # Resolve to absolute path and enforce containment under root_dir
            if serverapp:
                notebook_path = absolutize_under_root(serverapp, notebook_path)

            if serverapp:
                # Try YDoc approach first (with thread safety and transactions)
                notebook, actual_index, new_total_cells = await self._insert_cell_ydoc(
                    serverapp, notebook_path, cell_index, cell_type, cell_source
                )
            else:
                # Fall back to file operations
                notebook, actual_index, new_total_cells = await self._insert_cell_file(
                    notebook_path, cell_index, cell_type, cell_source
                )

        elif mode == ServerMode.MCP_SERVER and notebook_manager is not None:
            # MCP_SERVER mode: Use WebSocket connection with unified insert_cell pattern
            notebook, actual_index, new_total_cells = await self._insert_cell_websocket(
                notebook_manager, cell_index, cell_type, cell_source, notebook_name
            )
        else:
            raise ValueError(f"Invalid mode or missing required clients: mode={mode}")

        info_list = [f"Cell inserted successfully at index {actual_index} ({cell_type})!"]
        info_list.append(f"Notebook now has {new_total_cells} cells, showing surrounding cells:")
        # Show context near the insertion
        start_index = self._listing_start(actual_index, new_total_cells)
        info_list.append(
            notebook.format_output(response_format="brief", start_index=start_index, limit=10)
        )
        return "\n".join(info_list)
