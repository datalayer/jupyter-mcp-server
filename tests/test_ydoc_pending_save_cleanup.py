# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression tests for RTC pending-save preservation across room cleanup (#463)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jupyter_server_ydoc.rooms as ydoc_rooms  # type: ignore[import-untyped]
import pytest
from jupyter_server.services.contents.filemanager import AsyncFileContentsManager
from jupyter_server_ydoc.loaders import FileLoader  # type: ignore[import-untyped]
from jupyter_server_ydoc.stores import SQLiteYStore  # type: ignore[import-untyped]
from jupyter_server_ydoc.websocketserver import (  # type: ignore[import-untyped]
    JupyterWebsocketServer,
    exception_logger,
)

from jupyter_mcp_server.jupyter_extension.context import get_server_context
from jupyter_mcp_server.notebook_manager import NotebookManager
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.clear_cell_output_tool import ClearCellOutputTool
from jupyter_mcp_server.tools.delete_cell_tool import DeleteCellTool
from jupyter_mcp_server.tools.edit_cell_source_tool import EditCellSourceTool
from jupyter_mcp_server.tools.execute_cell_tool import ExecuteCellTool
from jupyter_mcp_server.tools.insert_cell_tool import InsertCellTool
from jupyter_mcp_server.tools.move_cell_tool import MoveCellTool
from jupyter_mcp_server.tools.overwrite_cell_source_tool import OverwriteCellSourceTool

pytestmark = pytest.mark.asyncio


def _base_notebook() -> dict[str, Any]:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "id": "cell-0",
                "metadata": {},
                "source": "alpha = 1",
                "outputs": [{"output_type": "stream", "name": "stdout", "text": "old\n"}],
                "execution_count": 1,
            },
            {
                "cell_type": "code",
                "id": "cell-1",
                "metadata": {},
                "source": "beta = 2",
                "outputs": [],
                "execution_count": None,
            },
        ],
    }


def _close_room_streams(room: ydoc_rooms.DocumentRoom) -> None:
    for attr in ("_update_send_stream", "_update_receive_stream"):
        stream = getattr(room, attr, None)
        if stream is not None:
            stream.close()


class _NbModelExtension:
    def __init__(self, execution_stack: Any) -> None:
        self._Extension__execution_stack = execution_stack


