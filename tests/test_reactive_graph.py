# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The dependency graph of a notebook's cells: order, refusals, stale outputs.

Pure: cells in, a graph out, with the ledger of what ran written by hand. No
notebook, no kernel, no server.

Launch the tests:
```
$ pytest tests/test_reactive_graph.py -v
```
"""

import time

import pytest

from jupyter_mcp_server.reactive import (
    FAILED,
    FRESH,
    MAX_CELLS,
    NOT_RUN,
    STALE,
    ReactiveError,
    analysis,
    build,
    describe,
    digest_of,
    ledger,
    states,
)
from jupyter_mcp_server.reactive import graph as graph_module


def cells(*sources: str, start: int = 0) -> list[tuple[int, str, str]]:
    """Code cells at consecutive notebook indices, with ids c0, c1…"""
    return [(start + n, f"c{start + n}", source) for n, source in enumerate(sources)]


def indices(graph, positions) -> list[int]:
    return [graph.cells[position].index for position in positions]


@pytest.fixture(autouse=True)
def _a_ledger_of_its_own():
    ledger.clear()
    yield
    ledger.clear()


def run(graph, *order: int, notebook: str = "nb", kernel: str = "k") -> None:
    """Write that the cells at these notebook indices ran, in this order."""
    for index in order:
        cell = graph.cells[graph.position(index)]
        ledger.record(notebook, kernel, cell.key, cell.analysis.digest)


def statuses(graph, notebook: str = "nb", kernel: str = "k") -> list[str]:
    return [state.status for state in states(graph, ledger.runs(notebook, kernel))]


class TestEdges:
    def test_a_cell_reads_from_the_cell_that_defines_its_name(self):
        graph = build(cells("x = 1", "y = x + 1", "print(y)"))
        assert [sorted(p) for p in graph.parents] == [[], [0], [1]]
        assert [sorted(c) for c in graph.children] == [[1], [2], []]

    def test_the_order_of_the_notebook_does_not_matter(self):
        graph = build(cells("print(y)", "y = x + 1", "x = 1"))
        assert [sorted(p) for p in graph.parents] == [[1], [2], []]

    def test_a_cell_does_not_read_from_itself(self):
        graph = build(cells("x = 1\nprint(x)"))
        assert graph.parents == [set()]

    def test_markdown_cells_are_not_in_the_graph_and_indices_are_the_notebook_s(self):
        graph = build([(1, "a", "x = 1"), (4, "b", "print(x)")])
        assert graph.position(4) == 1 and graph.position(2) is None
        assert describe(graph)["cells"][1]["parents"] == [1]

    def test_a_builtin_is_not_shown_as_a_read_unless_a_cell_defines_it(self):
        graph = build(cells("print(x)"))
        assert graph.reads(0) == ["x"]
        graph = build(cells("print = log", "print(x)"))
        assert graph.reads(1) == ["print", "x"]
        assert graph.parents[1] == {0}

    def test_a_cell_without_an_id_is_keyed_by_its_index(self):
        graph = build([(0, "", "x = 1"), (1, "", "print(x)")])
        assert [cell.key for cell in graph.cells] == ["index:0", "index:1"]
        assert describe(graph)["cells"][0]["cell_id"] == ""


class TestOrder:
    def test_a_plan_is_everything_downstream_in_dependency_order(self):
        graph = build(cells("a = 1", "b = a", "c = b", "d = a + c", "e = 0"))
        assert indices(graph, graph.plan(0)) == [1, 2, 3]
        assert indices(graph, graph.plan(2)) == [3]
        assert graph.plan(4) == []

    def test_a_cell_runs_after_what_it_reads_wherever_it_is_in_the_notebook(self):
        graph = build(cells("print(c)", "c = b * 2", "b = a + 1", "a = 1"))
        assert indices(graph, graph.plan(3)) == [2, 1, 0]

    def test_independent_cells_keep_the_order_of_the_notebook(self):
        graph = build(cells("a = 1", "z = a", "m = a", "b = a"))
        assert indices(graph, graph.plan(0)) == [1, 2, 3]

    def test_a_diamond_runs_its_end_once_after_both_sides(self):
        graph = build(cells("a = 1", "l = a", "r = a", "end = l + r"))
        assert indices(graph, graph.plan(0)) == [1, 2, 3]

    def test_ordered_takes_any_set_of_cells(self):
        graph = build(cells("c = b", "b = a", "a = 1", "other = 5"))
        assert indices(graph, graph.ordered({0, 1, 2, 3})) == [2, 1, 0, 3]
        assert indices(graph, graph.ordered({0, 3})) == [0, 3]


class TestOneDefinitionPerName:
    def test_two_cells_defining_a_name_are_refused_in_a_sentence(self):
        graph = build(cells("x = 1", "x = 2", "print(x)"))
        with pytest.raises(ReactiveError) as refusal:
            graph.plan(0)
        assert str(refusal.value).startswith("Cell 0 defines `x`, which cell 1 also defines")
        assert "underscore" in str(refusal.value)
        assert graph.conflicts == [{"name": "x", "cells": [0, 1], "kind": "defined twice"}]

    def test_three_cells_are_named(self):
        graph = build(cells("x = 1", "x = 2", "x = 3"))
        with pytest.raises(ReactiveError, match="which cell 0 and 2 also define:"):
            graph.plan(1)

    def test_an_augmented_assignment_in_another_cell_is_a_second_definition(self):
        graph = build(cells("total = 0", "total += 1"))
        with pytest.raises(ReactiveError, match="defines `total`"):
            graph.plan(1)

    def test_a_cell_downstream_of_the_one_that_runs_refuses_the_run(self):
        graph = build(cells("a = 1", "b = a", "b = 2"))
        with pytest.raises(ReactiveError, match="Cell 1 defines `b`"):
            graph.plan(0)

    def test_a_conflict_elsewhere_does_not(self):
        graph = build(cells("a = 1", "print(a)", "x = 1", "x = 2"))
        assert indices(graph, graph.plan(0)) == [1]

    def test_a_private_name_is_never_a_conflict(self):
        graph = build(cells("_i = 1\na = _i", "_i = 2\nb = _i"))
        assert not graph.conflicts and not graph.refused

    def test_deleting_another_cell_s_name_is_refused(self):
        graph = build(cells("x = 1", "del x"))
        with pytest.raises(ReactiveError, match="Cell 1 deletes `x`, which cell 0 defines"):
            graph.plan(0)
        assert graph.conflicts == [{"name": "x", "cells": [0, 1], "kind": "deleted"}]

    def test_a_cell_that_does_not_parse_is_refused(self):
        graph = build(cells("x = (", "print(1)"))
        with pytest.raises(ReactiveError, match="Cell 0 does not parse"):
            graph.plan(0)
        assert graph.plan(1) == []
        assert "error" in describe(graph)["cells"][0]


class TestCycles:
    def test_two_cells_reading_from_each_other_are_refused(self):
        graph = build(cells("a = b", "b = a", "c = 1"))
        assert graph.cycles == [[0, 1]]
        with pytest.raises(ReactiveError, match="Cells 0 and 1 read from each other"):
            graph.plan(0)
        assert graph.plan(2) == []

    def test_a_longer_circle_is_found_whole(self):
        graph = build(cells("a = c", "b = a", "c = b", "print(c)"))
        assert graph.cycles == [[0, 1, 2]]
        assert describe(graph)["cycles"] == [[0, 1, 2]]

    def test_a_cell_upstream_of_a_cycle_is_refused_too(self):
        graph = build(cells("s = 1", "a = b + s", "b = a"))
        with pytest.raises(ReactiveError, match="read from each other"):
            graph.plan(0)

    def test_two_cycles_are_two(self):
        graph = build(cells("a = b", "b = a", "c = d", "d = c"))
        assert graph.cycles == [[0, 1], [2, 3]]

    def test_ordered_says_it_when_asked_to_order_a_cycle(self):
        graph = build(cells("a = b", "b = a"))
        with pytest.raises(ReactiveError, match="no order"):
            graph.ordered({0, 1})

    def test_a_long_chain_is_no_cycle_and_needs_no_recursion(self):
        sources = ["v0 = 1"] + [f"v{n} = v{n - 1}" for n in range(1, MAX_CELLS)]
        graph = build(cells(*sources))
        assert graph.cycles == []
        assert len(graph.plan(0)) == MAX_CELLS - 1


class TestBound:
    def test_a_notebook_past_the_bound_is_refused_in_a_sentence(self):
        with pytest.raises(ReactiveError) as refusal:
            build(cells(*(f"n{n} = 1" for n in range(MAX_CELLS + 1))))
        assert f"{MAX_CELLS + 1:,} code cells" in str(refusal.value)
        assert f"{MAX_CELLS:,}" in str(refusal.value)

    def test_the_bound_itself_is_served_fast(self):
        sources = [f"n{n} = n{n - 1} + 1" if n else "n0 = 0" for n in range(MAX_CELLS)]
        analysis.clear_cache()
        build(cells(*sources))  # the analyses are read once
        parsed = analysis.parsed
        started = time.perf_counter()
        graph = build(cells(*sources))
        graph.plan(0)
        states(graph, {})
        elapsed = time.perf_counter() - started
        assert analysis.parsed == parsed, "a cell that did not change was parsed again"
        assert elapsed < 0.5, elapsed


class TestStale:
    def test_nothing_ran(self):
        graph = build(cells("x = 1", "print(x)"))
        assert statuses(graph) == [NOT_RUN, NOT_RUN]

    def test_run_in_order_everything_is_fresh(self):
        graph = build(cells("x = 1", "y = x", "print(y)"))
        run(graph, 0, 1, 2)
        assert statuses(graph) == [FRESH, FRESH, FRESH]

    def test_a_cell_that_ran_before_its_parent_ran_again_is_stale(self):
        graph = build(cells("x = 1", "y = x", "print(y)"))
        run(graph, 0, 1, 2, 0)
        found = states(graph, ledger.runs("nb", "k"))
        assert [state.status for state in found] == [FRESH, STALE, STALE]
        assert found[1].reason == "Cell 0, which it reads from, ran after it."
        assert found[2].reason == "It reads from cell 1, which is stale."

    def test_running_the_plan_makes_it_fresh_again(self):
        graph = build(cells("x = 1", "y = x", "print(y)"))
        run(graph, 0, 1, 2, 0, 1, 2)
        assert statuses(graph) == [FRESH, FRESH, FRESH]

    def test_an_edited_cell_is_stale_and_so_is_what_reads_from_it(self):
        graph = build(cells("x = 1", "print(x)", "z = 0"))
        run(graph, 0, 1, 2)
        edited = build(cells("x = 2", "print(x)", "z = 0"))
        found = states(edited, ledger.runs("nb", "k"))
        assert [state.status for state in found] == [STALE, STALE, FRESH]
        assert found[0].reason == "Its source changed since it ran."

    def test_a_cell_that_ran_while_its_parent_had_not_is_stale(self):
        graph = build(cells("x = 1", "print(x)"))
        run(graph, 1)
        found = states(graph, ledger.runs("nb", "k"))
        assert [state.status for state in found] == [NOT_RUN, STALE]
        assert "has not run" in found[1].reason

    def test_a_reader_of_a_name_its_cell_stopped_defining_is_stale(self):
        """`x = 1` becomes `del x` and runs: no cell defines `x` any more, so
        no parent says the reader's output no longer holds. The ledger does."""
        graph = build(cells("x = 1", "print(x)"))
        for cell in graph.cells:
            ledger.record("nb", "k", cell.key, cell.analysis.digest, defs=cell.analysis.defs)
        edited = build(cells("del x", "print(x)"))
        first = edited.cells[0]
        ledger.record("nb", "k", first.key, first.analysis.digest, defs=first.analysis.defs)
        found = states(edited, ledger.runs("nb", "k"), ledger.dropped("nb", "k"))
        assert [state.status for state in found] == [FRESH, STALE]
        assert found[1].reason == (
            "It reads `x`, which the cell that defined it stopped defining after it ran."
        )
        # Run again, it is what it is: its output says what the kernel holds.
        reader = edited.cells[1]
        ledger.record("nb", "k", reader.key, reader.analysis.digest, failed=True)
        found = states(edited, ledger.runs("nb", "k"), ledger.dropped("nb", "k"))
        assert found[1].status == FAILED

    def test_a_cell_run_again_with_the_same_names_drops_nothing(self):
        graph = build(cells("x = 1", "print(x)"))
        for index in (0, 1, 0, 1):
            cell = graph.cells[index]
            ledger.record("nb", "k", cell.key, cell.analysis.digest, defs=cell.analysis.defs)
        assert ledger.dropped("nb", "k") == {}
        assert statuses(graph) == [FRESH, FRESH]

    def test_a_failed_cell_is_failed_and_what_reads_from_it_is_stale(self):
        graph = build(cells("x = 1/0", "print(x)"))
        ledger.record("nb", "k", "c0", digest_of("x = 1/0"), failed=True)
        ledger.record("nb", "k", "c1", digest_of("print(x)"))
        found = states(graph, ledger.runs("nb", "k"))
        assert [state.status for state in found] == [FAILED, STALE]
        assert found[1].reason == "It reads from cell 0, which failed."

    def test_a_cell_that_moved_keeps_its_state(self):
        graph = build(cells("x = 1", "print(x)"))
        run(graph, 0, 1)
        moved = build([(3, "c1", "print(x)"), (7, "c0", "x = 1")])
        assert statuses(moved) == [FRESH, FRESH]

    def test_an_unrelated_cell_running_changes_nothing(self):
        graph = build(cells("x = 1", "print(x)", "other = 5"))
        run(graph, 0, 1, 2, 2, 2)
        assert statuses(graph) == [FRESH, FRESH, FRESH]

    def test_stale_goes_all_the_way_down_and_round_a_cycle(self):
        graph = build(cells("s = 1", "a = b + s", "b = a", "print(b)"))
        run(graph, 0, 1, 2, 3, 0)
        assert statuses(graph) == [FRESH, STALE, STALE, STALE]

    def test_a_reader_of_a_removed_cell_is_said_stale(self):
        graph = build(cells("x = 1", "print(x)"))
        run(graph, 0, 1)
        ledger.invalidate("nb", "k", "c1", "The cell that defined `x` was removed.")
        after = build([(0, "c1", "print(x)")])
        found = states(after, ledger.runs("nb", "k"))
        assert found[0].status == STALE and "removed" in found[0].reason
        # Running it again is what clears it.
        ledger.record("nb", "k", "c1", digest_of("print(x)"))
        assert statuses(after) == [FRESH]

    def test_describe_carries_the_state(self):
        graph = build(cells("x = 1", "print(x)"))
        run(graph, 0, 1, 0)
        described = describe(graph, states(graph, ledger.runs("nb", "k")))["cells"]
        assert described[0] == {
            "cell_index": 0, "cell_id": "c0", "defs": ["x"], "refs": [],
            "parents": [], "children": [1], "status": FRESH,
        }
        assert described[1]["status"] == STALE and described[1]["reason"]


