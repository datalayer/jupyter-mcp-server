#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression tests for list_files paths in MCP_SERVER mode.

The remote listing built each path as ``f"{current_path}/{name}"``, so a
``path`` given with a trailing slash ("work/") came back as "work//helper.py",
and with a leading one ("/work") as "/work/helper.py". Neither is a path the
other tools accept, and the pattern filter then failed to match them.
JUPYTER_SERVER mode already reports "work/helper.py" for the same request.
"""

from types import SimpleNamespace

import pytest

from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.list_files_tool import ListFilesTool, _list_files_mcp

_TREE = {
    "": [("work", "directory"), ("top.py", "file")],
    "work": [("helper.py", "file"), ("nested", "directory")],
    "work/nested": [("deep.py", "file")],
}


class _Contents:
    def list_directory(self, path):
        return [
            SimpleNamespace(name=name, type=kind, size=None, last_modified=None)
            for name, kind in _TREE[path.strip("/")]
        ]


_CLIENT = SimpleNamespace(contents=_Contents())


@pytest.mark.parametrize("path", ["work", "work/", "/work", "/work/"])
def test_listed_paths_have_no_doubled_or_leading_slash(path):
    paths = [entry["path"] for entry in _list_files_mcp(_CLIENT, path, 0, None, 1)]
    assert paths == ["work/helper.py", "work/nested", "work/nested/deep.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["work", "work/"])
async def test_pattern_matches_with_a_trailing_slash(path):
    listing = await ListFilesTool().execute(
        mode=ServerMode.MCP_SERVER,
        sandbox_server_client=_CLIENT,
        path=path,
        max_depth=0,
        limit=0,
        pattern="*.py",
    )
    rows = [line.split("\t")[0] for line in listing.splitlines()[2:] if line.strip()]
    assert rows[1:] == ["work/helper.py"]
