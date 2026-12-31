# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The reactive tools: run a cell, and what reads from it re-runs.

What is here is the part around :mod:`jupyter_mcp_server.reactive`: reading
the notebook's code cells the way every cell tool reads them, in the two
server modes, and walking a plan one cell at a time through
:class:`~jupyter_mcp_server.tools.ExecuteCellTool`, the path ``execute_cell``
runs a cell by. Nothing else reaches the kernel: the analysis reads source,
and a run of *n* cells is *n* executions.

@module jupyter_mcp_server.tools.reactive_tool
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from jupyter_core.utils import ensure_async
from mcp.types import ImageContent

from jupyter_mcp_server.reactive import (
    FAILED,
    FRESH,
    NOT_RUN,
    STALE,
    Graph,
    ReactiveError,
    State,
    build,
    describe,
    digest_of,
    ledger,
    states,
)
from jupyter_mcp_server.tools._base import ServerMode

#: Runs the cell at an index and answers its outputs, as ``execute_cell``
#: does, and whether the run failed, as the ledger was told.
RunCell = Callable[[int], Awaitable[tuple[list[Any], bool]]]
#: Reads the ids of the notebook's cells, in order.
ReadIds = Callable[[], Awaitable[list[str]]]

#: What an output starts with when the run did not end well: a refused
#: request, a lost kernel, a timeout. These are the server's own words, with
#: their colon; a cell that prints exactly them reads as failed, which stops
#: a reaction rather than running one on a doubt.
_FAILURE_PREFIXES = ("[ERROR:", "[ERROR reading outputs:", "[TIMEOUT ERROR:", "[TIMEOUT at ")
#: An exception of the cell's own code, as a kernel renders it: a rule, then
#: the traceback. A traceback the cell printed itself has no rule above it.
_TRACEBACK = "Traceback (most recent call last)"


def source_text(source: Any) -> str:
    """A cell's source as one string, however the notebook holds it."""
    if source is None:
        return ""
    if isinstance(source, str):
        return source
    if isinstance(source, (list, tuple)):
        return "".join(str(line) for line in source)
    to_py = getattr(source, "to_py", None)  # a shared text
    if callable(to_py):
        return source_text(to_py())
    return str(source)


def failed(outputs: Sequence[Any]) -> bool:
    """Whether the outputs of a run say it raised, timed out or was refused."""
    for output in outputs:
        if not isinstance(output, str):
            continue
        if output.startswith(_FAILURE_PREFIXES):
            return True
        if output.lstrip().startswith("-----") and _TRACEBACK in output:
            return True
    return False


def notebook_and_kernel(notebook_manager: Any, notebook_name: str | None) -> tuple[str, str]:
    """What the ledger keeps a notebook's runs by: its name, and its kernel."""
    name = notebook_name
    if name is None and notebook_manager is not None:
        name = notebook_manager.get_current_notebook()
    name = name or "default"
    kernel = ""
    if notebook_manager is not None:
        try:
            kernel = notebook_manager.get_code_sandbox_id(name) or ""
        except Exception:  # no kernel bound yet is an empty id
            kernel = ""
    return name, str(kernel)


def _triples(cells: Any) -> list[tuple[str, str, str]]:
    """``(cell_type, id, source)`` of each cell of a notebook's cell list."""
    found = []
    for cell in cells:
        getter = cell.get
        found.append(
            (str(getter("cell_type") or ""), str(getter("id") or ""), source_text(getter("source")))
        )
    return found


