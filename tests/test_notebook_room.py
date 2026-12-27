# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Notebooks opened in Loro rooms, against a real room server in process.

What is checked is what a tool call costs and what it is told: one connection
per notebook kept between calls, reads from memory, a tool's writes as one
update, and a refusal reported for what it is — close code 4009 as "open
elsewhere", never as an empty notebook.
"""

from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import pytest_asyncio
from loro_sync.rooms import ConnectionRefused, MemoryStore, RoomServer, serve_websockets
from nbmodel import NotebookModel

from jupyter_mcp_server import cell_ids, watchers as watchers_module
from jupyter_mcp_server import notebook_manager as module
from jupyter_mcp_server.config import (
    NOTEBOOK_TOOLSET_ENV,
    JupyterMCPConfig,
    reset_config,
    set_config,
)
from jupyter_mcp_server.models import NotebookWindow
from jupyter_mcp_server.notebook_manager import (
    NotebookConnection,
    NotebookManager,
    NotebookOpenElsewhere,
    NotebookRoom,
    NotebookRoomRefused,
)
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.insert_cell_tool import InsertCellTool
from jupyter_mcp_server.tools.move_cell_tool import MoveCellTool
from jupyter_mcp_server.utils import loro_room_notebook, notebook_transaction
from jupyter_mcp_server.watchers import NotebookWatchers

SERVER_URL = "http://jupyter.test"
PATH = "analysis.ipynb"


def _code(source: str, cell_id: str) -> dict:
    return {
        "id": cell_id,
        "cell_type": "code",
        "source": source,
        "metadata": {},
        "execution_count": None,
        "outputs": [],
    }


@dataclass
class Rooms:
    """A room server, and the door a Jupyter server would be."""

    base_url: str
    server: RoomServer
    store: MemoryStore
    #: The tokens the door was asked with, one per request.
    asked: list = field(default_factory=list)
    #: The tokens of the connections the room server was asked to admit.
    admissions: list = field(default_factory=list)
    #: Set to a close code to refuse every connection with it.
    refuse: int | None = None

    def seed(self, *cells: dict, room_id: str = PATH) -> None:
        self.store.canonicals[("notebook", room_id)] = {
            "cells": list(cells),
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        }

    def room(self, room_id: str = PATH):
        return self.server.get_room("notebook", room_id)

    def notebook(self, room_id: str = PATH) -> NotebookModel:
        """The notebook as the server holds it."""
        return NotebookModel(self.room(room_id).doc)

    def sources(self, room_id: str = PATH) -> list[str]:
        return [cell["source"] for cell in self.notebook(room_id).as_dict()["cells"]]

    def door(self, server_url, token, path, provider="jupyter", headers=None, backend="loro", **_):
        """Stands in for `PUT /api/loro/session/{path}`: the room's URL."""
        self.asked.append((token, backend))
        url = f"{self.base_url}/notebook/{path}"
        return f"{url}?token={token}" if token else url


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("localhost", 0))
        return sock.getsockname()[1]


@pytest_asyncio.fixture
async def rooms(monkeypatch):
    """A room server: the token `writer` may update, `reader` may view."""
    monkeypatch.setenv(watchers_module.ENABLED_ENV, "false")
    monkeypatch.delenv(NOTEBOOK_TOOLSET_ENV, raising=False)
    reset_config()
    set_config(document_url=SERVER_URL, document_token="writer", document_id=PATH)

    port = _free_port()
    store = MemoryStore()
    served = Rooms(f"ws://localhost:{port}", None, store)  # type: ignore[arg-type]

    async def admit(request):
        served.admissions.append(request.token)
        if served.refuse is not None:
            raise ConnectionRefused(served.refuse, "open elsewhere")
        return {"writer": "update", "reader": "view"}.get(request.token)

    served.server = RoomServer(store, admit=admit)
    listener = await serve_websockets(served.server, "localhost", port)
    monkeypatch.setattr(module, "get_notebook_websocket_url", served.door)
    try:
        yield served
    finally:
        listener.close()
        await listener.wait_closed()
        await served.server.shutdown()
        reset_config()


