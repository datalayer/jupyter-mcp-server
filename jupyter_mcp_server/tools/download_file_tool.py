# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Download a file's contents from the Jupyter server tool."""

import asyncio
import base64
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from jupyter_core.utils import ensure_async
from jupyter_server_client import JupyterServerClient
from mcp.types import BlobResourceContents, EmbeddedResource, ResourceLink

from jupyter_mcp_server.tools._base import BaseTool, ServerMode

#: Default largest file `download_file` returns, in bytes.
DEFAULT_MAX_DOWNLOAD_BYTES = 256 * 1024
#: Hard ceiling for `max_bytes`, so one call cannot pull an arbitrarily large file into the context,
#: and for a read of the file resource.
MAX_DOWNLOAD_BYTES = 10_000_000
#: The file resource a non-text file is embedded as or linked to.
FILE_RESOURCE = "jupyter-file://{+path}"
#: MIME types outside `text/*` whose content is text a model reads.
_TEXT_LIKE_MIME_TYPES = {
    "application/json",
    "application/x-ipynb+json",
    "application/javascript",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
    "application/x-sh",
    "image/svg+xml",
}

Getter = Callable[..., Awaitable[Any]]


def file_uri(path: str) -> str:
    """The `jupyter-file://` URI of a path relative to the server root.

    Percent-encoded, slashes kept: `{+path}` leaves reserved characters as they
    are, so `plots/a#1.png` would lose everything after `#`, and a `?` or `%`
    would be read as another path. The SDK decodes the variable once when it
    matches the template, which gives the path back.
    """
    return FILE_RESOURCE.replace("{+path}", quote(path.strip("/"), safe="/"))


def _field(model: Any, name: str) -> Any:
    """Read a field from a contents model, whether it is a dict or an object."""
    if isinstance(model, dict):
        return model.get(name)
    return getattr(model, name, None)


class FileTooLargeError(ValueError):
    """The file is larger than the limit it was read under."""


def _too_large(path: str, size: int, max_bytes: int) -> FileTooLargeError:
    return FileTooLargeError(
        f"'{path}' is {size} bytes, larger than max_bytes={max_bytes}. "
        f"Raise max_bytes (up to {MAX_DOWNLOAD_BYTES}) to download it."
    )


def _is_binary_type(mime_type: str | None) -> bool:
    """Whether a MIME type names content a model does not read as text.

    An unknown type is not called binary: the server decides from the bytes
    once they are fetched, and until then the file is treated like text.
    """
    if not mime_type:
        return False
    return not (mime_type.startswith("text/") or mime_type in _TEXT_LIKE_MIME_TYPES)


def _mime_type(path: str, model: Any) -> str:
    return _field(model, "mimetype") or mimetypes.guess_type(path)[0] or "application/octet-stream"


def contents_getter(
    mode: ServerMode,
    path: str,
    sandbox_server_client: JupyterServerClient | None,
    contents_manager: Any | None,
) -> Getter:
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


@dataclass
class FileInfo:
    """What the contents API says about a file before its content is read."""

    size: int | None
    mime_type: str | None


@dataclass
class FileContent:
    """A file's content as the contents API returned it."""

    format: str  # "text" or "base64"
    content: str
    size: int
    mime_type: str


async def stat_file(get: Getter, path: str) -> FileInfo:
    """Type, size and MIME type, without reading the content."""
    info = await get(content=False)
    if _field(info, "type") == "directory":
        raise ValueError(f"'{path}' is a directory; use list_files to see its contents")
    size = _field(info, "size")
    return FileInfo(size if isinstance(size, int) else None, _field(info, "mimetype"))


async def fetch_file(get: Getter, path: str, max_bytes: int) -> FileContent:
    """Read a file's content, refusing it if it is larger than `max_bytes`.

    `type="file"` returns a notebook as its raw JSON text instead of a parsed
    model; the server picks `text` or `base64` from the file's content.
    """
    model = await get(content=True, type="file")
    content = _field(model, "content")
    if content is None:
        raise ValueError(f"'{path}' returned no content")
    fmt = _field(model, "format") or "text"
    size = _field(model, "size")
    if not isinstance(size, int):
        size = len(content.encode()) if fmt == "text" else len(content) * 3 // 4
    # Some contents managers report no size up front, so check again once it is known.
    if size > max_bytes:
        raise _too_large(path, size, max_bytes)
    return FileContent(fmt, content, size, _mime_type(path, model))


