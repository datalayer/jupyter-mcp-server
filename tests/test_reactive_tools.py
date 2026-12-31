# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The reactive toolset: what it declares, how it walks a plan, and the tools
themselves against a notebook and a kernel in both server modes.

The parts that need no server are tested without one: the toolset and its
scopes, a walk over a plan with a stand-in for the kernel, the line the read
tools add for a stale output, and that every run of a cell is written to the
ledger. The tools are then driven over MCP, once in each mode, through one
scenario on one notebook: a kernel is started once a mode.

Launch the tests:
```
$ pytest tests/test_reactive_tools.py -v
```
"""

import asyncio
import json
import uuid
from types import SimpleNamespace

import nbformat
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import ImageContent

from jupyter_mcp_server.core_tools import (
    REACTIVE_TOOLSET,
    TASK_TOOLS,
    CoreToolsExtension,
    toolset_of,
)
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.reactive import FRESH, NOT_RUN, STALE, build, ledger, states
from jupyter_mcp_server.tools import reactive_tool
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from tests.conftest import remove_notebook_file
from tests.task_clients import LEGACY, MODERN, SHAPES, Caller, connected, text_of
from tests.test_common import MCPClient, timeout_wrapper

REACTIVE_TOOLS = {
    "reactive_run_cell",
    "reactive_run_code",
    "reactive_run_stale",
    "reactive_plan",
    "reactive_graph",
    "reactive_remove_cell",
}


@pytest.fixture(autouse=True)
def _a_ledger_of_its_own():
    ledger.clear()
    yield
    ledger.clear()


class TestWhatItDeclares:
    def test_the_tools_are_named_after_the_toolset(self):
        from jupyter_mcp_server.server import SCAFFOLD_TOOLS

        named = {name for name in SCAFFOLD_TOOLS if name.startswith("reactive_")}
        assert named == REACTIVE_TOOLS

    def test_one_opt_in_toolset_beside_the_notebooks(self):
        declared = {toolset.name: toolset for toolset in CoreToolsExtension().toolsets()}
        assert set(declared) == {"notebooks", REACTIVE_TOOLSET}
        assert declared[REACTIVE_TOOLSET].default is False
        assert declared["notebooks"].default is True
        assert "reactive_run_cell" in declared[REACTIVE_TOOLSET].instructions

    def test_the_server_that_serves_every_toolset_says_how_to_use_it(self):
        from jupyter_mcp_server.core_tools import REACTIVE_INSTRUCTIONS
        from jupyter_mcp_server.server import INSTRUCTIONS

        assert INSTRUCTIONS.endswith(REACTIVE_INSTRUCTIONS)
        assert "reactive_run_cell" in INSTRUCTIONS and "reactive_run_stale" in INSTRUCTIONS

    def test_each_tool_is_lifted_into_its_toolset(self):
        lifted = {spec.name: spec for spec in CoreToolsExtension().tools()}
        for name in REACTIVE_TOOLS:
            assert lifted[name].toolset == REACTIVE_TOOLSET
        assert lifted["execute_cell"].toolset == "notebooks"
        assert toolset_of("read_cell") == "notebooks"

    def test_the_tools_that_run_cells_may_be_tasks(self):
        runs = {"reactive_run_cell", "reactive_run_code", "reactive_run_stale"}
        assert {name for name in TASK_TOOLS if name.startswith("reactive_")} == runs
        lifted = {spec.name: spec.task for spec in CoreToolsExtension().tools()}
        assert all(lifted[name] == "optional" for name in runs)
        assert lifted["reactive_graph"] is None and lifted["reactive_plan"] is None

    def test_running_needs_code_execute_and_reading_the_graph_does_not(self):
        for name in ("reactive_run_cell", "reactive_run_code", "reactive_run_stale"):
            assert authz.SCOPE_EXECUTE in authz.requirement_for_tool(name, None).scopes
            assert ("kernels", "execute") in authz.requirement_for_tool(name, None).permissions
        for name in ("reactive_plan", "reactive_graph"):
            assert authz.requirement_for_tool(name, None).scopes == (authz.SCOPE_READ,)
        assert authz.requirement_for_tool("reactive_remove_cell", None).scopes == (
            authz.SCOPE_WRITE,
        )

    def test_the_annotations_say_what_a_client_may_repeat(self):
        from jupyter_mcp_server.server import mcp

        tools = {tool.name: tool.annotations for tool in asyncio.run(mcp.list_tools())}
        for name in ("reactive_plan", "reactive_graph"):
            assert tools[name].read_only_hint is True and tools[name].idempotent_hint is True
        for name in ("reactive_run_cell", "reactive_run_code", "reactive_run_stale"):
            assert tools[name].destructive_hint is True
            assert tools[name].idempotent_hint is False
        assert tools["reactive_remove_cell"].destructive_hint is True
        assert all(tools[name].title.startswith("Reactive: ") for name in REACTIVE_TOOLS)


class TestHelpers:
    @pytest.mark.parametrize(
        ("source", "text"),
        [
            ("x = 1", "x = 1"),
            (["a = 1\n", "b = 2"], "a = 1\nb = 2"),
            (None, ""),
            (SimpleNamespace(to_py=lambda: "shared = 1"), "shared = 1"),
        ],
    )
    def test_a_source_is_one_string_however_it_is_held(self, source, text):
        assert reactive_tool.source_text(source) == text

    @pytest.mark.parametrize(
        ("outputs", "broke"),
        [
            ([], False),
            (["2\n"], False),
            (["[ERROR: ExecutionError: no kernel]"], True),
            (["partial\n", "[TIMEOUT ERROR: Cell execution exceeded 5 seconds and was interrupted]"], True),
            (["-" * 75 + "\nZeroDivisionError  Traceback (most recent call last)\n..."], True),
            # A traceback the cell printed itself is an output, not a failure.
            (["Traceback (most recent call last):\n  File ...\nValueError: caught"], False),
            ([ImageContent(type="image", data="aGk=", mimeType="image/png")], False),
            # What a cell prints is its output: only the server's own words,
            # with their colon, say a run failed.
            (["[ERROR] handled\n"], False),
            (["[TIMEOUT] retried, fine\n"], False),
            (["[TIMEOUT at 5.0s: Interrupting execution]"], True),
        ],
    )
    def test_a_failed_run_is_told_from_its_outputs(self, outputs, broke):
        assert reactive_tool.failed(outputs) is broke

    def test_cells_are_read_by_key_whatever_holds_them(self):
        """A file's cell is a dict with its source in lines; a shared cell is
        a map whose source is a shared text."""
        shared = SimpleNamespace(
            get={
                "cell_type": "code",
                "id": "s1",
                "source": SimpleNamespace(to_py=lambda: "y = x"),
            }.get
        )
        from_file = {"cell_type": "code", "id": "f1", "source": ["x = 1\n", "x"]}
        old = {"cell_type": "markdown", "source": "# no id"}
        assert reactive_tool._triples([from_file, shared, old]) == [
            ("code", "f1", "x = 1\nx"),
            ("code", "s1", "y = x"),
            ("markdown", "", "# no id"),
        ]

    def test_code_cells_keep_their_notebook_index(self):
        cells = [("markdown", "m", "# t"), ("code", "a", "x = 1"), ("raw", "r", ""), ("code", "b", "x")]
        assert reactive_tool.code_cells(cells) == [(1, "a", "x = 1"), (3, "b", "x")]

    def test_a_cell_that_is_not_code_is_refused_in_a_sentence(self):
        cells = [("markdown", "m", "# t"), ("code", "a", "x = 1")]
        graph = build(reactive_tool.code_cells(cells))
        assert reactive_tool.position_of(graph, cells, 1) == 0
        with pytest.raises(ValueError, match="Cell 0 is a markdown cell"):
            reactive_tool.position_of(graph, cells, 0)
        with pytest.raises(ValueError, match="out of range"):
            reactive_tool.position_of(graph, cells, 2)

    def test_the_notebook_and_its_kernel(self):
        manager = NotebookManager()
        manager.add_notebook("nb", {"id": "kernel-1"}, server_url="local", path="nb.ipynb")
        manager.set_current_notebook("nb")
        assert reactive_tool.notebook_and_kernel(manager, None) == ("nb", "kernel-1")
        assert reactive_tool.notebook_and_kernel(manager, "nb") == ("nb", "kernel-1")
        assert reactive_tool.notebook_and_kernel(manager, "other") == ("other", "")
        assert reactive_tool.notebook_and_kernel(None, None) == ("default", "")

    def test_an_answer_carries_its_images_beside_the_text(self):
        image = ImageContent(type="image", data="aGk=", mimeType="image/png")
        images: list[ImageContent] = []
        shown = reactive_tool._shown(["text", image], images)
        answer = reactive_tool.RunAnswer({"outputs": shown}, images)
        assert shown == ["text", "[image/png image: content block 1]"]
        assert json.loads(answer[0]) == {"outputs": shown} and answer[1] is image
        assert reactive_tool.shape(answer) == {"outputs": shown}


CELLS = [
    ("markdown", "m0", "# A title"),
    ("code", "a", "x = 1"),
    ("code", "b", "y = x + 1"),
    ("code", "c", "print(y)"),
]


class TestTheStaleNote:
    def _ran(self, *keys):
        sources = {key: source for _, key, source in CELLS}
        for key in keys:
            ledger.record("nb", "k", key, reactive_tool.digest_of(sources[key]))

    def test_nothing_is_added_when_nothing_ran(self):
        assert reactive_tool.stale_note(CELLS, "nb", "k") == ""
        assert reactive_tool.stale_note(CELLS, "nb", "k", index=2) == ""

    def test_nothing_is_added_when_everything_is_fresh(self):
        self._ran("a", "b", "c")
        assert reactive_tool.stale_note(CELLS, "nb", "k") == ""
        assert reactive_tool.stale_note(CELLS, "nb", "k", index=3) == ""

    def test_the_notebook_names_its_stale_cells(self):
        self._ran("a", "b", "c", "a")
        note = reactive_tool.stale_note(CELLS, "nb", "k")
        assert note.startswith("Stale outputs: cells 2, 3.")
        assert "reactive_run_stale" in note

    def test_a_cell_says_why_it_is_stale(self):
        self._ran("a", "b", "c", "a")
        note = reactive_tool.stale_note(CELLS, "nb", "k", index=2)
        assert note.startswith("[STALE OUTPUT: Cell 1, which it reads from, ran after it.")
        assert reactive_tool.stale_note(CELLS, "nb", "k", index=1) == ""
        # A markdown cell has no output to be stale.
        assert reactive_tool.stale_note(CELLS, "nb", "k", index=0) == ""

    def test_a_cell_that_never_ran_is_not_called_stale(self):
        self._ran("a")
        assert reactive_tool.stale_note(CELLS, "nb", "k") == ""

    def test_the_graph_answer_counts_each_state(self):
        self._ran("a", "b", "a")
        answer = reactive_tool.graph_answer(*reactive_tool.graph_of(CELLS, "nb", "k"))
        assert answer["counts"] == {"fresh": 1, "stale": 1, "failed": 0, "not_run": 1}
        assert answer["stale"] == [2]
        assert answer["message"].startswith("3 code cells: 1 fresh, 1 stale")


@pytest.mark.asyncio
class TestTheWalk:
    """A plan walked with a stand-in for the kernel."""

    def _graph(self):
        return build(reactive_tool.code_cells(CELLS))

    async def test_every_cell_of_the_plan_runs_in_order(self):
        graph = self._graph()
        ran_at: list[int] = []

        async def run_cell(index):
            ran_at.append(index)
            return [f"out {index}"], False

        async def read_ids():
            return [key for _, key, _ in CELLS]

        images: list[ImageContent] = []
        ran, stopped = await reactive_tool.walk(
            graph, [0, *graph.plan(0)], run_cell=run_cell, read_ids=read_ids, images=images
        )
        assert ran_at == [1, 2, 3] and stopped == ""
        assert [entry["status"] for entry in ran] == ["ok", "ok", "ok"]
        assert ran[1] == {"cell_index": 2, "cell_id": "b", "status": "ok", "outputs": ["out 2"]}

    async def test_a_failing_cell_stops_the_walk(self):
        graph = self._graph()
        ran_at: list[int] = []

        async def run_cell(index):
            ran_at.append(index)
            # The status is the one the run reports, whatever the text reads
            # like: an exception rendered without a rule above it is one.
            return (["ZeroDivisionError: division by zero"], True) if index == 2 else ([], False)

        async def read_ids():
            return [key for _, key, _ in CELLS]

        ran, stopped = await reactive_tool.walk(
            graph, [0, 1, 2], run_cell=run_cell, read_ids=read_ids, images=[]
        )
        assert ran_at == [1, 2]
        assert ran[-1]["status"] == "error"
        assert stopped == "Cell 2 failed, so the 1 cell after it was not run."

    async def test_what_a_cell_prints_does_not_stop_the_walk(self):
        graph = self._graph()

        async def run_cell(index):
            return ["[ERROR: printed by the cell, which went on]"], False

        async def read_ids():
            return [key for _, key, _ in CELLS]

        ran, stopped = await reactive_tool.walk(
            graph, [0, 1, 2], run_cell=run_cell, read_ids=read_ids, images=[]
        )
        assert [entry["status"] for entry in ran] == ["ok", "ok", "ok"] and stopped == ""

    async def test_a_cell_that_moved_meanwhile_is_run_where_it_is_now(self):
        graph = self._graph()
        ran_at: list[int] = []

        async def run_cell(index):
            ran_at.append(index)
            return [], False

        async def read_ids():
            # Somebody inserted a cell at the top since the plan was made:
            # the first cell too is run where it is now.
            return ["new", *(key for _, key, _ in CELLS)]

        await reactive_tool.walk(graph, [0, 1, 2], run_cell=run_cell, read_ids=read_ids, images=[])
        assert ran_at == [2, 3, 4]

    async def test_a_first_cell_removed_meanwhile_runs_nothing(self):
        graph = self._graph()

        async def run_cell(index):
            raise AssertionError("nothing should run")

        async def read_ids():
            return ["m0", "b", "c"]

        ran, stopped = await reactive_tool.walk(
            graph, [0, 1, 2], run_cell=run_cell, read_ids=read_ids, images=[]
        )
        assert ran == [] and "removed" in stopped

    async def test_a_cell_removed_meanwhile_stops_the_walk(self):
        graph = self._graph()

        async def run_cell(index):
            return [], False

        async def read_ids():
            return ["m0", "a", "c"]

        ran, stopped = await reactive_tool.walk(
            graph, [0, 1, 2], run_cell=run_cell, read_ids=read_ids, images=[]
        )
        assert len(ran) == 1 and "removed" in stopped


class _Stack:
    """An execution stack that answers at once with what it was told to."""

    def __init__(self, outputs):
        self.outputs = outputs

    def put(self, kernel_id, code, metadata):
        return "request-id"

    def get(self, kernel_id, request_id):
        return {"status": "ok", "execution_count": 3, "outputs": json.dumps(self.outputs)}


@pytest.fixture
def a_notebook_file(monkeypatch, tmp_path):
    """A notebook file a Jupyter Server nobody has open would run cells of."""

    def make(outputs):
        path = tmp_path / "notebook.ipynb"
        cells = [nbformat.v4.new_code_cell(source) for source in ("x = 1", "y = x + 1")]
        nbformat.write(nbformat.v4.new_notebook(cells=cells), path)
        serverapp = SimpleNamespace(
            root_dir=str(tmp_path),
            web_app=SimpleNamespace(
                settings={"file_id_manager": SimpleNamespace(get_id=lambda _path: "file-id")}
            ),
            extension_manager=SimpleNamespace(
                extension_apps={
                    "jupyter_server_nbmodel": [SimpleNamespace(_execution_stack=_Stack(outputs))]
                }
            ),
        )
        monkeypatch.setattr(
            "jupyter_mcp_server.jupyter_extension.context.get_server_context",
            lambda: SimpleNamespace(serverapp=serverapp),
        )
        manager = NotebookManager()
        manager.add_notebook("nb", {"id": "kernel-1"}, server_url="local", path="notebook.ipynb")
        manager.set_current_notebook("nb")
        common = {
            "mode": ServerMode.JUPYTER_SERVER,
            "contents_manager": object(),
            "notebook_manager": manager,
            "kernel_manager": SimpleNamespace(list_kernels=lambda: [{"id": "kernel-1"}]),
        }
        ids = [cell["id"] for cell in nbformat.read(path, as_version=4).cells]
        return common, ids, manager

    return make


@pytest.mark.asyncio
class TestEveryRunIsWritten:
    """execute_cell writes to the ledger, whoever asked for the run."""

    async def test_a_run_is_recorded_with_the_source_that_ran(self, a_notebook_file):
        common, ids, _ = a_notebook_file([{"output_type": "stream", "name": "stdout", "text": "ok\n"}])
        await ExecuteCellTool().execute(**common, cell_index=0)
        runs = ledger.runs("nb", "kernel-1")
        assert set(runs) == {ids[0]}
        assert runs[ids[0]].digest == reactive_tool.digest_of("x = 1")
        assert runs[ids[0]].failed is False

    async def test_the_order_of_the_runs_is_what_makes_an_output_stale(self, a_notebook_file):
        common, ids, _ = a_notebook_file([])
        graph = build([(0, ids[0], "x = 1"), (1, ids[1], "y = x + 1")])
        for index in (0, 1):
            await ExecuteCellTool().execute(**common, cell_index=index)
        assert [s.status for s in states(graph, ledger.runs("nb", "kernel-1"))] == [FRESH, FRESH]
        await ExecuteCellTool().execute(**common, cell_index=0)
        assert [s.status for s in states(graph, ledger.runs("nb", "kernel-1"))] == [FRESH, STALE]

    async def test_a_cell_that_raised_is_recorded_as_failed(self, a_notebook_file):
        common, ids, _ = a_notebook_file(
            [{"output_type": "error", "ename": "ZeroDivisionError", "evalue": "division by zero",
              "traceback": ["ZeroDivisionError: division by zero"]}]
        )
        await ExecuteCellTool().execute(**common, cell_index=0)
        assert ledger.runs("nb", "kernel-1")[ids[0]].failed is True

    async def test_the_status_of_the_run_is_kept_on_the_tool(self, a_notebook_file):
        common, _, _ = a_notebook_file(
            [{"output_type": "error", "ename": "ZeroDivisionError", "evalue": "division by zero",
              "traceback": ["ZeroDivisionError: division by zero"]}]
        )
        tool = ExecuteCellTool()
        await tool.execute(**common, cell_index=0)
        assert tool.broke is True
        common, _, _ = a_notebook_file([{"output_type": "stream", "name": "stdout", "text": "ok\n"}])
        tool = ExecuteCellTool()
        await tool.execute(**common, cell_index=0)
        assert tool.broke is False

    async def test_a_run_is_written_to_the_notebook_it_started_on(self, a_notebook_file):
        """Another client activating another notebook while a cell runs does
        not move the run to that notebook."""
        common, ids, manager = a_notebook_file([])
        manager.add_notebook("other", {"id": "kernel-2"}, server_url="local", path="other.ipynb")
        tool = ExecuteCellTool()
        run = tool._run

        async def run_then_switch(mode, **arguments):
            outputs = await run(mode, **arguments)
            manager.set_current_notebook("other")
            return outputs

        tool._run = run_then_switch
        await tool.execute(**common, cell_index=0)
        assert set(ledger.runs("nb", "kernel-1")) == {ids[0]}
        assert ledger.runs("other", "kernel-2") == {}

    async def test_a_run_is_recorded_with_the_names_it_defines(self, a_notebook_file):
        common, ids, _ = a_notebook_file([])
        await ExecuteCellTool().execute(**common, cell_index=1)
        assert ledger.runs("nb", "kernel-1")[ids[1]].defs == frozenset({"y"})

    async def test_a_restart_forgets_every_notebook_of_the_kernel(self, a_notebook_file):
        from jupyter_mcp_server.tools.restart_notebook_tool import RestartNotebookTool

        ledger.record("one", "shared", "c0", "d")
        ledger.record("two", "shared", "c0", "d")
        ledger.record("apart", "its-own", "c0", "d")
        await RestartNotebookTool()._report_restarted("shared", "one")
        assert ledger.runs("one", "shared") == {} and ledger.runs("two", "shared") == {}
        assert set(ledger.runs("apart", "its-own")) == {"c0"}

    async def test_a_call_that_ran_nothing_records_nothing(self, a_notebook_file):
        common, _, _ = a_notebook_file([])
        with pytest.raises(ValueError, match="out of range"):
            await ExecuteCellTool().execute(**common, cell_index=9)
        assert ledger.runs("nb", "kernel-1") == {}

    async def test_removing_the_notebook_forgets_its_runs(self, a_notebook_file):
        common, _, manager = a_notebook_file([])
        await ExecuteCellTool().execute(**common, cell_index=0)
        manager.remove_notebook("nb")
        assert ledger.runs("nb", "kernel-1") == {}

    async def test_a_restart_forgets_its_runs(self, a_notebook_file):
        from jupyter_mcp_server.tools.restart_notebook_tool import RestartNotebookTool

        common, _, _ = a_notebook_file([])
        await ExecuteCellTool().execute(**common, cell_index=0)
        await RestartNotebookTool()._report_restarted("kernel-1", "nb")
        assert ledger.runs("nb", "kernel-1") == {}


class TestAReactiveRunAsATask:
    """A reactive run may outlive the request that asked for it."""

    @pytest.fixture
    def notebook(self, monkeypatch):
        """The module server over a notebook of four cells and a kernel that
        runs a cell when it is let go."""
        from jupyter_mcp_server import server

        Caller(monkeypatch).is_("ada")
        ran: list[int] = []
        gate = asyncio.Event()

        async def cells(notebook_name):
            return list(CELLS)

        async def index(cell_index, cell_id, notebook_name):
            return cell_index

        async def ids(**_):
            return [key for _, key, _ in CELLS]

        async def execute(self, mode, **arguments):
            await gate.wait()
            ran.append(arguments["cell_index"])
            self.broke = False
            return [f"cell {arguments['cell_index']} ran"]

        monkeypatch.setattr(server, "_reactive_cells", cells)
        monkeypatch.setattr(server, "_reactive_index", index)
        monkeypatch.setattr(server.cell_ids, "cell_ids", ids)
        monkeypatch.setattr(server.ExecuteCellTool, "execute", execute)
        return SimpleNamespace(ran=ran, gate=gate, server=server.mcp)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_it_answers_at_once_and_the_cells_run_after(self, notebook, shape):
        async with connected(notebook.server, shape) as session:
            task_id = await session.call_as_task("reactive_run_cell", {"cell_index": 1})
            assert (await session.get(task_id))["status"] == "working"
            assert notebook.ran == []
            notebook.gate.set()
            task = await session.ended(task_id)
        assert task["status"] == "completed"
        assert notebook.ran == [1, 2, 3]
        assert "Cell 1 ran, then cells 2, 3 ran again after it." in text_of(task["result"])

    @pytest.mark.asyncio
    async def test_a_client_that_declared_nothing_gets_the_plain_call(self, notebook):
        notebook.gate.set()
        async with connected(notebook.server, MODERN, declares=False) as session:
            result = await session.call("reactive_run_cell", {"cell_index": 2})
        assert result.get("resultType", "complete") == "complete"
        assert notebook.ran == [2, 3]
        assert result["structuredContent"]["reactions"][0]["cell_id"] == "c"

    @pytest.mark.asyncio
    async def test_reading_the_graph_takes_no_task(self, notebook):
        async with connected(notebook.server, LEGACY) as session:
            with pytest.raises(MCPError, match="takes no task"):
                await session.call("reactive_graph", task={})


###############################################################################
# Over MCP, in both server modes.
###############################################################################


async def _call(client, name, **arguments):
    """Call a tool; its structured answer, or the text of its refusal."""
    try:
        result = await client._session.call_tool(name, arguments=arguments)  # type: ignore[union-attr]
    except MCPError as error:  # the Jupyter extension answers a refusal as an error
        return {"error": str(error)}
    text = "\n".join(getattr(block, "text", "") for block in result.content)
    if result.is_error:
        return {"error": text}
    return {**(result.structured_content or {}), "_text": text}


def _statuses(graph):
    return {cell["cell_index"]: cell["status"] for cell in graph["cells"]}


def _printed(entry: dict) -> str:
    """What a run printed. A kernel sends `print(y)` as one stream message or
    as two (the value, then the newline), whichever way its flush falls."""
    return "".join(entry["outputs"])


@pytest.mark.asyncio
@timeout_wrapper(240)
async def test_reactive_cells_over_mcp(mcp_server_url, content_dir):
    """One notebook, one kernel, the whole life of a reactive notebook."""
    name = f"reactive-{uuid.uuid4().hex[:8]}"
    path = content_dir / f"{name}.ipynb"
    notebook = nbformat.v4.new_notebook()
    notebook.cells = [
        nbformat.v4.new_markdown_cell("# Reactive"),
        nbformat.v4.new_code_cell("x = 1"),
        nbformat.v4.new_code_cell("y = x + 1"),
        nbformat.v4.new_code_cell("print(y)"),
        nbformat.v4.new_code_cell("z = 5"),
    ]
    nbformat.write(notebook, path)
    try:
        async with MCPClient(mcp_server_url, token="MY_TOKEN") as client:
            listed = {tool.name for tool in (await client.list_tools()).tools}
            assert REACTIVE_TOOLS <= listed

            await client.use_notebook(name, f"{name}.ipynb")

            # Nothing ran on this kernel: the graph is known, the outputs are not.
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert graph["kind"] == "reactive.graph"
            assert _statuses(graph) == {1: NOT_RUN, 2: NOT_RUN, 3: NOT_RUN, 4: NOT_RUN}
            assert [cell["parents"] for cell in graph["cells"]] == [[], [1], [2], []]
            assert graph["cells"][1]["defs"] == ["y"] and graph["cells"][1]["refs"] == ["x"]
            ids = {cell["cell_index"]: cell["cell_id"] for cell in graph["cells"]}
            assert all(ids.values())

            plan = await _call(client, "reactive_plan", cell_index=1, notebook_name=name)
            assert [step["cell_index"] for step in plan["plan"]] == [2, 3]
            assert [step["cell_id"] for step in plan["plan"]] == [ids[2], ids[3]]

            # The whole notebook, in dependency order.
            everything = await _call(
                client, "reactive_run_stale", include_not_run=True, notebook_name=name
            )
            assert [entry["cell_index"] for entry in everything["ran"]] == [1, 2, 3, 4]
            assert _printed(everything["ran"][2]) == "2\n"
            assert everything["stale"] == []
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert set(_statuses(graph).values()) == {FRESH}

            # Fresh outputs are read exactly as before.
            assert "STALE" not in str(await client.read_cell(3))
            assert "Stale outputs" not in await client.read_notebook(name)

            # The stale kernel state the toolset is for: a plain execute_cell of
            # the cell the others read from.
            await client._session.call_tool(  # type: ignore[union-attr]
                "overwrite_cell_source",
                arguments={"cell_index": 1, "cell_source": "x = 5", "notebook_name": name},
            )
            await client._session.call_tool(  # type: ignore[union-attr]
                "execute_cell", arguments={"cell_index": 1, "notebook_name": name}
            )
            read = await _call(client, "read_cell", cell_index=3, notebook_name=name)
            assert "[STALE OUTPUT: It reads from cell 2, which is stale." in read["_text"]
            assert "2\n" in read["_text"]  # the output it still shows
            listing = await client.read_notebook(name)
            assert "Stale outputs: cells 2, 3." in listing
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert _statuses(graph) == {1: FRESH, 2: STALE, 3: STALE, 4: FRESH}
            assert graph["stale"] == [2, 3]

            # Only what is stale runs again.
            caught_up = await _call(client, "reactive_run_stale", notebook_name=name)
            assert [entry["cell_index"] for entry in caught_up["ran"]] == [2, 3]
            assert _printed(caught_up["ran"][1]) == "6\n"

            # Change a cell and run it: what reads from it runs after it.
            run = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x = 10", notebook_name=name
            )
            assert run["kind"] == "reactive.run" and run["status"] == "ok"
            assert run["cell_id"] == ids[1] and run["defs"] == ["x"]
            assert [entry["cell_index"] for entry in run["reactions"]] == [2, 3]
            assert _printed(run["reactions"][1]) == "11\n"
            assert run["stale"] == []
            assert run["message"] == "Cell 1 ran, then cells 2, 3 ran again after it."
            assert "x = 10" in str(await client.read_cell(1))

            # By id, alone: what reads from it is left stale, and said so.
            alone = await _call(
                client, "reactive_run_cell", cell_id=ids[1], react=False, notebook_name=name
            )
            assert alone["reactions"] == []
            assert [entry["cell_index"] for entry in alone["stale"]] == [2, 3]
            assert "left stale" in alone["message"]
            await _call(client, "reactive_run_stale", notebook_name=name)

            # One definition per name: refused before anything is inserted.
            refused = await _call(client, "reactive_run_code", code="x = 3", notebook_name=name)
            assert "Cell 5 defines `x`, which cell 1 also defines" in refused["error"]
            refused = await _call(
                client, "reactive_run_cell", cell_index=4, cell_source="y = 0", notebook_name=name
            )
            assert "defines `y`" in refused["error"]
            # No cycle either.
            refused = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x = y", notebook_name=name
            )
            assert "read from each other" in refused["error"]
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert len(graph["cells"]) == 4 and graph["conflicts"] == []
            assert "x = 10" in str(await client.read_cell(1))
            assert "z = 5" in str(await client.read_cell(4))

            # A markdown cell is not a cell to run.
            refused = await _call(client, "reactive_run_cell", cell_index=0, notebook_name=name)
            assert "Cell 0 is a markdown cell" in refused["error"]

            # New code as a cell of its own.
            added = await _call(
                client, "reactive_run_code", code="w = y * 2\nprint(w)", notebook_name=name
            )
            assert added["cell_index"] == 5 and _printed(added) == "22\n"
            assert added["refs"] == ["y"] and added["cell_id"]

            # A cell that fails stops the run; what did not run is stale.
            broken = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x = 1 / 0", notebook_name=name
            )
            assert broken["status"] == "error" and broken["reactions"] == []
            assert "ZeroDivisionError" in str(broken["outputs"])
            assert [entry["cell_index"] for entry in broken["stale"]] == [1, 2, 3, 5]
            assert broken["stale"][0]["status"] == "failed"
            assert broken["message"] == "Cell 1 failed, so nothing that reads from it was run."

            fixed = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x = 2", notebook_name=name
            )
            assert [entry["cell_index"] for entry in fixed["reactions"]] == [2, 3, 5]
            assert _printed(fixed["reactions"][2]) == "6\n" and fixed["stale"] == []

            # A cell that stops defining its name leaves its readers stale,
            # though no cell is their parent any more.
            renamed = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x2 = 3", notebook_name=name
            )
            assert renamed["status"] == "ok" and renamed["reactions"] == []
            assert [entry["cell_index"] for entry in renamed["stale"]] == [2, 3, 5]
            assert "stopped defining" in renamed["stale"][0]["reason"]
            assert "[STALE OUTPUT" in str(await client.read_cell(2))
            back = await _call(
                client, "reactive_run_cell", cell_index=1, cell_source="x = 2", notebook_name=name
            )
            assert [entry["cell_index"] for entry in back["reactions"]] == [2, 3, 5]
            assert back["stale"] == []

            # Removing a cell: its readers have nothing to read.
            removed = await _call(client, "reactive_remove_cell", cell_index=1, notebook_name=name)
            assert removed["removed"] is True and removed["defs"] == ["x"]
            assert removed["orphans"] == [{"cell_index": 1, "cell_id": ids[2], "names": ["x"]}]
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert _statuses(graph) == {1: STALE, 2: STALE, 3: FRESH, 4: STALE}
            assert "removed" in graph["cells"][0]["reason"]

            # A restarted kernel remembers nothing, and neither does the ledger.
            await client.restart_notebook(name)
            graph = await _call(client, "reactive_graph", notebook_name=name)
            assert set(_statuses(graph).values()) == {NOT_RUN}
            assert "Stale outputs" not in await client.read_notebook(name)
            await client.unuse_notebook(name)
    finally:
        remove_notebook_file(path)
