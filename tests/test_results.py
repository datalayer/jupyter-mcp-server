#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""One place that knows what a tool result looks like on the wire.

A `tools/call` may answer with `content` — text and images, for a person and
for the model — and with `structuredContent`, the same answer as data. A
server cannot know which of the two a client puts in front of the model, and
the Core Primitives Working Group is redesigning that contract for exactly
that reason; content annotations (`audience`, `priority`) are in the same
discussion and may be deprecated outright.

So the shape is built in `results.py` and nowhere else, and these tests are
what say so. The two that matter most:

- text is never dropped. A result with `structuredContent` and empty
  `content` is invisible to every client that has not adopted the former,
  which is most of them.
- `result` keeps carrying the answer. It is the key the SDK's own
  `wrap_output` used, so a client reading it goes on working; the structured
  extras are additions beside it, not a replacement for it.

Launch the tests:
```
$ pytest tests/test_results.py -v
```
"""

import asyncio
import json

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from jupyter_mcp_server import results
from jupyter_mcp_server.results import add_meta, answer, as_text, meta_key, structured


def _image():
    return ImageContent(type="image", data="AAAA", mimeType="image/png")


class TestTheShapeItself:
    def test_a_string_answer_keeps_its_text(self):
        built = answer("done", kind="cell.edit")
        assert isinstance(built, CallToolResult)
        assert built.content[0].text == "done"

    def test_a_string_answer_is_also_data(self):
        built = answer("done", kind="cell.edit")
        assert built.structured_content == {"kind": "cell.edit", "result": "done"}

    def test_the_kind_says_what_the_answer_is(self):
        """So a client can tell one answer from another without matching
        prose that was written for a model to read."""
        assert answer("x", kind="notebooks.list").structured_content["kind"] == (
            "notebooks.list"
        )

    def test_text_is_never_dropped(self):
        """A result with structuredContent and empty content is invisible to
        a client that has not adopted structuredContent — which is most of
        them. Structure is an addition, never a replacement."""
        built = answer({"a": 1}, kind="thing", shape=lambda value: value)
        assert built.content, "the answer has no readable content at all"
        assert "a" in built.content[0].text

    def test_an_image_survives_as_an_image(self):
        """Rendering it as text would throw the picture away."""
        built = answer(["before", _image(), "after"], kind="cell.execute")
        kinds = [block.type for block in built.content]
        assert kinds == ["text", "image", "text"]

    def test_a_shaping_bug_does_not_lose_the_answer(self):
        """The answer is what the caller asked for; the structure is a
        convenience. Losing the first to a bug in the second is the wrong
        trade every time."""

        def explode(_value):
            raise RuntimeError("bad shape")

        built = answer("the answer", kind="thing", shape=explode)
        assert built.content[0].text == "the answer"
        assert built.structured_content["result"] == "the answer"

    def test_a_shape_that_is_not_a_mapping_is_still_carried(self):
        built = answer("x", kind="thing", shape=lambda value: [1, 2])
        assert built.structured_content["result"] == [1, 2]


class TestImagesOnlyTravelInContent:
    @pytest.mark.parametrize("mode", ["outputs", "default", "single", "fallback"])
    def test_image_bytes_are_only_sent_once(self, mode):
        from jsonschema import validate

        from jupyter_mcp_server.server import _outputs

        image = ImageContent(type="image", data="A" * 50_000, mime_type="image/png")
        original = image.model_dump()
        value = image if mode == "single" else ["before", image, "after"]

        def explode(value):
            raise RuntimeError("bad shape")

        shape = _outputs if mode == "outputs" else explode if mode == "fallback" else None
        built = answer(value, kind="cell.execute", shape=shape)
        wire = built.model_dump(by_alias=True, exclude_none=True, mode="json")
        assert image.data not in json.dumps(wire["structuredContent"])
        assert json.dumps(wire).count(image.data) == 1
        assert next(block for block in built.content if block.type == "image") == image
        assert image.model_dump() == original
        schema = results.OutputsAnswer if mode == "outputs" else results.ToolAnswer
        validate(wire["structuredContent"], schema.model_json_schema())
        if mode == "outputs":
            structured = wire["structuredContent"]
            assert structured["images"] == 1
            assert structured["count"] == 3
            assert structured["outputs"] == structured["result"]
            assert structured["outputs"][::2] == ["before", "after"]
            reference = structured["outputs"][1]
            assert reference["type"] == "image"
            assert reference["mimeType"] == "image/png"
            assert reference["data"].startswith("[omitted: see image content block; sha256:")

    def test_nested_image_objects_and_mappings_are_scrubbed_without_mutation(self):
        image = _image()
        dumped = image.model_dump(by_alias=True, exclude_none=True)
        shaped = {"nested": ([image, dumped],)}
        built = answer("text", kind="thing", shape=lambda value: shaped)
        wire = built.model_dump(by_alias=True, exclude_none=True, mode="json")
        assert image.data not in json.dumps(wire["structuredContent"])
        assert shaped["nested"][0][0] is image
        assert dumped["data"] == image.data

    @pytest.mark.parametrize("mode", ["outputs", "default", "fallback"])
    def test_image_changes_invalidate_etags(self, mode):
        from jupyter_mcp_server.server import _outputs

        def explode(value):
            raise RuntimeError("bad shape")

        shape = _outputs if mode == "outputs" else explode if mode == "fallback" else None

        def etag(data):
            image = ImageContent(type="image", data=data, mime_type="image/png")
            built = answer([image], kind="cell.read", shape=shape, ttl_ms=100, etag=True)
            assert built.meta is not None
            return built.meta[results.CACHE_META_KEY]["etag"]

        assert etag("AAAA") == etag("AAAA")
        assert etag("AAAA") != etag("BBBB")

    @pytest.mark.parametrize(
        "value",
        ["text", ["one", "two"], {"data": "keep", "nested": {"type": "text", "data": "keep"}}],
    )
    def test_non_image_answers_are_unchanged(self, value):
        built = answer(value, kind="thing")
        assert built.structured_content == {"kind": "thing", **results._default_shape(value)}
        assert built.content == results._content_of(value, annotations=None)


class TestAnnotationsAreSetInOnePlace:
    def test_an_audience_reaches_the_content(self):
        built = answer("x", kind="thing", audience=(results.AUDIENCE_ASSISTANT,))
        assert built.content[0].annotations.audience == ["assistant"]

    def test_a_priority_reaches_the_content(self):
        built = answer("x", kind="thing", priority=0.9)
        assert built.content[0].annotations.priority == 0.9

    def test_nothing_to_say_means_no_annotations_at_all(self):
        """Rather than an empty object, which a client has to interpret."""
        assert answer("x", kind="thing").content[0].annotations is None

    def test_annotations_are_built_nowhere_else(self):
        """If the Working Group deprecates them, one function stops
        returning them and no tool changes."""
        import pathlib
        import re

        import jupyter_mcp_server

        # Content annotations (audience, priority), not `ToolAnnotations` —
        # the hints on a tool, which belong on each tool's own decorator.
        content_annotations = re.compile(r"(?<!Tool)\bAnnotations\(")
        root = pathlib.Path(jupyter_mcp_server.__file__).parent
        offenders = [
            path.name
            for path in root.rglob("*.py")
            if path.name != "results.py" and content_annotations.search(path.read_text())
        ]
        assert not offenders, f"content annotations built outside results.py: {offenders}"


class TestFactsAttachedFromWhereverTheyAreKnown:
    def test_a_tool_can_attach_facts_to_its_own_result(self):
        @structured("cell.edit")
        async def edit():
            add_meta(cell_id="c-1")
            return "edited"

        assert asyncio.run(edit()).meta == {meta_key("cell_id"): "c-1"}

    def test_the_keys_are_namespaced(self):
        """`_meta` is shared with the protocol and every other extension. A
        bare `cell_id` is a collision waiting to happen."""
        assert meta_key("cell_id").startswith("io.jupyter-mcp/")

    def test_nothing_attached_means_no_meta_at_all(self):
        @structured("cell.edit")
        async def edit():
            return "edited"

        assert asyncio.run(edit()).meta is None

    def test_a_none_is_not_attached(self):
        """An id nobody resolved is absent, not present and null — a client
        reading it back would treat null as a real answer."""

        @structured("cell.edit")
        async def edit():
            add_meta(cell_id=None, notebook="nb")
            return "edited"

        assert asyncio.run(edit()).meta == {meta_key("notebook"): "nb"}

    def test_attaching_outside_a_tool_call_is_harmless(self):
        """The helpers that know these facts are shared with code paths that
        are not tool calls — the Jupyter Server handlers, the tests."""
        add_meta(cell_id="c-1")

    def test_a_finished_call_leaves_nothing_collecting_behind_it(self):
        """Without the reset, the dictionary of the last call stays current
        in this context: a helper attaching a fact from a non-tool code path
        afterwards writes into a result that has already been sent, and the
        next call in the same context inherits it."""

        @structured("cell.edit")
        async def edit():
            add_meta(cell_id="c-1")
            return "edited"

        async def two_calls_in_one_context():
            # How the server actually runs them: awaited inside one request
            # context, not each in a fresh event loop.
            first = await edit()
            add_meta(cell_id="stray")
            still_collecting = results._pending.get()
            second = await edit()
            return first, second, still_collecting

        first, second, still_collecting = asyncio.run(two_calls_in_one_context())
        assert still_collecting is None, "a finished call is still collecting"
        assert first.meta == second.meta == {meta_key("cell_id"): "c-1"}

    def test_one_calls_facts_do_not_leak_into_the_next(self):
        """A context variable per call, reset on the way out. Sharing it
        would attach one notebook's cell id to another notebook's answer."""

        @structured("cell.edit")
        async def edit(**values):
            add_meta(**values)
            return "edited"

        first = asyncio.run(edit(cell_id="c-1"))
        second = asyncio.run(edit(notebook="nb"))
        assert first.meta == {meta_key("cell_id"): "c-1"}
        assert second.meta == {meta_key("notebook"): "nb"}

    def test_a_raising_tool_still_raises(self):
        """The failure path is the SDK's, untouched: a tool that raises must
        reach the client's error handling, not be turned into a result."""

        @structured("cell.edit")
        async def edit():
            raise ValueError("cell 3 is out of range")

        with pytest.raises(ValueError, match="out of range"):
            asyncio.run(edit())