async def read_cells(
    *,
    mode: Any,
    contents_manager: Any = None,
    notebook_manager: Any = None,
    notebook_name: str | None = None,
) -> list[tuple[str, str, str]]:
    """``(cell_type, id, source)`` of every cell of the notebook, in order.

    Read where the cell tools read: the shared document when the notebook is
    open in one, the file otherwise, the room connection in ``MCP_SERVER``
    mode. Outputs are not read where the document lets a cell be read
    without them.
    """
    from jupyter_mcp_server.utils import (
        absolutize_under_root,
        get_notebook_model,
        resolve_notebook_connection,
        resolve_notebook_path,
    )

    def of_model(model: Any) -> list[tuple[str, str, str]]:
        shared = getattr(getattr(model, "_doc", None), "ycells", None)
        if shared is not None:
            return _triples(shared)
        return _triples(model[index] for index in range(len(model)))

    if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
        from jupyter_mcp_server.jupyter_extension.context import get_server_context

        notebook_path, _ = resolve_notebook_path(notebook_manager, notebook_name)
        if not notebook_path:
            raise ValueError(
                "No active notebook. Use the use_notebook tool to activate a notebook first."
            )
        serverapp = get_server_context().serverapp
        shared_path = notebook_path
        if serverapp and not Path(shared_path).is_absolute():
            shared_path = absolutize_under_root(serverapp, shared_path)
        model = await get_notebook_model(serverapp, shared_path) if serverapp else None
        if model is not None:
            return of_model(model)
        held = await ensure_async(
            contents_manager.get(notebook_path, content=True, type="notebook")
        )
        if "content" not in held:
            raise ValueError(f"Could not read notebook content from {notebook_path}")
        return _triples(held["content"].get("cells", []))
    if mode == ServerMode.MCP_SERVER and notebook_manager is not None:
        async with resolve_notebook_connection(notebook_manager, notebook_name) as notebook:
            return of_model(notebook)
    raise ValueError(f"Invalid mode or missing required clients: mode={mode}")


def code_cells(cells: Sequence[tuple[str, str, str]]) -> list[tuple[int, str, str]]:
    """The code cells as the graph takes them: ``(index, id, source)``."""
    return [
        (index, key, source)
        for index, (cell_type, key, source) in enumerate(cells)
        if cell_type == "code"
    ]


def stale_cells(graph: Graph, found: Sequence[State]) -> list[dict[str, Any]]:
    """The cells whose output does not hold: stale, or failed."""
    return [
        {
            "cell_index": graph.cells[position].index,
            "cell_id": _id(graph, position),
            "status": state.status,
            "reason": state.reason,
        }
        for position, state in enumerate(found)
        if state.status in (STALE, FAILED)
    ]


def stale_note(
    cells: Sequence[tuple[str, str, str]], notebook: str, kernel: str, index: int | None = None
) -> str:
    """One line saying which outputs are stale, or nothing.

    What ``read_cell`` and ``read_notebook`` add to what they answer. Costs a
    dictionary lookup when nothing ran on the notebook's kernel, which is
    every notebook the reactive question does not arise for.

    Args:
        index: Speak of this cell only.
    """
    runs = ledger.runs(notebook, kernel)
    if not runs:
        return ""
    try:
        graph = build(code_cells(cells))
    except ReactiveError:
        return ""
    found = states(graph, runs, ledger.dropped(notebook, kernel))
    if index is not None:
        position = graph.position(index)
        if position is None or found[position].status not in (STALE, FAILED):
            return ""
        return (
            f"[STALE OUTPUT: {found[position].reason} Run it again with reactive_run_cell "
            "or execute_cell.]"
        )
    stale = [
        str(graph.cells[position].index)
        for position, state in enumerate(found)
        if state.status in (STALE, FAILED)
    ]
    if not stale:
        return ""
    return (
        f"Stale outputs: cell{'s' if len(stale) > 1 else ''} {', '.join(stale)}. Each ran "
        "before a cell it reads from changed or ran again; reactive_graph says why, "
        "reactive_run_stale runs them again."
    )


def cell_id_of(graph: Graph, position: int) -> str:
    """The notebook id of the cell at a graph position, empty when it has none."""
    key = graph.cells[position].key
    return "" if key.startswith("index:") else key


_id = cell_id_of


class RunAnswer(list):
    """What a reactive tool answers: the facts as text, then the images.

    A list, so the images of the cells that ran stay content blocks a client
    can show; `data` is the same answer as an object, for
    ``structuredContent``.
    """

    def __init__(self, data: dict[str, Any], images: Sequence[ImageContent] = ()) -> None:
        super().__init__([json.dumps(data, indent=2, default=str), *images])
        self.data = data


def shape(value: Any) -> Any:
    """The structured answer of a reactive tool."""
    return value.data if isinstance(value, RunAnswer) else {"result": value}


