# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""list_files reports a directory it cannot list in JUPYTER_SERVER mode.

The local listing swallowed the error, so a mistyped path answered "No files
found", the same as an empty directory. MCP_SERVER mode lists an error row.
"""

import pytest
from jupyter_server.services.contents.largefilemanager import LargeFileManager

from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.list_files_tool import ListFilesTool, _list_files_local


async def _list_files(contents_manager, path):
    return await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER, contents_manager=contents_manager, path=path
    )


@pytest.mark.asyncio
async def test_a_missing_path_is_not_an_empty_directory(tmp_path):
    (tmp_path / "empty").mkdir()
    manager = LargeFileManager(root_dir=str(tmp_path))

    assert await _list_files(manager, "empty") == "No files found in path 'empty'"

    row = (await _list_files(manager, "missing")).splitlines()[-1].split("\t")
    assert row[:2] == ["missing", "error"]
    assert row[3].startswith("Error: ") and "missing" in row[3]


@pytest.mark.asyncio
async def test_an_unreadable_subdirectory_keeps_the_rest_of_the_listing(tmp_path):
    (tmp_path / "locked").mkdir()
    (tmp_path / "notes.txt").write_text("hi")

    class LockedManager(LargeFileManager):
        def get(self, path, *args, **kwargs):
            if path == "locked":
                raise PermissionError("Permission denied: locked")
            return super().get(path, *args, **kwargs)

    files = await _list_files_local(LockedManager(root_dir=str(tmp_path)))

    assert sorted((f["path"], f["type"]) for f in files) == [
        ("locked", "directory"),
        ("locked", "error"),
        ("notes.txt", "file"),
    ]


@pytest.mark.asyncio
async def test_a_pattern_never_hides_an_error(tmp_path):
    manager = LargeFileManager(root_dir=str(tmp_path))

    listed = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER, contents_manager=manager, path="missing", pattern="*.py"
    )

    row = listed.splitlines()[-1].split("\t")
    assert row[:2] == ["missing", "error"]


def test_the_pattern_advertises_its_length_limit():
    import asyncio

    from jupyter_mcp_server.server import mcp
    from jupyter_mcp_server.tools.list_files_tool import MAX_GLOB_PATTERN_LENGTH

    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    pattern = tools["list_files"].input_schema["properties"]["pattern"]
    assert pattern["maxLength"] == MAX_GLOB_PATTERN_LENGTH