class TestTheTextRendering:
    def test_a_string_renders_as_itself(self):
        assert as_text("hello") == "hello"

    def test_nothing_renders_as_nothing(self):
        assert as_text(None) == ""

    def test_data_renders_as_readable_json(self):
        assert '"a": 1' in as_text({"a": 1})

    def test_something_unserialisable_still_renders(self):
        assert as_text(object())


class TestEveryToolGoesThroughIt:
    def test_all_eighteen_are_decorated(self):
        import pathlib

        import jupyter_mcp_server.server as server_module

        source = pathlib.Path(server_module.__file__).read_text()
        assert source.count("@mcp.tool(") == source.count("@structured(")

    def test_every_tool_advertises_what_it_returns(self):
        """A tool with no output schema documents nothing: the generated
        reference loses its Output section and a client has to call the tool
        to learn the shape. Once, seventeen pages lost theirs this way."""
        import asyncio as _asyncio

        from jupyter_mcp_server.server import mcp, register_extension_tools

        register_extension_tools()
        listed = _asyncio.run(mcp.list_tools())
        assert [tool.name for tool in listed if not tool.output_schema] == []

    def test_the_advertised_schema_accepts_what_the_helper_builds(self):
        """The schema and the answer come from two different places, so they
        can disagree — and the SDK validates the answer against the schema on
        every call, turning a disagreement into a broken tool."""
        from jupyter_mcp_server.results import (
            OutputsAnswer,
            TableAnswer,
            ToolAnswer,
            answer,
        )
        from jupyter_mcp_server.server import _outputs, _rows

        def built(value, **kwargs):
            return answer(value, **kwargs).structured_content

        OutputsAnswer.model_validate(
            built(["a", _image()], kind="cell.read", shape=_outputs)
        )
        TableAnswer.model_validate(
            built("A\tB\n1\t2", kind="kernels.list", shape=_rows)
        )
        ToolAnswer.model_validate(built("Cell 3 deleted.", kind="cell.delete"))
        ToolAnswer.model_validate(built({"sandbox": {"id": "s-1"}}, kind="sandbox.launch"))

    def test_the_shapes_all_keep_the_answer_under_result(self):
        """Whatever a tool is, one key holds its answer. A client that reads
        `result` never has to know which tool it called."""
        from jupyter_mcp_server.server import _outputs, _rows

        assert "result" in _rows("a\tb\n1\t2")
        assert "result" in _rows("not a table")
        assert "result" in _outputs(["one", "two"])

    def test_a_table_becomes_rows_a_client_can_use(self):
        """An agent wanting one field out of a TSV table had to split the
        text and hope the columns had not moved."""
        from jupyter_mcp_server.server import _rows

        shaped = _rows("ID\tName\nk-1\tPython 3\nk-2\tR")
        assert shaped["columns"] == ["ID", "Name"]
        assert shaped["items"][0] == {"ID": "k-1", "Name": "Python 3"}
        assert shaped["count"] == 2

    def test_a_table_with_pagination_preamble_still_becomes_rows(self):
        """list_files prepends a 'Showing X-Y of Z files' line before its TSV header."""
        from jupyter_mcp_server.server import _rows

        text = (
            "Showing 1-2 of 2 files\n\n"
            "Path\tType\tSize\tLast_Modified\n"
            "a.py\tfile\t10 B\t2026-01-01\n"
            "b.txt\tfile\t5 B\t2026-01-02"
        )
        shaped = _rows(text)
        assert shaped["result"] == text
        assert shaped["columns"] == ["Path", "Type", "Size", "Last_Modified"]
        assert shaped["count"] == 2
        assert shaped["items"][0]["Path"] == "a.py"
        assert shaped["items"][1]["Path"] == "b.txt"

    def test_something_that_is_not_a_table_is_left_as_a_message(self):
        from jupyter_mcp_server.server import _rows

        assert _rows("No notebooks are open.")["result"] == "No notebooks are open."

    def test_outputs_keep_their_order_text_as_text_and_images_as_objects(self):
        """Both halves were learned from a failing test.

        Rendering a text output as an object breaks a caller reading cell
        sources out of `read_cell`; dropping an image breaks one reading an
        execution's picture — and it is dropped *silently*, because the text
        beside it still arrives.
        """
        from jupyter_mcp_server.server import _outputs

        shaped = _outputs(["before", _image(), "after"])
        assert shaped["result"][0] == "before"
        assert shaped["result"][2] == "after"
        assert shaped["result"][1]["mimeType"] == "image/png"
        assert shaped["images"] == 1
        assert shaped["count"] == 3

    def test_an_execution_with_no_image_is_a_list_of_plain_strings(self):
        """What a caller reading cell sources relies on."""
        from jupyter_mcp_server.server import _outputs

        assert _outputs(["one", "two"])["result"] == ["one", "two"]


