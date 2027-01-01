# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""
Unified Notebook and Code Sandbox Management Module

This module provides centralized management for Jupyter notebooks and the code
sandboxes that run their cells, replacing the scattered global variable
approach with a unified architecture.

"Code sandbox" is the generic name for whatever executes code for a notebook: a
Jupyter kernel reached over HTTP/WebSocket in MCP_SERVER mode, a non-Jupyter
sandbox engine contributed by an extension, or — in JUPYTER_SERVER mode — a
plain ``{"id": kernel_id}`` handle to a kernel the local kernel manager owns.
The MCP tools keep speaking of "kernels" to their callers; internally the
generic name is used so the non-Jupyter cases are not mislabelled.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import asyncio
import functools
import hashlib
import logging
import os
import re
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Any, Dict, Optional, TYPE_CHECKING
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests

from jupyter_nbmodel_client import (
    LoroNotebookModel,
    NotebookModel,
    get_notebook_client,
    get_notebook_websocket_url,
)
from loro_sync.client import RoomClient, RoomError, RoomRefused
from loro_sync.protocol import CLOSE_OPEN_ELSEWHERE, KIND_NOTEBOOK, parse_room_path

from .__version__ import __version__
from .config import NOTEBOOKS, NOTEBOOKS_YJS, caller_token, get_config
from .sandbox_client import code_sandbox_gone, forget_code_sandbox_gone

if TYPE_CHECKING:
    from code_sandboxes import CodeSandboxClient

logger = logging.getLogger(__name__)

# Bounds NbModelClient.__aexit__ (the notebook websocket disconnect). The client's own
# teardown already bounds propagating queued changes to REQUEST_TIMEOUT (10s default),
# but a stuck cancellation of its background sender task past that point has no further
# bound of its own, so a hang there was blocking every tool call that opened this
# connection forever with no response ever reaching the MCP client (#160).
DISCONNECT_TIMEOUT = 20

#: Seconds a notebook room is given to sync, when it is opened and when a tool
#: call finds it reconnecting. A room that is open elsewhere is reported at
#: once, without waiting for it.
ROOM_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", 10))

#: Seconds a tool call waits for its writes to reach the room's socket.
FLUSH_TIMEOUT = 5.0

#: How often a room that is not synced yet is looked at for a refusal.
_REFUSAL_POLL = 0.05


class NoNotebookInUse(ValueError):
    """The call is about a notebook, and none it could be about is in use.

    Said in a sentence that names what to do first: with no notebook to
    connect to, what fails otherwise is the address of a document made of
    nothing, in the words of the library that builds it.
    """

    def __init__(self, notebook_name: str | None = None) -> None:
        if notebook_name is None:
            sentence = (
                "No notebook is in use. Call use_notebook with the path of a notebook "
                "first, then call this tool again."
            )
        else:
            sentence = (
                f"Notebook '{notebook_name}' is not connected. Call use_notebook with "
                "that name and the path of the notebook first; list_notebooks shows the "
                "notebooks in use."
            )
        super().__init__(sentence)


class NotebookOpenElsewhere(RuntimeError):
    """The notebook is open in the other collaboration backend.

    One backend holds a notebook at a time. While somebody has it open in the
    other one, its room refuses this server with close code 4009.
    """

    def __init__(self, path: str, reason: str = ""):
        super().__init__(
            f"Notebook {path} is open elsewhere: its Loro room refused this server with "
            f"close code {CLOSE_OPEN_ELSEWHERE}"
            + (f" ({reason})" if reason else "")
            + ". It is open in a Yjs room on its server. Close it there, or serve the "
            f"notebook tools as the {NOTEBOOKS_YJS} toolset "
            f"(--notebook-toolset {NOTEBOOKS_YJS}) if its server runs Yjs."
        )
        self.path = path
        self.code = CLOSE_OPEN_ELSEWHERE
        self.reason = reason


class NotebookRoomRefused(RuntimeError):
    """The notebook's room refused this server for good (no token, a token
    that is not accepted, not a notebook)."""

    def __init__(self, path: str, error: BaseException):
        super().__init__(f"Notebook {path} cannot be opened: {error}")
        self.path = path
        self.code = getattr(error, "code", None)


def _room_address(websocket_url: str) -> tuple[str, str, str | None]:
    """The rooms' base URL, the room id and the token of a notebook room URL
    (``<base>/notebook/<id>?token=<token>``)."""
    kind, room_id, token = parse_room_path(websocket_url)
    if kind != KIND_NOTEBOOK:
        raise ValueError(f"Not a notebook room: a {kind!r} room")
    parts = urlsplit(websocket_url)
    base_path = parts.path.rstrip("/").rsplit("/", 2)[0]
    return urlunsplit((parts.scheme, parts.netloc, base_path, "", "")), room_id, token


#: What a room is opened with: its websocket URL (from the door of its
#: server) and the headers of the handshake.
RoomDoor = Callable[[], Awaitable[tuple[str, Optional[Dict[str, str]]]]]

