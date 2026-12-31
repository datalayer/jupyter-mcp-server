# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A task answers only to who created it, still holding its tool's scopes
(GHSA-gv2m-429j-j3v5).

Tasks were readable by any authenticated caller: `tasks/list` returned every
task, and `tasks/get`, `tasks/result` and `tasks/cancel` took any id. A token
without `notebooks:read` could read a notebook through another caller's task.

The Tasks extension binds a task to its principal: the subject and the client
of the verified token. This server publishes that token for it, and holds
tasks to its own delegated scopes before the extension sees a request: a call
the scopes refuse makes no task, and a credential narrowed since is told "no
such task".

Launch the tests:
```
$ pytest tests/test_tasks_belong_to_their_creator.py -v
```
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import MCPError
from starlette.testclient import TestClient

from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.server import mcp
from tests.task_clients import (
    LEGACY,
    SHAPES,
    Caller,
    Kernel,
    connected,
    envelope,
    run_code_on,
    text_of,
)

EVERYTHING = (authz.SCOPE_READ, authz.SCOPE_WRITE, authz.SCOPE_EXECUTE)


@pytest.fixture
def caller(monkeypatch) -> Caller:
    who = Caller(monkeypatch)
    who.is_("ada", *EVERYTHING)
    return who


@pytest_asyncio.fixture
async def kernel(monkeypatch, caller) -> Kernel:
    running = Kernel()
    run_code_on(monkeypatch, running)
    return running


