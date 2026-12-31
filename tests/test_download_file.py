# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""download_file returns a file's contents, in both server modes, within a size limit."""

import base64
import json
from types import SimpleNamespace

import pytest
from mcp.types import EmbeddedResource, ResourceLink

from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.download_file_tool import (
    MAX_DOWNLOAD_BYTES,
    DownloadFileTool,
    read_file_resource,
)

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
NOTEBOOK = json.dumps({"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5})

FILES = {
    "notes.txt": {"format": "text", "content": "hello\nworld\n"},
    "plots/fig.png": {"format": "base64", "content": base64.b64encode(PNG).decode()},
    "analysis.ipynb": {"format": "text", "content": NOTEBOOK},
    # No MIME type the server can name: only the bytes say it is binary.
    "blob.dat": {"format": "base64", "content": base64.b64encode(PNG).decode()},
}
MIME_TYPES = {"notes.txt": "text/plain", "plots/fig.png": "image/png", "analysis.ipynb": None}


# The fakes keep the real APIs' parameter names (`type`, `format`), so A002 is expected.
def _model(
    path: str,
    *,
    content: bool,
    type: str | None = None,  # noqa: A002
    report_size: bool = True,
) -> dict:
    if path == "plots":
        return {"type": "directory", "path": path, "size": None, "content": None, "format": None}
    if path not in FILES:
        raise FileNotFoundError(f"No such file: {path}")
    entry = FILES[path]
    text = entry["format"] == "text"
    raw = entry["content"].encode() if text else base64.b64decode(entry["content"])
    kind = "notebook" if path.endswith(".ipynb") and type != "file" else "file"
    return {
        "type": kind,
        "path": path,
        "size": len(raw) if report_size else None,
        "format": entry["format"] if content else None,
        "content": entry["content"] if content else None,
        # Like jupyter_server: the type it can guess from the name, even without content;
        # with content, octet-stream for bytes it could not name.
        "mimetype": MIME_TYPES.get(path)
        or ("application/octet-stream" if content and not text else None),
    }


class FakeContentsManager:
    """Stands in for jupyter_server's ContentsManager (JUPYTER_SERVER mode)."""

    def __init__(self, report_size: bool = True):
        self.report_size = report_size
        self.calls: list[dict] = []

    async def get(self, path, content=True, type=None, format=None):  # noqa: A002
        self.calls.append({"path": path, "content": content, "type": type})
        return _model(path, content=content, type=type, report_size=self.report_size)


class FakeContents:
    """Stands in for JupyterServerClient.contents (MCP_SERVER mode); returns objects, not dicts."""

    def get(self, path, type=None, format=None, content=None, hash_content=None):  # noqa: A002
        return SimpleNamespace(**_model(path, content=bool(content), type=type))


def _local(**kwargs):
    manager = kwargs.pop("manager", None) or FakeContentsManager()
    return DownloadFileTool().execute(
        mode=ServerMode.JUPYTER_SERVER, contents_manager=manager, **kwargs
    )


def _remote(**kwargs):
    client = SimpleNamespace(contents=FakeContents())
    return DownloadFileTool().execute(
        mode=ServerMode.MCP_SERVER, sandbox_server_client=client, **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_local, _remote], ids=["jupyter_server", "mcp_server"])
async def test_text_file_is_returned_as_text(call):
    result = await call(path="notes.txt")
    assert result == "path: notes.txt | format: text | size: 12 bytes\n\nhello\nworld\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_local, _remote], ids=["jupyter_server", "mcp_server"])
async def test_binary_file_is_returned_as_an_embedded_blob_resource(call):
    header, block = await call(path="/plots/fig.png")
    assert (
        header == f"path: plots/fig.png | format: blob | mime: image/png | size: {len(PNG)} bytes"
    )
    assert isinstance(block, EmbeddedResource)
    assert str(block.resource.uri) == "jupyter-file://plots/fig.png"
    assert block.resource.mime_type == "image/png"
    assert base64.b64decode(block.resource.blob) == PNG


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_local, _remote], ids=["jupyter_server", "mcp_server"])
async def test_binary_file_over_max_bytes_is_linked_not_read(call):
    header, link = await call(path="plots/fig.png", max_bytes=5)
    assert header.startswith(
        f"path: plots/fig.png | format: link | mime: image/png | size: {len(PNG)}"
    )
    assert isinstance(link, ResourceLink)
    assert str(link.uri) == "jupyter-file://plots/fig.png"
    assert (link.mime_type, link.size, link.name) == ("image/png", len(PNG), "fig.png")