class _RtcHarness:
    """Manage real WebSocket server, DocumentRoom, FileLoader, and SQLiteYStore."""

    def __init__(self, tmp_path: Path, filename: str = "proof.ipynb", file_id: str = "proof-id"):
        self.tmp_path = tmp_path
        self.filename = filename
        self.file_id = file_id
        self.room_id = f"json:notebook:{file_id}"
        self.db_path = str(tmp_path / "ystore.sqlite")
        self.cm = AsyncFileContentsManager(root_dir=str(tmp_path))
        self.file_id_manager: Any = SimpleNamespace(
            get_id=lambda _path: self.file_id,
            get_path=lambda _fid: self.filename,
            index=lambda _path: self.file_id,
        )
        self.event_logger: Any = SimpleNamespace(emit=lambda **_kwargs: None)
        self.room_locks: dict[str, asyncio.Lock] = {}
        self.ws_server = JupyterWebsocketServer(
            rooms_ready=False,
            auto_clean_rooms=False,
            ystore_class=SQLiteYStore,
            exception_handler=exception_logger,
        )
        self._ws_runner: asyncio.Task[Any] | None = None
        self._rooms: list[ydoc_rooms.DocumentRoom] = []
        self._loaders: list[FileLoader] = []
        self._stores: list[SQLiteYStore] = []
        self.ydoc_app = SimpleNamespace(
            ywebsocket_server=self.ws_server,
            _room_locks=self.room_locks,
        )
        self.serverapp: Any = SimpleNamespace(
            root_dir=str(tmp_path),
            web_app=SimpleNamespace(settings={"file_id_manager": self.file_id_manager}),
            extension_manager=SimpleNamespace(
                extension_points={"jupyter_server_ydoc": SimpleNamespace(app=self.ydoc_app)},
                extension_apps={},
            ),
        )
        self.notebook_manager = NotebookManager()
        self.notebook_manager.add_notebook(
            "default",
            None,
            server_url="local",
            token=None,
            path=self.filename,
        )
        self.notebook_manager.set_current_notebook("default")

    async def start(self) -> None:
        await self.cm.save(
            {"type": "notebook", "format": "json", "content": _base_notebook()},
            self.filename,
        )
        self._ws_runner = asyncio.create_task(self.ws_server.start())
        await self.ws_server.started.wait()
        get_server_context().update(context_type="JUPYTER_SERVER", serverapp=self.serverapp)

    async def open_room(self, save_delay: float | None = 10.0) -> ydoc_rooms.DocumentRoom:
        loader = FileLoader(self.file_id, self.file_id_manager, self.cm)
        self._loaders.append(loader)
        store = SQLiteYStore(path=f".notebook:{self.file_id}.y", db_path=self.db_path)
        self._stores.append(store)
        room = ydoc_rooms.DocumentRoom(
            self.room_id,
            "json",
            "notebook",
            loader,
            self.event_logger,
            store,
            None,
            save_delay=save_delay,
        )
        self._rooms.append(room)
        await self.ws_server.start_room(room)
        self.ws_server.add_room(self.room_id, room)
        await room.initialize()
        await room.ydoc_observed.wait()
        return room

    async def evict_room(self, room: ydoc_rooms.DocumentRoom) -> None:
        async with self.room_locks.setdefault(self.room_id, asyncio.Lock()):
            if self.ws_server.room_exists(self.room_id):
                await self.ws_server.delete_room(room=room)
            self.room_locks.pop(self.room_id, None)
        _close_room_streams(room)

    async def disk_cells(self) -> list[dict[str, Any]]:
        model = await self.cm.get(self.filename, type="notebook", format="json")
        return list(model["content"]["cells"])

    async def _drain_rooms_and_stores(self) -> None:
        for room in self._rooms:
            _close_room_streams(room)
            if room._saving_document is not None:
                await asyncio.gather(room._saving_document, return_exceptions=True)
        for loader in self._loaders:
            await loader.clean()
        for store in self._stores:
            if store.started.is_set():
                await store.stop()
        for room in self._rooms:
            if room._background_tasks:
                await asyncio.gather(*list(room._background_tasks), return_exceptions=True)

    async def close(self) -> None:
        get_server_context().reset()
        for room in list(self.ws_server.rooms.values()):
            await self.ws_server.delete_room(room=room)
        await self._drain_rooms_and_stores()
        await self.ws_server.clean()
        if self._ws_runner is not None:
            await asyncio.gather(self._ws_runner, return_exceptions=True)
        if hasattr(self.ws_server, "_stopped_rooms"):
            self.ws_server._stopped_rooms.close()


async def _run_mutation(harness: _RtcHarness, operation: str) -> None:
    common: dict[str, Any] = {
        "mode": ServerMode.JUPYTER_SERVER,
        "contents_manager": harness.cm,
        "notebook_manager": harness.notebook_manager,
    }
    if operation == "insert":
        await InsertCellTool().execute(
            **common, cell_index=-1, cell_type="code", cell_source="gamma = 3"
        )
    elif operation == "edit":
        await EditCellSourceTool().execute(
            **common, cell_index=0, old_string="alpha = 1", new_string="alpha = 100"
        )
    elif operation == "overwrite":
        await OverwriteCellSourceTool().execute(
            **common, cell_index=0, cell_source="replaced = True"
        )
    elif operation == "delete":
        await DeleteCellTool().execute(**common, cell_indices=[0])
    elif operation == "move":
        await MoveCellTool().execute(**common, source_index=0, target_index=1)
    elif operation == "clear_output":
        await ClearCellOutputTool().execute(**common, cell_index=0)


