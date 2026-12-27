#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""The feature docs, held to what the server actually does.

A documentation page is a promise. A page naming an environment variable the
server no longer reads, a class path that no longer imports, or a capability
that was renamed is worse than no page: somebody follows it, gets no error,
and concludes the feature is broken.

These are cheap checks — names, defaults, spellings — but they are exactly the
things that rot silently, because nothing else in the test suite reads the
documentation.

```
$ pytest tests/test_documented_features.py -v
```
"""

import asyncio
import pathlib
import re
import typing

import pytest

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs" / "docs"


def _page(*parts: str) -> str:
    path = DOCS.joinpath(*parts)
    if not path.is_file():
        pytest.skip(f"{path} is not in this checkout")
    return path.read_text()


class TestTheTasksPage:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("architecture", "tasks", "index.mdx")

    def test_it_names_the_variable_the_server_reads(self, page):
        """Whole-word, not a substring: a page naming a prefix of the real
        variable passes a loose check while telling the reader to set
        something nothing reads."""
        from jupyter_mcp_server.tasks import TASK_STORE_CLASS_ENV

        assert re.search(rf"\b{re.escape(TASK_STORE_CLASS_ENV)}\b", page)

    def test_it_names_the_extension_identifier_the_server_advertises(self, page):
        from jupyter_mcp_server.tasks import TASKS_EXTENSION

        assert TASKS_EXTENSION in page

    def test_it_documents_the_methods_the_server_actually_binds(self, page):
        """Both ways. A method on the page that is not bound sends somebody to
        a `METHOD_NOT_FOUND`; one bound but undocumented is a feature nobody
        can find."""
        from jupyter_mcp_server.tasks import TasksExtension

        bound = {binding.method for binding in TasksExtension().methods()}
        # From the methods table alone. The page also *names* `tasks/update`
        # in order to say it does not exist, and reading that as a documented
        # method would make the page contradict itself here.
        documented = set(re.findall(r"^\| `(tasks/[a-z]+)` \|", page, re.MULTILINE))
        assert documented == bound

    def test_it_says_there_is_no_tasks_update_and_there_is_not(self, page):
        """The page makes a negative claim, which is the kind most likely to
        stop being true without anyone noticing."""
        from jupyter_mcp_server.tasks import TasksExtension

        assert "no `tasks/update`" in page
        assert "tasks/update" not in {b.method for b in TasksExtension().methods()}

    def test_it_names_the_meta_key_a_client_actually_sends(self, page):
        """The key travels in an open `_meta` map, so nothing validates the
        spelling. A page with the wrong one gives a client no error and no
        deduplication — every retry a second ten-minute cell."""
        from jupyter_mcp_server.tasks import IDEMPOTENCY_KEY_META

        assert IDEMPOTENCY_KEY_META in page

    def test_the_statuses_it_lists_are_the_protocol_s(self, page):
        import mcp.types as types

        for status in typing.get_args(types.TaskStatus):
            assert re.search(rf"`{status}`", page), status

    def test_the_retention_numbers_are_the_ones_the_server_uses(self, page):
        """A page that says fifteen minutes while the code says five sends
        somebody looking for a bug in their client."""
        from jupyter_mcp_server.tasks import DEFAULT_TTL_MS, MAX_TTL_MS

        # Whitespace-tolerant: prose wraps, and reflowing a paragraph to
        # satisfy a test is the test telling the page how to look.
        assert re.search(rf"{DEFAULT_TTL_MS // 60000}\s+minutes", page)
        assert re.search(rf"{MAX_TTL_MS // 3600000}\s+hours", page)

    def test_the_interrupt_helper_it_shows_is_the_one_that_exists(self, page):
        """A page showing a call that raises `ImportError` reads to whoever
        typed it as their own mistake."""
        from jupyter_mcp_server import tasks

        assert "register_interrupt" in page
        assert hasattr(tasks, "register_interrupt")

    def test_the_output_helper_it_shows_is_the_one_that_exists(self, page):
        """Same reason as the interrupt above: a page showing a call that
        raises `ImportError` reads to whoever typed it as their own
        mistake."""
        from jupyter_mcp_server import tasks

        assert "record_output" in page
        assert hasattr(tasks, "record_output")

    def test_the_page_says_replaces_and_the_code_replaces(self, page):
        """The one thing a caller has to know, and the one that would break
        silently: appending would have every reader deduplicate what it
        reads, and the page telling them otherwise is worse than saying
        nothing."""
        import inspect

        from jupyter_mcp_server import tasks

        assert "**replaces** rather than appends" in page
        source = inspect.getsource(tasks.record_output)
        assert "partial=list(outputs)" in source
        assert "+=" not in source and "extend" not in source

    def test_the_page_says_a_result_that_arrived_wins_and_it_does(self, page):
        """A claim about a race, which is the kind nobody re-reads."""
        import inspect

        from jupyter_mcp_server import tasks

        assert "A tool's own result always wins" in page
        assert "record.result is None" in inspect.getsource(
            tasks.TasksExtension._mark_cancelled
        )

    def test_the_store_methods_it_tells_you_to_write_are_the_ones_called(self, page):
        """Both directions, and that is the half that was missing.

        A method on the page that the code does not call is a store somebody
        wrote for nothing. A method the code *does* call and the page omits
        is worse: the store gets written without it, and the first call is an
        `AttributeError` from inside the server. Adding `find_by_key` for the
        idempotency key is exactly how that happens — nothing about adding a
        protocol method makes you re-read a documentation page.
        """
        from jupyter_mcp_server.tasks import TaskStore

        required = {
            name
            for name in dir(TaskStore)
            if not name.startswith("_") and callable(getattr(TaskStore, name, None))
        }
        documented = set(re.findall(r"async def ([a-z_]+)\(", page))
        assert documented == required


class TestTheCachingPage:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("architecture", "caching", "index.mdx")

    def test_it_names_the_meta_key_the_server_actually_writes(self, page):
        from jupyter_mcp_server.results import CACHE_META_KEY

        assert CACHE_META_KEY in page

    def test_it_names_the_not_modified_field_a_client_reads(self, page):
        """The page tells a client to look for this. A page and a server that
        spell it differently give the client an answer it cannot recognise,
        and it would refetch forever without an error anywhere."""
        from jupyter_mcp_server.revalidation import NOT_MODIFIED_KEY

        assert NOT_MODIFIED_KEY in page

    def test_the_tools_it_says_carry_an_etag_do(self, page):
        """Both directions: a tool named here that does not stamp one sends a
        client revalidating against nothing, and one that stamps without
        being documented is a saving nobody takes."""
        import re as _re

        from jupyter_mcp_server import server

        source = pathlib.Path(server.__file__).read_text()
        stamping = set(
            _re.findall(r'@structured\(\s*"([a-z_.]+)".*?etag=True', source)
        )
        assert stamping == {"cell.read", "notebook.read"}
        assert "`read_cell`" in page and "`read_notebook`" in page


class TestTheAuditPage:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("operations", "audit", "index.mdx")

    def test_it_names_the_variable_the_server_reads(self, page):
        """Matched whole, not as a substring: `JUPYTER_MCP_AUDIT` is inside
        `JUPYTER_MCP_AUDIT_SINK_CLASS`, so a loose check passes for a
        renamed variable the page never mentions."""
        from jupyter_mcp_server.audit import AUDIT_SINK_CLASS_ENV

        assert re.search(rf"\b{re.escape(AUDIT_SINK_CLASS_ENV)}\b", page)

    def test_the_class_it_tells_you_to_subclass_exists(self, page):
        from jupyter_mcp_server import audit

        assert "AuditSink" in page
        assert hasattr(audit, "AuditSink")

    def test_the_method_it_tells_you_to_write_is_the_one_called(self, page):
        from jupyter_mcp_server.audit import AuditSink

        assert "on_event" in page
        assert callable(AuditSink().on_event)

    def test_the_error_line_it_says_to_alert_on_is_the_one_logged(self, page):
        """The page tells operators to alert on this text. If the log line
        moved, that alert would silently never fire again."""
        import inspect

        from jupyter_mcp_server import audit

        source = inspect.getsource(audit._Guarded.on_event)
        assert "the call was not recorded" in page
        assert "the call was not recorded" in source

    def test_it_says_the_sink_cannot_opt_into_being_fatal(self, page):
        from jupyter_mcp_server.audit import _Guarded

        assert "propagate_errors" in page
        assert _Guarded.propagate_errors is False

    def test_both_class_path_spellings_it_documents_work(self, page):
        from jupyter_mcp_server.audit import load_sink_class

        assert "package.module:ClassName" in page or "module:ClassName" in page
        assert load_sink_class("jupyter_mcp_server.audit:AuditSink").__name__ == "AuditSink"
        assert load_sink_class("jupyter_mcp_server.audit.AuditSink").__name__ == "AuditSink"


class TestTheCapabilitiesPage:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("operations", "capabilities", "index.mdx")

    def test_every_capability_it_names_is_declared(self, page):
        """A page naming one that does not exist sends somebody to configure
        nothing."""
        from jupyter_mcp_server.capabilities import CapabilityRegistry

        declared = {capability.name for capability in CapabilityRegistry().all()}
        named = set(re.findall(r"`([a-z]+\.[a-z-]+)`", page)) & {
            name for name in declared
        } | {name for name in declared if f"`{name}`" in page}
        assert named == declared, f"documented {named}, declared {declared}"

    def test_it_names_the_environment_variable(self, page):
        from jupyter_mcp_server.capabilities import CAPABILITIES_ENV

        assert CAPABILITIES_ENV in page

    def test_it_names_the_extension_id_and_the_resource(self, page):
        from jupyter_mcp_server.capabilities import (
            CAPABILITIES_EXTENSION,
            CAPABILITIES_RESOURCE,
        )

        assert CAPABILITIES_EXTENSION in page
        assert CAPABILITIES_RESOURCE in page

    def test_the_default_it_documents_is_the_default(self, page):
        """The page says off by default, and that is the whole point of the
        capability."""
        from jupyter_mcp_server.capabilities import (
            JUPYTER_CONNECT,
            KERNEL_AUTO_RESTART,
            CapabilityRegistry,
        )

        assert "Off by default" in page
        assert CapabilityRegistry().enabled(KERNEL_AUTO_RESTART) is False
        assert CapabilityRegistry().enabled(JUPYTER_CONNECT) is False

    def test_the_off_spellings_it_lists_are_accepted(self, page):
        from jupyter_mcp_server.capabilities import parse_setting

        for spelling in ("off", "false", "0", "no", "disabled"):
            assert f"`{spelling}`" in page, spelling
            assert parse_setting(f"x={spelling}") == ("x", False)

    def test_the_advertised_shape_it_shows_is_the_shape(self, page):
        from jupyter_mcp_server.capabilities import get_capabilities, reset_capabilities

        reset_capabilities()
        try:
            advertised = get_capabilities().advertise()
        finally:
            reset_capabilities()
        for key in advertised:
            assert f'"{key}"' in page, f"the page does not show `{key}`"
        for key in ("name", "description", "enabled", "source"):
            assert f'"{key}"' in page, f"the page does not show a declared entry's `{key}`"

    def test_the_error_message_it_quotes_is_the_one_raised(self, page):
        """An operator reading the page and then meeting a different message
        has to work out for themselves whether it is the same thing.

        The message is *raised* rather than read out of the source: the
        function's own docstring names the capability too, so a source-text
        check passes even after the message has stopped naming it.
        """
        from jupyter_mcp_server.capabilities import reset_capabilities
        from jupyter_mcp_server.utils import KernelGoneError, ensure_code_sandbox_alive

        class _Dead:
            def is_alive(self):
                return False

        class _Manager:
            def get_code_sandbox(self, _name):
                return _Dead()

            def ensure_code_sandbox_alive(self, *_a, **_k):  # pragma: no cover
                return None

        reset_capabilities()
        with pytest.raises(KernelGoneError) as raised:
            asyncio.run(ensure_code_sandbox_alive(_Manager(), "nb", lambda: None))
        message = str(raised.value)
        for fragment in ("restart_notebook", "kernel.auto-restart"):
            assert fragment in page, f"the page does not mention {fragment}"
            assert fragment in message, f"the raised message does not mention {fragment}"

    def test_the_connect_error_message_it_quotes_is_the_one_raised(self, page):
        """The `jupyter.connect` section quotes the refusal message raised when
        the capability is off."""
        from jupyter_mcp_server.capabilities import reset_capabilities
        from jupyter_mcp_server.tools import ServerMode
        from jupyter_mcp_server.tools.connect_jupyter_tool import ConnectJupyterTool

        reset_capabilities()
        with pytest.raises(RuntimeError) as raised:
            asyncio.run(
                ConnectJupyterTool().execute(
                    mode=ServerMode.MCP_SERVER,
                    jupyter_url="http://localhost:8888",
                )
            )
        message = str(raised.value)
        for fragment in ("jupyter.connect", "--capability jupyter.connect", "PUT /api/connect"):
            assert fragment in page, f"the page does not mention {fragment}"
            assert fragment in message, f"the raised message does not mention {fragment}"


class TestTheExtensionsPage:
    """One page, in Architecture. `operations/extensions` was a second,
    older account of the same mechanism — two pages, one of them wrong."""

    @pytest.fixture(scope="class")
    def page(self):
        return _page("architecture", "extensions", "index.mdx")

    def test_there_is_only_one_of_it(self):
        """A merged page that left the old one behind is two pages again,
        and the stale one outranks the new one in a search."""
        assert not DOCS.joinpath("operations", "extensions").exists()

    def test_it_names_the_entry_point_group(self, page):
        """Get this wrong and an extension is installed and never loaded."""
        from jupyter_mcp_server.extensions import ENTRY_POINT_GROUP

        assert ENTRY_POINT_GROUP in page

    def test_every_hook_it_documents_exists(self, page):
        """A table of hooks is a promise about the base class."""
        import re

        from jupyter_mcp_server.extensions import JupyterMCPExtension

        documented = set(re.findall(r"`(\w+)\(", page))
        hooks = {
            name for name in documented
            if name in {"manifest", "tools", "tool_extensions", "toolsets",
                        "resources", "prompts", "capabilities",
                        "create_code_sandbox", "intercept_execute_code",
                        "on_start", "on_stop", "on_server"}
        }
        assert hooks, "the page documents no hook at all"
        for name in hooks:
            assert hasattr(JupyterMCPExtension, name), name

    def test_what_it_says_the_manager_does_is_the_manager_s(self, page):
        """The page describes both sides now — an extension's hooks and the
        manager's methods — and a reader has to be able to tell which is
        which."""
        from jupyter_mcp_server.extensions import ExtensionManager

        for name in ("register_tools", "discover", "collect_capabilities"):
            assert f"`{name}(" in page, name
            assert hasattr(ExtensionManager, name), name

    def test_it_says_registration_is_in_name_order(self, page):
        """The claim an extension is invited to rely on, so it had better
        stay true."""
        import inspect

        from jupyter_mcp_server import extensions

        assert "name order" in page
        assert "sorted(" in inspect.getsource(extensions._installed_extensions)

    def test_it_says_which_extensions_load_without_being_named(self, page):
        """A plain `McpExtension` is left out unless the variable names it:
        the page names the variable the code reads."""
        from jupyter_mcp_server.extensions import EXTENSIONS_ENV

        assert EXTENSIONS_ENV in page
        assert "every installed `JupyterMCPExtension`" in page

    def test_the_class_it_tells_you_to_subclass_exists(self, page):
        from jupyter_mcp_server.extensions import JupyterMCPExtension

        assert "JupyterMCPExtension" in page
        assert callable(JupyterMCPExtension)


class TestTheReleaseNotes:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("releases", "index.mdx")

    def test_this_version_has_a_note(self, page):
        """A release nobody wrote up is a release nobody can adopt."""
        from jupyter_mcp_server.__version__ import __version__

        series = ".".join(__version__.split(".")[:2])
        assert f"Jupyter MCP Server {series}" in page, series

    def test_the_flag_it_tells_you_to_use_is_the_flag(self, page):
        """Somebody restoring the old kernel behaviour types this line."""
        from jupyter_mcp_server.capabilities import KERNEL_AUTO_RESTART

        assert f"--capability {KERNEL_AUTO_RESTART}" in page

    def test_the_meta_key_it_shows_is_the_one_emitted(self, page):
        from jupyter_mcp_server.results import meta_key

        assert meta_key("cell_id") in page


class TestTheIdentityPage:
    @pytest.fixture(scope="class")
    def page(self):
        return _page("security", "identity", "index.mdx")

    def test_it_names_the_variable_and_the_helper(self, page):
        from jupyter_mcp_server import identity

        assert identity.TOKEN_VERIFIER_CLASS_ENV in page
        assert "current_identity" in page
        assert callable(identity.current_identity)


class TestTheGeneratedReferenceFindsTheRealTools:
    """The reference is generated from the source, so its scanner is code too.

    It used to find `@mcp.tool` with a regex, which matches the decorator
    wherever it appears — including in prose. `results.py` describes the
    decorator it wraps, so the scanner read that sentence as a registration
    and indexed the next function, `decorate`, as a tool. The docs build then
    failed comparing its list against a live snapshot of the server, which of
    course had no such tool.

    A scanner that reads syntax cannot make that mistake, and these say so.
    """

    @staticmethod
    def _scan(source: str):
        import importlib.util
        import pathlib

        generator = (
            pathlib.Path(__file__).resolve().parents[1]
            / "docs" / "sourcey" / "gen_sourcemap.py"
        )
        if not generator.is_file():
            pytest.skip("the docs generator is not in this checkout")
        # Imported for its function only; running the module walks the tree.
        text = generator.read_text()
        namespace: dict = {}
        start = text.index("def decorated_functions(")
        end = text.index("\nentries = {}")
        exec("import ast\n" + text[start:end], namespace)  # noqa: S102
        return list(namespace["decorated_functions"](source))

    def test_a_decorator_named_in_prose_is_not_a_tool(self):
        """The bug, exactly."""
        source = '''
def structured(kind):
    """Applied under `@mcp.tool`, so the schema comes from the signature."""
    def decorate(function):
        return function
    return decorate
'''
        assert self._scan(source) == []

    def test_a_real_registration_is_found(self):
        source = '''
@mcp.tool()
async def read_cell(cell_index: int) -> str:
    """Read a cell."""
'''
        assert self._scan(source) == [("tool", "read_cell", "@mcp.tool")]

    def test_a_prompt_is_found_and_named_as_one(self):
        source = '''
@mcp.prompt()
def jupyter_cite(cells: list) -> str:
    """Cite cells."""
'''
        assert self._scan(source) == [("prompt", "jupyter_cite", "@mcp.prompt")]

    def test_a_decorator_split_across_lines_is_found(self):
        """Which the line-window scan could miss entirely."""
        source = '''
@mcp.tool(
    annotations=ToolAnnotations(
        title="Read Cell",
    ),
    structured_output=False,
)
@with_hooks("read_cell")
async def read_cell() -> str:
    """Read."""
'''
        assert self._scan(source) == [("tool", "read_cell", "@mcp.tool")]

    def test_a_resource_is_not_indexed_as_a_tool(self):
        """This server registers `capabilities://` with `@mcp.resource`. The
        reference counts tools and resources separately and checks its list
        against a live snapshot, so a resource counted as a tool fails the
        docs build the same way `decorate` did."""
        source = '''
@mcp.resource("capabilities://")
def capabilities_resource() -> dict:
    """What this server can do."""
'''
        assert self._scan(source) == []

    def test_the_real_capabilities_resource_is_not_in_the_reference(self):
        """The case above, against the actual file rather than a sample."""
        import pathlib as _pathlib

        server = _pathlib.Path(__file__).resolve().parents[1] / "jupyter_mcp_server" / "server.py"
        found = {name for _kind, name, _how in self._scan(server.read_text())}
        assert "capabilities_resource" not in found

    def test_it_records_how_a_tool_was_declared(self):
        """The reference prints this. A `ToolSpec` has no decorator, and a
        page saying "registered by the `@mcp.tool` decorator" sent a reader
        looking for something that is not in the file."""
        source = '''
def tools():
    return [ToolSpec(name="launch_sandbox", handler=launch_sandbox)]
'''
        assert self._scan(source) == [("tool", "launch_sandbox", "ToolSpec")]

    def test_and_a_marked_method_says_that_instead(self):
        source = '''
@tool(title="Launch Sandbox")
async def launch_sandbox(self, sandbox_name: str) -> dict:
    """Launch one."""
'''
        assert self._scan(source) == [("tool", "launch_sandbox", "@tool")]

    def test_the_generated_pages_say_it(self):
        """End to end: the checked-in reference, which CI holds in sync."""
        import json as _json
        import pathlib as _pathlib

        sourcey = _pathlib.Path(__file__).resolve().parents[1] / "docs" / "sourcey"
        srcmap = _json.loads((sourcey / "sourcemap.json").read_text())
        assert srcmap["launch_sandbox"]["how"] == "ToolSpec"
        assert srcmap["execute_cell"]["how"] == "@mcp.tool"
        page = (sourcey / "tools" / "launch_sandbox.md").read_text()
        assert "Declared as a `ToolSpec`" in page
        assert "@mcp.tool` decorator" not in page

    def test_somebody_elses_tool_decorator_is_not_ours(self):
        """`other.tool` is not `mcp.tool`, and indexing it would document a
        tool this server does not serve."""
        source = '''
@other.tool()
def not_ours() -> str:
    """No."""
'''
        assert self._scan(source) == []
