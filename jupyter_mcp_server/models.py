# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

from collections.abc import Collection
from functools import cache
from itertools import islice
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from jupyter_mcp_server.utils import cell_source_text, normalize_cell_source, safe_extract_outputs


class DocumentCodeSandbox(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # `provider` is what this field was called before v1.3.2; the /connect payload
    # of an older client still names it that way.
    document_provider: str = Field(validation_alias=AliasChoices("document_provider", "provider"))
    document_url: str | None = None
    document_id: str
    document_token: str
    code_sandbox_url: str
    code_sandbox_id: str
    code_sandbox_token: str
    allowed_jupyter_tools: str | None = None


class Cell(BaseModel):
    """Notebook cell information as returned by the MCP server"""

    index: Annotated[int, Field(default=0)]
    cell_type: Annotated[Literal["raw", "code", "markdown"], Field(default="raw")]
    source: Annotated[Any, Field(default=[])]
    metadata: Annotated[Any, Field(default={})]
    id: Annotated[str, Field(default="")]
    execution_count: Annotated[int | None, Field(default=None)]
    outputs: Annotated[Any, Field(default=[])]
    # nbformat 4 attachments of a markdown or raw cell (name -> mime bundle).
    attachments: Annotated[dict[str, Any] | None, Field(default=None)]

    def get_source(self, response_format: Literal["raw", "readable"] = "readable"):
        """Get the cell source in the requested format"""
        source = normalize_cell_source(self.source)
        if response_format == "raw":
            return source
        elif response_format == "readable":
            return "\n".join([line.rstrip("\n") for line in source])

    def get_outputs(self, response_format: Literal["raw", "readable"] = "readable"):
        """Get the cell output in the requested format"""
        if response_format == "raw":
            return self.outputs
        elif response_format == "readable":
            return safe_extract_outputs(self.outputs)

    def get_overview(self) -> str:
        """Get the cell overview(First Line and Lines)"""
        source = normalize_cell_source(self.source)
        if len(source) == 0:
            return ""
        first_line = source[0].rstrip("\n")
        if len(source) > 1:
            first_line += f"...({len(source) - 1} lines hidden)"
        return first_line

    def matches(
        self,
        search: str | None = None,
        cell_type: Literal["code", "markdown", "raw"] | None = None,
    ) -> bool:
        """Whether the cell passes the `read_notebook` filters.

        Args:
            search: Text the cell source must contain, ignoring case. Empty or
                None matches every cell.
            cell_type: Type the cell must have. None matches every type.
        """
        if cell_type is not None and self.cell_type != cell_type:
            return False
        if search:
            return search.casefold() in self.get_source("readable").casefold()
        return True


@cache
def _selector_env() -> Any:
    """The JSONPath environment selectors are compiled in.

    RFC 9535 only: strict mode turns off python-jsonpath's non-standard
    extensions (`in`, `contains`, `=~`, keys selectors, ...) so a selector that
    works here works with any conforming JSONPath implementation. Imported on
    first use, which keeps it off the server's startup path.
    """
    from jsonpath import JSONPathEnvironment

    return JSONPathEnvironment(strict=True)


SELECTOR_EXAMPLES = (
    "code cells containing read_csv: "
    "$.cells[?@.cell_type == 'code' && search(@.source, 'read_csv')]; "
    "cells tagged mycustomtag: $.cells[?@.metadata.tags[?@ == 'mycustomtag']]"
)


class CellSelectorError(ValueError):
    """A `read_notebook` selector that is not valid JSONPath or does not select cells."""


def compile_cell_selector(selector: str) -> Any:
    """Compile an RFC 9535 JSONPath selector, raising CellSelectorError if invalid."""
    from jsonpath import JSONPathError

    try:
        return _selector_env().compile(selector)
    except JSONPathError as e:
        # The library's message carries a caret diagram of where parsing stopped;
        # its first line is the reason.
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        raise CellSelectorError(
            f"Invalid selector {selector!r}: {reason}. The selector must be an RFC 9535 "
            f"JSONPath query over the notebook document, selecting elements of $.cells. "
            f"Examples - {SELECTOR_EXAMPLES}"
        ) from e


class Notebook(BaseModel):
    cells: Annotated[list[Cell], Field(default=[])]
    metadata: Annotated[dict, Field(default={})]
    nbformat: Annotated[int, Field(default=4)]
    nbformat_minor: Annotated[int, Field(default=4)]

    def __len__(self) -> int:
        """Return the number of cells in the notebook"""
        return len(self.cells)

    def __getitem__(self, key) -> Cell | list[Cell]:
        """Support indexing and slicing operations on cells"""
        return self.cells[key]

    def selector_document(self) -> dict[str, Any]:
        """The notebook as the JSON document a `read_notebook` selector runs against.

        It is shaped like the .ipynb file (nbformat 4), so `$.cells[...]` reads
        the way the file does, with one normalization: each cell's `source` is a
        single string even when the notebook stores it as a list of lines (the
        lines joined as nbformat joins them, trailing newlines kept), so
        `search(@.source, ...)` sees the whole cell source and `@.source ==`
        compares against the exact text of the file. Markdown and raw cells
        carry their `attachments` when the file has them.
        """
        cells = []
        for cell in self.cells:
            entry: dict[str, Any] = {
                "id": cell.id,
                "cell_type": cell.cell_type,
                "metadata": cell.metadata if cell.metadata is not None else {},
                "source": cell_source_text(cell.source),
            }
            if cell.cell_type == "code":
                entry["execution_count"] = cell.execution_count
                entry["outputs"] = cell.outputs if cell.outputs is not None else []
            elif cell.attachments is not None:
                entry["attachments"] = cell.attachments
            cells.append(entry)
        return {
            "cells": cells,
            "metadata": self.metadata,
            "nbformat": self.nbformat,
            "nbformat_minor": self.nbformat_minor,
        }

    def select_cell_indices(self, selector: str) -> list[int]:
        """Notebook indices of the cells an RFC 9535 JSONPath selector selects.

        The selector is evaluated against :meth:`selector_document` and must
        select cells, i.e. nodes at `$['cells'][<index>]`. Indices come back
        sorted and without duplicates.

        Raises:
            CellSelectorError: The selector is not valid JSONPath, or it selects
                something other than a cell (a cell's source, the notebook
                metadata, ...).
        """
        from jsonpath import JSONPathError

        path = compile_cell_selector(selector)
        indices: set[int] = set()
        try:
            for match in path.finditer(self.selector_document()):
                parts = match.parts
                if len(parts) != 2 or parts[0] != "cells" or not isinstance(parts[1], int):
                    raise CellSelectorError(
                        f"Selector {selector!r} selected {match.path}, which is not a cell. "
                        f"A selector must select elements of $.cells (the notebook's cells, "
                        f"as in the .ipynb file), e.g. {SELECTOR_EXAMPLES}"
                    )
                indices.add(parts[1])
        except JSONPathError as e:
            raise CellSelectorError(f"Could not evaluate selector {selector!r}: {e}") from e
        return sorted(indices)

    def format_output(
        self,
        response_format: Literal["brief", "detailed"] = "brief",
        start_index: int = 0,
        limit: int = 0,
        search: str | None = None,
        cell_type: Literal["code", "markdown", "raw"] | None = None,
        selected: Collection[int] | None = None,
        index_offset: int = 0,
    ):
        """
        Format notebook output based on response format and range parameters.
        Args:
            response_format: Format of the response ("brief" or "detailed")
            start_index: Starting index for cell range (default: 0)
            limit: Maximum number of cells to show (default: 0 means no limit)
            search: Only show cells whose source contains this text, ignoring case
            cell_type: Only show cells of this type
            selected: Only show cells at these notebook indices (as returned by
                :meth:`select_cell_indices`). None means no restriction.
            index_offset: The notebook index of this object's first cell, when it
                holds only some of the notebook's cells (see `NotebookWindow`).
        Returns:
            Formatted output string
        """
        if start_index < 0:
            raise ValueError(f"start_index must be >= 0, got {start_index}")
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")

        # Determine the range of cells to display
        total_cells = len(self.cells)
        if total_cells == 0:
            return "Notebook is empty"

        # Walk the cells from start_index on, keeping their notebook index, so
        # a filtered listing still shows positions the cell tools accept.
        # limit caps the cells shown, not the cells scanned.
        selected_set = set(selected) if selected is not None else None
        candidates = (
            (index, cell)
            for index, cell in enumerate(
                self.cells[start_index:], start=start_index + index_offset
            )
            if cell.matches(search, cell_type) and (selected_set is None or index in selected_set)
        )
        cells_to_show = list(islice(candidates, limit or None))
        if len(cells_to_show) == 0:
            if search or cell_type is not None or selected_set is not None:
                return "No matching cells in the specified range"
            return "No cells in the specified range"

        if response_format == "brief":
            # Generate TSV table for brief format using get_overview
            from jupyter_mcp_server.utils import format_TSV

            headers = ["Index", "Type", "Count", "First Line"]
            rows = []

            for absolute_idx, cell in cells_to_show:
                execution_count = cell.execution_count if cell.execution_count else "N/A"
                overview = cell.get_overview()

                rows.append([absolute_idx, cell.cell_type, execution_count, overview])

            return format_TSV(headers, rows)

        elif response_format == "detailed":
            info_list = []
            for absolute_idx, cell in cells_to_show:
                info_list.append(
                    f"=====Cell {absolute_idx} | type: {cell.cell_type} | execution count: {cell.execution_count if cell.execution_count else 'N/A'}=====\n"
                )
                info_list.append(cell.get_source("readable"))
                info_list.append("\n\n")

            return "\n".join(info_list)


class NotebookWindow(Notebook):
    """Some consecutive cells of a notebook, listed under their notebook indices.

    What a tool shows after an edit is a few cells around it. Read from a
    shared notebook, only those cells are converted, however long the
    notebook is and however large its outputs are.
    """

    #: The notebook index of the first cell held.
    offset: Annotated[int, Field(default=0)]
    #: The number of cells of the whole notebook.
    total: Annotated[int, Field(default=0)]

    @classmethod
    def read(cls, notebook: Any, start_index: int = 0, limit: int = 0) -> "NotebookWindow":
        """The `limit` cells of a shared notebook from `start_index` on (all
        of them from there when `limit` is 0)."""
        total = len(notebook)
        start = max(0, min(start_index, total))
        stop = total if not limit else min(total, start + limit)
        return cls(
            cells=[Cell(**notebook[index]) for index in range(start, stop)],
            offset=start,
            total=total,
        )

    def __len__(self) -> int:
        return self.total

    def format_output(
        self,
        response_format: Literal["brief", "detailed"] = "brief",
        start_index: int = 0,
        limit: int = 0,
        **filters: Any,
    ):
        return super().format_output(
            response_format=response_format,
            start_index=max(0, start_index - self.offset),
            limit=limit,
            index_offset=self.offset,
            **filters,
        )
