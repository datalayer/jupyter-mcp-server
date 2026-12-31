# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""What ran on each notebook's kernel, and in which order.

The graph says what a cell reads from; whether its output is stale also
needs *when* things ran. That is all this keeps: for each cell that ran, the
hash of the source that ran and a number that grows with every run. A cell
whose parent has a larger number ran before its parent did.

Every run of a cell is written here, whichever tool ran it: ``execute_cell``
and ``insert_execute_code_cell`` as well as the reactive tools, since all of
them run a cell through :class:`~jupyter_mcp_server.tools.ExecuteCellTool`.

Kept in memory, per notebook, for the kernel the notebook is bound to. It
describes the kernel's memory and nothing else, so it is dropped when that
kernel restarts or is replaced, and it is gone when the server stops: a cell
then reads as not run, which is true of what this server knows. Nothing is
written to the notebook.

@module jupyter_mcp_server.reactive.ledger
"""

from __future__ import annotations

import contextvars
from collections import OrderedDict
from dataclasses import dataclass, field

#: How many notebooks' runs are kept; the one used longest ago goes first.
MAX_NOTEBOOKS = 256


@dataclass(frozen=True)
class Run:
    """One cell's last run."""

    #: The hash of the source that ran.
    digest: str
    #: Larger than the number of every run before it on this notebook.
    sequence: int
    #: The run raised, timed out or was stopped.
    failed: bool = False
    #: Why the output no longer holds although nothing re-ran, in a sentence.
    invalid: str = ""
    #: The names the source that ran defines.
    defs: frozenset[str] = frozenset()


@dataclass
class _Notebook:
    kernel: str
    sequence: int = 0
    runs: dict[str, Run] = field(default_factory=dict)
    #: For a name a cell defined and, run again, no longer does: the number
    #: of that run. A cell that read the name before it reads nothing now.
    dropped: dict[str, int] = field(default_factory=dict)


_notebooks: OrderedDict[str, _Notebook] = OrderedDict()


def _kept(notebook: str, kernel: str) -> _Notebook | None:
    """What is kept of a notebook on this kernel, if anything."""
    kept = _notebooks.get(notebook)
    if kept is None:
        return None
    if kept.kernel != kernel:
        # Another kernel: nothing that ran on the old one is in its memory.
        del _notebooks[notebook]
        return None
    _notebooks.move_to_end(notebook)
    return kept


def record(
    notebook: str,
    kernel: str,
    cell: str,
    digest: str,
    *,
    failed: bool = False,
    defs: frozenset[str] = frozenset(),
) -> None:
    """Write that a cell ran, now.

    Args:
        defs: The names its source defines. A name its run before defined
            and this one does not is noted as dropped: the graph no longer
            ties its readers to this cell, and their output is stale.
    """
    if not cell:
        return
    kept = _kept(notebook, kernel)
    if kept is None:
        kept = _notebooks[notebook] = _Notebook(kernel=kernel)
        if len(_notebooks) > MAX_NOTEBOOKS:
            _notebooks.popitem(last=False)
    kept.sequence += 1
    before = kept.runs.get(cell)
    if before is not None:
        for name in before.defs - defs:
            kept.dropped[name] = kept.sequence
    kept.runs[cell] = Run(digest=digest, sequence=kept.sequence, failed=failed, defs=defs)


def invalidate(notebook: str, kernel: str, cell: str, reason: str) -> None:
    """Say a cell's output no longer holds, for a reason no run shows."""
    kept = _kept(notebook, kernel)
    if kept is None or cell not in kept.runs:
        return
    run = kept.runs[cell]
    kept.runs[cell] = Run(
        digest=run.digest,
        sequence=run.sequence,
        failed=run.failed,
        invalid=reason,
        defs=run.defs,
    )


def runs(notebook: str, kernel: str) -> dict[str, Run]:
    """The last run of each cell of a notebook on its kernel; empty when
    nothing ran, or when the kernel is another one."""
    kept = _kept(notebook, kernel)
    return kept.runs if kept is not None else {}


def dropped(notebook: str, kernel: str) -> dict[str, int]:
    """The names a cell stopped defining, each with the number of the run
    that dropped it."""
    kept = _kept(notebook, kernel)
    return kept.dropped if kept is not None else {}


#: The error outputs seen while a cell runs. A list, so what a helper task or
#: thread of the run adds is seen by the run that is watching.
_errors: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "jupyter_mcp_reactive_errors", default=None
)


def watch_errors() -> list[bool]:
    """Start noting the error outputs rendered from here on, for one run."""
    seen: list[bool] = []
    _errors.set(seen)
    return seen


def note_error() -> None:
    """Say an error output was rendered. Nothing to do when no run watches."""
    seen = _errors.get()
    if seen is not None and not seen:
        seen.append(True)


def forget(notebook: str) -> None:
    """Drop what ran on a notebook: its kernel restarted, or it was closed."""
    _notebooks.pop(notebook, None)


def forget_kernel(kernel: str) -> None:
    """Drop what ran on a kernel, for every notebook bound to it: notebooks
    can share one, and a restart empties the memory of all of them."""
    for notebook in [name for name, kept in _notebooks.items() if kept.kernel == kernel]:
        del _notebooks[notebook]


def clear() -> None:
    """Forget everything. For tests."""
    _notebooks.clear()