def _shown(outputs: Sequence[Any], images: list[ImageContent]) -> list[Any]:
    """Outputs for the answer's text: an image is named here and sent beside it."""
    shown: list[Any] = []
    for output in outputs:
        if isinstance(output, ImageContent):
            images.append(output)
            shown.append(f"[{output.mime_type} image: content block {len(images)}]")
        else:
            shown.append(output)
    return shown


async def walk(
    graph: Graph,
    positions: Sequence[int],
    *,
    run_cell: RunCell,
    read_ids: ReadIds,
    images: list[ImageContent],
) -> tuple[list[dict[str, Any]], str]:
    """Run the cells at `positions`, in that order, until one fails.

    Each cell, the first too, is looked up again by its id before it runs:
    the notebook is shared, and a cell inserted above since the plan was
    made, or while the cells before were running, moves every index after
    it.

    Returns:
        One entry for each cell that ran, and the sentence saying why the
        walk stopped early, empty when it did not.
    """
    ran: list[dict[str, Any]] = []
    for step, position in enumerate(positions):
        cell = graph.cells[position]
        index = cell.index
        if not cell.key.startswith("index:"):
            ids = await read_ids()
            if cell.key not in ids:
                return ran, (
                    f"The run stopped before cell {cell.key!r}, which was removed "
                    "from the notebook meanwhile."
                )
            index = ids.index(cell.key)
        outputs, broke = await run_cell(index)
        ran.append(
            {
                "cell_index": index,
                "cell_id": _id(graph, position),
                "status": "error" if broke else "ok",
                "outputs": _shown(outputs, images),
            }
        )
        if broke:
            left = len(positions) - step - 1
            return ran, (
                f"Cell {index} failed"
                + (
                    f", so the {left} cell{'s' if left > 1 else ''} after it "
                    f"{'were' if left > 1 else 'was'} not run."
                    if left
                    else "."
                )
            )
    return ran, ""


def graph_of(
    cells: Sequence[tuple[str, str, str]], notebook: str, kernel: str
) -> tuple[Graph, list[State]]:
    """The graph of a notebook's cells and the state of each."""
    graph = build(code_cells(cells))
    return graph, states(graph, ledger.runs(notebook, kernel), ledger.dropped(notebook, kernel))


def position_of(graph: Graph, cells: Sequence[tuple[str, str, str]], index: int) -> int:
    """The graph position of the cell at a notebook index, a code cell."""
    if not 0 <= index < len(cells):
        raise ValueError(f"Cell index {index} is out of range. Notebook has {len(cells)} cells.")
    position = graph.position(index)
    if position is None:
        raise ReactiveError(
            f"Cell {index} is a {cells[index][0]} cell: only code cells run, and only "
            "they are in the graph."
        )
    return position


def graph_answer(graph: Graph, found: Sequence[State]) -> dict[str, Any]:
    """What ``reactive_graph`` answers."""
    answer = describe(graph, found)
    counts = dict.fromkeys((FRESH, STALE, FAILED, NOT_RUN), 0)
    for state in found:
        counts[state.status] += 1
    answer["stale"] = [entry["cell_index"] for entry in stale_cells(graph, found)]
    answer["counts"] = counts
    refused = len(graph.refused)
    answer["message"] = (
        f"{len(graph.cells)} code cell{'s' if len(graph.cells) != 1 else ''}: "
        f"{counts[FRESH]} fresh, {counts[STALE]} stale, {counts[FAILED]} failed, "
        f"{counts[NOT_RUN]} not run on this kernel."
        + (
            f" {refused} cell{'s' if refused > 1 else ''} cannot run reactively: see "
            "`refused`, `conflicts` and `cycles`."
            if refused
            else ""
        )
    )
    return answer


__all__ = [
    "ReactiveError",
    "RunAnswer",
    "cell_id_of",
    "code_cells",
    "digest_of",
    "failed",
    "graph_answer",
    "graph_of",
    "notebook_and_kernel",
    "position_of",
    "read_cells",
    "shape",
    "source_text",
    "stale_cells",
    "stale_note",
    "walk",
]