class TestTheLedger:
    def test_another_kernel_starts_from_nothing(self):
        graph = build(cells("x = 1", "print(x)"))
        run(graph, 0, 1, kernel="k1")
        assert statuses(graph, kernel="k1") == [FRESH, FRESH]
        assert statuses(graph, kernel="k2") == [NOT_RUN, NOT_RUN]
        # And the runs of the kernel that is gone are not kept for its return.
        assert ledger.runs("nb", "k1") == {}

    def test_forgetting_a_notebook_is_a_restart(self):
        graph = build(cells("x = 1"))
        run(graph, 0)
        ledger.forget("nb")
        assert statuses(graph) == [NOT_RUN]

    def test_notebooks_do_not_share_runs(self):
        graph = build(cells("x = 1"))
        run(graph, 0, notebook="one")
        assert statuses(graph, notebook="one") == [FRESH]
        assert statuses(graph, notebook="two") == [NOT_RUN]

    def test_reading_does_not_make_an_entry(self):
        ledger.runs("never-ran", "k")
        assert "never-ran" not in ledger._notebooks

    def test_the_notebooks_kept_are_bounded(self, monkeypatch):
        monkeypatch.setattr(ledger, "MAX_NOTEBOOKS", 3)
        for number in range(6):
            ledger.record(f"nb{number}", "k", "c0", "d")
        assert list(ledger._notebooks) == ["nb3", "nb4", "nb5"]

    def test_a_cell_without_a_key_is_not_recorded(self):
        ledger.record("nb", "k", "", "d")
        assert ledger.runs("nb", "k") == {}

    def test_an_error_output_is_noted_only_by_the_run_that_watches(self):
        ledger.note_error()  # nobody watches: nothing happens
        seen = ledger.watch_errors()
        assert not seen
        ledger.note_error()
        ledger.note_error()
        assert seen == [True]


def test_the_tarjan_walk_matches_a_plain_definition():
    """Every pair of cells in a found cycle reaches each other, and no other pair does."""
    graph = build(cells("a = e", "b = a", "c = b + f", "d = c", "e = d", "f = 1", "g = f"))
    assert graph.cycles == [[0, 1, 2, 3, 4]]
    assert graph_module._cycles([set(), {0}, {1}]) == []
