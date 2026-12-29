# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""A task belongs to the principal that created it (GHSA-gv2m-429j-j3v5).

`tasks/list`, `tasks/get`, `tasks/result` and `tasks/cancel` answer a task
only to the user *and* client that created it, still holding the scopes its
tool needed. Anyone else is told "no such task", exactly as for an id that
never existed. Idempotency keys are namespaced by principal, and the tool's
scope requirement is checked before a key is looked up or a task created.
"""

from __future__ import annotations

import asyncio

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, CreateTaskResult, TaskMetadata

from jupyter_mcp_server.identity import Identity, reset_current_identity, set_current_identity
from jupyter_mcp_server.jupyter_extension import authz
from jupyter_mcp_server.tasks import (
    IDEMPOTENCY_KEY_META,
    MemoryTaskStore,
    TasksExtension,
    use_task_store,
)

ALICE = Identity(
    username="alice",
    client_id="agent-a",
    scopes=(authz.SCOPE_READ, authz.SCOPE_WRITE, authz.SCOPE_EXECUTE),
)
#: Another user.
BOB = Identity(username="bob", client_id="agent-b", scopes=(authz.SCOPE_EXECUTE,))
#: Alice's own agent with a narrower token: same user, same client, fewer scopes.
ALICE_NARROWED = Identity(username="alice", client_id="agent-a", scopes=(authz.SCOPE_EXECUTE,))
#: Alice through another client: another principal.
ALICE_OTHER_CLIENT = Identity(username="alice", client_id="agent-z", scopes=ALICE.scopes)


@pytest.fixture
def store() -> MemoryTaskStore:
    replacement = MemoryTaskStore()
    use_task_store(replacement)
    yield replacement
    use_task_store(None)


@pytest.fixture
def extension(store: MemoryTaskStore) -> TasksExtension:
    return TasksExtension(store)


class _Params:
    def __init__(self, task_id: str = "", cursor=None) -> None:
        self.task_id = task_id
        self.cursor = cursor


def _call(name: str, key: str = "") -> CallToolRequestParams:
    meta = {IDEMPOTENCY_KEY_META: key} if key else None
    return CallToolRequestParams(
        name=name, arguments={}, task=TaskMetadata(), **({"_meta": meta} if meta else {})
    )


async def _as(identity, coroutine_factory):
    token = set_current_identity(identity)
    try:
        return await coroutine_factory()
    finally:
        reset_current_identity(token)


async def _settle() -> None:
    for _ in range(200):
        await asyncio.sleep(0)


async def _create(extension, identity, name="list_files", key="", work=None):
    async def call_next(ctx):
        if work is not None:
            return await work()
        return {"content": "alice-secret-canary.ipynb"}

    answer = await _as(
        identity, lambda: extension.intercept_tool_call(_call(name, key), object(), call_next)
    )
    await _settle()
    return answer


@pytest.mark.asyncio
async def test_the_creator_reads_its_own_task(extension):
    answer = await _create(extension, ALICE)
    assert isinstance(answer, CreateTaskResult)
    task_id = answer.task.task_id
    result = await _as(ALICE, lambda: extension._handle_result(None, _Params(task_id)))
    assert result == {"content": "alice-secret-canary.ipynb"}
    listed = await _as(ALICE, lambda: extension._handle_list(None, _Params()))
    assert [task.task_id for task in listed.tasks] == [task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intruder", [BOB, ALICE_NARROWED, ALICE_OTHER_CLIENT, None],
    ids=["another-user", "narrowed-token", "another-client", "unauthenticated"],
)
async def test_another_principal_sees_no_such_task(extension, intruder):
    task_id = (await _create(extension, ALICE)).task.task_id
    for handler in (extension._handle_get, extension._handle_result, extension._handle_cancel):
        with pytest.raises(MCPError, match=f"No such task: {task_id}"):
            await _as(intruder, lambda handler=handler: handler(None, _Params(task_id)))
    listed = await _as(intruder, lambda: extension._handle_list(None, _Params()))
    assert listed.tasks == []


@pytest.mark.asyncio
async def test_another_principal_cannot_cancel_a_running_task(extension, store):
    release = asyncio.Event()
    interrupted = []

    async def work():
        from jupyter_mcp_server.tasks import register_interrupt

        await register_interrupt(lambda: interrupted.append(1))
        await release.wait()
        return {"content": "done"}

    task_id = (await _create(extension, ALICE, name="execute_code", work=work)).task.task_id
    with pytest.raises(MCPError, match="No such task"):
        await _as(BOB, lambda: extension._handle_cancel(None, _Params(task_id)))
    assert interrupted == []
    assert (await store.get(task_id)).status == "working"

    # Its creator still can.
    cancelled = await _as(ALICE, lambda: extension._handle_cancel(None, _Params(task_id)))
    assert cancelled.status == "cancelled"
    assert interrupted == [1]
    release.set()


@pytest.mark.asyncio
async def test_an_idempotency_key_is_namespaced_by_principal(extension):
    first = await _create(extension, ALICE, name="execute_code", key="idem-1")
    again = await _create(extension, ALICE, name="execute_code", key="idem-1")
    assert again.task.task_id == first.task.task_id

    other = await _create(extension, BOB, name="execute_code", key="idem-1")
    assert isinstance(other, CreateTaskResult)
    assert other.task.task_id != first.task.task_id


@pytest.mark.asyncio
async def test_a_key_replay_is_scope_checked_before_the_lookup(extension, store):
    """The replay answers without reaching `call_tool`, so the tool's scope
    check has to happen before the key is looked up."""
    await _create(extension, ALICE, name="list_files", key="idem-2")
    refused = await _create(extension, ALICE_NARROWED, name="list_files", key="idem-2")
    assert isinstance(refused, CallToolResult)
    assert refused.is_error
    assert "Not allowed to call list_files" in refused.content[0].text
    assert "notebooks:read" in refused.content[0].text
    assert len(await store.list(owner=ALICE.principal())) == 1


@pytest.mark.asyncio
async def test_a_task_is_not_created_for_a_call_the_scopes_refuse(extension, store):
    ran = []

    async def work():
        ran.append(1)
        return {}

    refused = await _create(extension, BOB, name="read_notebook", work=work)
    assert isinstance(refused, CallToolResult) and refused.is_error
    assert ran == []
    assert await store.list(owner=BOB.principal()) == []


@pytest.mark.asyncio
async def test_the_record_keeps_its_owner_and_scopes(extension, store):
    task_id = (await _create(extension, ALICE, name="read_cell")).task.task_id
    record = await store.get(task_id)
    assert record.owner == ALICE.principal()
    assert record.scopes == authz.TOOL_REQUIREMENTS["read_cell"].scopes


@pytest.mark.asyncio
async def test_an_unauthenticated_server_keeps_working(extension):
    """No identity at all (stdio, --insecure-mcp-noauth): one principal."""
    task_id = (await _create(extension, None)).task.task_id
    result = await _as(None, lambda: extension._handle_result(None, _Params(task_id)))
    assert result == {"content": "alice-secret-canary.ipynb"}