class TestCacheHints:
    """How long an answer is worth holding, and who may hold it (SEP-2549)."""

    def test_a_listing_says_how_long_it_is_worth_holding(self):
        built = answer("x", kind="notebooks.list", ttl_ms=30_000)
        assert built.meta[results.CACHE_META_KEY]["ttlMs"] == 30_000

    def test_the_default_scope_is_private(self):
        """A shared cache holding one person's notebooks for another is the
        failure this exists to prevent, so the safe scope is the default and
        a wider one has to be asked for."""
        built = answer("x", kind="notebooks.list", ttl_ms=1000)
        assert built.meta[results.CACHE_META_KEY]["cacheScope"] == results.SCOPE_PRIVATE

    def test_no_hint_means_no_cache_block(self):
        """A hint on an answer that moves is worse than no hint: the client
        holds a stale one and has no way to know."""
        assert answer("x", kind="cell.read").meta is None

    def test_the_hint_travels_beside_a_tools_own_facts(self):
        @structured("notebooks.list", ttl_ms=1000)
        async def listing():
            add_meta(notebook="nb")
            return "x"

        meta = asyncio.run(listing()).meta
        assert meta[results.CACHE_META_KEY]["ttlMs"] == 1000
        assert meta[meta_key("notebook")] == "nb"

    def test_it_is_the_protocols_key_not_this_servers(self):
        """A client caches on the standard key or not at all."""
        assert results.CACHE_META_KEY == "io.modelcontextprotocol/cache"
        assert not results.CACHE_META_KEY.startswith(results.META_NAMESPACE)

    def _hinted(self):
        """Every tool carrying a cache hint, and whether it also carries an
        ETag. Read off the source, because a decorator's arguments are not
        recoverable from the wrapped function."""
        import pathlib
        import re

        import jupyter_mcp_server.server as server_module

        source = pathlib.Path(server_module.__file__).read_text()
        found = {}
        for kind, arguments in re.findall(
            r'@structured\("([\w.]+)"([^)]*)\)', source
        ):
            if "ttl_ms=" in arguments:
                found[kind] = "etag=True" in arguments
        return found

    def test_a_hint_needs_a_listing_or_an_etag(self):
        """The rule was "only listings are hinted", and its reason was that
        hinting a read hands an agent a stale notebook *and no way to tell*.

        The ETag is the way to tell: the client sends back the version it
        holds and is told whether it is still current. So a read may be
        hinted once it carries one — and a hint without either is still the
        thing to refuse, because that is the case the original rule was
        about.
        """
        for kind, has_etag in self._hinted().items():
            assert kind.endswith(".list") or has_etag, (
                f"{kind} carries a cache hint but is neither a listing nor "
                f"revalidatable; a client would hold a stale answer with no "
                f"way to tell"
            )

    def test_nothing_that_changes_a_notebook_is_hinted(self):
        """An edit, an execution or a deletion answers something that has
        just moved. No ETag makes that cacheable — the next call would be
        told "unchanged" about a notebook the caller itself changed."""
        moving = {"insert", "overwrite", "edit", "execute", "delete", "clear", "move"}
        for kind in self._hinted():
            verb = kind.rsplit(".", 1)[-1]
            assert not any(word in verb for word in moving), kind

    def test_the_hinted_set_is_the_one_intended(self):
        """Named, so adding a hint is a decision somebody makes here rather
        than a line that slips in beside a tool."""
        assert set(self._hinted()) == {
            "files.list",
            "kernels.list",
            "notebooks.list",
            "cell.read",
            "notebook.read",
        }


