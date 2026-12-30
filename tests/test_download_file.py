# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""download_file returns a file's contents, in both server modes, within a size limit."""

import base64
import json
from types import SimpleNamespace

import pytest

from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.download_file_tool import (
    MAX_DOWNLOAD_BYTES,
    DownloadFileTool,
)

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
NOTEBOOK = json.dumps({"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5})

FILES = {
    "notes.txt": {"format": "text", "content": "hello\nworld\n"},
    "plots/fig.png": {"format": "base64", "content": base64.b64encode(PNG).decode()},
    "analysis.ipynb": {"format": "text", "content": NOTEBOOK},
}


# The fakes keep the real APIs' parameter names (`type`, `format`), so A002 is expected.
def _model(
    path: str,
    *,
    content: bool,
    type: str | None = None,
    report_size: bool = True,  # noqa: A002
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
async def test_binary_file_is_returned_base64_encoded(call):
    result = await call(path="/plots/fig.png")
    header, body = result.split("\n\n", 1)
    assert header == f"path: plots/fig.png | format: base64 | size: {len(PNG)} bytes"
    assert base64.b64decode(body) == PNG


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
