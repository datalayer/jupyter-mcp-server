# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""In MCP_SERVER mode the contents calls are blocking HTTP requests, so the file
tools make them off the event loop: a large download or a deep listing must not
stall every other request the server is handling."""

import threading
from types import SimpleNamespace

import pytest

from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.download_file_tool import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DownloadFileTool,
)
from jupyter_mcp_server.tools.list_files_tool import ListFilesTool


class RecordingContents:
    """A blocking contents API that records which thread each call ran on."""

    def __init__(self):
        self.threads: list[int] = []

    def get(self, path, type=None, format=None, content=None, hash_content=None):  # noqa: A002
        self.threads.append(threading.get_ident())
        return SimpleNamespace(
            type="file",
            path=path,
            size=5,
            format="text" if content else None,
            content="hello" if content else None,
        )

    def list_directory(self, path=""):
        self.threads.append(threading.get_ident())
        if path.strip("/") == "":
            return [SimpleNamespace(name="sub", type="directory", size=None, last_modified=None)]
        return [SimpleNamespace(name="a.txt", type="file", size=5, last_modified=None)]


@pytest.mark.asyncio
async def test_download_file_fetches_off_the_event_loop():
    contents = RecordingContents()
    result = await DownloadFileTool().execute(
        mode=ServerMode.MCP_SERVER,
        sandbox_server_client=SimpleNamespace(contents=contents),
        path="a.txt",
    )
    assert result.endswith("hello")
    assert len(contents.threads) == 2
    assert threading.get_ident() not in contents.threads


@pytest.mark.asyncio
async def test_list_files_walks_off_the_event_loop():
    contents = RecordingContents()
    result = await ListFilesTool().execute(
        mode=ServerMode.MCP_SERVER,
        sandbox_server_client=SimpleNamespace(contents=contents),
        max_depth=1,
    )
    assert "sub/a.txt" in result
    assert len(contents.threads) == 2
    assert threading.get_ident() not in contents.threads


def test_the_default_download_size_is_256_kib():
    assert DEFAULT_MAX_DOWNLOAD_BYTES == 256 * 1024
