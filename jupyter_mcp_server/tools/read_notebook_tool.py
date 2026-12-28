# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""List cells tool implementation."""

from pathlib import Path
from typing import Any, Literal

from jupyter_core.utils import ensure_async
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.models import SELECTOR_EXAMPLES, Notebook, compile_cell_selector
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import BaseTool, ServerMode
from jupyter_mcp_server.utils import get_notebook_model
from jupyter_mcp_server.utils import absolutize_under_root


def _describe_matches(
    notebook: Notebook,
    search: str | None,
    cell_type: Literal["code", "markdown", "raw"] | None,
) -> str:
    """Say how many cells pass the filters.

    Counted over the whole notebook, so the caller knows how many matches
    there are beyond the page it was handed.
    """
    matching = sum(cell.matches(search, cell_type) for cell in notebook.cells)
    filters = []
    if search:
        filters.append(f"search={search!r}")
    if cell_type is not None:
        filters.append(f"cell_type={cell_type!r}")
    return f"Cells matching the filters ({', '.join(filters)}): {matching}."


def _validate_selector(
    selector: str | None,
    search: str | None,
    cell_type: Literal["code", "markdown", "raw"] | None,
    limit: int = 0,
) -> None:
    """Reject invalid pagination bounds or a selector combined with the other filters.

    Done before the notebook is read, so a bad argument fails the same way in
    every server mode and without touching the document.
    """
    if limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")
    if not selector:
        return
    if search or cell_type is not None:
        given = []
        if search:
            given.append("search")
        if cell_type is not None:
            given.append("cell_type")
        raise ValueError(
            f"selector cannot be combined with {' or '.join(given)}: pass either selector "
            "or search/cell_type. Express the other conditions inside the selector instead, "
            f"e.g. {SELECTOR_EXAMPLES}"
        )
    compile_cell_selector(selector)


class ReadNotebookTool(BaseTool):
    """Tool to read a notebook and return index, source content, type, execution count of each cell."""

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        notebook_manager: NotebookManager | None = None,
        notebook_name: str = None,
        response_format: Literal["brief", "detailed"] = "brief",
        start_index: int = 0,
        limit: int = 20,
        search: str | None = None,
        cell_type: Literal["code", "markdown", "raw"] | None = None,
        selector: str | None = None,
        **kwargs,
    ) -> str:
        """Execute the read_notebook tool.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            contents_manager: Direct API access for JUPYTER_SERVER mode
            notebook_manager: Notebook manager instance
            notebook_name: Notebook identifier to read
            response_format: Response format (brief or detailed)
            start_index: Starting index for pagination (0-based)
            limit: Maximum number of items to return (0 means no limit)
            search: Only return cells whose source contains this text, ignoring case
            cell_type: Only return cells of this type
            selector: RFC 9535 JSONPath query over the notebook document (shaped like
                the .ipynb file, cell sources joined into one string) that selects
                elements of ``$.cells``. Mutually exclusive with search and cell_type.
            **kwargs: Additional parameters

        Returns:
            Formatted table with cell information

        Raises:
            ValueError: selector is combined with search or cell_type, is not valid
                JSONPath, or selects something other than cells.
        """
        _validate_selector(selector, search, cell_type, limit)

        if notebook_name not in notebook_manager:
            return f"Notebook '{notebook_name}' is not connected. All currently connected notebooks: {list(notebook_manager.list_all_notebooks().keys())}"

        if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
            # Local mode: try the live YDoc first (collaborative session), same
            # as every cell-mutation tool, so a read right after our own write
            # sees it instead of the on-disk copy the autosave hasn't flushed yet.
            notebook_path = notebook_manager.get_notebook_path(notebook_name)

            from jupyter_mcp_server.jupyter_extension.context import get_server_context

            context = get_server_context()
            serverapp = context.serverapp
            ydoc_path = notebook_path
            if serverapp and not Path(ydoc_path).is_absolute():
                ydoc_path = absolutize_under_root(serverapp, ydoc_path)

            nb_model = await get_notebook_model(serverapp, ydoc_path) if serverapp else None
            if nb_model:
                notebook = Notebook(**nb_model.as_dict())
            else:
                model = await ensure_async(
                    contents_manager.get(notebook_path, content=True, type="notebook")
                )
                if "content" not in model:
                    raise ValueError(f"Could not read notebook content from {notebook_path}")
                notebook = Notebook(**model["content"])
        elif mode == ServerMode.MCP_SERVER and notebook_manager is not None:
            # Remote mode: use WebSocket connection to Y.js document
            async with notebook_manager.get_notebook_connection(notebook_name) as notebook_content:
                notebook = Notebook(**notebook_content.as_dict())
        else:
            raise ValueError(f"Invalid mode or missing required clients: mode={mode}")

        # Index zero is the canonical first page of an empty collection, not a
        # position past it. Let Notebook.format_output render "Notebook is
        # empty" while keeping genuinely advanced offsets out of range.
        if start_index < 0 or (
            start_index >= len(notebook) and not (start_index == 0 and len(notebook) == 0)
        ):
            return f"Start index {start_index} is out of range. Notebook has {len(notebook)} cells."

        selected = notebook.select_cell_indices(selector) if selector else None

        header = f"Notebook {notebook_name} has {len(notebook)} cells."
        if selected is not None:
            header += f" Cells matching the selector ({selector!r}): {len(selected)}."
        elif search or cell_type is not None:
            header += " " + _describe_matches(notebook, search, cell_type)

        info_list = [header + "\n"]
        info_list.append(
            notebook.format_output(
                response_format=response_format,
                start_index=start_index,
                limit=limit,
                search=search,
                cell_type=cell_type,
                selected=selected,
            )
        )

        return "\n".join(info_list)
