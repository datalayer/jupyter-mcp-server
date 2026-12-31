# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The reactive tools on the first day: what a call that cannot work is told.

A call made before a notebook is used, on a notebook with nothing to run, for
a cell that is not there, or on a notebook that is not Python, is answered a
sentence that says what to do, by each of the six tools, in both server
modes. The checks that answer it read what the server already holds, or what
the call reads anyway: the number of times a call reads the notebook is
counted here.

Launch the tests:
```
$ pytest tests/test_reactive_first_use.py -v
```
"""

import uuid
from types import SimpleNamespace

import nbformat
import pytest

from jupyter_mcp_server import notebook_manager as notebook_manager_module
from jupyter_mcp_server.cell_ids import UnknownCellId
from jupyter_mcp_server.notebook_manager import NoNotebookInUse, NotebookManager
from jupyter_mcp_server.reactive import NOT_RUN, ReactiveError, build, ledger
from jupyter_mcp_server.tools import reactive_tool
from jupyter_mcp_server.tools._base import ServerMode
from tests.task_clients import MODERN, Caller, connected, text_of
from tests.test_common import MCPClient, timeout_wrapper
from tests.test_reactive_tools import _call, _printed

#: Every reactive tool, with the least it can be called with.
EVERY_TOOL = {
    "reactive_run_cell": {"cell_index": 0},
    "reactive_run_code": {"code": "first_use = 1"},
    "reactive_run_stale": {},
    "reactive_plan": {"cell_index": 0},
    "reactive_graph": {},
    "reactive_remove_cell": {"cell_index": 0},
}
#: The three that name a cell.
OF_A_CELL = ("reactive_run_cell", "reactive_plan", "reactive_remove_cell")

#: What a library says of an address made of nothing, and of a path that is
#: none: the answers a first call got in place of a sentence.
RAW = ("quote_from_bytes", "expected bytes", "NoneType", "Traceback", "unsupported operand")

NO_NOTEBOOK = (
    "No notebook is in use. Call use_notebook with the path of a notebook first, "
    "then call this tool again."
)


def _not_connected(name: str) -> str:
    return (
        f"Notebook '{name}' is not connected. Call use_notebook with that name and the "
        "path of the notebook first; list_notebooks shows the notebooks in use."
    )


@pytest.fixture(autouse=True)
def _a_ledger_of_its_own():
    ledger.clear()
    yield
    ledger.clear()


class TestTheNotebookACallIsAbout:
    """Asked of what the server holds, before anything is read."""

    def test_no_notebook_in_use_is_said_with_what_to_do(self):
        with pytest.raises(NoNotebookInUse) as refusal:
            reactive_tool.notebook_in_use(NotebookManager(), None)
        assert str(refusal.value) == NO_NOTEBOOK

    def test_a_name_no_notebook_is_used_under_is_said_too(self):
        manager = NotebookManager()
        manager.add_notebook("mine", {"id": "k"}, server_url="local", path="mine.ipynb")
        with pytest.raises(NoNotebookInUse) as refusal:
            reactive_tool.notebook_in_use(manager, "nobody")
        assert str(refusal.value) == _not_connected("nobody")

    def test_the_current_notebook_is_named_so_a_run_stays_on_it(self):
        manager = NotebookManager()
        manager.add_notebook("one", {"id": "k"}, server_url="local", path="one.ipynb")
        manager.add_notebook("two", {"id": "k"}, server_url="local", path="two.ipynb")
        manager.set_current_notebook("two")
        assert reactive_tool.notebook_in_use(manager, None) == "two"
        assert reactive_tool.notebook_in_use(manager, "one") == "one"

    def test_no_manager_is_no_notebook(self):
        with pytest.raises(NoNotebookInUse):
            reactive_tool.notebook_in_use(None, None)

    @pytest.mark.asyncio
    async def test_the_default_connection_is_refused_when_no_document_is_configured(
        self, monkeypatch
    ):
        """The root of "quote_from_bytes() expected bytes": with no notebook
        in use and none configured, the current connection was one onto a
        document whose path is None, and the address of its room was made of
        it."""
        monkeypatch.setattr(
            notebook_manager_module,
            "get_config",
            lambda: SimpleNamespace(
                document_id=None,
                resolved_document_url=lambda: "http://localhost:8888",
                resolved_document_token=lambda: None,
            ),
        )
        with pytest.raises(NoNotebookInUse) as refusal:
            async with NotebookManager().get_current_connection():
                pass
        assert str(refusal.value) == NO_NOTEBOOK

    @pytest.mark.asyncio
    async def test_cell_ids_are_not_read_from_a_path_that_is_none(self, monkeypatch):
        from jupyter_mcp_server import cell_ids

        monkeypatch.setattr(
            "jupyter_mcp_server.jupyter_extension.context.get_server_context",
            lambda: SimpleNamespace(serverapp=SimpleNamespace(root_dir="/srv")),
        )
        monkeypatch.setattr(
            "jupyter_mcp_server.utils.resolve_notebook_path", lambda manager, name: (None, None)
        )
        with pytest.raises(NoNotebookInUse):
            await cell_ids.cell_ids(
                mode=ServerMode.JUPYTER_SERVER,
                contents_manager=object(),
                notebook_manager=NotebookManager(),
            )


class TestTheCellACallNames:
    CELLS = [("markdown", "m", "# Title"), ("code", "a", "x = 1"), ("code", "b", "y = x")]

    def test_by_index_or_by_id_in_the_cells_already_read(self):
        assert reactive_tool.locate(self.CELLS, 2, None) == 2
        assert reactive_tool.locate(self.CELLS, None, "b") == 2
        assert reactive_tool.locate(self.CELLS, 0, "a") == 1  # the id wins

    def test_an_unknown_id_is_never_the_index_that_came_with_it(self):
        with pytest.raises(UnknownCellId, match="No cell 'gone' in this notebook"):
            reactive_tool.locate(self.CELLS, 1, "gone")

    def test_neither_is_told_where_both_are_listed(self):
        with pytest.raises(ValueError, match="by cell_index or by cell_id: reactive_graph"):
            reactive_tool.locate(self.CELLS, None, None)

    def test_an_index_beyond_the_cells_says_which_there_are(self):
        graph = build(reactive_tool.code_cells(self.CELLS))
        with pytest.raises(ValueError) as refusal:
            reactive_tool.position_of(graph, self.CELLS, 7)
        assert str(refusal.value) == (
            "Cell index 7 is out of range: the notebook has 3 cells, 0 to 2."
        )
        assert "1 cell, cell 0" in str(reactive_tool.out_of_range(1, 1))

    def test_an_empty_notebook_says_how_to_add_a_cell(self):
        with pytest.raises(ValueError) as refusal:
            reactive_tool.position_of(build([]), [], 0)
        assert str(refusal.value) == (
            "Cell index 0 is out of range: the notebook has no cell yet. Add one with "
            "reactive_run_code."
        )


class TestTheLanguageOfANotebook:
    @pytest.mark.parametrize(
        ("metadata", "language"),
        [
            (None, ""),
            ({}, ""),
            ({"kernelspec": {"name": "python3", "language": "python"}}, "python"),
            ({"kernelspec": {"language": "R"}}, "r"),
            # What the kernel wrote is read before what was chosen.
            ({"language_info": {"name": "Julia"}, "kernelspec": {"language": "python"}}, "julia"),
            ({"language_info": {}, "kernelspec": None}, ""),
            ("not a mapping", ""),
        ],
    )
    def test_read_from_its_metadata(self, metadata, language):
        assert reactive_tool.language_of(metadata) == language

    @pytest.mark.parametrize("language", ["", "python", "ipython", "python3"])
    def test_python_and_a_notebook_that_does_not_say_are_read(self, language):
        reactive_tool.check_python(reactive_tool.Cells([("code", "a", "x = 1")], language))
        reactive_tool.check_python([("code", "a", "x = 1")])  # a plain list says nothing

    @pytest.mark.parametrize("language", ["r", "julia", "scala"])
    def test_another_language_is_refused_with_what_to_use(self, language):
        with pytest.raises(ReactiveError) as refusal:
            reactive_tool.check_python(reactive_tool.Cells([("code", "a", "x <- 1")], language))
        assert f"says it is written in {language}" in str(refusal.value)
        assert "execute_cell" in str(refusal.value)

    @pytest.mark.asyncio
    async def test_it_is_read_with_the_cells_from_the_file(self, monkeypatch, tmp_path):
        notebook = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("x <- 1")])
        notebook.metadata["kernelspec"] = {"name": "ir", "display_name": "R", "language": "R"}
        nbformat.write(notebook, tmp_path / "r.ipynb")
        manager = NotebookManager()
        manager.add_notebook("r", {"id": "k"}, server_url="local", path="r.ipynb")
        monkeypatch.setattr(
            "jupyter_mcp_server.jupyter_extension.context.get_server_context",
            lambda: SimpleNamespace(serverapp=None),
        )

        class Contents:
            reads = 0

            def get(self, path, **_):
                Contents.reads += 1
                held = nbformat.read(tmp_path / path, as_version=4)
                return {"content": held}

        cells = await reactive_tool.read_cells(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=Contents(),
            notebook_manager=manager,
            notebook_name="r",
        )
        assert [(kind, source) for kind, _, source in cells] == [("code", "x <- 1")]
        assert cells.language == "r"
        assert Contents.reads == 1  # the language came with the cells


###############################################################################
# The module server, with what it reads counted.
###############################################################################

CELLS = [
    ("markdown", "m0", "# A title"),
    ("code", "a", "x = 1"),
    ("code", "b", "y = x + 1"),
    ("code", "c", "print(y)"),
]


class TestWhatACallReads:
    """The checks are made on what a call reads anyway, or on nothing read."""

    @pytest.fixture
    def served(self, monkeypatch):
        """The module server over a notebook of four cells, with every read
        of the notebook and every run of a cell counted."""
        from jupyter_mcp_server import server

        Caller(monkeypatch).is_("ada")
        counted = SimpleNamespace(cells=0, ids=0, ran=[], language="", server=server.mcp)

        async def read_cells(**_):
            counted.cells += 1
            return reactive_tool.Cells(CELLS, counted.language)

        async def read_ids(**_):
            counted.ids += 1
            return [key for _, key, _ in CELLS]

        async def resolve(**_):
            raise AssertionError("the cell is found in the cells the call read")

        async def execute(self, mode, **arguments):
            counted.ran.append(arguments["cell_index"])
            self.broke = False
            return [f"cell {arguments['cell_index']} ran"]

        monkeypatch.setattr(server.reactive_tool, "read_cells", read_cells)
        monkeypatch.setattr(server.cell_ids, "cell_ids", read_ids)
        monkeypatch.setattr(server.cell_ids, "resolve", resolve)
        monkeypatch.setattr(server.ExecuteCellTool, "execute", execute)
        monkeypatch.setattr(server, "notebook_manager", NotebookManager())
        counted.manager = server.notebook_manager
        return counted

    def _use(self, served, name="nb"):
        served.manager.add_notebook(name, {"id": "k"}, server_url="local", path=f"{name}.ipynb")
        served.manager.set_current_notebook(name)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", EVERY_TOOL)
    @pytest.mark.parametrize("named", [None, "nobody"])
    async def test_with_no_notebook_in_use_nothing_is_read(self, served, tool, named):
        """The defect: reactive_run_stale answered "quote_from_bytes()
        expected bytes" when no notebook was in use."""
        arguments = dict(EVERY_TOOL[tool])
        if named:
            arguments["notebook_name"] = named
        async with connected(served.server, MODERN, declares=False) as session:
            result = await session.call(tool, arguments)
        assert result.get("isError") is True
        said = text_of(result)
        assert (NO_NOTEBOOK if named is None else _not_connected(named)) in said
        assert not any(raw in said for raw in RAW)
        assert (served.cells, served.ids, served.ran) == (0, 0, [])

    @pytest.mark.asyncio
    async def test_running_a_cell_reads_the_notebook_once_before_it_runs(self, served):
        self._use(served)
        reads_at_first_run = []

        async def execute(self, mode, **arguments):
            reads_at_first_run.append(served.cells)
            served.ran.append(arguments["cell_index"])
            self.broke = False
            return ["ran"]

        from jupyter_mcp_server import server

        served_execute = server.ExecuteCellTool.execute
        server.ExecuteCellTool.execute = execute
        try:
            async with connected(served.server, MODERN, declares=False) as session:
                result = await session.call("reactive_run_cell", {"cell_id": "a"})
        finally:
            server.ExecuteCellTool.execute = served_execute
        assert result["structuredContent"]["cell_index"] == 1
        assert served.ran == [1, 2, 3]
        assert reads_at_first_run[0] == 1  # found and planned on one read
        assert served.cells == 2  # and one after the run, for what is stale

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("reactive_plan", {"cell_id": "a"}),
            ("reactive_graph", {}),
            ("reactive_run_stale", {}),
        ],
    )
    async def test_a_question_reads_the_notebook_once(self, served, tool, arguments):
        self._use(served)
        async with connected(served.server, MODERN, declares=False) as session:
            result = await session.call(tool, arguments)
        assert result.get("isError") is not True, text_of(result)
        assert (served.cells, served.ids, served.ran) == (1, 0, [])

    @pytest.mark.asyncio
    async def test_the_current_notebook_is_the_one_run_to_the_end(self, served):
        """The name is settled once: every cell of the run is asked of it."""
        self._use(served, "first")
        asked = []

        async def execute(self, mode, **arguments):
            asked.append(arguments["notebook_name"])
            # Another client makes another notebook the current one meanwhile.
            served.manager.add_notebook("second", {"id": "k"}, server_url="local", path="s.ipynb")
            served.manager.set_current_notebook("second")
            self.broke = False
            return ["ran"]

        from jupyter_mcp_server import server

        served_execute = server.ExecuteCellTool.execute
        server.ExecuteCellTool.execute = execute
        try:
            async with connected(served.server, MODERN, declares=False) as session:
                await session.call("reactive_run_cell", {"cell_index": 1})
        finally:
            server.ExecuteCellTool.execute = served_execute
        assert asked == ["first", "first", "first"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", EVERY_TOOL)
    async def test_a_notebook_that_is_not_python_is_refused_on_the_one_read(self, served, tool):
        self._use(served)
        served.language = "r"
        async with connected(served.server, MODERN, declares=False) as session:
            result = await session.call(tool, EVERY_TOOL[tool])
        assert result.get("isError") is True
        assert "says it is written in r" in text_of(result)
        assert (served.cells, served.ids, served.ran) == (1, 0, [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", ["", "  \n\t"])
    async def test_empty_code_is_not_inserted(self, served, code):
        self._use(served)
        async with connected(served.server, MODERN, declares=False) as session:
            result = await session.call("reactive_run_code", {"code": code})
        assert result.get("isError") is True
        assert "The code is empty" in text_of(result)
        assert (served.cells, served.ran) == (0, [])


###############################################################################
# Over MCP, in both server modes.
###############################################################################


def _notebook(path, cells, language=None):
    notebook = nbformat.v4.new_notebook()
    notebook.cells = cells
    if language:
        notebook.metadata["kernelspec"] = {
            "name": language.lower(),
            "display_name": language,
            "language": language,
        }
    nbformat.write(notebook, path)


def _refusal(answer: dict) -> str:
    """The sentence a refused call was answered, and that it is one."""
    assert "error" in answer, answer
    assert not any(raw in answer["error"] for raw in RAW), answer["error"]
    return answer["error"]


@pytest.mark.asyncio
@timeout_wrapper(240)
async def test_the_first_day_over_mcp(mcp_server_url, content_dir):
    """What a new user meets, in the order they meet it."""
    stem = uuid.uuid4().hex[:8]
    empty, prose, code, other = (f"{kind}-{stem}" for kind in ("empty", "prose", "code", "r"))
    _notebook(content_dir / f"{empty}.ipynb", [])
    _notebook(
        content_dir / f"{prose}.ipynb",
        [nbformat.v4.new_markdown_cell("# Notes"), nbformat.v4.new_markdown_cell("More.")],
    )
    _notebook(
        content_dir / f"{code}.ipynb",
        [nbformat.v4.new_code_cell("x = 1"), nbformat.v4.new_code_cell("y = x + 1\nprint(y)")],
        language="python",
    )
    _notebook(
        content_dir / f"{other}.ipynb",
        [nbformat.v4.new_code_cell("x <- 1"), nbformat.v4.new_code_cell("print(x + 1)")],
        language="R",
    )
    async with MCPClient(mcp_server_url, token="MY_TOKEN") as client:
        # Before any notebook is used: each tool says what to do first.
        for tool, arguments in EVERY_TOOL.items():
            assert NO_NOTEBOOK in _refusal(await _call(client, tool, **arguments)), tool
            said = _refusal(await _call(client, tool, **arguments, notebook_name="nobody"))
            assert _not_connected("nobody") in said, tool

        # An empty notebook: there is nothing to run, and a cell can be added.
        await client.use_notebook(empty, f"{empty}.ipynb")
        for tool in OF_A_CELL:
            said = _refusal(await _call(client, tool, cell_index=0))
            assert "the notebook has no cell yet. Add one with reactive_run_code." in said, tool
        graph = await _call(client, "reactive_graph")
        assert graph["cells"] == [] and graph["message"].startswith("0 code cells")
        for include_not_run in (False, True):
            nothing = await _call(client, "reactive_run_stale", include_not_run=include_not_run)
            assert nothing["ran"] == []
            assert nothing["message"] == (
                "The notebook has no code cell: nothing was run. Add one with reactive_run_code."
            )
        assert "The code is empty" in _refusal(await _call(client, "reactive_run_code", code=" "))
        # The first cell of a notebook, on a kernel that may not be started
        # yet: the Jupyter extension starts one when the first cell runs.
        first = await _call(client, "reactive_run_code", code="a = 20\nprint(a + 1)")
        assert first["status"] == "ok" and first["cell_index"] == 0
        assert _printed(first) == "21\n" and first["defs"] == ["a"]
        graph = await _call(client, "reactive_graph")
        assert [cell["status"] for cell in graph["cells"]] == ["fresh"]

        # Only markdown cells: none is a cell to run.
        await client.use_notebook(prose, f"{prose}.ipynb")
        for tool in OF_A_CELL:
            said = _refusal(await _call(client, tool, cell_index=0, notebook_name=prose))
            assert "Cell 0 is a markdown cell" in said, tool
        graph = await _call(client, "reactive_graph", notebook_name=prose)
        assert graph["cells"] == []
        nothing = await _call(client, "reactive_run_stale", notebook_name=prose)
        assert nothing["ran"] == [] and "has no code cell" in nothing["message"]

        # A cell that is not there, by index and by id, and no cell named.
        await client.use_notebook(code, f"{code}.ipynb")
        for tool in OF_A_CELL:
            said = _refusal(await _call(client, tool, cell_index=7))
            assert "Cell index 7 is out of range: the notebook has 2 cells, 0 to 1." in said, tool
            said = _refusal(await _call(client, tool, cell_id="no-such-cell"))
            assert "No cell 'no-such-cell' in this notebook." in said, tool
            # An unknown id is not the index that came with it.
            said = _refusal(await _call(client, tool, cell_index=0, cell_id="no-such-cell"))
            assert "No cell 'no-such-cell' in this notebook." in said, tool
            said = _refusal(await _call(client, tool))
            assert "by cell_index or by cell_id" in said, tool
        said = _refusal(await _call(client, "reactive_run_code", code="q = 1", cell_index=9))
        assert "Cell index 9 is out of range: the notebook has 2 cells" in said
        said = _refusal(
            await _call(client, "reactive_run_cell", cell_index=7, cell_source="lost = 1")
        )
        assert "is out of range" in said
        # Nothing ran yet: nothing is stale, and the tool says what runs them.
        nothing = await _call(client, "reactive_run_stale")
        assert nothing["ran"] == [] and "include_not_run runs them" in nothing["message"]
        graph = await _call(client, "reactive_graph")
        assert [cell["status"] for cell in graph["cells"]] == [NOT_RUN, NOT_RUN]
        assert len(graph["cells"]) == 2  # no refused call left a cell behind
        # The first run, whether or not the notebook had a kernel before it.
        everything = await _call(client, "reactive_run_stale", include_not_run=True)
        assert [entry["cell_index"] for entry in everything["ran"]] == [0, 1]
        assert _printed(everything["ran"][1]) == "2\n"
        by_id = await _call(client, "reactive_run_cell", cell_id=graph["cells"][0]["cell_id"])
        assert by_id["cell_index"] == 0
        assert [entry["cell_index"] for entry in by_id["reactions"]] == [1]

        # A notebook that is not Python: its source is not read as if it were.
        await client.use_notebook(other, f"{other}.ipynb")
        for tool, arguments in EVERY_TOOL.items():
            said = _refusal(await _call(client, tool, **arguments, notebook_name=other))
            assert "says it is written in r" in said and "execute_cell" in said, tool
        assert "has 2 cells." in await client.read_notebook(other)  # nothing was inserted
