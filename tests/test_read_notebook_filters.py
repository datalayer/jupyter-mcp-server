# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`read_notebook` can narrow its listing with `search` and `cell_type` (#169),
or with an RFC 9535 JSONPath `selector` for what those cannot express (#507).

The filters keep each cell's index in the notebook, so what an agent finds can
be handed straight to the cell tools, and pagination counts matching cells.
"""

import contextlib
import uuid
from pathlib import Path
from typing import Any, cast

import nbformat
import pytest
from mcp.shared.exceptions import MCPError

from jupyter_mcp_server.models import Cell, CellSelectorError, Notebook
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.read_notebook_tool import ReadNotebookTool
from tests.test_common import MCPClient, timeout_wrapper

CELLS = [
    {"cell_type": "markdown", "source": "# Load the data"},
    {"cell_type": "code", "source": "import pandas as pd\ndf = pd.read_csv('data.csv')"},
    {"cell_type": "markdown", "source": "## Plot the DATA"},
    {"cell_type": "code", "source": "df.plot()"},
    {"cell_type": "raw", "source": "raw data"},
    {"cell_type": "code", "source": "print('done')"},
]


def _cell(cell_type: str, source: str | list[str]) -> Cell:
    return Cell.model_validate({"cell_type": cell_type, "source": source})


def _notebook() -> Notebook:
    return Notebook.model_validate({"cells": CELLS})


def _indices(brief_table: str) -> list[int]:
    """The Index column of a brief listing."""
    rows = brief_table.strip().splitlines()[1:]
    return [int(row.split("\t")[0]) for row in rows]


class TestCellMatches:
    def test_no_filter_matches_every_cell(self):
        assert all(cell.matches() for cell in _notebook().cells)
        assert all(cell.matches(search="") for cell in _notebook().cells)

    def test_cell_type(self):
        assert _cell("code", "x").matches(cell_type="code")
        assert not _cell("markdown", "x").matches(cell_type="code")

    def test_search_ignores_case(self):
        assert _cell("code", "df.Plot()").matches(search="pLoT")
        assert not _cell("code", "df.plot()").matches(search="hist")

    def test_search_reads_a_source_stored_as_lines(self):
        cell = _cell("code", ["import os\n", "os.getcwd()"])
        assert cell.matches(search="getcwd")
        assert cell.matches(search="os\nos")

    def test_both_filters_must_hold(self):
        cell = _cell("markdown", "plot")
        assert cell.matches(search="plot", cell_type="markdown")
        assert not cell.matches(search="plot", cell_type="code")


class TestFormatOutput:
    def test_unfiltered_listing_is_unchanged(self):
        assert _indices(_notebook().format_output(start_index=1, limit=3)) == [1, 2, 3]

    def test_cell_type_keeps_notebook_indices(self):
        output = _notebook().format_output(cell_type="code")
        assert _indices(output) == [1, 3, 5]

    def test_search_keeps_notebook_indices(self):
        assert _indices(_notebook().format_output(search="data")) == [0, 1, 2, 4]

    def test_filters_combine(self):
        output = _notebook().format_output(search="data", cell_type="markdown")
        assert _indices(output) == [0, 2]

    def test_limit_counts_matching_cells(self):
        assert _indices(_notebook().format_output(cell_type="code", limit=2)) == [1, 3]

    def test_start_index_is_where_the_scan_starts(self):
        output = _notebook().format_output(cell_type="code", start_index=2, limit=1)
        assert _indices(output) == [3]

    def test_detailed_format_shows_the_matching_sources(self):
        output = _notebook().format_output(response_format="detailed", search="plot")
        assert "=====Cell 2 | type: markdown" in output
        assert "=====Cell 3 | type: code" in output
        assert "df.plot()" in output
        assert "print('done')" not in output

    def test_no_match(self):
        output = _notebook().format_output(search="no such text")
        assert output == "No matching cells in the specified range"

    @pytest.mark.parametrize("bad_start", [-1, -10])
    def test_negative_start_index_raises(self, bad_start):
        with pytest.raises(ValueError, match="start_index"):
            _notebook().format_output(start_index=bad_start)

    @pytest.mark.parametrize("bad_limit", [-1, -5])
    def test_negative_limit_raises(self, bad_limit):
        with pytest.raises(ValueError, match="limit"):
            _notebook().format_output(limit=bad_limit)


READ_CSV = "$.cells[?@.cell_type == 'code' && search(@.source, 'read_csv')]"
TAGGED = "$.cells[?@.metadata.tags[?@ == 'mycustomtag']]"

TAGGED_CELLS = [
    {"cell_type": "markdown", "source": "# Intro", "metadata": {"tags": ["mycustomtag"]}},
    # read_csv in a markdown cell must not match the code-only selector.
    {"cell_type": "markdown", "source": "We call read_csv below", "metadata": {}},
    # Source stored as a list of lines, the way an .ipynb file often has it.
    {
        "cell_type": "code",
        "source": ["import pandas as pd\n", "df = pd.read_csv('a.csv')"],
        "metadata": {"tags": ["other", "mycustomtag"]},
        "outputs": [],
        "execution_count": 1,
    },
    # No metadata at all.
    {"cell_type": "code", "source": "df.head()"},
    {"cell_type": "code", "source": "pd.read_csv('b.csv')", "metadata": {"tags": "mycustomtag"}},
    {"cell_type": "raw", "source": "read_csv", "metadata": {"tags": ["mycustomtag"]}},
    {"cell_type": "code", "source": "other = pd.read_csv('c.csv')", "metadata": {"tags": []}},
]


def _tagged_notebook() -> Notebook:
    return Notebook.model_validate({"cells": TAGGED_CELLS})


class TestSelectCellIndices:
    def test_code_cells_containing_read_csv(self):
        assert _tagged_notebook().select_cell_indices(READ_CSV) == [2, 4, 6]

    def test_cells_tagged(self):
        # Cell 4's tags is a string, not a list: the nested filter selects
        # nothing from it, so it does not count as tagged.
        assert _tagged_notebook().select_cell_indices(TAGGED) == [0, 2, 5]

    def test_tag_and_type_combined(self):
        selector = "$.cells[?@.cell_type == 'code' && @.metadata.tags[?@ == 'mycustomtag']]"
        assert _tagged_notebook().select_cell_indices(selector) == [2]

    def test_missing_metadata_is_not_an_error(self):
        selector = "$.cells[?@.metadata.tags]"
        assert _tagged_notebook().select_cell_indices(selector) == [0, 2, 4, 5, 6]

    def test_source_lines_are_joined(self):
        # Spans the line break of a source stored as a list of lines.
        # `\n` is the JSONPath string escape for a newline.
        selector = r"$.cells[?search(@.source, 'pd\ndf')]"
        assert _tagged_notebook().select_cell_indices(selector) == [2]

    def test_match_is_a_whole_string_regex(self):
        # A regex backslash is itself escaped inside a JSONPath string literal.
        selector = r"$.cells[?match(@.source, 'df\\.head\\(\\)')]"
        assert _tagged_notebook().select_cell_indices(selector) == [3]
        # match() anchors at both ends, search() does not.
        assert _tagged_notebook().select_cell_indices("$.cells[?match(@.source, 'head')]") == []

    def test_index_slice_and_duplicates(self):
        notebook = _tagged_notebook()
        assert notebook.select_cell_indices("$.cells[-1, 0, 0]") == [0, 6]
        assert notebook.select_cell_indices("$.cells[1:3]") == [1, 2]
        assert notebook.select_cell_indices("$.cells[*]") == list(range(7))

    def test_descendant_query_selecting_cells(self):
        assert _tagged_notebook().select_cell_indices("$..[?@.cell_type == 'raw']") == [5]

    def test_no_match_is_empty(self):
        assert _tagged_notebook().select_cell_indices("$.cells[?@.cell_type == 'x']") == []
        assert Notebook().select_cell_indices(TAGGED) == []

    @pytest.mark.parametrize(
        "selector",
        [
            "$.cells[?",  # unterminated
            "cells[0]",  # no root identifier
            "$.cells[?@.source contains 'x']",  # python-jsonpath extension, not RFC 9535
            "$.cells[?@.metadata.tags in ['x']]",  # likewise
            "$.cells[?match(@.source)]",  # wrong arity
        ],
    )
    def test_invalid_syntax(self, selector):
        with pytest.raises(CellSelectorError, match="Invalid selector") as info:
            _tagged_notebook().select_cell_indices(selector)
        # The error teaches the expected shape.
        assert "$.cells" in str(info.value)
        assert "mycustomtag" in str(info.value)

    @pytest.mark.parametrize(
        "selector",
        [
            "$",
            "$.cells",
            "$.metadata",
            "$.cells[*].source",
            "$.cells[0].metadata.tags[0]",
            # Looks like a filter over cells, but the root is the notebook
            # document, so it filters the document's members.
            "$[?@[0]]",
        ],
    )
    def test_selecting_something_other_than_cells(self, selector):
        with pytest.raises(CellSelectorError, match="not a cell"):
            _tagged_notebook().select_cell_indices(selector)

    def test_selector_error_is_a_value_error(self):
        assert issubclass(CellSelectorError, ValueError)


class TestFormatOutputSelected:
    def test_keeps_notebook_indices(self):
        output = _tagged_notebook().format_output(selected=[2, 4, 6])
        assert _indices(output) == [2, 4, 6]

    def test_pagination_counts_selected_cells(self):
        notebook = _tagged_notebook()
        assert _indices(notebook.format_output(selected=[2, 4, 6], limit=2)) == [2, 4]
        assert _indices(notebook.format_output(selected=[2, 4, 6], start_index=3)) == [4, 6]
        output = notebook.format_output(selected=[2, 4, 6], start_index=3, limit=1)
        assert _indices(output) == [4]

    def test_empty_selection(self):
        output = _tagged_notebook().format_output(selected=[])
        assert output == "No matching cells in the specified range"

    def test_detailed(self):
        output = _tagged_notebook().format_output(response_format="detailed", selected=[2])
        assert "=====Cell 2 | type: code | execution count: 1=====" in output
        assert "import pandas as pd\ndf = pd.read_csv('a.csv')" in output
        assert "df.head()" not in output


class _Manager:
    def __init__(self, cells):
        self._cells = cells

    def __contains__(self, name):
        return name == "nb"

    def list_all_notebooks(self):
        return {"nb": {}}

    @contextlib.asynccontextmanager
    async def get_notebook_connection(self, name):
        assert name == "nb"
        cells = self._cells

        class _Document:
            def as_dict(self):
                return {"cells": cells, "metadata": {}, "nbformat": 4, "nbformat_minor": 5}

        yield _Document()


async def _read(cells=CELLS, **kwargs: Any) -> str:
    return await ReadNotebookTool().execute(
        mode=ServerMode.MCP_SERVER,
        notebook_manager=cast(Any, _Manager(cells)),
        notebook_name="nb",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_header_counts_every_match_not_just_the_page():
    result = await _read(cell_type="code", limit=1)

    assert result.startswith(
        "Notebook nb has 6 cells. Cells matching the filters (cell_type='code'): 3.\n"
    )
    assert _indices(result.split("\n", 2)[2]) == [1]


@pytest.mark.asyncio
async def test_header_names_both_filters():
    result = await _read(search="data", cell_type="markdown")

    assert "Cells matching the filters (search='data', cell_type='markdown'): 2." in result


@pytest.mark.asyncio
async def test_empty_search_is_no_filter():
    result = await _read(search="")

    assert result.startswith("Notebook nb has 6 cells.\n")
    assert "matching the filters" not in result
    assert _indices(result.split("\n", 2)[2]) == [0, 1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_no_match_reports_zero():
    result = await _read(search="no such text")

    assert "Cells matching the filters (search='no such text'): 0." in result
    assert "No matching cells in the specified range" in result


@pytest.mark.asyncio
async def test_start_index_past_the_end_is_still_out_of_range():
    result = await _read(search="data", start_index=6)

    assert result == "Start index 6 is out of range. Notebook has 6 cells."


@pytest.mark.asyncio
async def test_negative_start_index_is_out_of_range():
    result = await _read(start_index=-1)

    assert result == "Start index -1 is out of range. Notebook has 6 cells."


@pytest.mark.asyncio
async def test_negative_limit_raises_value_error():
    with pytest.raises(ValueError, match="limit"):
        await _read(limit=-1)


@pytest.mark.asyncio
async def test_selector_header_and_listing():
    result = await _read(TAGGED_CELLS, selector=READ_CSV)

    assert result.startswith(
        f"Notebook nb has 7 cells. Cells matching the selector ({READ_CSV!r}): 3.\n"
    )
    assert _indices(result.split("\n", 2)[2]) == [2, 4, 6]


@pytest.mark.asyncio
async def test_selector_header_counts_every_match_not_just_the_page():
    result = await _read(TAGGED_CELLS, selector=TAGGED, start_index=1, limit=1)

    assert f"Cells matching the selector ({TAGGED!r}): 3." in result
    assert _indices(result.split("\n", 2)[2]) == [2]


@pytest.mark.asyncio
async def test_selector_detailed():
    result = await _read(TAGGED_CELLS, selector=TAGGED, response_format="detailed")

    assert "=====Cell 0 | type: markdown" in result
    assert "=====Cell 2 | type: code" in result
    assert "=====Cell 5 | type: raw" in result
    assert "df.head()" not in result


@pytest.mark.asyncio
async def test_selector_with_no_match():
    result = await _read(TAGGED_CELLS, selector="$.cells[?@.metadata.tags[?@ == 'nope']]")

    assert "Cells matching the selector" in result
    assert ": 0." in result
    assert "No matching cells in the specified range" in result


@pytest.mark.asyncio
async def test_empty_selector_is_no_selector():
    result = await _read(selector="")

    assert result.startswith("Notebook nb has 6 cells.\n")
    assert _indices(result.split("\n", 2)[2]) == [0, 1, 2, 3, 4, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "named"),
    [
        ({"search": "data"}, "search"),
        ({"cell_type": "code"}, "cell_type"),
        ({"search": "data", "cell_type": "code"}, "search or cell_type"),
    ],
)
async def test_selector_excludes_search_and_cell_type(kwargs, named):
    with pytest.raises(ValueError, match=f"selector cannot be combined with {named}"):
        await _read(selector=TAGGED, **kwargs)


@pytest.mark.asyncio
async def test_selector_with_empty_search_is_allowed():
    # search defaults to "" on the tool, which means no filter.
    result = await _read(TAGGED_CELLS, selector=TAGGED, search="")

    assert _indices(result.split("\n", 2)[2]) == [0, 2, 5]


class _UnreadableManager(_Manager):
    @contextlib.asynccontextmanager
    async def get_notebook_connection(self, name):
        raise AssertionError("an invalid selector must fail before the notebook is read")
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_invalid_selector_fails_before_reading_the_notebook():
    with pytest.raises(CellSelectorError, match="Invalid selector"):
        await ReadNotebookTool().execute(
            mode=ServerMode.MCP_SERVER,
            notebook_manager=cast(Any, _UnreadableManager(CELLS)),
            notebook_name="nb",
            selector="$.cells[?",
        )


@pytest.mark.asyncio
async def test_non_cell_selector_is_an_input_error():
    with pytest.raises(CellSelectorError, match="not a cell"):
        await _read(selector="$.cells[*].source")


@pytest.mark.asyncio
async def test_selector_in_jupyter_server_mode(monkeypatch):
    """The local (JUPYTER_SERVER) read path, falling back to the contents manager."""
    from jupyter_mcp_server.jupyter_extension import context as context_module

    class _Context:
        serverapp = None

    class _ContentsManager:
        def get(self, path, content=True, type=None):  # noqa: A002
            assert path == "nb.ipynb"
            return {"content": {"cells": TAGGED_CELLS, "metadata": {}}}

    class _LocalManager(_Manager):
        def get_notebook_path(self, name):
            return "nb.ipynb"

    monkeypatch.setattr(context_module, "get_server_context", lambda: _Context())

    async def read(**kwargs):
        return await ReadNotebookTool().execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=_ContentsManager(),
            notebook_manager=cast(Any, _LocalManager(TAGGED_CELLS)),
            notebook_name="nb",
            **kwargs,
        )

    result = await read(selector=TAGGED)
    assert _indices(result.split("\n", 2)[2]) == [0, 2, 5]
    with pytest.raises(CellSelectorError, match="Invalid selector"):
        await read(selector="$.cells[?")
    with pytest.raises(ValueError, match="cannot be combined with cell_type"):
        await read(selector=TAGGED, cell_type="code")


async def _call_expecting_error(client: MCPClient, arguments: dict[str, Any]) -> str:
    """Call read_notebook and return the text of the error it must fail with."""
    try:
        result = await client._session.call_tool("read_notebook", arguments=arguments)  # type: ignore[union-attr]
    except MCPError as error:
        # The extension reports tool failures as protocol errors.
        return str(error)
    assert result.is_error, result
    return "\n".join(block.text for block in result.content if hasattr(block, "text"))


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_read_notebook_selector_over_mcp(mcp_server_url):
    filename = f"selector-{uuid.uuid4().hex}.ipynb"
    path = Path("dev/content") / filename
    notebook = nbformat.v4.new_notebook()
    notebook.cells = [
        nbformat.v4.new_markdown_cell("# Load with read_csv", metadata={"tags": ["mycustomtag"]}),
        nbformat.v4.new_code_cell("import pandas as pd\ndf = pd.read_csv('data.csv')"),
        nbformat.v4.new_code_cell("df.plot()", metadata={"tags": ["mycustomtag"]}),
        nbformat.v4.new_code_cell("more = pd.read_csv('more.csv')"),
    ]
    nbformat.write(notebook, path)
    try:
        client = MCPClient(mcp_server_url, token="MY_TOKEN")
        async with client:
            await client.use_notebook("selector", filename)
            by_csv = await client.read_notebook("selector", selector=READ_CSV)
            by_tag = await client.read_notebook("selector", selector=TAGGED)
            paged = await client.read_notebook(
                "selector", selector=READ_CSV, start_index=2, response_format="detailed"
            )
            invalid = await _call_expecting_error(
                client, {"notebook_name": "selector", "selector": "$.cells[?"}
            )
            not_cells = await _call_expecting_error(
                client, {"notebook_name": "selector", "selector": "$.cells[*].source"}
            )
            combined = await _call_expecting_error(
                client,
                {"notebook_name": "selector", "selector": TAGGED, "cell_type": "code"},
            )

        assert f"Cells matching the selector ({READ_CSV!r}): 2." in by_csv
        assert _indices(by_csv.split("\n", 2)[2]) == [1, 3]
        assert _indices(by_tag.split("\n", 2)[2]) == [0, 2]
        assert "=====Cell 3 | type: code" in paged
        assert "=====Cell 1 " not in paged
        assert "Invalid selector" in invalid
        assert "not a cell" in not_cells
        assert "cannot be combined with cell_type" in combined
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_read_notebook_filters_over_mcp(mcp_server_url):
    filename = f"filters-{uuid.uuid4().hex}.ipynb"
    path = Path("dev/content") / filename
    notebook = nbformat.v4.new_notebook()
    notebook.cells = [
        nbformat.v4.new_markdown_cell("# Load the data"),
        nbformat.v4.new_code_cell("import pandas as pd"),
        nbformat.v4.new_markdown_cell("## Plot the data"),
        nbformat.v4.new_code_cell("df.plot()"),
    ]
    nbformat.write(notebook, path)
    try:
        client = MCPClient(mcp_server_url, token="MY_TOKEN")
        async with client:
            await client.use_notebook("filters", filename)
            by_type = await client.read_notebook("filters", cell_type="code")
            by_text = await client.read_notebook("filters", search="PLOT")
            unfiltered = await client.read_notebook("filters")

        assert "Cells matching the filters (cell_type='code'): 2." in by_type
        assert _indices(by_type.split("\n", 2)[2]) == [1, 3]
        assert "Cells matching the filters (search='PLOT'): 2." in by_text
        assert _indices(by_text.split("\n", 2)[2]) == [2, 3]
        assert "matching the filters" not in unfiltered
        assert _indices(unfiltered.split("\n", 2)[2]) == [0, 1, 2, 3]
    finally:
        path.unlink(missing_ok=True)


# The cells as an .ipynb file stores them (#555): sources as lists of lines
# ending in "\n", attachments on a markdown cell.
IPYNB_CELLS = [
    {
        "cell_type": "code",
        "id": "c0",
        "source": ["import os\n"],
        "metadata": {},
        "outputs": [],
        "execution_count": None,
    },
    {
        "cell_type": "markdown",
        "id": "m1",
        "source": ["![img](attachment:img.png)\n"],
        "metadata": {},
        "attachments": {"img.png": {"image/png": "iVBORw0KGgo="}},
    },
    {"cell_type": "raw", "id": "r2", "source": "plain\n\n", "metadata": {}},
    {"cell_type": "markdown", "id": "m3", "source": "no attachments", "metadata": {}},
]


def _ipynb_notebook() -> Notebook:
    return Notebook.model_validate({"cells": IPYNB_CELLS})


class TestSelectorDocumentMatchesTheFile:
    def test_source_is_the_joined_lines_with_trailing_newlines(self):
        sources = [cell["source"] for cell in _ipynb_notebook().selector_document()["cells"]]
        assert sources == [
            "import os\n",
            "![img](attachment:img.png)\n",
            "plain\n\n",
            "no attachments",
        ]

    def test_equality_on_the_exact_source(self):
        notebook = _ipynb_notebook()
        assert notebook.select_cell_indices(r"$.cells[?@.source == 'import os\n']") == [0]
        assert notebook.select_cell_indices("$.cells[?@.source == 'import os']") == []

    def test_attachments_are_kept(self):
        notebook = _ipynb_notebook()
        assert notebook.select_cell_indices("$.cells[?@.attachments]") == [1]
        assert notebook.select_cell_indices("$.cells[?@.attachments['img.png']]") == [1]
        cells = notebook.selector_document()["cells"]
        assert cells[1]["attachments"] == {"img.png": {"image/png": "iVBORw0KGgo="}}
        # A cell without attachments has no key, as in the file.
        assert "attachments" not in cells[2]
        assert "attachments" not in cells[3]

    def test_document_round_trips_an_nbformat_notebook(self):
        nb = nbformat.v4.new_notebook()
        nb.cells = [
            nbformat.v4.new_code_cell("import os\n"),
            nbformat.v4.new_markdown_cell(
                "![img](attachment:img.png)",
                attachments={"img.png": {"image/png": "iVBORw0KGgo="}},
            ),
        ]
        notebook = Notebook.model_validate(nbformat.reads(nbformat.writes(nb), as_version=4))
        cells = notebook.selector_document()["cells"]
        assert cells[0]["source"] == "import os\n"
        assert cells[1]["attachments"] == {"img.png": {"image/png": "iVBORw0KGgo="}}