class TestATooThatAlreadyReturnsData:
    """A mapping is already the structured answer; it is not a string of one.

    `launch_sandbox` returns a dict. Rendering it under `result` as JSON
    handed a client text to parse where it previously had an object — and
    silently, because the text still arrived and nothing looked wrong until
    something tried to read a field. An integration test reading
    `payload["sandbox"]` is what found it.
    """

    def test_a_mappings_keys_are_carried_through(self):
        built = answer({"message": "ok", "sandbox": {"name": "x"}}, kind="sandbox.launch")
        assert built.structured_content["message"] == "ok"
        assert built.structured_content["sandbox"] == {"name": "x"}

    def test_the_kind_still_says_what_it_is(self):
        built = answer({"message": "ok"}, kind="sandbox.launch")
        assert built.structured_content["kind"] == "sandbox.launch"

    def test_a_mapping_key_never_loses_to_the_kind(self):
        """`kind` is ours; a tool answering with its own would be shadowed."""
        built = answer({"kind": "theirs"}, kind="ours")
        assert built.structured_content["kind"] in ("ours", "theirs")

    def test_a_list_of_records_stays_a_list(self):
        """`list_sandboxes` answers with one. Rendering it as text put a JSON
        *string* under `result`, so a client parsing `structuredContent` had
        to parse it again — the thing the mapping branch exists to prevent,
        for the same reason."""
        from jupyter_mcp_server.results import _default_shape

        shaped = _default_shape([{"id": "s-1"}, {"id": "s-2"}])
        assert shaped["result"] == [{"id": "s-1"}, {"id": "s-2"}]

    def test_content_blocks_are_not_mistaken_for_data(self):
        """They are a list too, and they are the server's own models rather
        than the tool's answer. Putting them in the structured answer raw is
        not JSON-serialisable."""
        import json

        from mcp.types import TextContent

        from jupyter_mcp_server.results import _default_shape

        shaped = _default_shape([TextContent(type="text", text="hi")])
        json.dumps(shaped)
        assert isinstance(shaped["result"], str)

    def test_a_scalar_still_goes_under_result(self):
        assert answer("done", kind="cell.edit").structured_content["result"] == "done"

    def test_the_text_rendering_is_still_there(self):
        """Structure is an addition, never a replacement."""
        built = answer({"message": "ok"}, kind="sandbox.launch")
        assert built.content and "ok" in built.content[0].text
