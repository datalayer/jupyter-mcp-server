# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Tests for execute_code_local using the borrowed jupyter-server sandbox path.

Covers:
1. Event-loop non-blocking: connecting (`create_jupyter_sandbox_client`) and
   releasing (`stop(shutdown_kernel=False)`) run off the event loop thread so
   a Jupyter server calling execute_code_local on its own loop does not deadlock.
2. Token, server_url, and kernel_id forwarding and kernel preservation on stop.
3. Startup timeout (`SandboxTimeoutError`) returns the local timeout error
   without firing execution hooks or running code.
4. Execution timeout does not call `interrupt()` and defers `stop(shutdown_kernel=False)`
   until the background thread completes.
5. First-output reliability against freshly started real kernels on `jupyter_server`.
"""

from __future__ import annotations

import asyncio
import threading

import pytest
import requests
from code_sandboxes.exceptions import SandboxTimeoutError
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.hooks import HookRegistry
from jupyter_mcp_server.utils import execute_code_local

from .conftest import JUPYTER_TOKEN


class _RecordingHandler:
    propagate_errors = False

    def __init__(self):
        self.events = []

    async def on_event(self, event, **kwargs):
        self.events.append(event)


@pytest.fixture(autouse=True)
def reset_registry():
    HookRegistry.reset()
    yield
    HookRegistry.reset()


class _FakeServerApp:
    def __init__(self, connection_url="http://localhost:8888/", token="secret-token"):  # noqa: S107
        self.connection_url = connection_url
        self.token = token


class _FakeSandboxClient:
    def __init__(self, execute_impl=None, stop_hook=None):
        self._execute_impl = execute_impl or (lambda code, timeout=None: {"outputs": []})
        self._stop_hook = stop_hook
        self.interrupted = False
        self.stop_calls: list[bool] = []
        self.stop_threads: list[threading.Thread] = []

    def execute(self, code, timeout=None):
        return self._execute_impl(code, timeout)

    def interrupt(self):
        self.interrupted = True
        return True

    def stop(self, shutdown_kernel=True):
        self.stop_threads.append(threading.current_thread())
        self.stop_calls.append(shutdown_kernel)
        if self._stop_hook is not None:
            self._stop_hook()


@pytest.mark.asyncio
async def test_local_passes_connection_url_token_and_kernel_id_and_preserves_kernel(monkeypatch):
    captured: dict = {}

    def _fake_create(**kwargs):
        captured.update(kwargs)
        return _FakeSandboxClient(
            execute_impl=lambda code, timeout=None: {
                "outputs": [{"output_type": "stream", "name": "stdout", "text": "ok\n"}]
            }
        )

    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        _fake_create,
    )

    outputs = await execute_code_local(
        serverapp=_FakeServerApp(connection_url="http://127.0.0.1:9999/", token="tok-123"),
        notebook_path="",
        code="print('ok')",
        kernel_id="kernel-42",
        timeout=15,
    )

    assert outputs == ["ok\n"]
    assert captured["server_url"] == "http://127.0.0.1:9999"
    assert captured["token"] == "tok-123"  # noqa: S105
    assert captured["kernel_id"] == "kernel-42"


@pytest.mark.asyncio
async def test_local_returns_no_output_generated_when_outputs_empty(monkeypatch):
    client = _FakeSandboxClient(execute_impl=lambda code, timeout=None: {"outputs": []})
    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        lambda **kwargs: client,
    )

    outputs = await execute_code_local(
        serverapp=_FakeServerApp(),
        notebook_path="",
        code="x = 1",
        kernel_id="kernel-1",
    )

    assert outputs == ["[No output generated]"]
    assert client.stop_calls == [False]


@pytest.mark.asyncio
async def test_a_kernel_that_never_gets_ready_times_out_without_executing(monkeypatch):
    hooks = _RecordingHandler()
    HookRegistry.get_instance().register(hooks)

    def _timeout_connect(**kwargs):
        raise SandboxTimeoutError(1.0, "Timed out waiting for kernel IOPub")

    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        _timeout_connect,
    )

    outputs = await execute_code_local(
        serverapp=_FakeServerApp(),
        notebook_path="",
        code="print('hello')",
        kernel_id="kernel-1",
        timeout=1,
    )

    assert outputs == ["[TIMEOUT ERROR: Code execution exceeded 1 seconds]"]
    assert hooks.events == []


@pytest.mark.asyncio
async def test_local_connect_and_release_do_not_block_the_event_loop(monkeypatch):
    """Both start() and stop() are synchronous HTTP/WS calls; if either ran on
    the event loop thread, the loop could not advance concurrent tasks (such as
    Tornado serving the loopback request itself) and this test would deadlock."""
    loop_thread = threading.current_thread()
    connect_threads: list[threading.Thread] = []
    connect_ready = threading.Event()
    stop_ready = threading.Event()

    def _blocking_connect(**kwargs):
        connect_threads.append(threading.current_thread())
        assert connect_ready.wait(timeout=2.0), "event loop was blocked during connect"
        return client

    def _blocking_stop():
        assert stop_ready.wait(timeout=2.0), "event loop was blocked during release"

    client = _FakeSandboxClient(
        execute_impl=lambda code, timeout=None: {
            "outputs": [{"output_type": "stream", "name": "stdout", "text": "42\n"}]
        },
        stop_hook=_blocking_stop,
    )
    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        _blocking_connect,
    )

    async def _unblock_loop_tasks():
        while not connect_threads:
            await asyncio.sleep(0.01)
        connect_ready.set()
        while not client.stop_threads:
            await asyncio.sleep(0.01)
        stop_ready.set()

    unblocker = asyncio.create_task(_unblock_loop_tasks())
    try:
        outputs = await execute_code_local(
            serverapp=_FakeServerApp(),
            notebook_path="",
            code="print(42)",
            kernel_id="kernel-1",
            timeout=10,
        )
    finally:
        await unblocker

    assert outputs == ["42\n"]
    assert len(connect_threads) == 1
    assert connect_threads[0] is not loop_thread
    assert len(client.stop_threads) == 1
    assert client.stop_threads[0] is not loop_thread
    assert client.stop_calls == [False]


@pytest.mark.asyncio
async def test_local_timeout_does_not_interrupt_and_defers_release(monkeypatch):
    release_exec = threading.Event()

    def _slow_execute(_code, _timeout=None):
        release_exec.wait(timeout=2.0)
        return {"outputs": []}

    client = _FakeSandboxClient(execute_impl=_slow_execute)
    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        lambda **kwargs: client,
    )

    try:
        outputs = await execute_code_local(
            serverapp=_FakeServerApp(),
            notebook_path="",
            code="import time; time.sleep(5)",
            kernel_id="kernel-1",
            timeout=0,
        )

        assert outputs == ["[TIMEOUT ERROR: Code execution exceeded 0 seconds]"]
        assert client.interrupted is False
        # Background execute() is still blocked on release_exec, so release must wait.
        assert client.stop_calls == []
    finally:
        release_exec.set()
        await asyncio.sleep(0.05)

    assert client.stop_calls == [False]


@pytest.mark.asyncio
async def test_output_of_the_first_request_to_a_new_kernel_is_not_lost(jupyter_server):
    """Against freshly started real kernels, the first execute_code_local call
    captures stdout reliably and leaves the kernel alive afterwards."""
    headers = {"Authorization": f"token {JUPYTER_TOKEN}"}
    server_client = JupyterServerClient(base_url=jupyter_server, token=JUPYTER_TOKEN)
    serverapp = _FakeServerApp(connection_url=jupyter_server, token=JUPYTER_TOKEN)

    for idx in range(6):
        resp = requests.post(
            f"{jupyter_server.rstrip('/')}/api/kernels",
            headers=headers,
            json={"name": "python3"},
            timeout=10,
        )
        resp.raise_for_status()
        kernel_id = resp.json()["id"]
        try:
            outputs = await execute_code_local(
                serverapp=serverapp,
                notebook_path="",
                code=f"print('hello-{idx}')",
                kernel_id=kernel_id,
                timeout=30,
            )
            assert outputs == [f"hello-{idx}\n"], f"run {idx} lost output: {outputs!r}"
            # Releasing the borrowed client must not shut the kernel down.
            assert any(k.id == kernel_id for k in server_client.kernels.list_kernels())
        finally:
            requests.delete(
                f"{jupyter_server.rstrip('/')}/api/kernels/{kernel_id}",
                headers=headers,
                timeout=10,
            )
