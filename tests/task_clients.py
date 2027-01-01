# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""What the task tests share: a client of either protocol revision that
declares what it is told to, and a caller the server sees."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

from mcp import types
from mcp.client import Client
from mcp.client.extension import ClientExtension, NotificationBinding, advertise
from mcp.server.auth.provider import AccessToken
from mcp.types.version import LATEST_MODERN_VERSION, MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict, TypeAdapter
from reactor_mcp_server import oauth
from reactor_mcp_server.extensions.tasks import TASKS_EXTENSION

from jupyter_mcp_server import identity, server
from jupyter_mcp_server.auth import JupyterAnonymousAuth
from jupyter_mcp_server.identity import identity_from_access_token

#: The two shapes of the Tasks extension: revision 2026-07-28, where the
#: client declares the extension, and specification 2025-11-25, where it
#: sends a `task` object.
MODERN = LATEST_MODERN_VERSION
LEGACY = "legacy"
SHAPES = [MODERN, LEGACY]

_ANY = TypeAdapter(dict[str, Any])


class _Request(types.Request[dict[str, Any], str]):
    pass


class Caller:
    """Who the server sees calling: set, then every request is theirs.

    Both halves of a caller are set from one token, as a request's are: the
    verified token the Tasks extension reads a principal from, and the
    identity this server checks delegated scopes against.
    """

    def __init__(self, monkeypatch: Any) -> None:
        self.token: AccessToken | None = None
        monkeypatch.setattr(oauth, "get_access_token", lambda: self.token)
        # Read by the server for a call, and by its guard of tasks for a task.
        for module in (server, identity):
            monkeypatch.setattr(
                module,
                "current_identity",
                lambda: identity_from_access_token(self.token) if self.token else None,
            )

    def is_(self, subject: str, *scopes: str, client: str = "tests") -> None:
        self.token = AccessToken(
            token=subject, client_id=client, scopes=list(scopes), subject=subject
        )

    def is_nobody(self) -> None:
        self.token = None


#: What a client that follows tasks is sent: the acknowledgement of its
#: `subscriptions/listen`, a task in the extension's shape, and a task's
#: status in specification 2025-11-25.
ACKNOWLEDGED = "notifications/subscriptions/acknowledged"
TOLD = "notifications/tasks"
STATUS = "notifications/tasks/status"


class _Anything(BaseModel):
    model_config = ConfigDict(extra="allow")


class Hears(ClientExtension):
    """A client that declares the Tasks extension and keeps what the server
    tells it about tasks, in the order it came."""

    identifier = TASKS_EXTENSION

    def __init__(self) -> None:
        self.heard: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    def notifications(self) -> list[NotificationBinding[Any]]:
        return [
            NotificationBinding(
                method=method, params_type=_Anything, handler=partial(self._take, method)
            )
            for method in (TOLD, STATUS)
        ]

    async def _take(self, method: str, params: BaseModel) -> None:
        self.heard.put_nowait((method, params.model_dump(by_alias=True)))

    async def message_handler(self, message: Any) -> None:
        """The acknowledgement is the core protocol's, not the extension's."""
        if getattr(message, "method", "") == ACKNOWLEDGED:
            self.heard.put_nowait(
                (message.method, message.params.model_dump(by_alias=True, exclude_none=True))
            )

    async def next(self, method: str, within: float = 5) -> dict[str, Any]:
        """The next notification, which is a `method`: waited for, never
        slept for.

        Args:
            within: Seconds it may take to come. A stand-in answers at once;
                a real kernel may have to be started first.
        """
        heard, params = await asyncio.wait_for(self.heard.get(), within)
        assert heard == method, (heard, params)
        return params

    async def the_end_of(self, task_id: str, method: str, within: float = 5) -> dict[str, Any]:
        """The notification that says `task_id` ended, each one waited for
        `within` seconds."""
        while True:
            told = await self.next(method, within)
            if told["taskId"] == task_id and told["status"] in TERMINAL:
                return told


TERMINAL = ("completed", "failed", "cancelled")


@asynccontextmanager
async def connected(
    served: Any,
    shape: str = MODERN,
    *,
    declares: bool = True,
    hears: Hears | None = None,
    auth: Any = None,
):
    """A client of `served` (a server, or the URL of one) speaking `shape`,
    declaring the Tasks extension unless told not to, and keeping in `hears`
    what it is told about tasks."""
    extensions: list[Any] | None = [advertise(TASKS_EXTENSION)] if declares else None
    if hears is not None:
        extensions = [hears]
    async with Client(
        served,
        mode=shape,
        extensions=extensions,
        cache=None,
        message_handler=hears.message_handler if hears else None,
        auth=auth,
    ) as client:
        yield Session(client, shape)