@pytest.mark.parametrize(
    ("operation", "expected_sources", "check_cleared_output"),
    [
        ("insert", ["alpha = 1", "beta = 2", "gamma = 3"], False),
        ("edit", ["alpha = 100", "beta = 2"], False),
        ("overwrite", ["replaced = True", "beta = 2"], False),
        ("delete", ["beta = 2"], False),
        ("move", ["beta = 2", "alpha = 1"], False),
        ("clear_output", ["alpha = 1", "beta = 2"], True),
    ],
)
async def test_cell_mutations_survive_unused_room_cleanup_and_reopen(
    tmp_path: Path,
    operation: str,
    expected_sources: list[str],
    check_cleared_output: bool,
) -> None:
    """Edits made shortly before unused RTC room cleanup persist on disk and after reopen."""
    harness = _RtcHarness(tmp_path)
    await harness.start()
    try:
        room = await harness.open_room(save_delay=10.0)
        assert not room.clients
        await _run_mutation(harness, operation)

        # Evict the unused room immediately, before the 10s save_delay could expire.
        await harness.evict_room(room)

        disk_cells = await harness.disk_cells()
        assert [c["source"] for c in disk_cells] == expected_sources
        if check_cleared_output:
            assert disk_cells[0]["outputs"] == []
            assert disk_cells[0]["execution_count"] is None

        reopened = await harness.open_room(save_delay=10.0)
        reopened_cells = reopened._document.get(deduplicate=False)["cells"]
        assert [c["source"] for c in reopened_cells] == expected_sources
        if check_cleared_output:
            assert reopened_cells[0]["outputs"] == []
            assert reopened_cells[0]["execution_count"] is None
    finally:
        await harness.close()


async def test_insert_cell_falls_back_to_file_when_cleanup_wins_room_lock(tmp_path: Path) -> None:
    """When cleanup holds _room_locks[room_id] first, a concurrent edit waits and writes to file."""
    harness = _RtcHarness(tmp_path)
    await harness.start()
    try:
        room = await harness.open_room(save_delay=10.0)
        lock = harness.room_locks.setdefault(harness.room_id, asyncio.Lock())
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def _locked_cleanup() -> None:
            async with lock:
                cleanup_entered.set()
                await release_cleanup.wait()
                await harness.ws_server.delete_room(room=room)
                _close_room_streams(room)
                harness.room_locks.pop(harness.room_id, None)

        cleanup_task = asyncio.create_task(_locked_cleanup())
        await cleanup_entered.wait()

        insert_task = asyncio.create_task(
            InsertCellTool().execute(
                mode=ServerMode.JUPYTER_SERVER,
                contents_manager=harness.cm,
                notebook_manager=harness.notebook_manager,
                cell_index=-1,
                cell_type="code",
                cell_source="after_cleanup = 4",
            )
        )
        await asyncio.sleep(0)
        assert not insert_task.done()

        release_cleanup.set()
        await cleanup_task
        await insert_task

        disk_cells = await harness.disk_cells()
        assert [c["source"] for c in disk_cells] == ["alpha = 1", "beta = 2", "after_cleanup = 4"]
    finally:
        await harness.close()


async def test_connected_client_with_autosave_disabled_is_not_force_saved(tmp_path: Path) -> None:
    """When a connected client disables autosave in awareness, MCP edits leave disk untouched."""
    harness = _RtcHarness(tmp_path)
    await harness.start()
    try:
        room = await harness.open_room(save_delay=10.0)
        fake_client: Any = object()
        room.clients.add(fake_client)
        room.awareness.set_local_state({"autosave": False})

        try:
            await OverwriteCellSourceTool().execute(
                mode=ServerMode.JUPYTER_SERVER,
                contents_manager=harness.cm,
                notebook_manager=harness.notebook_manager,
                cell_index=0,
                cell_source="unsaved_live_edit = 99",
            )
            disk_cells = await harness.disk_cells()
            assert disk_cells[0]["source"] == "alpha = 1"
            assert room._document.get(deduplicate=False)["cells"][0]["source"] == (
                "unsaved_live_edit = 99"
            )
        finally:
            room.clients.discard(fake_client)
    finally:
        await harness.close()