@pytest.mark.asyncio
async def test_a_linked_file_is_never_fetched():
    manager = FakeContentsManager()
    await _local(manager=manager, path="plots/fig.png", max_bytes=5)
    assert [call["content"] for call in manager.calls] == [False]


@pytest.mark.asyncio
async def test_binary_with_no_known_type_is_a_blob_named_octet_stream():
    _, block = await _local(path="blob.dat")
    assert block.resource.mime_type == "application/octet-stream"


@pytest.mark.asyncio
async def test_binary_with_no_known_type_over_max_bytes_is_refused():
    """Without a MIME type the size check cannot know it is binary, so it errs
    toward refusing, as it does for text."""
    with pytest.raises(ValueError, match=r"larger than max_bytes=5"):
        await _local(path="blob.dat", max_bytes=5)


@pytest.mark.asyncio
async def test_binary_of_unknown_size_over_max_bytes_is_still_linked():
    header, link = await _local(
        manager=FakeContentsManager(report_size=False), path="plots/fig.png", max_bytes=5
    )
    assert isinstance(link, ResourceLink) and "format: link" in header


@pytest.mark.asyncio
async def test_text_over_max_bytes_is_refused_not_linked():
    with pytest.raises(ValueError, match=r"larger than max_bytes=5"):
        await _local(path="notes.txt", max_bytes=5)


@pytest.mark.asyncio
async def test_the_file_resource_serves_text_as_text_and_binary_as_bytes():
    manager = FakeContentsManager()
    read = read_file_resource
    assert await read(ServerMode.JUPYTER_SERVER, "notes.txt", None, manager) == "hello\nworld\n"
    assert await read(ServerMode.JUPYTER_SERVER, "/plots/fig.png", None, manager) == PNG


@pytest.mark.asyncio
async def test_the_file_resource_refuses_a_directory():
    with pytest.raises(ValueError, match="is a directory"):
        await read_file_resource(ServerMode.JUPYTER_SERVER, "plots", None, FakeContentsManager())


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_local, _remote], ids=["jupyter_server", "mcp_server"])
async def test_notebook_is_returned_as_its_raw_json(call):
    result = await call(path="analysis.ipynb")
    assert json.loads(result.split("\n\n", 1)[1]) == json.loads(NOTEBOOK)


@pytest.mark.asyncio
async def test_oversized_file_is_refused_before_its_content_is_read():
    manager = FakeContentsManager()
    with pytest.raises(ValueError, match=r"larger than max_bytes=5"):
        await _local(manager=manager, path="notes.txt", max_bytes=5)
    assert [call["content"] for call in manager.calls] == [False]


@pytest.mark.asyncio
async def test_size_limit_still_applies_when_the_size_is_not_reported_up_front():
    manager = FakeContentsManager(report_size=False)
    with pytest.raises(ValueError, match=r"larger than max_bytes=5"):
        await _local(manager=manager, path="notes.txt", max_bytes=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_local, _remote], ids=["jupyter_server", "mcp_server"])
async def test_directory_is_refused_with_a_pointer_to_list_files(call):
    with pytest.raises(ValueError, match=r"is a directory; use list_files"):
        await call(path="plots")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/"])
async def test_empty_path_is_refused(path):
    with pytest.raises(ValueError, match=r"path is required"):
        await _local(path=path)


@pytest.mark.asyncio
@pytest.mark.parametrize("max_bytes", [0, MAX_DOWNLOAD_BYTES + 1])
async def test_max_bytes_outside_the_allowed_range_is_refused(max_bytes):
    with pytest.raises(ValueError, match=r"max_bytes must be between"):
        await _local(path="notes.txt", max_bytes=max_bytes)


@pytest.mark.asyncio
async def test_missing_file_raises_the_contents_manager_error():
    with pytest.raises(FileNotFoundError):
        await _local(path="missing.txt")


@pytest.mark.asyncio
async def test_missing_clients_are_reported():
    with pytest.raises(ValueError, match=r"Invalid mode or missing required clients"):
        await DownloadFileTool().execute(mode=ServerMode.MCP_SERVER, path="notes.txt")


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        ("plots/a#1.png", "jupyter-file://plots/a%231.png"),
        ("a b/c?.png", "jupyter-file://a%20b/c%3F.png"),
        ("100%41.png", "jupyter-file://100%2541.png"),
        ("/Data/fig.png", "jupyter-file://Data/fig.png"),
    ],
)
def test_file_uri_percent_encodes_the_path_and_keeps_its_slashes(path, uri):
    from jupyter_mcp_server.tools.download_file_tool import file_uri

    assert file_uri(path) == uri