def _link(path: str, size: int, mime_type: str) -> list[Any]:
    header = f"path: {path} | format: link | mime: {mime_type} | size: {size} bytes"
    note = "The file is too large to embed; read the linked resource to get its bytes."
    return [
        f"{header}\n\n{note}",
        ResourceLink(
            type="resource_link",
            uri=file_uri(path),
            name=path.rsplit("/", 1)[-1],
            mime_type=mime_type,
            size=size,
        ),
    ]


def _blob(path: str, file: FileContent) -> list[Any]:
    header = f"path: {path} | format: blob | mime: {file.mime_type} | size: {file.size} bytes"
    return [
        header,
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=file_uri(path), mime_type=file.mime_type, blob=file.content
            ),
        ),
    ]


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
    ) -> str | list[Any]:
        """Return the contents of the file at `path`.

        Text files (notebooks included, as their raw JSON) are returned as text,
        for the model to read. A non-text file is returned as an embedded blob
        resource with its MIME type, so a client can save it without passing
        base64 to the model. A non-text file larger than `max_bytes` (up to
        `MAX_DOWNLOAD_BYTES`) is returned as a link to the `jupyter-file://`
        resource instead, and the client fetches it on its own.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            sandbox_server_client: JupyterServerClient for MCP_SERVER mode
            contents_manager: Direct API access for JUPYTER_SERVER mode
            path: Path of the file, relative to the Jupyter server root
            max_bytes: Largest file to return inline, in bytes
            **kwargs: Additional parameters

        Returns:
            For text, a header line (path, format, size), a blank line, then the
            content. For a non-text file, the header line followed by a blob
            resource or a resource link.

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
        get = contents_getter(mode, path, sandbox_server_client, contents_manager)

        # Check the size first, without the content, so an oversized file is
        # linked or refused before it is read.
        info = await stat_file(get, path)
        if info.size is not None and info.size > max_bytes:
            if _is_binary_type(info.mime_type) and info.size <= MAX_DOWNLOAD_BYTES:
                return _link(path, info.size, info.mime_type or "application/octet-stream")
            raise _too_large(path, info.size, max_bytes)

        try:
            file = await fetch_file(get, path, max_bytes)
        except FileTooLargeError:
            # The size was unknown up front. A non-text file over the limit is
            # still linked rather than refused, if the resource can serve it.
            if info.size is None and _is_binary_type(info.mime_type):
                file = await fetch_file(get, path, MAX_DOWNLOAD_BYTES)
                return _link(path, file.size, file.mime_type)
            raise

        if file.format == "text":
            return f"path: {path} | format: text | size: {file.size} bytes\n\n{file.content}"
        return _blob(path, file)


async def read_file_resource(
    mode: ServerMode,
    path: str,
    sandbox_server_client: JupyterServerClient | None,
    contents_manager: Any | None,
) -> str | bytes:
    """The bytes behind a `jupyter-file://` URI: text as text, anything else as bytes.

    Capped at `MAX_DOWNLOAD_BYTES`, the same ceiling as the tool, because some
    clients put a resource's content into the prompt.
    """
    path = path.strip("/")
    if not path:
        raise ValueError("A jupyter-file:// URI needs a file path")
    get = contents_getter(mode, path, sandbox_server_client, contents_manager)
    info = await stat_file(get, path)
    if info.size is not None and info.size > MAX_DOWNLOAD_BYTES:
        raise _too_large(path, info.size, MAX_DOWNLOAD_BYTES)
    file = await fetch_file(get, path, MAX_DOWNLOAD_BYTES)
    if file.format == "text":
        return file.content
    return base64.b64decode(file.content)
