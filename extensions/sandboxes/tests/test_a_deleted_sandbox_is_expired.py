# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A named sandbox its provider deleted, once an execution has found out.

`list_sandboxes` says it is expired, `use_sandbox` and `execute_code` refuse it
with the way to replace it, and `launch_sandbox` takes the name back. None of it
asks the provider anything: what the execution learned is enough.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from code_sandboxes import SandboxNotFoundError
from jupyter_mcp_sandboxes import manager as manager_module
from jupyter_mcp_sandboxes.extension import SandboxesExtension
from jupyter_mcp_sandboxes.manager import CodeSandboxManager, SandboxExpiredError
from jupyter_mcp_sandboxes.tools import UseSandboxTool

from jupyter_mcp_server import sandbox_client


class Client:
    def __init__(self, name, *, deleted=False):
        self.id = name
        self.deleted = deleted
        self.info = SimpleNamespace(variant="anything", status="running")
        self.config = SimpleNamespace(environment=None, gpu=None, max_lifetime=None)
        self.runs = []
        self.alive_checks = 0
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def is_alive(self):
        self.alive_checks += 1
        return True

    def execute_code_streaming(self, code, timeout):
        self.runs.append(code)
        if self.deleted:
            raise SandboxNotFoundError(self.id, f"The sandbox {self.id} was deleted.")
        if code.startswith("print"):
            yield SimpleNamespace(line=f"ran on {self.id}", error=False)


@pytest.fixture
def manager():
    manager = CodeSandboxManager()
    manager._sandboxes = {"gone": Client("sbx-1", deleted=True), "other": Client("sbx-2")}
    manager._active_name = "gone"
    return manager


def _find_out(manager):
    with pytest.raises(SandboxExpiredError) as raised:
        manager.execute_on_active("print(1)", timeout=10)
    return str(raised.value)


def test_the_execution_that_finds_out_says_it_was_not_sent_again(manager):
    said = _find_out(manager)

    assert "The sandbox sbx-1 was deleted." in said
    assert "not sent again" in said
    assert "launch_sandbox with sandbox_name 'gone'" in said


def test_the_deleted_sandbox_is_not_reached_for_again(manager):
    _find_out(manager)

    assert "launch_sandbox" in _find_out(manager)

    assert manager._sandboxes["gone"].runs == ["print(1)"]
    # Nor is the code quietly run on another one.
    assert manager.get_active_name() == "gone"
    assert manager._sandboxes["other"].runs == []


def test_the_listing_says_expired_without_asking(manager):
    assert [s["status"] for s in manager.list()] == ["running", "running"]
    _find_out(manager)

    gone, other = manager.list()

    assert gone["status"] == "expired"
    assert gone["status_reason"] == "The sandbox sbx-1 was deleted."
    assert other["status"] == "running"
    assert "status_reason" not in other
    assert manager._sandboxes["gone"].alive_checks == 0


@pytest.mark.asyncio
async def test_use_sandbox_refuses_it_and_does_not_look_it_up(manager, monkeypatch):
    _find_out(manager)
    manager.use("other")
    monkeypatch.setattr(manager, "attach", lambda *a, **k: pytest.fail("looked up by name"))

    with pytest.raises(SandboxExpiredError, match="launch_sandbox with sandbox_name 'gone'"):
        await UseSandboxTool().execute(mode=None, code_sandbox_manager=manager, sandbox_name="gone")

    assert manager.get_active_name() == "other"


def test_launching_the_same_name_replaces_it(manager, monkeypatch):
    fresh = Client("sbx-3")
    monkeypatch.setattr(
        manager_module, "CodeSandboxClient", SimpleNamespace(create=lambda **kwargs: fresh)
    )
    with pytest.raises(ValueError, match="already exists"):
        manager.launch(sandbox_name="gone", variant="daytona", timeout=10)
    dead = manager._sandboxes["gone"]
    _find_out(manager)

    launched = manager.launch(sandbox_name="gone", variant="daytona", timeout=10)

    assert launched["status"] == "running"
    assert launched["active"] is True
    assert dead.stopped
    assert manager.execute_on_active("print(1)", timeout=10) == ["ran on sbx-3\n"]


def test_a_cell_that_finds_out_tells_the_manager(manager):
    """A notebook runs on the same client, and the server marks it there."""
    sandbox_client.mark_code_sandbox_gone(manager._sandboxes["gone"], "deleted")
    assert manager.list()[0]["status"] == "expired"

    _find_out(manager)
    assert sandbox_client.code_sandbox_gone(manager._sandboxes["gone"]) == "deleted"
    # And it stops being expired when restart_notebook starts it again.
    sandbox_client.forget_code_sandbox_gone(manager._sandboxes["gone"])
    assert manager.list()[0]["status"] == "running"


def test_a_notebook_is_not_bound_to_an_expired_sandbox(manager):
    extension = SandboxesExtension()
    extension._manager = manager
    log = logging.getLogger(__name__)
    assert extension.get_active_code_sandbox(None, log) is manager._sandboxes["gone"]
    _find_out(manager)

    assert extension.get_active_code_sandbox(None, log) is None


def test_code_that_prints_nothing_is_sent_once(manager):
    manager.use("other")

    assert manager.execute_on_active("x = 1", timeout=10) == []

    assert manager._sandboxes["other"].runs == ["x = 1"]