class Session:
    def __init__(self, client: Client, shape: str) -> None:
        self.client = client
        self.shape = shape

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """One request, its result as the wire carried it."""
        if self.client.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            # Below the SDK client's own reading of a result: its 2025-11-25
            # schema has no task, and it refuses the answer a task is.
            return await self.client.session._dispatcher.send_raw_request(
                method, params or {}, {}
            )
        return await self.client.session.send_request(
            _Request(method=method, params=params or {}), _ANY
        )

    def listen(self, *task_ids: str) -> asyncio.Task[dict[str, Any]]:
        """A `subscriptions/listen` stream that follows tasks: a request that
        stays open until every one of them ended, then answers."""
        return asyncio.ensure_future(
            self.request("subscriptions/listen", {"notifications": {"taskIds": list(task_ids)}})
        )

    async def call(
        self, name: str, arguments: dict[str, Any] | None = None, **more: Any
    ) -> dict[str, Any]:
        params = {"name": name, "arguments": arguments or {}, **more}
        return await self.request("tools/call", params)

    async def call_as_task(
        self, name: str, arguments: dict[str, Any] | None = None, key: str = ""
    ) -> str:
        """Call a tool the way this shape asks for a task; answers its id."""
        more: dict[str, Any] = {"task": {}} if self.shape == LEGACY else {}
        if key:
            more["_meta"] = {"io.datalayer/idempotency-key": key}
        created = await self.call(name, arguments, **more)
        if self.shape == LEGACY:
            return created["task"]["taskId"]
        assert created["resultType"] == "task", created
        return created["taskId"]

    async def get(self, task_id: str) -> dict[str, Any]:
        return await self.request("tasks/get", {"taskId": task_id})

    async def ended(self, task_id: str) -> dict[str, Any]:
        """The task once it is terminal, and what it answered.

        `tasks/result` waits for the end in 2025-11-25; the extension's
        `tasks/get` carries the result, and is asked until it does.
        """
        if self.shape == LEGACY:
            result = await self.request("tasks/result", {"taskId": task_id})
            return {**(await self.get(task_id)), "result": result}
        while True:
            task = await self.get(task_id)
            if task["status"] in TERMINAL:
                return task
            await asyncio.sleep(0.01)


def text_of(result: dict[str, Any]) -> str:
    return "".join(item.get("text", "") for item in result.get("content", ()))


class Kernel:
    """What `execute_code` runs on in these tests: code that goes on until
    it is let go, or interrupted.

    `interrupt` is called from a thread, as the tools call a kernel's, and
    answers what a kernel's does: nothing when it stopped the code, ``False``
    when it could not.
    """

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.interrupts = 0
        self.takes_interrupts = True
        self._loop = asyncio.get_running_loop()
        self._done = asyncio.Event()

    def finish(self) -> None:
        self._done.set()

    def interrupt(self) -> Any:
        self.interrupts += 1
        if not self.takes_interrupts:
            return False
        self._loop.call_soon_threadsafe(self._done.set)
        return None

    async def execute(self, code: str) -> list[str]:
        from jupyter_mcp_server.utils import interrupt_when_cancelled

        self.ran.append(code)
        interrupt_when_cancelled(self)
        await self._done.wait()
        if self.interrupts:
            return [f"{code} printed", "KeyboardInterrupt"]
        return [f"{code} printed"]


def run_code_on(monkeypatch: Any, kernel: Kernel) -> None:
    """Make the `execute_code` tool of the module server run on `kernel`."""

    async def execute(self: Any, *, code: str, **_: Any) -> list[str]:
        return await kernel.execute(code)

    monkeypatch.setattr(server.ExecuteCodeTool, "execute", execute)

    # The server's first call asks the Jupyter server for its cookie, and none
    # runs here. Windows takes two seconds for each address of `localhost` to
    # say so, longer than these tests wait for an answer.
    def unreachable(self: Any) -> None:
        raise RuntimeError("no Jupyter server runs in this test")

    monkeypatch.setattr(JupyterAnonymousAuth, "login", unreachable)


def envelope(
    method: str, params: dict[str, Any] | None = None, *, bearer: str = ""
) -> dict[str, Any]:
    """The keywords of one 2026-07-28 request posted to `/mcp`, declaring
    the Tasks extension: its own envelope, no session."""
    params = dict(params or {})
    params["_meta"] = {
        **params.get("_meta", {}),
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}},
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
    }
    if isinstance(params.get("name"), str):
        headers["Mcp-Name"] = params["name"]
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    return {
        "json": {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        "headers": headers,
    }
