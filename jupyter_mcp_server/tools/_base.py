# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Base classes and enums for MCP tools."""

from abc import ABC, abstractmethod
from enum import Enum
from typing import Any

from jupyter_server_client import JupyterServerClient


class ServerMode(str, Enum):
    """Enum to indicate which server mode the tool is running in."""

    MCP_SERVER = "mcp_server"
    JUPYTER_SERVER = "jupyter_server"


def validate_cell_index(cell_index: int | None, total_cells: int) -> int:
    """Validate that a cell index is a non-negative 0-based position within range."""
    if (
        cell_index is None
        or isinstance(cell_index, bool)
        or cell_index < 0
        or cell_index >= total_cells
    ):
        raise ValueError(
            f"Cell index {cell_index} is out of range. Notebook has {total_cells} cells."
        )
    return cell_index


class BaseTool(ABC):
    """Abstract base class for all MCP tools.

    Each tool must implement the execute method which handles both
    MCP_SERVER mode (using HTTP clients) and JUPYTER_SERVER mode
    (using direct API access to serverapp managers).
    """

    def __init__(self):
        """Initialize the tool."""
        pass

    @abstractmethod
    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        **kwargs,
    ) -> Any:
        """Execute the tool logic.

        Args:
            mode: ServerMode indicating MCP_SERVER or JUPYTER_SERVER
            sandbox_server_client: JupyterServerClient for HTTP access (MCP_SERVER mode)
            contents_manager: Direct access to contents manager (JUPYTER_SERVER mode)
            kernel_manager: Direct access to kernel manager (JUPYTER_SERVER mode)
            kernel_spec_manager: Direct access to kernel spec manager (JUPYTER_SERVER mode)
            **kwargs: Tool-specific parameters

        Returns:
            Tool execution result (type varies by tool)
        """
        pass
