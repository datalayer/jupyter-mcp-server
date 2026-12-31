# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Reactive cells: run a cell, and the cells that read what it defines re-run.

A kernel keeps whatever the last run of each cell left in it. Change a cell
and run it, and every cell that read its names still shows the output it
computed from the old values: the notebook looks right and is not.

This package is what the ``reactive`` toolset is built on:

* :mod:`~jupyter_mcp_server.reactive.analysis` reads, from a cell's source,
  the names it defines and the names it reads;
* :mod:`~jupyter_mcp_server.reactive.graph` makes the dependency graph of a
  notebook's cells from that, orders a run, and says which cells are stale;
* :mod:`~jupyter_mcp_server.reactive.ledger` remembers which cells ran on
  the notebook's kernel, in which order.

The cells are the notebook's own, addressed as every other tool addresses
them, and they run through the same execution path as ``execute_cell``.

@module jupyter_mcp_server.reactive
"""

from jupyter_mcp_server.reactive import ledger
from jupyter_mcp_server.reactive.analysis import CellAnalysis, analyze, digest_of
from jupyter_mcp_server.reactive.graph import (
    FAILED,
    FRESH,
    MAX_CELLS,
    NOT_RUN,
    STALE,
    Graph,
    ReactiveError,
    State,
    build,
    describe,
    states,
)

__all__ = [
    "FAILED",
    "FRESH",
    "MAX_CELLS",
    "NOT_RUN",
    "STALE",
    "CellAnalysis",
    "Graph",
    "ReactiveError",
    "State",
    "analyze",
    "build",
    "describe",
    "digest_of",
    "ledger",
    "states",
]
