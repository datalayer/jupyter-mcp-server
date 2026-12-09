# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression test for execute_code_local releasing its borrowed sandbox client.

stop(shutdown_kernel=False) must still run in ``finally`` when execution fails
(for example via a FailingBeforeExecuteHandler), and must not be attempted if
connecting to the kernel failed before a client was created.
"""

import pytest

from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.utils import execute_code_local


class FailingBeforeExecuteHandler:
    """Raises out of BEFORE_EXECUTE, after the sandbox client has started."""

    propagate_errors = True

    async def on_event(self, event: HookEvent, **kwargs) -> None:
        if event == HookEvent.BEFORE_EXECUTE:
            raise RuntimeError("handler failed")


class FakeSandboxClient:
    def __init__(self):
        self.stop_calls: list[bool] = []

    def stop(self, shutdown_kernel=True):
        self.stop_calls.append(shutdown_kernel)


class FakeServerApp:
    def __init__(self, connection_url="http://localhost:8888/", token="test-token"):  # noqa: S107
        self.connection_url = connection_url
        self.token = token


@pytest.fixture(autouse=True)
def reset_registry():
    HookRegistry.reset()
    yield
    HookRegistry.reset()


@pytest.mark.asyncio
async def test_channels_stopped_when_execution_raises(monkeypatch):
    client = FakeSandboxClient()
    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        lambda **kwargs: client,
    )
    HookRegistry.get_instance().register(FailingBeforeExecuteHandler())

    result = await execute_code_local(FakeServerApp(), "notebook.ipynb", "1 + 1", "kernel-1")

    assert result == ["[ERROR: handler failed]"]
    assert client.stop_calls == [False]


@pytest.mark.asyncio
async def test_no_cleanup_attempted_when_the_kernel_lookup_fails(monkeypatch):
    def _fail_connect(**kwargs):
        raise KeyError(kwargs["kernel_id"])

    monkeypatch.setattr(
        "jupyter_mcp_server.sandbox_client.create_jupyter_sandbox_client",
        _fail_connect,
    )

    result = await execute_code_local(
        FakeServerApp(), "notebook.ipynb", "1 + 1", "missing"
    )

    assert result == ["[ERROR: 'missing']"]
