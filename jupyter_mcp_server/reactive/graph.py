# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The dependency graph of a notebook's code cells, and which are stale.

A cell depends on the cell that defines a name it reads. The graph is built
from the cells as they are now, at each call: the only thing kept between
calls is each cell's analysis, by the hash of its source, so building is one
hash a cell and a few dictionary lookups a name.

Two rules make the graph a plan a run can follow:

* **one definition per name.** When two cells define a name, which one a
  third cell reads depends on the order they happened to run in. Those cells
  are refused, in a sentence naming the name and the cells;
* **no cycles.** Cells that read each other's names have no order to run in.

*Stale* is said from the graph and the ledger of what ran
(:mod:`~jupyter_mcp_server.reactive.ledger`): a cell is stale when its source
changed since it ran, when a cell it depends on ran after it, or when a cell
it depends on is itself stale, failed or has not run.

@module jupyter_mcp_server.reactive.graph
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jupyter_mcp_server.reactive.analysis import BUILTINS, CellAnalysis, analyze, digest_of

#: The most code cells a notebook may have for the reactive tools to work on
#: it. Past it they answer a sentence instead of a graph.
MAX_CELLS = 1000

#: What a cell's output is, against what ran.
FRESH = "fresh"
STALE = "stale"
FAILED = "failed"
NOT_RUN = "not_run"


class ReactiveError(ValueError):
    """Why the reactive tools refuse, in a sentence worth showing an agent."""


@dataclass(frozen=True)
class Cell:
    """One code cell of the notebook."""

    #: Where the cell is in the notebook, markdown cells counted.
    index: int
    #: The cell's id; ``index:<n>`` in a notebook older than nbformat 4.5.
    key: str
    analysis: CellAnalysis


@dataclass
class Graph:
    """The code cells of a notebook and what each reads from the others."""

    cells: list[Cell]
    #: For each cell (by position in `cells`), the positions it reads from.
    parents: list[set[int]]
    #: For each cell, the positions that read from it.
    children: list[set[int]]
    #: Name -> the positions of the cells that define it.
    definers: dict[str, list[int]]
    #: Position -> the sentences that refuse the cell.
    refused: dict[int, list[str]] = field(default_factory=dict)
    #: The groups of cells that read from each other, as positions.
    cycles: list[list[int]] = field(default_factory=list)
    #: The names more than one cell writes, with the cells' indices.
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    _by_key: dict[str, int] = field(default_factory=dict)
    _by_index: dict[int, int] = field(default_factory=dict)

    def position(self, index: int) -> int | None:
        """The position of the code cell at notebook index `index`."""
        return self._by_index.get(index)

    def position_of_key(self, key: str) -> int | None:
        return self._by_key.get(key)

    def reads(self, position: int) -> list[str]:
        """The names a cell reads that are worth showing: another cell's, or
        one nothing defines. A builtin no cell redefines is left out."""
        refs = self.cells[position].analysis.refs
        return sorted(name for name in refs if name in self.definers or name not in BUILTINS)

    def downstream(self, position: int) -> set[int]:
        """Every cell that reads, directly or not, from the cell."""
        seen: set[int] = set()
        frontier = [position]
        while frontier:
            for child in self.children[frontier.pop()]:
                if child not in seen and child != position:
                    seen.add(child)
                    frontier.append(child)
        return seen

    def ordered(self, positions: Iterable[int]) -> list[int]:
        """The positions in an order that runs each cell after the cells it
        reads from; cells that do not depend on each other keep the order of
        the notebook."""
        wanted = set(positions)
        waiting = {
            position: sum(parent in wanted for parent in self.parents[position])
            for position in wanted
        }
        ready = [position for position, count in waiting.items() if not count]
        heapq.heapify(ready)
        order: list[int] = []
        while ready:
            position = heapq.heappop(ready)
            order.append(position)
            for child in self.children[position]:
                if child in wanted:
                    waiting[child] -= 1
                    if not waiting[child]:
                        heapq.heappush(ready, child)
        if len(order) != len(wanted):
            left = sorted(self.cells[position].index for position in wanted - set(order))
            raise ReactiveError(
                f"Cells {_listed(left)} read from each other, so there is no order to run "
                "them in. Move the names they share into one cell."
            )
        return order

    def check(self, positions: Iterable[int]) -> None:
        """Refuse a run that would touch a cell the rules refuse."""
        for position in sorted(positions):
            sentences = self.refused.get(position)
            if sentences:
                raise ReactiveError(sentences[0])

    def plan(self, position: int) -> list[int]:
        """The cells that re-run after a cell, in the order they would run."""
        downstream = self.downstream(position)
        self.check({position, *downstream})
        return self.ordered(downstream)