@pytest_asyncio.fixture
async def manager(rooms):
    manager = NotebookManager()
    manager.add_notebook("nb", {"id": "kernel-1"}, server_url=SERVER_URL, token="writer", path=PATH)
    try:
        yield manager
    finally:
        await manager.close_rooms()


async def eventually(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("The condition was not met in time.")
        await asyncio.sleep(0.01)


# -- one connection, kept


@pytest.mark.asyncio
async def test_notebooks_is_the_default_and_no_other_name_is_accepted(monkeypatch):
    monkeypatch.delenv(NOTEBOOK_TOOLSET_ENV, raising=False)
    assert JupyterMCPConfig().notebook_toolset == "notebooks"
    assert JupyterMCPConfig().collaboration_backend == "loro"
    assert JupyterMCPConfig(notebook_toolset="notebooks-yjs").collaboration_backend == "yjs"
    # No alias: a name that says Loro, and the backend's own name, are
    # refused with the two names there are.
    for refused in ("notebooks-loro", "loro", "yjs", "automerge"):
        with pytest.raises(ValueError, match="'notebooks' .*'notebooks-yjs'"):
            JupyterMCPConfig(notebook_toolset=refused)
    monkeypatch.setenv(NOTEBOOK_TOOLSET_ENV, "notebooks-yjs")
    assert JupyterMCPConfig().notebook_toolset == "notebooks-yjs"
    monkeypatch.setenv(NOTEBOOK_TOOLSET_ENV, "notebooks-loro")
    with pytest.raises(ValueError, match="'notebooks' .*'notebooks-yjs'"):
        JupyterMCPConfig()


@pytest.mark.asyncio
async def test_the_room_is_joined_once_and_kept_between_calls(rooms, manager):
    rooms.seed(_code("a = 1", "c1"))

    async with manager.get_notebook_connection("nb") as first:
        assert isinstance(first, NotebookRoom) and first.backend == "loro"
        assert first.synced and first.room_id == PATH
        assert [cell["source"] for cell in first] == ["a = 1"]
    async with manager.get_notebook_connection("nb") as second:
        assert second is first
    # The current notebook and the named one are the same room.
    async with manager.get_current_connection() as third:
        assert third is first

    # One request to the door, one connection admitted, for three calls.
    assert rooms.asked == [("writer", "loro")]
    assert rooms.admissions == ["writer"]
    assert first.opened == 1 and len(rooms.server.connections()) == 1


@pytest.mark.asyncio
async def test_what_a_call_writes_is_sent_before_it_answers(rooms, manager):
    async with manager.get_notebook_connection("nb") as notebook:
        notebook.insert_cell(0, "print('hello')", "code")
    await eventually(lambda: rooms.sources() == ["print('hello')"])


@pytest.mark.asyncio
async def test_a_change_made_elsewhere_is_read_without_a_round_trip(rooms, manager):
    rooms.seed(_code("a = 1", "c1"))
    async with manager.get_notebook_connection("nb") as notebook:
        assert notebook.get_cell_source(0) == "a = 1"

    served = rooms.notebook()
    served.set_cell_source(0, "a = 2")
    rooms.room().commit("somebody")

    async with manager.get_notebook_connection("nb") as notebook:
        await eventually(lambda: notebook.get_cell_source(0) == "a = 2")
    assert rooms.asked == [("writer", "loro")] and rooms.admissions == ["writer"]


@pytest.mark.asyncio
async def test_each_credential_has_its_own_room(rooms):
    kept: dict = {}
    info = {"server_url": SERVER_URL, "path": PATH}
    async with NotebookConnection({**info, "token": "writer"}, rooms=kept) as writer:
        async with NotebookConnection({**info, "token": "reader"}, rooms=kept) as reader:
            assert writer is not reader
            assert not writer.read_only and reader.read_only
    assert len(kept) == 2
    for room in kept.values():
        await room.close()


@pytest.mark.asyncio
async def test_a_forwarded_credential_is_not_kept_with_the_room(rooms):
    from jupyter_mcp_server.identity import Identity, reset_current_identity, set_current_identity

    kept: dict = {}
    info = {"server_url": SERVER_URL, "token": "configured", "path": PATH}
    caller = set_current_identity(Identity(username="ada", token="writer"))
    try:
        async with NotebookConnection(info, rooms=kept) as notebook:
            assert notebook.synced
        async with NotebookConnection(info, rooms=kept) as again:
            assert again is notebook
    finally:
        reset_current_identity(caller)
    # The caller's token went to the door, once, and the room holds no door
    # to ask again with it.
    assert rooms.asked == [("writer", "loro")]
    assert notebook._door is None

    # The configured credential is another room, which keeps its door.
    rooms.asked.clear()
    async with NotebookConnection({**info, "token": "reader"}, rooms=kept) as configured:
        assert configured is not notebook and configured._door is not None
    assert rooms.asked == [("reader", "loro")]
    for room in kept.values():
        await room.close()


@pytest.mark.asyncio
async def test_a_connection_without_kept_rooms_closes_its_own(rooms):
    async with NotebookConnection({"server_url": SERVER_URL, "token": "writer", "path": PATH}) as nb:
        assert nb.synced
    await eventually(lambda: not rooms.server.connections())


@pytest.mark.asyncio
async def test_releasing_the_notebook_leaves_its_room(rooms, manager):
    async with manager.get_notebook_connection("nb"):
        pass
    assert len(rooms.server.connections()) == 1

    assert manager.remove_notebook("nb")

    await eventually(lambda: not rooms.server.connections())
    assert not manager._rooms


@pytest.mark.asyncio
async def test_a_room_refused_for_good_is_opened_again_into_the_same_notebook(rooms, manager):
    rooms.seed(_code("a = 1", "c1"))
    async with manager.get_notebook_connection("nb") as notebook:
        seen: list = []
        notebook.observe(seen.append)

    # The server ends the connection as it does for a token it accepts no more.
    for connection in rooms.server.connections():
        await rooms.server.close_connection(connection, 4003, "refused")
    await eventually(lambda: not notebook.synced)

    async with manager.get_notebook_connection("nb") as again:
        assert again is notebook and again.synced and again.opened == 2
        assert again.get_cell_source(0) == "a = 1"
    # What observed the notebook still does.
    rooms.notebook().set_cell_source(0, "a = 3")
    rooms.room().commit("somebody")
    await eventually(lambda: any(not change.local and "c1" in change.cells for change in seen))


# -- refusals, said for what they are


@pytest.mark.asyncio
async def test_a_room_open_elsewhere_is_reported_as_such_and_at_once(rooms, manager):
    rooms.refuse = 4009
    started = time.monotonic()

    with pytest.raises(NotebookOpenElsewhere, match="4009") as raised:
        async with manager.get_notebook_connection("nb"):
            pytest.fail("the room was refused")

    assert time.monotonic() - started < module.ROOM_TIMEOUT / 2
    assert raised.value.code == 4009 and PATH in str(raised.value)
    assert "open elsewhere" in str(raised.value) and "--notebook-toolset notebooks-yjs" in str(raised.value)
    # Nothing is kept of a room that never opened, and nothing stays connected.
    assert not manager._rooms
    await eventually(lambda: not rooms.server.connections())

    # Free again: the next call opens it.
    rooms.refuse = None
    async with manager.get_notebook_connection("nb") as notebook:
        assert notebook.synced


@pytest.mark.asyncio
async def test_a_room_taken_elsewhere_between_two_calls_is_reported(rooms, manager, monkeypatch):
    async with manager.get_notebook_connection("nb") as notebook:
        pass
    rooms.refuse = 4009
    for connection in rooms.server.connections():
        await rooms.server.close_connection(connection, 1012, "restart")
    await eventually(lambda: not notebook.synced)

    with pytest.raises(NotebookOpenElsewhere):
        async with manager.get_notebook_connection("nb"):
            pytest.fail("the room was refused")

    # The connection keeps trying: once the room is free the call goes through.
    rooms.refuse = None
    await eventually(lambda: notebook.synced, timeout=10.0)
    async with manager.get_notebook_connection("nb") as again:
        assert again is notebook and again.opened == 1


@pytest.mark.asyncio
async def test_a_token_the_room_does_not_admit_is_a_refusal(rooms):
    with pytest.raises(NotebookRoomRefused, match="4003") as raised:
        async with NotebookConnection(
            {"server_url": SERVER_URL, "token": "stranger", "path": PATH}, rooms={}
        ):
            pytest.fail("the room was refused")
    assert raised.value.code == 4003


@pytest.mark.asyncio
async def test_a_view_only_room_refuses_edits(rooms):
    rooms.seed(_code("a = 1", "c1"))
    async with NotebookConnection(
        {"server_url": SERVER_URL, "token": "reader", "path": PATH}
    ) as notebook:
        assert notebook.get_cell_source(0) == "a = 1"
        with pytest.raises(PermissionError, match="view-only"):
            notebook.insert_cell(0, "x", "code")
        with pytest.raises(PermissionError, match="view-only"):
            notebook.set_cell_source(0, "a = 2")
    assert rooms.sources() == ["a = 1"]


@pytest.mark.asyncio
async def test_a_password_login_reaches_the_door_and_the_handshake(rooms, monkeypatch):
    from jupyter_mcp_server.server_context import ServerContext

    login = {"Cookie": "_xsrf=tok; session=abc", "X-XSRFToken": "tok"}
    monkeypatch.setattr(ServerContext, "document_auth_headers", property(lambda self: login))
    asked: list = []
    door = rooms.door

    def recording(*args, headers=None, **kwargs):
        asked.append(headers)
        return door(*args, headers=headers, **kwargs)

    monkeypatch.setattr(module, "get_notebook_websocket_url", recording)
    seen: list = []
    admit = rooms.server.admit

    async def recording_admit(request):
        seen.append(request.context.request.headers.get("Cookie"))
        seen.append(request.context.request.headers.get("X-XSRFToken"))
        return await admit(request)

    rooms.server.admit = recording_admit

    async with NotebookConnection({"server_url": SERVER_URL, "token": "writer", "path": PATH}):
        pass

    # The door is asked with the cookie and the XSRF token; the websocket
    # handshake carries the cookie only.
    assert asked == [login]
    assert seen == ["_xsrf=tok; session=abc", None]


# -- what a tool costs


def _count_updates(rooms) -> list:
    """The updates the room server receives, one entry per update."""
    received: list = []
    receive = rooms.server.receive

    def counting(connection, frame):
        if frame[:1] == b"\x03":
            received.append(len(frame))
        return receive(connection, frame)

    rooms.server.receive = counting
    return received


@pytest.mark.asyncio
async def test_moving_a_cell_is_one_update(rooms, manager):
    rooms.seed(_code("a", "c1"), _code("b", "c2"), _code("c", "c3"))
    async with manager.get_notebook_connection("nb"):
        pass
    received = _count_updates(rooms)

    listing, moved = await MoveCellTool()._move_cell_websocket(manager, 0, 2, "nb")

    await eventually(lambda: rooms.sources() == ["b", "c", "a"])
    assert moved == {"cell_type": "code", "source": "a"}
    assert len(received) == 1
    assert len(listing) == 3 and [cell.source for cell in listing.cells] == ["b", "c", "a"]


@pytest.mark.asyncio
async def test_a_transaction_that_raises_writes_nothing(rooms, manager):
    rooms.seed(_code("a", "c1"), _code("b", "c2"))
    async with manager.get_notebook_connection("nb") as notebook:
        with pytest.raises(RuntimeError, match="stop"):
            with notebook_transaction(notebook):
                notebook.delete_cell(0)
                raise RuntimeError("stop")
        assert [cell["source"] for cell in notebook] == ["a", "b"]
    await asyncio.sleep(0.05)
    assert rooms.sources() == ["a", "b"]


@pytest.mark.asyncio
async def test_inserting_reads_the_cells_it_shows_not_the_notebook(rooms, manager, monkeypatch):
    rooms.seed(*[_code(f"x = {index}", f"c{index}") for index in range(40)])
    async with manager.get_notebook_connection("nb") as notebook:
        pass
    read: list = []
    get = NotebookRoom.__getitem__
    monkeypatch.setattr(
        NotebookRoom, "__getitem__", lambda self, index: read.append(index) or get(self, index)
    )
    monkeypatch.setattr(
        NotebookRoom, "as_dict", lambda self: pytest.fail("the whole notebook was exported")
    )
    received = _count_updates(rooms)

    listing, index, total = await InsertCellTool()._insert_cell_websocket(
        manager, 20, "code", "inserted", "nb"
    )

    assert (index, total, len(listing)) == (20, 41, 41)
    assert read == list(range(15, 25))
    shown = listing.format_output(response_format="brief", start_index=15, limit=10)
    assert "inserted" in shown and "\n15\t" in shown and "\n24\t" in shown and "\n25\t" not in shown
    await eventually(lambda: len(rooms.sources()) == 41)
    assert len(received) == 1 and notebook.opened == 1


@pytest.mark.asyncio
async def test_a_window_lists_cells_under_their_notebook_indices(rooms, manager):
    rooms.seed(*[_code(f"x = {index}", f"c{index}") for index in range(8)])
    async with manager.get_notebook_connection("nb") as notebook:
        window = NotebookWindow.read(notebook, 5, 2)
    assert len(window) == 8 and window.offset == 5
    assert [cell.id for cell in window.cells] == ["c5", "c6"]
    assert NotebookWindow.read(notebook, 0, 0).total == 8
    assert NotebookWindow.read(notebook, 99, 3).cells == []


@pytest.mark.asyncio
async def test_cell_ids_are_read_from_the_kept_room(rooms, manager):
    rooms.seed(_code("a", "c1"), _code("b", "c2"))
    ids = await cell_ids.cell_ids(
        mode=ServerMode.MCP_SERVER, notebook_manager=manager, notebook_name="nb"
    )
    assert ids == ["c1", "c2"]
    index = await cell_ids.resolve(
        cell_id="c2", mode=ServerMode.MCP_SERVER, notebook_manager=manager, notebook_name="nb"
    )
    assert index == 1
    assert rooms.admissions == ["writer"]


# -- changes made by others


@pytest.mark.asyncio
async def test_the_watcher_listens_on_the_room_the_tools_keep(rooms, manager, monkeypatch):
    rooms.seed(_code("a = 1", "c1"), _code("b = 1", "c2"))
    monkeypatch.setenv(watchers_module.ENABLED_ENV, "true")
    monkeypatch.setattr(watchers_module, "DEBOUNCE_SECONDS", 0.02)
    told: list = []

    async def publish(server, name, cells=()):
        told.append((name, list(cells)))
        return True

    from jupyter_mcp_server import notifications

    monkeypatch.setattr(notifications, "publish_notebook_updated", publish)
    watching = NotebookWatchers()
    watching.serve(object())
    try:
        assert watching.watch("nb", manager)
        await eventually(lambda: len(rooms.server.connections()) == 1)
        async with manager.get_notebook_connection("nb") as notebook:
            # What this server writes is its tools' to announce.
            notebook.set_cell_source(0, "a = 2")
        await asyncio.sleep(0.1)
        assert told == []

        rooms.notebook().set_cell_source(1, "b = 2")
        rooms.room().commit("somebody")

        await eventually(lambda: told == [("nb", ["c2"])])
        # The watch and the tool call are one connection.
        assert rooms.admissions == ["writer"]
    finally:
        watching.stop_all()
        await asyncio.sleep(0)


# -- the Jupyter Server extension: the room is in this process


@pytest.mark.asyncio
async def test_a_live_room_of_this_jupyter_server_is_edited_in_process(rooms, manager, tmp_path):
    rooms.seed(_code("a = 1", "c1"))
    service = SimpleNamespace(server=rooms.server, find_room_id=lambda path: path)
    serverapp = SimpleNamespace(
        root_dir=str(tmp_path),
        web_app=SimpleNamespace(settings={"nbmodel_loro_service": service}),
    )

    # Nobody has it open: no room, the file is what is edited.
    assert loro_room_notebook(serverapp, str(tmp_path / PATH)) is None

    async with manager.get_notebook_connection("nb") as connected:
        local = loro_room_notebook(serverapp, str(tmp_path / PATH))
        assert local is not None and local.backend == "loro"
        assert cell_ids._ids_in(local) == ["c1"]
        local.insert_cell(1, "b = 2", "code")
        # Who is connected receives it.
        await eventually(lambda: [cell["source"] for cell in connected] == ["a = 1", "b = 2"])


@pytest.mark.asyncio
async def test_the_extension_refuses_a_toolset_that_is_not_what_its_server_holds(rooms):
    """In a Jupyter Server, the notebooks are opened in the backend that
    server runs: a toolset named for the other one is refused, saying what
    to set."""
    from types import SimpleNamespace

    from jupyter_mcp_server.utils import get_notebook_model

    serverapp = SimpleNamespace(
        web_app=SimpleNamespace(settings={"nbmodel_collaboration_backend": "yjs"})
    )
    with pytest.raises(RuntimeError, match="notebook_toolset.*notebooks-yjs"):
        await get_notebook_model(serverapp, PATH)


# -- Yjs, under its own toolset name


@pytest.mark.asyncio
async def test_yjs_is_chosen_with_the_notebooks_yjs_toolset(rooms, monkeypatch):
    set_config(notebook_toolset="notebooks-yjs")
    made: list = []

    class Client:
        synced = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            made.append("closed")

    def client(url, *, backend, **kwargs):
        made.append((url, backend))
        return Client()

    monkeypatch.setattr(module, "get_notebook_client", client)
    kept: dict = {}
    async with NotebookConnection(
        {"server_url": SERVER_URL, "token": "writer", "path": PATH}, rooms=kept
    ) as notebook:
        assert isinstance(notebook, Client)

    assert rooms.asked == [("writer", "yjs")]
    assert made == [(f"{rooms.base_url}/notebook/{PATH}?token=writer", "yjs"), "closed"]
    # A Yjs connection lasts one call: nothing is kept, no Loro room is joined.
    assert not kept and rooms.admissions == []


@pytest.mark.asyncio
async def test_a_room_that_fails_to_close_does_not_keep_the_others_open():
    """Stopping the server leaves every room, also after one that raised."""
    left: list[str] = []

    class Room:
        def __init__(self, name: str, error: Exception | None = None) -> None:
            self.name, self.error = name, error
            self.loop = asyncio.get_running_loop()

        async def close(self) -> None:
            if self.error is not None:
                raise self.error
            left.append(self.name)

    manager = NotebookManager()
    manager._rooms = {
        (SERVER_URL, "a.ipynb", "x"): Room("a", RuntimeError("the socket was already gone")),
        (SERVER_URL, "b.ipynb", "x"): Room("b"),
    }

    await manager.close_rooms()

    assert left == ["b"]
    assert manager._rooms == {}
