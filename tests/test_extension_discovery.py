# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Which installed extensions this server registers by itself.

The entry-point group is the foundation's, read by every `reactor_mcp_server`
host, so a package installed beside this server can publish extensions written
for another one. `loro-sync`, a dependency, publishes four: their tools need a
room server, and they tripled the tool list of a standalone Jupyter MCP server
that had asked for none of them.

So: a `JupyterMCPExtension` is registered for being installed, a plain
`McpExtension` only for being named in `JUPYTER_MCP_EXTENSIONS`, and one that
is passed over is not built.

Launch the tests:
```
$ pytest tests/test_extension_discovery.py -v
```
"""

from __future__ import annotations

import importlib.metadata as metadata
from typing import Any

import pytest
from reactor import PluginCompatibility, PluginManifest, ReactorExtension
from reactor_mcp_server import McpExtension

from jupyter_mcp_server.extensions import (
    EXTENSION_ENTRY_POINT_GROUP,
    EXTENSIONS_ENV,
    ExtensionManager,
    JupyterMCPExtension,
)

CORE = "jupyter-mcp-server"

#: Every fake built during a test, by manifest name: registered or not.
BUILT: list[str] = []


def _manifest(name: str) -> PluginManifest:
    return PluginManifest(
        name=name,
        version="1.0.0",
        description="A fake.",
        compatibility=PluginCompatibility(api_version="v1"),
    )


class Generic(McpExtension):
    """Written for another host: a rooms toolset, say."""

    def __init__(self) -> None:
        BUILT.append("generic")

    def manifest(self) -> PluginManifest:
        return _manifest("generic")


class Jupyter(JupyterMCPExtension):
    def __init__(self) -> None:
        BUILT.append("jupyter")

    def manifest(self) -> PluginManifest:
        return _manifest("jupyter")


def generic_factory() -> Generic:
    return Generic()


def jupyter_factory() -> Jupyter:
    return Jupyter()


def unannotated_generic_factory():
    return Generic()


def unannotated_jupyter_factory():
    return Jupyter()


def any_jupyter_factory() -> Any:
    return Jupyter()


def base_jupyter_factory() -> McpExtension:
    return Jupyter()


def grouped_factory() -> ReactorExtension:
    BUILT.append("grouped")
    raise AssertionError("passed over, so never built")


def broken_factory() -> Jupyter:
    raise RuntimeError("its backend is not there")


class _EntryPoint:
    def __init__(self, name: str, published: Any) -> None:
        self.name = name
        self._published = published

    def load(self) -> Any:
        return self._published


@pytest.fixture
def installed(monkeypatch):
    """Install fakes on the extension group; every other group is the real one."""
    monkeypatch.delenv(EXTENSIONS_ENV, raising=False)
    BUILT.clear()
    real = metadata.entry_points
    scans: list[str] = []

    def install(**published: Any) -> list[str]:
        def entry_points(**params: Any):
            if params.get("group") == EXTENSION_ENTRY_POINT_GROUP:
                scans.append(params["group"])
                return [
                    _EntryPoint(name.replace("_", "-"), each) for name, each in published.items()
                ]
            return real(**params)

        monkeypatch.setattr(metadata, "entry_points", entry_points)
        return scans

    return install


def _registered() -> list[str]:
    manager = ExtensionManager()
    manager.discover()
    return [name for name in manager._extensions if name != CORE]


class TestByDefault:
    def test_a_jupyter_extension_is_registered_for_being_installed(self, installed):
        installed(a_jupyter=Jupyter, b_generic=Generic)
        assert _registered() == ["jupyter"]

    def test_a_generic_class_is_not_built(self, installed):
        installed(a_jupyter=Jupyter, b_generic=Generic)
        _registered()
        assert BUILT == ["jupyter"]

    def test_a_factory_that_says_what_it_returns_is_not_called(self, installed):
        """What loro-sync publishes: a function annotated with its extension,
        which looks for a room server when it is called."""
        installed(a_generic=generic_factory, b_jupyter=jupyter_factory)
        assert _registered() == ["jupyter"]
        assert BUILT == ["jupyter"]

    def test_a_factory_that_does_not_say_is_asked(self, installed):
        installed(a_generic=unannotated_generic_factory, b_jupyter=unannotated_jupyter_factory)
        assert _registered() == ["jupyter"]
        assert BUILT == ["generic", "jupyter"]

    @pytest.mark.parametrize("factory", [any_jupyter_factory, base_jupyter_factory])
    def test_a_factory_that_only_says_any_extension_is_asked(self, installed, factory):
        """`-> Any` and `-> McpExtension` do not say which kind: a Jupyter
        extension published that way is still registered."""
        installed(a_jupyter=factory)
        assert _registered() == ["jupyter"]

    def test_an_empty_value_is_no_value(self, installed, monkeypatch):
        installed(a_jupyter=Jupyter, b_generic=Generic)
        monkeypatch.setenv(EXTENSIONS_ENV, " , ")
        assert _registered() == ["jupyter"]

    def test_the_group_is_read_once(self, installed):
        scans = installed(a_jupyter=Jupyter, b_generic=Generic)
        manager = ExtensionManager()
        manager.discover()
        manager.discover()
        manager.tools()
        assert len(scans) == 1

    def test_one_that_cannot_load_costs_only_itself(self, installed):
        installed(a_broken=broken_factory, b_jupyter=Jupyter)
        assert _registered() == ["jupyter"]


class TestNamed:
    def test_a_generic_extension_is_registered_when_named(self, installed, monkeypatch):
        installed(a_jupyter=Jupyter, b_generic=generic_factory)
        monkeypatch.setenv(EXTENSIONS_ENV, "a-jupyter, b-generic")
        assert _registered() == ["jupyter", "generic"]

    def test_the_names_are_the_whole_list(self, installed, monkeypatch):
        """A Jupyter extension that is not named is left out, and not built."""
        installed(a_jupyter=Jupyter, b_generic=Generic)
        monkeypatch.setenv(EXTENSIONS_ENV, "b-generic")
        assert _registered() == ["generic"]
        assert BUILT == ["generic"]

    def test_they_register_in_the_order_of_their_names(self, installed, monkeypatch):
        installed(z_jupyter=Jupyter, a_generic=Generic)
        monkeypatch.setenv(EXTENSIONS_ENV, "z-jupyter,a-generic")
        assert _registered() == ["generic", "jupyter"]


class TestWhatIsReallyInstalled:
    def test_nothing_written_for_another_host_is_registered(self, monkeypatch):
        """With loro-sync installed, as it always is: its four extensions are
        on the group, and none of them is on this server."""
        monkeypatch.delenv(EXTENSIONS_ENV, raising=False)
        published = {
            point.name for point in metadata.entry_points(group=EXTENSION_ENTRY_POINT_GROUP)
        }
        assert {name for name in published if name.startswith("loro-sync-")}, published

        manager = ExtensionManager()
        manager.discover()
        others = {
            name: extension for name, extension in manager._extensions.items() if name != CORE
        }
        assert all(isinstance(each, JupyterMCPExtension) for each in others.values()), others

    def test_one_of_them_is_registered_when_named(self, monkeypatch):
        monkeypatch.setenv(EXTENSIONS_ENV, "loro-sync-documents")
        manager = ExtensionManager()
        manager.discover()
        others = [each for name, each in manager._extensions.items() if name != CORE]
        assert len(others) == 1
        assert not isinstance(others[0], JupyterMCPExtension)


class TestTheMcpExtensionsOfTheFoundation:
    """`reactor_mcp_server` publishes its MCP extensions on the group, each a
    reactor extension grouping its plugins."""

    NAMES = {
        "mcp-tasks",
        "mcp-events",
        "mcp-skills",
        "mcp-apps",
        "mcp-authorization",
        "mcp-discovery",
    }

    def test_they_are_installed_and_none_is_registered_for_that(self, monkeypatch):
        monkeypatch.delenv(EXTENSIONS_ENV, raising=False)
        published = {
            point.name for point in metadata.entry_points(group=EXTENSION_ENTRY_POINT_GROUP)
        }
        assert self.NAMES <= published, published
        assert not self.NAMES & set(_registered())

    def test_a_factory_of_a_reactor_extension_is_not_called(self, installed):
        installed(grouped=grouped_factory)
        assert _registered() == []
        assert BUILT == []

    def test_one_is_loaded_when_named(self, monkeypatch):
        from reactor_mcp_server.extensions.events import EVENTS_EXTENSION

        monkeypatch.setenv(EXTENSIONS_ENV, "mcp-events")
        manager = ExtensionManager()
        manager.discover()
        assert "mcp-events" in manager._extensions
        assert EVENTS_EXTENSION in manager.host.build().server.extensions

    def test_tasks_are_loaded_whatever_is_named(self, monkeypatch):
        from reactor_mcp_server.extensions.tasks import TASKS_EXTENSION

        monkeypatch.setenv(EXTENSIONS_ENV, "sandboxes")
        manager = ExtensionManager()
        manager.discover()
        assert TASKS_EXTENSION in manager.host.build().server.extensions