def _listed(indices: Sequence[int]) -> str:
    words = [str(index) for index in indices]
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def _cycles(children: list[set[int]]) -> list[list[int]]:
    """The strongly connected groups of more than one cell (Tarjan, no recursion)."""
    count = len(children)
    index_of = [-1] * count
    low = [0] * count
    on_stack = [False] * count
    stack: list[int] = []
    found: list[list[int]] = []
    counter = 0
    for root in range(count):
        if index_of[root] != -1:
            continue
        work = [(root, iter(sorted(children[root])))]
        index_of[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack[root] = True
        while work:
            node, successors = work[-1]
            advanced = False
            for successor in successors:
                if index_of[successor] == -1:
                    index_of[successor] = low[successor] = counter
                    counter += 1
                    stack.append(successor)
                    on_stack[successor] = True
                    work.append((successor, iter(sorted(children[successor]))))
                    advanced = True
                    break
                if on_stack[successor]:
                    low[node] = min(low[node], index_of[successor])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index_of[node]:
                group = []
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    group.append(member)
                    if member == node:
                        break
                if len(group) > 1:
                    found.append(sorted(group))
    return sorted(found)


def _refuse(graph: Graph) -> None:
    """Find what the rules refuse: cells that do not parse, names written by
    more than one cell, and cycles."""
    nodes, definers = graph.cells, graph.definers
    refused = graph.refused
    for position, node in enumerate(nodes):
        if node.analysis.error:
            refused.setdefault(position, []).append(
                f"Cell {node.index} does not parse ({node.analysis.error}), so what it "
                "defines and reads is not known. Fix it first."
            )
    for name in sorted(definers):
        writers = definers[name]
        if len(writers) > 1:
            indices = [nodes[position].index for position in writers]
            graph.conflicts.append({"name": name, "cells": indices, "kind": "defined twice"})
            for position in writers:
                others = [index for index in indices if index != nodes[position].index]
                refused.setdefault(position, []).append(
                    f"Cell {nodes[position].index} defines `{name}`, which cell "
                    f"{_listed(others)} also define{'s' if len(others) == 1 else ''}: in a "
                    "reactive notebook one cell defines a name. Rename it in one of them, "
                    "or start it with an underscore to keep it private to its cell."
                )
    for position, node in enumerate(nodes):
        for name in sorted(node.analysis.deletes):
            owners = [definer for definer in definers.get(name, ()) if definer != position]
            if not owners:
                continue
            indices = [nodes[owner].index for owner in owners]
            graph.conflicts.append(
                {"name": name, "cells": sorted([node.index, *indices]), "kind": "deleted"}
            )
            sentence = (
                f"Cell {node.index} deletes `{name}`, which cell {_listed(indices)} "
                f"define{'s' if len(indices) == 1 else ''}: a cell that removes another "
                "cell's name leaves its readers nothing to read. Delete it in the cell "
                "that defines it."
            )
            for member in (position, *owners):
                refused.setdefault(member, []).append(sentence)
    graph.cycles = _cycles(graph.children)
    for group in graph.cycles:
        indices = [nodes[position].index for position in group]
        sentence = (
            f"Cells {_listed(indices)} read from each other, so there is no order to run "
            "them in. Move the names they share into one cell."
        )
        for position in group:
            refused.setdefault(position, []).append(sentence)


def build(cells: Sequence[tuple[int, str, str]]) -> Graph:
    """The graph of a notebook's code cells.

    Args:
        cells: ``(index, id, source)`` for each **code** cell, in notebook
            order. The index is the cell's place in the notebook.

    Raises:
        ReactiveError: The notebook has more than `MAX_CELLS` code cells.
    """
    if len(cells) > MAX_CELLS:
        raise ReactiveError(
            f"This notebook has {len(cells):,} code cells; the reactive tools work on at "
            f"most {MAX_CELLS:,}. Split the notebook, or run its cells with execute_cell."
        )
    nodes = [
        Cell(index=index, key=key or f"index:{index}", analysis=analyze(source, digest_of(source)))
        for index, key, source in cells
    ]
    definers: dict[str, list[int]] = {}
    for position, node in enumerate(nodes):
        for name in node.analysis.defs:
            definers.setdefault(name, []).append(position)
    parents: list[set[int]] = [set() for _ in nodes]
    children: list[set[int]] = [set() for _ in nodes]
    for position, node in enumerate(nodes):
        for name in node.analysis.refs:
            for definer in definers.get(name, ()):
                if definer != position:
                    parents[position].add(definer)
                    children[definer].add(position)

    graph = Graph(
        cells=nodes,
        parents=parents,
        children=children,
        definers=definers,
        _by_key={node.key: position for position, node in enumerate(nodes)},
        _by_index={node.index: position for position, node in enumerate(nodes)},
    )
    _refuse(graph)
    return graph


@dataclass(frozen=True)
class State:
    """What a cell's output is, and why."""

    status: str
    reason: str = ""


def states(
    graph: Graph, runs: Mapping[str, Any], dropped: Mapping[str, int] | None = None
) -> list[State]:
    """The state of every cell of the graph, in the order of its cells.

    Args:
        runs: For each cell key that ran on the notebook's kernel, its
            :class:`~jupyter_mcp_server.reactive.ledger.Run`.
        dropped: For each name a cell stopped defining when it ran again,
            the number of that run. A cell that read the name and ran before
            has no cell to read it from any more, so no parent says it.
    """
    dropped = dropped or {}
    cells = graph.cells
    found: list[State] = []
    for position, cell in enumerate(cells):
        run = runs.get(cell.key)
        if run is None:
            found.append(State(NOT_RUN, "It has not run on this kernel."))
        elif run.digest != cell.analysis.digest:
            found.append(State(STALE, "Its source changed since it ran."))
        elif run.failed:
            found.append(State(FAILED, "Its last run failed or did not finish."))
        elif run.invalid:
            found.append(State(STALE, run.invalid))
        else:
            reason = ""
            for parent in sorted(graph.parents[position]):
                before = runs.get(cells[parent].key)
                if before is None:
                    reason = (
                        f"It reads from cell {cells[parent].index}, which has not run on "
                        "this kernel."
                    )
                elif before.sequence > run.sequence:
                    reason = f"Cell {cells[parent].index}, which it reads from, ran after it."
                if reason:
                    break
            if not reason and dropped:
                for name in sorted(cell.analysis.refs):
                    if dropped.get(name, 0) > run.sequence:
                        reason = (
                            f"It reads `{name}`, which the cell that defined it stopped "
                            "defining after it ran."
                        )
                        break
            found.append(State(STALE, reason) if reason else State(FRESH))
    # What reads from a cell that is not fresh is stale too, however far down.
    frontier = [position for position, state in enumerate(found) if state.status in (STALE, FAILED)]
    while frontier:
        position = frontier.pop()
        for child in graph.children[position]:
            if found[child].status == FRESH:
                word = "failed" if found[position].status == FAILED else "is stale"
                found[child] = State(
                    STALE, f"It reads from cell {cells[position].index}, which {word}."
                )
                frontier.append(child)
    return found


def describe(graph: Graph, found: Sequence[State] | None = None) -> dict[str, Any]:
    """The graph as a tool answers it."""
    cells = []
    for position, cell in enumerate(graph.cells):
        entry: dict[str, Any] = {
            "cell_index": cell.index,
            "cell_id": "" if cell.key.startswith("index:") else cell.key,
            "defs": sorted(cell.analysis.defs),
            "refs": graph.reads(position),
            "parents": sorted(graph.cells[parent].index for parent in graph.parents[position]),
            "children": sorted(graph.cells[child].index for child in graph.children[position]),
        }
        if found is not None:
            entry["status"] = found[position].status
            if found[position].reason:
                entry["reason"] = found[position].reason
        if cell.analysis.opaque:
            entry["opaque"] = True
        if cell.analysis.error:
            entry["error"] = cell.analysis.error
        if position in graph.refused:
            entry["refused"] = graph.refused[position][0]
        cells.append(entry)
    return {
        "cells": cells,
        "conflicts": graph.conflicts,
        "cycles": [[graph.cells[position].index for position in group] for group in graph.cycles],
    }