def _about_a_task(shape: str) -> list[str]:
    methods = ["tasks/get", "tasks/cancel", "tasks/update"]
    return [*methods, "tasks/result"] if shape == LEGACY else methods


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_the_creator_reads_its_own_task(kernel, shape):
    kernel.finish()
    async with connected(mcp, shape) as session:
        task_id = await session.call_as_task("execute_code", {"code": "secret()"})
        task = await session.ended(task_id)
        if shape == LEGACY:
            listed = (await session.request("tasks/list"))["tasks"]
            assert task_id in [item["taskId"] for item in listed]
    assert "secret() printed" in text_of(task["result"])


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "intruder",
    [
        ("mallory", "tests", EVERYTHING),
        ("ada", "another-client", EVERYTHING),
        ("ada", "tests", (authz.SCOPE_READ,)),
        None,
    ],
    ids=["another-user", "another-client", "narrowed-token", "unauthenticated"],
)
async def test_anybody_else_is_told_there_is_no_such_task(kernel, caller, shape, intruder):
    async with connected(mcp, shape) as session:
        task_id = await session.call_as_task("execute_code", {"code": "secret()"})
        await asyncio.sleep(0.05)

        if intruder is None:
            caller.is_nobody()
        else:
            subject, client, scopes = intruder
            caller.is_(subject, *scopes, client=client)
        for method in _about_a_task(shape):
            with pytest.raises(MCPError, match=f"No such task: {task_id}"):
                await session.request(method, {"taskId": task_id, "inputResponses": {}})
        if shape == LEGACY:
            # A principal lists its own tasks, and this one is not theirs; the
            # creator with a narrowed credential no longer lists it either.
            listed = (await session.request("tasks/list"))["tasks"]
            assert task_id not in [item["taskId"] for item in listed]

        # Nobody stopped it: the kernel was not interrupted, and its creator
        # still reads it.
        assert kernel.interrupts == 0
        caller.is_("ada", *EVERYTHING)
        assert (await session.get(task_id))["status"] == "working"
        kernel.finish()
        await session.ended(task_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_server_of_another_host_checks_its_own_store(kernel, caller, shape):
    """A server built by a host of its own keeps its tasks in that host's
    store, and that is where the scopes of a task are checked: a creator
    whose credential was narrowed is told there is no such task, and does not
    stop it."""
    from jupyter_mcp_server.extensions import ExtensionManager, get_extension_manager

    manager = ExtensionManager()
    manager.discover()
    served = manager.host.build().server
    assert manager.host is not get_extension_manager().host

    async with connected(served, shape) as session:
        task_id = await session.call_as_task("execute_code", {"code": "secret()"})
        await asyncio.sleep(0.05)

        caller.is_("ada", authz.SCOPE_READ)
        for method in _about_a_task(shape):
            with pytest.raises(MCPError, match=f"No such task: {task_id}"):
                await session.request(method, {"taskId": task_id, "inputResponses": {}})
        if shape == LEGACY:
            assert (await session.request("tasks/list"))["tasks"] == []

        assert kernel.interrupts == 0
        caller.is_("ada", *EVERYTHING)
        assert (await session.get(task_id))["status"] == "working"
        kernel.finish()
        await session.ended(task_id)


@pytest.mark.asyncio
async def test_the_module_server_keeps_its_tasks_in_the_store_the_host_has_now(
    kernel, caller, monkeypatch
):
    """The module server is made at import, before a deployment's extensions
    are discovered. A store the host is given after that is the one its tasks
    are kept in, and the one their scopes are checked on."""
    from reactor_mcp_server.extensions.tasks import MemoryTaskStore

    from jupyter_mcp_server.extensions import get_extension_manager

    manager = get_extension_manager()
    contributed = MemoryTaskStore()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(manager.tasks_protocol, "store", lambda build: contributed)
            # What registering an extension does: the host changed.
            manager.host.forget_built()

            async with connected(mcp) as session:
                task_id = await session.call_as_task("execute_code", {"code": "secret()"})
                await asyncio.sleep(0.05)
                assert (await contributed.get(task_id)).tool == "execute_code"

                caller.is_("ada", authz.SCOPE_READ)
                with pytest.raises(MCPError, match=f"No such task: {task_id}"):
                    await session.request("tasks/get", {"taskId": task_id})

                caller.is_("ada", *EVERYTHING)
                kernel.finish()
                await session.ended(task_id)
    finally:
        # The host's own store again, for the tests after this one.
        manager.host.forget_built()


def test_the_scopes_of_a_task_are_a_guard_of_every_host():
    """Who holds a task is asked by the Tasks extension, on the record it
    read: this server contributes the answer and reads no store of its own."""
    from reactor_mcp_server.extensions.tasks import TASK_GUARDS

    from jupyter_mcp_server.extensions import (
        ExtensionManager,
        get_extension_manager,
        holds_the_scopes_of,
    )

    for manager in (get_extension_manager(), ExtensionManager()):
        contributed = manager.host.platform.get_contributions(TASK_GUARDS)
        assert [item.value for item in contributed] == [holds_the_scopes_of]
    assert not hasattr(mcp, "_tasks")


@pytest.mark.asyncio
async def test_an_idempotency_key_is_namespaced_by_principal(kernel, caller):
    async with connected(mcp) as session:
        first = await session.call_as_task("execute_code", {"code": "a()"}, key="idem-1")
        again = await session.call_as_task("execute_code", {"code": "a()"}, key="idem-1")
        caller.is_("mallory", *EVERYTHING)
        other = await session.call_as_task("execute_code", {"code": "a()"}, key="idem-1")
        await asyncio.sleep(0.05)
        kernel.finish()
    assert again == first
    assert other != first
    assert kernel.ran == ["a()", "a()"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_call_the_scopes_refuse_makes_no_task(kernel, caller, shape):
    """Refused before a key is looked up or a task created: a replay under
    the creator's key answers the refusal, not the creator's task."""
    kernel.finish()
    async with connected(mcp, shape) as session:
        await session.ended(
            await session.call_as_task("execute_code", {"code": "a()"}, key=f"idem-{shape}")
        )
        caller.is_("ada", authz.SCOPE_READ)
        refused = await session.call(
            "execute_code",
            {"code": "a()"},
            **({"task": {}} if shape == LEGACY else {}),
            _meta={"io.datalayer/idempotency-key": f"idem-{shape}"},
        )
    assert refused["isError"] is True
    assert "Not allowed to call execute_code" in text_of(refused)
    assert authz.SCOPE_EXECUTE in text_of(refused)
    assert "task" not in refused and "taskId" not in refused
    assert kernel.ran == ["a()"]


@pytest.mark.asyncio
async def test_an_unauthenticated_server_keeps_working(kernel, caller):
    """No identity at all (stdio, --insecure-mcp-noauth): one principal."""
    caller.is_nobody()
    kernel.finish()
    async with connected(mcp) as session:
        task = await session.ended(await session.call_as_task("execute_code", {"code": "a()"}))
    assert "a() printed" in text_of(task["result"])


class _Verifier:
    """`subject|scope scope` is a token; anything else is refused."""

    async def verify_token(self, presented: str) -> AccessToken | None:
        subject, bar, scopes = presented.partition("|")
        if not bar or not subject:
            return None
        return AccessToken(
            token=presented, client_id="tests", scopes=scopes.split(), subject=subject
        )


def test_over_http_the_verified_token_is_who_a_task_belongs_to(monkeypatch):
    """The whole path, with nothing stood in for the caller: the bearer
    token is verified by the server's application, and the principal read
    from it is who the task is answered to. Without the token published for
    the request, every caller is the same one."""

    async def execute(self, *, code, **_):
        return [f"{code} printed"]

    from jupyter_mcp_server import server

    monkeypatch.setattr(server.ExecuteCodeTool, "execute", execute)
    monkeypatch.setattr(mcp, "_token_verifier", _Verifier(), raising=False)
    ada = "ada|" + " ".join(EVERYTHING)
    mallory = "mallory|" + " ".join(EVERYTHING)
    narrowed = f"ada|{authz.SCOPE_READ}"

    with TestClient(mcp.streamable_http_app(), base_url="http://127.0.0.1:8000") as client:
        call = {"name": "execute_code", "arguments": {"code": "s()"}}
        created = client.post("/mcp", **envelope("tools/call", call, bearer=ada)).json()["result"]
        assert created["resultType"] == "task", created
        asked = {"taskId": created["taskId"]}

        for bearer in (mallory, narrowed):
            refused = client.post("/mcp", **envelope("tasks/get", asked, bearer=bearer)).json()
            assert "No such task" in refused["error"]["message"], refused

        for _ in range(200):
            task = client.post("/mcp", **envelope("tasks/get", asked, bearer=ada)).json()["result"]
            if task["status"] == "completed":
                break
        assert "s() printed" in text_of(task["result"])
