# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Download a file's contents from the Jupyter server tool."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from jupyter_core.utils import ensure_async
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.tools._base import BaseTool, ServerMode

#: Default largest file `download_file` returns, in bytes.
DEFAULT_MAX_DOWNLOAD_BYTES = 256 * 1024
#: Hard ceiling for `max_bytes`, so one call cannot pull an arbitrarily large file into the context.
MAX_DOWNLOAD_BYTES = 10_000_000


def _field(model: Any, name: str) -> Any:
    """Read a field from a contents model, whether it is a dict or an object."""
    if isinstance(model, dict):
        return model.get(name)
    return getattr(model, name, None)


def _check_size(path: str, size: Any, max_bytes: int) -> None:
    """Refuse a file whose known size is over `max_bytes`."""
    if isinstance(size, int) and size > max_bytes:
        raise ValueError(
            f"'{path}' is {size} bytes, larger than max_bytes={max_bytes}. "
            f"Raise max_bytes (up to {MAX_DOWNLOAD_BYTES}) to download it."
        )


def _contents_getter(
    mode: ServerMode,
    path: str,
    sandbox_server_client: JupyterServerClient | None,
    contents_manager: Any | None,
) -> Callable[..., Awaitable[Any]]:
    """Return an async `get(**options)` for `path` that works in either server mode."""
    if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:

        async def get_local(**options: Any) -> Any:
            return await ensure_async(contents_manager.get(path, **options))

        return get_local
    if mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:

        async def get_remote(**options: Any) -> Any:
            # A blocking HTTP call: off the event loop, so a large file does not stall it.
            return await asyncio.to_thread(sandbox_server_client.contents.get, path, **options)

        return get_remote
    raise ValueError(f"Invalid mode or missing required clients: mode={mode}")


class DownloadFileTool(BaseTool):
    """Return a file's contents from the Jupyter server's file system."""

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        notebook_manager: Any | None = None,
        # Tool-specific parameters
        path: str = "",
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        **kwargs,
    ) -> str:
        """Return the contents of the file at `path`.

        Text files (notebooks included, as their raw JSON) are returned as text.
        Other files are returned base64-encoded. A file larger than `max_bytes`
        is refused before its content is fetched.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            sandbox_server_client: JupyterServerClient for MCP_SERVER mode
            contents_manager: Direct API access for JUPYTER_SERVER mode
            path: Path of the file, relative to the Jupyter server root
            max_bytes: Largest file size to return, in bytes
            **kwargs: Additional parameters

        Returns:
            A header line giving the path, the format (`text` or `base64`) and the
            size in bytes, a blank line, then the content.

        Raises:
            ValueError: If the path is empty or a directory, the file is too large,
                or the mode is invalid.
        """
        path = path.strip("/")
        if not path:
            raise ValueError("path is required: give the path of a file, not the server root")
        if max_bytes < 1 or max_bytes > MAX_DOWNLOAD_BYTES:
            raise ValueError(
                f"max_bytes must be between 1 and {MAX_DOWNLOAD_BYTES}, got {max_bytes}"
            )
        get = _contents_getter(mode, path, sandbox_server_client, contents_manager)

        # Check the type and size first, without the content, so an oversized file
        # is refused before it is read.
        info = await get(content=False)
        if _field(info, "type") == "directory":
            raise ValueError(f"'{path}' is a directory; use list_files to see its contents")
        _check_size(path, _field(info, "size"), max_bytes)

        # type="file" returns notebooks as their raw JSON text instead of a parsed model;
        # the server picks `text` or `base64` from the file's content.
        model = await get(content=True, type="file")
        content = _field(model, "content")
        if content is None:
            raise ValueError(f"'{path}' returned no content")
        fmt = _field(model, "format") or "text"
        size = _field(model, "size")
        if not isinstance(size, int):
            size = len(content.encode()) if fmt == "text" else len(content) * 3 // 4
        # Some contents managers report no size up front, so check again once it is known.
        _check_size(path, size, max_bytes)

        return f"path: {path} | format: {fmt} | size: {size} bytes\n\n{content}"