async def test_execute_cell_rtc_preserves_outputs_across_room_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outputs written via RTC ExecutionStack are flushed before room cleanup can discard them."""
    harness = _RtcHarness(tmp_path)
    await harness.start()
    try:
        room = await harness.open_room(save_delay=10.0)

        class _RtcExecutionStack:
            def put(self, _kernel_id: str, _code: str, metadata: dict[str, Any]) -> str:
                assert metadata["document_id"] == harness.room_id
                ycell = room._document.ycells[0]
                with ycell.doc.transaction():
                    ycell["outputs"].clear()
                    ycell["outputs"].append(
                        {"output_type": "stream", "name": "stdout", "text": "fresh_rtc_out\n"}
                    )
                    ycell["execution_count"] = 7
                return "req-1"

            def get(self, _kernel_id: str, _request_id: str) -> dict[str, Any]:
                return {
                    "pending": False,
                    "request_status": "complete",
                    "status": "ok",
                    "execution_count": 7,
                    "outputs": json.dumps(
                        [{"output_type": "stream", "name": "stdout", "text": "fresh_rtc_out\n"}]
                    ),
                }

            def cancel(self, _kernel_id: str) -> None:
                return None

        nbmodel_ext = _NbModelExtension(_RtcExecutionStack())
        harness.serverapp.extension_manager.extension_apps = {
            "jupyter_server_nbmodel": {nbmodel_ext}
        }
        kernel_manager = SimpleNamespace(list_kernels=lambda: [{"id": "kernel-rtc"}])
        monkeypatch.setattr(
            "jupyter_mcp_server.tools.execute_cell_tool.get_current_notebook_context",
            lambda _nm: (harness.filename, "kernel-rtc"),
        )

        outputs = await ExecuteCellTool().execute(
            mode=ServerMode.JUPYTER_SERVER,
            contents_manager=harness.cm,
            kernel_manager=kernel_manager,
            notebook_manager=harness.notebook_manager,
            cell_index=0,
        )
        assert outputs == ["fresh_rtc_out\n"]

        await harness.evict_room(room)

        disk_cells = await harness.disk_cells()
        assert disk_cells[0]["execution_count"] == 7
        assert disk_cells[0]["outputs"][0]["text"] == "fresh_rtc_out\n"

        reopened = await harness.open_room(save_delay=10.0)
        reopened_cells = reopened._document.get(deduplicate=False)["cells"]
        assert reopened_cells[0]["execution_count"] == 7
        assert "".join(reopened_cells[0]["outputs"][0]["text"]) == "fresh_rtc_out\n"
    finally:
        await harness.close()


async def test_execute_cell_rtc_writes_file_if_room_evicted_mid_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the RTC room is evicted mid-execution, ExecuteCellTool persists outputs to disk."""
    harness = _RtcHarness(tmp_path)
    await harness.start()
    try:
        room = await harness.open_room(save_delay=10.0)
        evicted = False

        class _EvictingExecutionStack:
            def put(self, _kernel_id: str, _code: str, metadata: dict[str, Any]) -> str:
                assert metadata["document_id"] == harness.room_id
                return "req-mid-evict"

            def get(self, _kernel_id: str, _request_id: str) -> dict[str, Any] | None:
                if not evicted:
                    return None
                return {
                    "pending": False,
                    "request_status": "complete",
                    "status": "ok",
                    "execution_count": 9,
                    "outputs": json.dumps(
                        [{"output_type": "stream", "name": "stdout", "text": "post_evict_out\n"}]
                    ),
                }

            def cancel(self, _kernel_id: str) -> None:
                return None

        nbmodel_ext = _NbModelExtension(_EvictingExecutionStack())
        harness.serverapp.extension_manager.extension_apps = {
            "jupyter_server_nbmodel": {nbmodel_ext}
        }
        kernel_manager = SimpleNamespace(list_kernels=lambda: [{"id": "kernel-rtc"}])
        monkeypatch.setattr(
            "jupyter_mcp_server.tools.execute_cell_tool.get_current_notebook_context",
            lambda _nm: (harness.filename, "kernel-rtc"),
        )

        exec_task = asyncio.create_task(
            ExecuteCellTool().execute(
                mode=ServerMode.JUPYTER_SERVER,
                contents_manager=harness.cm,
                kernel_manager=kernel_manager,
                notebook_manager=harness.notebook_manager,
                cell_index=0,
            )
        )
        await asyncio.sleep(0.02)
        await harness.evict_room(room)
        evicted = True

        outputs = await exec_task
        assert outputs == ["post_evict_out\n"]

        disk_cells = await harness.disk_cells()
        assert disk_cells[0]["execution_count"] == 9
        assert disk_cells[0]["outputs"][0]["text"] == "post_evict_out\n"
    finally:
        await harness.close()