#: The closings of rooms that were let go from a synchronous call.
_CLOSING: set[Any] = set()


class NotebookRoom(LoroNotebookModel):
    """A notebook held in a Loro room this server stays connected to.

    The room is joined once and kept: a tool call reads the notebook from
    memory and writes it as one update, with no round trip of its own. The
    connection reconnects by itself; one that was refused for good is opened
    again through the door at the next call, into the same document, so what
    observes the notebook keeps observing it.

    Args:
        path: how the notebook is named in errors and logs.
        door: asked for the room's websocket URL and handshake headers, when
            the room is opened and each time it has to be opened again. A
            room made without one is given the door of each call (`ready`):
            nothing of a caller's credential is then kept between two calls
            but the connection itself.
        renew: whether the door is asked again, by the connection itself,
            when the room says the token expired. Needs a door of its own.
        timeout: seconds the room is given to sync.
    """

    def __init__(
        self,
        path: str,
        door: RoomDoor | None = None,
        *,
        renew: bool = False,
        timeout: float | None = None,
    ) -> None:
        super().__init__()
        self.path = path
        self._door = door
        self._renew = renew and door is not None
        self._timeout = ROOM_TIMEOUT if timeout is None else timeout
        self._client: RoomClient | None = None
        self._gate: asyncio.Lock | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        #: How many times the room was opened through its door.
        self.opened = 0

    # -- what the room says of itself

    @property
    def room_id(self) -> str | None:
        """The id of the room: the `document_id` of an execution request."""
        return self._client.room_id if self._client is not None else None

    @property
    def synced(self) -> bool:
        return self._client is not None and self._client.synced

    @property
    def read_only(self) -> bool:
        """Whether the room only lets this server view the notebook."""
        return self._client is not None and self._client.read_only

    @property
    def last_close(self) -> tuple[int, str] | None:
        """The close code and reason the last connection ended with."""
        return self._client.last_close if self._client is not None else None

    def peers(self) -> dict[str, dict[str, Any]]:
        """Who else is in the room, by connection."""
        return self._client.peers() if self._client is not None else {}

    # -- lifecycle

    async def ready(self, door: RoomDoor | None = None) -> NotebookRoom:
        """The notebook, synced. Costs nothing when the room is connected.

        Args:
            door: the door to open the room through, should it have to be
                opened; the room's own by default.

        Raises:
            NotebookOpenElsewhere: the room is open in the other backend.
            NotebookRoomRefused: the room does not admit this server.
            RuntimeError: the room did not sync in time.
        """
        loop = asyncio.get_running_loop()
        if self._gate is None or self.loop is not loop:
            self._gate = asyncio.Lock()
            self.loop = loop
        async with self._gate:
            client = self._client
            if client is not None and client.synced:
                return self
            if client is not None:
                try:
                    await self._until_synced(client, client.wait_synced)
                    return self
                except RoomError as error:
                    # Stopped for good (a token that expired, a server that
                    # restarted without the room): opened again below.
                    logger.info("Room of notebook %s is opened again: %s", self.path, error)
                    self._client = None
                    await client.close()
            door = door or self._door
            if door is None:
                raise RuntimeError(f"Notebook {self.path} has no door to be opened through.")
            await self._open(door)
            return self

    async def _open(self, door: RoomDoor) -> None:
        url, headers = await door()
        base_url, room_id, token = _room_address(url)
        first = [token]

        async def renewed() -> str:
            # Asked once before the first connection: that token is at hand.
            if first:
                return first.pop() or ""
            return _room_address((await door())[0])[2] or ""

        client = RoomClient(
            base_url,
            KIND_NOTEBOOK,
            room_id,
            token=renewed if self._renew and token else token,
            headers=headers,
            doc=self.doc,
            open_timeout=self._timeout,
        )
        client.user.update(
            {
                "name": os.environ.get("USER", "jupyter-mcp-server"),
                "agent": f"jupyter-mcp-server/{__version__}",
            }
        )
        try:
            await self._until_synced(client, functools.partial(client.connect, self._timeout))
        except RoomRefused as error:
            raise NotebookRoomRefused(self.path, error) from error
        except RoomError as error:
            raise RuntimeError(f"Notebook {self.path} failed to load: {error}") from error
        except BaseException:
            await client.close()
            raise
        self._client = client
        self.opened += 1
        client.set_presence(None)

    async def _until_synced(
        self, client: RoomClient, wait: Callable[[], Awaitable[Any]]
    ) -> None:
        """Wait for the room to sync, and stop at once when it says it is
        open elsewhere: a client keeps trying such a room, the caller is told."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        waiting = asyncio.ensure_future(wait())
        try:
            while True:
                done, _ = await asyncio.wait({waiting}, timeout=_REFUSAL_POLL)
                if done:
                    waiting.result()
                    return
                close = client.last_close
                if close is not None and close[0] == CLOSE_OPEN_ELSEWHERE:
                    raise NotebookOpenElsewhere(self.path, close[1])
                if loop.time() >= deadline:
                    raise RuntimeError(
                        f"Notebook {self.path} failed to load: its room did not sync within "
                        f"{self._timeout:g}s"
                        + (f" (last close: {close[0]} {close[1]})" if close else "")
                        + "."
                    )
        except asyncio.TimeoutError as error:
            raise RuntimeError(
                f"Notebook {self.path} failed to load: its room did not sync within "
                f"{self._timeout:g}s."
            ) from error
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

    async def flush(self, timeout: float | None = FLUSH_TIMEOUT) -> None:
        """Wait until what was written is on the socket."""
        client = self._client
        if client is not None and client.synced:
            await client.flush(timeout)

    async def close(self) -> None:
        """Leave the room: what is queued is sent first."""
        client, self._client = self._client, None
        if client is not None:
            await client.close()

    def discard(self) -> None:
        """Leave the room from a synchronous call: closed on its own loop
        when that loop still runs, dropped with it otherwise."""
        client, self._client = self._client, None
        loop = self.loop
        if client is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        closing: Any
        if running is loop:
            closing = loop.create_task(client.close())
        elif loop.is_running():
            # From another thread than the room's.
            closing = asyncio.run_coroutine_threadsafe(client.close(), loop)
        else:
            return
        _CLOSING.add(closing)
        closing.add_done_callback(_CLOSING.discard)

    # -- writing

    def transaction(self) -> AbstractContextManager[Any]:
        """Send what the block writes as one update, or nothing if it raises.

        The block does not await.
        """
        if self._client is None:
            raise RuntimeError(f"Notebook {self.path} is not connected.")
        return self._client.transaction()

    def _require_update(self) -> None:
        if self.read_only:
            raise PermissionError(
                f"Notebook {self.path} is view-only for this server: its room does not "
                "accept edits made with this credential."
            )


def _refusing_view_only(name: str) -> Callable[..., Any]:
    method = getattr(LoroNotebookModel, name)

    @functools.wraps(method)
    def guarded(self: NotebookRoom, *args: Any, **kwargs: Any) -> Any:
        self._require_update()
        return method(self, *args, **kwargs)

    return guarded


# An edit of a view-only room would be dropped by its server without a word:
# it is refused here instead.
for _name in (
    "__setitem__",
    "__delitem__",
    "insert",
    "set_notebook_metadata",
    "set_cell_metadata",
    "set_cell_source",
    "delete_cell",
    "delete_many_cells",
    "execute_cell",
):
    setattr(NotebookRoom, _name, _refusing_view_only(_name))
del _name

#: Spacer's documents API, where the session id and the notebook-scoped token
#: are fetched and the room is served.
_DATALAYER_DOCUMENTS_ENDPOINT = "/api/spacer/v1/documents"


def _datalayer_room_url_with_scoped_token(
    server_url: str,
    user_token: str | None,
    room_id: str,
    headers: dict[str, str] | None,
    timeout: float,
) -> str:
    """The Datalayer room URL, opened with a notebook-scoped token when one is offered.

    The counterpart to ``jupyter_nbmodel_client``'s datalayer helper, but it
    uses the **notebook-scoped document token** Spacer returns beside the
    session id (see Spacer's ``documents/token.py``): the session id is fetched
    with the caller's own token, and the websocket is opened with the scoped
    one, so the token the room ends up holding is a key to this one document and
    no other. Spacer that does not return a scoped token (an older image) leaves
    the caller token in its place, so this degrades to the prior behaviour
    rather than failing.
    """
    base = server_url.rstrip("/")
    request_headers = dict(headers or {})
    if user_token:
        request_headers.setdefault("Authorization", f"Bearer {user_token}")
    response = requests.get(
        f"{base}{_DATALAYER_DOCUMENTS_ENDPOINT}/{room_id}",
        headers=request_headers,
        timeout=timeout,
    )
    response.raise_for_status()
    content = response.json()
    if not content.get("success", False):
        raise ValueError(f"Failed to fetch session_id: {content.get('message', '')}")
    session_id = content.get("sessionId")
    if not session_id:
        raise ValueError(f"Failed to fetch session_id: {content.get('message', '')}")

    # The scoped capability when Spacer issues one, the caller's own token
    # otherwise — never nothing, so a room that requires a token still gets one.
    ws_token = content.get("token") or user_token

    # The websocket lives one segment deeper than the session endpoint:
    # `/documents/{id}` hands out the session, `/documents/ws/{id}` serves the
    # room. Reusing the session path for the socket is a 403 on the upgrade.
    ws_base = re.sub(r"^http", "ws", base, count=1)
    params = {"sessionId": session_id}
    if ws_token:
        params["token"] = ws_token
    return f"{ws_base}{_DATALAYER_DOCUMENTS_ENDPOINT}/ws/{room_id}?{urlencode(params)}"


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _credential_fingerprint(token: str | None) -> str:
    """What an entry remembers of the credential it was bound with.

    A digest rather than the token itself: the entry only has to tell one
    credential from another, and need not hold a key that outlives the request.
    ``""`` stands for "no forwarded credential", the configured one.
    """
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _code_sandbox_reports_alive(code_sandbox: Any) -> bool:
    """Ask the sandbox object itself whether it is alive, unless it is known to be gone."""
    if code_sandbox_gone(code_sandbox) is not None:
        return False
    return hasattr(code_sandbox, "is_alive") and bool(code_sandbox.is_alive())


class NotebookConnection:
    """
    Context manager handing a tool call the shared notebook it works on.

    On Loro (the default) the notebook is a `NotebookRoom` kept by the
    notebook manager: entering finds it connected, leaving waits for what was
    written to be sent and keeps the room. On Yjs a `NbModelClient` is opened
    for the call and closed after it.

    Note: This is only used in MCP_SERVER mode with remote document servers.
    In JUPYTER_SERVER mode (local), the notebook is reached in process.
    """

    def __init__(
        self,
        notebook_info: dict[str, str],
        is_local: bool = False,
        rooms: dict[tuple[str, str, str], NotebookRoom] | None = None,
    ):
        self.notebook_info = notebook_info
        self.is_local = is_local
        #: The rooms kept between calls; without them the room is this
        #: connection's own and is closed with it.
        self._rooms = rooms
        self._notebook: Any = None
        self._room: NotebookRoom | None = None

    async def __aenter__(self) -> NotebookModel:
        """Enter context, establish notebook connection."""
        if self.is_local:
            raise ValueError(
                "NotebookConnection cannot be used in local/JUPYTER_SERVER mode. "
                "Cell operations in local mode should use contents_manager directly to read notebook JSON files."
            )

        config = get_config()
        server_url = self.notebook_info.get("server_url") or config.resolved_document_url()
        # The caller's forwarded credential wins over the token the entry was
        # registered with, which is the configured one (GHSA-g635-4824-3mgr).
        forwarded = caller_token()
        token = (
            forwarded
            or self.notebook_info.get("token")
            or config.configured_document_token()
        )
        path = self.notebook_info.get("path", config.document_id)

        if config.notebook_toolset == NOTEBOOKS:
            return await self._enter_room(server_url, token, path, config, bool(forwarded))

        from jupyter_mcp_server.server_context import ServerContext
        server_context = ServerContext.get_instance()
        auth_headers = server_context.document_auth_headers

        ws_url = self._get_ws_url(server_url, token, path, config, auth_headers)
        websocket_headers = self._websocket_headers()
        self._notebook = get_notebook_client(
            ws_url, backend="yjs", additional_headers=websocket_headers
        )
        await self._notebook.__aenter__()
        # Older nbmodel clients only log a warning when the document never syncs
        # (e.g. it is larger than the websocket message limit), leaving an empty
        # model that reads as a notebook with no cells.
        if not self._notebook.synced:
            await self._notebook.__aexit__(None, None, None)
            self._notebook = None
            raise RuntimeError(
                f"Notebook {path} failed to load: the collaborative document did not sync. "
                "If the notebook is large, raise the WEBSOCKETS_MAX_BODY_SIZE environment "
                "variable (in bytes) for the MCP server."
            )
        return self._notebook

    @staticmethod
    def _websocket_headers() -> dict[str, str] | None:
        """The cookie of a password login, for the websocket handshake.

        Read after the websocket URL was asked for: that request may have
        logged in again on an expired cookie, and the handshake wants the
        fresh one rather than a snapshot taken before.
        """
        from jupyter_mcp_server.server_context import ServerContext

        auth_headers = ServerContext.get_instance().document_auth_headers
        if auth_headers and "Cookie" in auth_headers:
            return {"Cookie": auth_headers["Cookie"]}
        return None

    async def _enter_room(self, server_url, token, path, config, forwarded: bool) -> NotebookRoom:
        """The notebook's Loro room: the one kept for it, opened when there
        is none. Kept per credential, so a room is only ever handed to the
        caller whose authority opened it."""
        key = (server_url, path, _credential_fingerprint(token))
        room = self._rooms.get(key) if self._rooms is not None else None
        if room is not None and room.loop is not None and room.loop is not _running_loop():
            # Its connection lives on a loop that is not this one (a host
            # that restarted its loop): it cannot be awaited from here.
            room.discard()
            room = None

        async def door() -> tuple[str, dict[str, str] | None]:
            from jupyter_mcp_server.server_context import ServerContext

            # The door is an HTTP request: off the loop.
            url = await asyncio.to_thread(
                self._get_ws_url,
                server_url,
                token,
                path,
                config,
                ServerContext.get_instance().document_auth_headers,
            )
            return url, self._websocket_headers()

        if room is None:
            # A forwarded credential is not kept past the request that brought
            # it: such a room has no door of its own, is opened through the
            # door of each call, and never renews its token by itself.
            room = NotebookRoom(
                path,
                None if forwarded else door,
                renew=config.document_provider == "datalayer",
            )
            if self._rooms is not None:
                self._rooms[key] = room

        try:
            await room.ready(door)
        except BaseException:
            if self._rooms is not None and not room.synced and room.opened == 0:
                # Never opened: nothing to keep.
                self._rooms.pop(key, None)
            raise
        self._room = room
        return room

    def _get_ws_url(self, server_url, token, path, config, auth_headers):
        """Fetch the collaboration WebSocket URL, retrying once after a re-login
        if the session cookie has expired (HTTP 401 or 403 on the session PUT).

        On a Datalayer document server the room is opened with a
        notebook-scoped token (see ``_datalayer_room_url_with_scoped_token``):
        the session id is still fetched with the caller's own token, but the
        websocket carries a capability good for this one document, so a leaked
        connection token is a key to it alone.
        """
        from jupyter_mcp_server.server_context import ServerContext

        backend = config.collaboration_backend

        def build(headers):
            # A Loro room on Datalayer is entered with the token its door
            # gives, which is already good for this one notebook.
            if config.document_provider == "datalayer" and config.notebook_toolset == NOTEBOOKS_YJS:
                from jupyter_nbmodel_client.helpers import REQUEST_TIMEOUT

                return _datalayer_room_url_with_scoped_token(
                    server_url=server_url,
                    user_token=token,
                    room_id=path,
                    headers=headers or None,
                    timeout=REQUEST_TIMEOUT,
                )
            return get_notebook_websocket_url(
                server_url=server_url,
                token=token,
                path=path,
                provider=config.document_provider,
                headers=headers or None,
                backend=backend,
            )

        try:
            return build(auth_headers)
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code not in (401, 403):
                raise
            logger.warning(
                "Collaboration session request returned %s — session cookie likely "
                "expired. Re-authenticating and retrying.",
                error.response.status_code,
            )
            ServerContext.get_instance().relogin_document()
            fresh_headers = ServerContext.get_instance().document_auth_headers
            return build(fresh_headers)

    async def __aexit__(
        self, exc_type: type | None, exc_val: BaseException | None, exc_tb: TracebackType | None
    ) -> None:
        """Exit context, clean up connection.

        Bounded by DISCONNECT_TIMEOUT so a stuck disconnect cannot hang the tool call
        that owns this connection forever; any exception being propagated through this
        context manager still surfaces normally either way.
        """
        room, self._room = self._room, None
        if room is not None:
            try:
                # What the call wrote is on the socket before it answers.
                await room.flush()
            except (asyncio.TimeoutError, RoomError) as error:
                logger.warning(
                    "Notebook %s: what was written is not sent yet (%r); the room sends "
                    "it when it is connected again.",
                    room.path,
                    error,
                )
            finally:
                if self._rooms is None:
                    await room.close()
            return
        if self._notebook:
            try:
                await asyncio.wait_for(
                    self._notebook.__aexit__(exc_type, exc_val, exc_tb),
                    timeout=DISCONNECT_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Notebook client disconnect did not finish within %ss; "
                    "continuing without waiting for its cleanup.",
                    DISCONNECT_TIMEOUT,
                )


class NotebookManager:
    """
    Centralized manager for multiple notebooks and their code sandboxes.

    This class replaces the global code sandbox variable approach with a unified
    management system that supports both single and multiple notebook scenarios.

    Note that this state is per *process*, not per caller. A server accepting
    several users therefore shares its managed notebooks between them: one
    user's ``use_notebook`` is visible to another, and ``list_notebooks``
    reports the union rather than each caller's own.

    The credential is already per request — see
    :attr:`~jupyter_mcp_server.identity.Identity.token` — so a shared entry
    still cannot be *read* without the reader's own authority behind it. What
    is shared is the alias and its binding, which leaks the existence and path
    of a notebook rather than its contents. An entry also holds a kernel
    connection opened with the credential of whoever bound it, so that
    connection is only handed to a caller presenting the same credential: see
    :meth:`ensure_bound_to_caller`.

    A deployment serving several users should therefore run **one process per
    user** rather than sharing one. That is the supported pattern, not a
    stopgap: a process is a boundary the operating system already enforces,
    and it covers this state along with every other piece a future change
    might cache. The hosted Datalayer gateway works exactly this way — it
    authenticates and authorizes centrally, then hands each request to that
    user's own server process.
    """

    def __init__(self):
        self._notebooks: dict[str, dict[str, Any]] = {}
        #: The Loro rooms kept between tool calls, one per notebook and
        #: credential: (server URL, path, credential fingerprint).
        self._rooms: dict[tuple[str, str, str], NotebookRoom] = {}
        self._default_notebook_name = "default"
        self._current_notebook: str | None = None  # Currently active notebook

    def __contains__(self, name: str) -> bool:
        """Check if a notebook is managed by this instance."""
        return name in self._notebooks

    def __iter__(self):
        """Iterate over notebook name, info pairs."""
        return iter(self._notebooks.items())

    def add_notebook(
        self,
        name: str,
        code_sandbox: CodeSandboxClient | dict[str, Any],
        server_url: str | None = None,
        token: str | None = None,
        path: str | None = None,
    ) -> None:
        """
        Add a notebook to the manager.

        Args:
            name: Unique identifier for the notebook
            code_sandbox: Sandbox client instance (MCP_SERVER mode) or kernel metadata dict (JUPYTER_SERVER mode)
            server_url: Jupyter server URL (optional, uses config default). Use "local" for JUPYTER_SERVER mode.
            token: Authentication token (optional, uses config default)
            path: Notebook file path (optional, uses config default)
        """
        config = get_config()

        # Determine if this is local (JUPYTER_SERVER) mode or HTTP (MCP_SERVER) mode
        is_local_mode = server_url == "local"
        replaced = self._notebooks.get(name, {}).get("notebook_info")

        self._notebooks[name] = {
            "code_sandbox": code_sandbox,
            "is_local": is_local_mode,
            # The credential the kernel connection was opened with.
            "bound_credential": _credential_fingerprint(caller_token()),
            "notebook_info": {
                "server_url": server_url or config.resolved_document_url(),
                # The configured token, never the resolved one: a caller's
                # credential frozen here outlives the request that brought it.
                "token": token or config.configured_document_token(),
                "path": path or config.document_id,
            },
        }

        if replaced is not None:
            # The name points at another notebook now: the room of the one it
            # pointed at is left, unless another name still uses it.
            self._leave_rooms(replaced.get("server_url"), replaced.get("path"))

        # For backward compatibility: if this is the first notebook or it's "default",
        # set it as the current notebook
        if self._current_notebook is None or name == self._default_notebook_name:
            self._current_notebook = name
        # A bound remote notebook is watched for changes made elsewhere, for
        # as long as it is bound. Best effort: a watcher that cannot start is
        # a subscriber not told, never a `use_notebook` that failed.
        if not is_local_mode:
            try:
                from jupyter_mcp_server.watchers import watchers  # noqa: PLC0415

                watchers.watch(name, self)
            except Exception:  # noqa: BLE001
                logger.debug("Notebook [%s] could not be watched", name, exc_info=True)

    def remove_notebook(self, name: str) -> bool:
        """
        Remove a notebook from the manager.

        Args:
            name: Notebook identifier

        Returns:
            True if removed successfully, False if not found
        """
        if name in self._notebooks:
            from jupyter_mcp_server.reactive import ledger  # noqa: PLC0415

            ledger.forget(name)
            try:
                from jupyter_mcp_server.watchers import watchers  # noqa: PLC0415

                watchers.unwatch(name)
            except Exception:  # noqa: BLE001
                pass
            try:
                notebook_data = self._notebooks[name]
                is_local = notebook_data.get("is_local", False)
                code_sandbox = notebook_data["code_sandbox"]
                sandbox_id = self.get_code_sandbox_id(name)

                # Only stop the sandbox if it's an HTTP sandbox client (MCP_SERVER
                # mode) and no other managed notebook still shares the same kernel.
                # In JUPYTER_SERVER mode it is just metadata; the kernel itself is
                # managed by the local kernel manager.
                shared_with_other = sandbox_id is not None and any(
                    other_name != name and self.get_code_sandbox_id(other_name) == sandbox_id
                    for other_name in self._notebooks
                )
                if (
                    not is_local
                    and not shared_with_other
                    and code_sandbox
                    and hasattr(code_sandbox, "stop")
                ):
                    code_sandbox.stop()
            except Exception:
                # Ignore errors during code sandbox cleanup
                pass
            finally:
                info = self._notebooks[name]["notebook_info"]
                del self._notebooks[name]
                self._leave_rooms(info.get("server_url"), info.get("path"))

                # If we removed the current notebook, update the current pointer
                if self._current_notebook == name:
                    # Set to another notebook if available, prefer "default" for compatibility
                    if self._default_notebook_name in self._notebooks:
                        self._current_notebook = self._default_notebook_name
                    elif self._notebooks:
                        # Set to the first available notebook
                        self._current_notebook = next(iter(self._notebooks.keys()))
                    else:
                        # No notebooks left
                        self._current_notebook = None
            return True
        return False

    def _leave_rooms(self, server_url: str | None, path: str | None) -> None:
        """Leave the rooms of a notebook no entry points at any more."""
        still_used = any(
            data["notebook_info"].get("server_url") == server_url
            and data["notebook_info"].get("path") == path
            for data in self._notebooks.values()
        )
        if still_used:
            return
        for key in [key for key in self._rooms if key[:2] == (server_url, path)]:
            self._rooms.pop(key).discard()

    async def close_rooms(self) -> None:
        """Leave every notebook room: when the server stops.

        A room that fails to close is already left behind (its client is
        dropped before the close is awaited), so the failure is logged and the
        rooms after it are still left: the server is stopping either way.
        """
        rooms, self._rooms = list(self._rooms.values()), {}
        for room in rooms:
            try:
                if room.loop is _running_loop():
                    await room.close()
                else:
                    room.discard()
            except Exception:  # noqa: BLE001 - one room never keeps the others open
                logger.warning("A notebook room did not close cleanly", exc_info=True)

    def ensure_bound_to_caller(self, name: str) -> None:
        """Refuse a notebook's kernel to a caller with another credential.

        An entry's kernel connection authenticates as whoever bound it: the
        configured token, or the forwarded credential of the caller who ran
        ``use_notebook``. Handing it to a caller presenting another credential
        would act for them with that authority (GHSA-g635-4824-3mgr).

        Nothing is checked when no caller is authenticated at all: a background
        task, the server's own startup, or an endpoint deliberately left
        without authentication, where there is a single credential anyway.

        Raises:
            PermissionError: when the caller's credential is not the entry's.
        """
        from .identity import current_identity

        if name not in self._notebooks or current_identity() is None:
            return
        bound = self._notebooks[name].get("bound_credential", "")
        if bound != _credential_fingerprint(caller_token()):
            raise PermissionError(
                f"Notebook '{name}' was connected with another credential. "
                "Connect it yourself with use_notebook under a notebook_name of your own."
            )

    def get_code_sandbox(self, name: str) -> CodeSandboxClient | dict[str, Any] | None:
        """
        Get the code sandbox for a specific notebook.

        Args:
            name: Notebook identifier

        Returns:
            Sandbox client (MCP_SERVER mode) or kernel metadata dict (JUPYTER_SERVER mode), or None if not found

        Raises:
            PermissionError: when it was bound with another caller's credential.
        """
        if name in self._notebooks:
            self.ensure_bound_to_caller(name)
            return self._notebooks[name]["code_sandbox"]
        return None

    def set_code_sandbox(
        self, name: str, code_sandbox: CodeSandboxClient | dict[str, Any] | None
    ) -> bool:
        """
        Update the code sandbox bound to an already-managed notebook without
        resetting its notebook_info or stopping the previous kernel on the server.

        Args:
            name: Notebook identifier
            code_sandbox: New sandbox client (MCP_SERVER mode) or kernel metadata dict (JUPYTER_SERVER mode)

        Returns:
            True if updated, False if notebook is not managed
        """
        if name in self._notebooks:
            self.ensure_bound_to_caller(name)
            self._notebooks[name]["code_sandbox"] = code_sandbox
            return True
        return False

    def get_code_sandbox_id(self, name: str) -> str | None:
        """
        Get the code sandbox ID for a specific notebook.

        The id is a Jupyter kernel id whenever the sandbox is Jupyter-backed,
        which is what the `kernel_id` tool parameters name.

        Args:
            name: Notebook identifier

        Returns:
            Code sandbox ID string or None if not found
        """
        if name in self._notebooks:
            code_sandbox = self._notebooks[name]["code_sandbox"]
            # Handle both sandbox client objects and kernel metadata dicts
            if isinstance(code_sandbox, dict):
                return code_sandbox.get("id")
            elif hasattr(code_sandbox, "id"):
                return code_sandbox.id
        return None

    def get_notebook_path(self, name: str) -> str | None:
        """
        Get the path of a notebook.

        Args:
            name: Notebook identifier

        Returns:
            Notebook path or None if not found
        """
        if name in self._notebooks:
            return self._notebooks[name]["notebook_info"].get("path")
        return None

    def is_local_notebook(self, name: str) -> bool:
        """
        Check if a notebook is using local (JUPYTER_SERVER) mode.

        Args:
            name: Notebook identifier

        Returns:
            True if local mode, False otherwise
        """
        if name in self._notebooks:
            return self._notebooks[name].get("is_local", False)
        return False

    def get_notebook_connection(self, name: str) -> NotebookConnection:
        """
        Get a context manager for notebook connection.

        Args:
            name: Notebook identifier

        Returns:
            NotebookConnection context manager

        Raises:
            ValueError: If notebook doesn't exist
        """
        if name not in self._notebooks:
            raise ValueError(f"Notebook '{name}' does not exist in manager")
        # Not bound to its caller: a connection is opened with the credential
        # of the caller using it, and a kept room is only handed to the
        # credential that opened it (see NotebookConnection).

        return NotebookConnection(self._notebooks[name]["notebook_info"], rooms=self._rooms)

    def restart_notebook(self, name: str) -> bool:
        """
        Restart the code sandbox for a specific notebook.

        Args:
            name: Notebook identifier

        Returns:
            True if restarted successfully, False otherwise
        """
        if name in self._notebooks:
            self.ensure_bound_to_caller(name)
            try:
                code_sandbox = self._notebooks[name]["code_sandbox"]
                restart = getattr(code_sandbox, "restart", None)
                if code_sandbox is not None and callable(restart):
                    restart()
                    # The same client on a sandbox of its own again, when its
                    # provider had ended the one before.
                    forget_code_sandbox_gone(code_sandbox)
                    return True
                return False
            except Exception:
                return False
        return False

    def is_empty(self) -> bool:
        """Check if the manager is empty (no notebooks)."""
        return len(self._notebooks) == 0

    def ensure_code_sandbox_alive(
        self,
        name: str,
        code_sandbox_factory: Callable[[], CodeSandboxClient],
        is_alive_fn: Callable[[Any], bool] | None = None,
    ) -> CodeSandboxClient:
        """
        Ensure a code sandbox is alive, create if necessary.

        Args:
            name: Notebook identifier
            code_sandbox_factory: Function to create a new code sandbox
            is_alive_fn: Liveness test for the tracked sandbox. Defaults to the
                sandbox's own `is_alive()`, which reports whether this process
                started it and not whether it still exists where it runs.

        Returns:
            The alive code sandbox instance
        """
        code_sandbox = self.get_code_sandbox(name)
        if is_alive_fn is None:
            is_alive_fn = _code_sandbox_reports_alive
        if code_sandbox is None or not is_alive_fn(code_sandbox):
            new_code_sandbox = code_sandbox_factory()
            if name in self._notebooks:
                # Swap only the sandbox: a restart replaces the sandbox, never the
                # notebook the entry points at. Re-adding via add_notebook without
                # the original server_url/token/path would reset notebook_info to
                # the config defaults (see add_notebook) and silently rebind this
                # notebook to the default document.
                self._notebooks[name]["code_sandbox"] = new_code_sandbox
            else:
                self.add_notebook(name, new_code_sandbox)
            return new_code_sandbox
        return code_sandbox

    def set_current_notebook(self, name: str) -> bool:
        """
        Set the currently active notebook.

        Args:
            name: Notebook identifier

        Returns:
            True if set successfully, False if notebook doesn't exist
        """
        if name in self._notebooks:
            self._current_notebook = name
            return True
        return False

    def get_current_notebook(self) -> str | None:
        """
        Get the name of the currently active notebook.

        Returns:
            Current notebook name or None if no active notebook
        """
        return self._current_notebook

    def name_in_use(self, notebook_name: str | None = None) -> str:
        """The name of the notebook a call is about, which is in use.

        The one named, or the current one when none is named. Read from what
        this manager holds: nothing is asked of a server.

        Raises:
            NoNotebookInUse: The notebook named is not in use, or none is.
        """
        if notebook_name is not None:
            if notebook_name not in self._notebooks:
                raise NoNotebookInUse(notebook_name)
            return notebook_name
        current = self._current_notebook or self._default_notebook_name
        if current not in self._notebooks:
            raise NoNotebookInUse()
        return current

    def get_current_connection(self) -> NotebookConnection:
        """
        Get the connection for the currently active notebook.
        For backward compatibility, defaults to "default" if no current notebook is set.

        Returns:
            NotebookConnection context manager for the current notebook

        Raises:
            NoNotebookInUse: If no notebook is in use and none is configured
        """
        current = self._current_notebook or self._default_notebook_name

        # For backward compatibility: if the requested notebook doesn't exist but we're
        # asking for default, create a connection using the default config
        if current not in self._notebooks and current == self._default_notebook_name:
            # Return a connection using default configuration
            config = get_config()
            if not config.document_id:
                # No notebook was used and none is configured: there is no
                # document to connect to, and a room address made of nothing
                # fails far from here, in words that say nothing of it.
                raise NoNotebookInUse()
            return NotebookConnection(
                {
                    "server_url": config.resolved_document_url(),
                    "token": config.resolved_document_token(),
                    "path": config.document_id,
                },
                rooms=self._rooms,
            )

        return self.get_notebook_connection(current)

    def get_current_notebook_path(self) -> str | None:
        """
        Get the file path of the currently active notebook.

        Returns:
            Notebook file path or None if no active notebook
        """
        current = self._current_notebook or self._default_notebook_name
        if current in self._notebooks:
            return self._notebooks[current]["notebook_info"].get("path")
        return None

    def list_all_notebooks(self, kernel_manager: Any | None = None) -> dict[str, dict[str, Any]]:
        """
        Get information about all managed notebooks.

        Args:
            kernel_manager: Jupyter server's kernel manager (JUPYTER_SERVER mode only).
                In that mode the code sandbox is a plain dict ({"id": kernel_id}),
                not a client, so liveness has to be checked against the real kernel
                manager instead of via `is_alive()`.

        Returns:
            Dictionary with notebook names as keys and their info as values.
            `kernel_status` keeps its name because `list_notebooks` reports it
            to callers under the `Kernel_Status` column.
        """
        result = {}
        for name, notebook_data in self._notebooks.items():
            code_sandbox = notebook_data["code_sandbox"]
            notebook_info = notebook_data["notebook_info"]

            kernel_status = "unknown"
            if code_sandbox:
                try:
                    if hasattr(code_sandbox, "is_alive"):
                        kernel_status = (
                            "alive" if _code_sandbox_reports_alive(code_sandbox) else "dead"
                        )
                    elif isinstance(code_sandbox, dict) and kernel_manager is not None:
                        kernel_id = code_sandbox.get("id")
                        kernel_status = (
                            "alive" if kernel_id and kernel_id in kernel_manager else "dead"
                        )
                except Exception:
                    kernel_status = "error"
            else:
                kernel_status = "not_initialized"

            result[name] = {
                "path": notebook_info.get("path", ""),
                "kernel_status": kernel_status,
                "is_current": name == self._current_notebook,
            }

        return result
