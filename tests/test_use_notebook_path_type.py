# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""use_notebook opens notebooks only (issue #554).

A directory or a plain file in connect mode, and a path that does not end in
.ipynb in create mode, are refused before a kernel is started or the path is
registered. The type comes from the parent directory listing the check already
makes: no extra contents request.
"""

from types import SimpleNamespace

import pytest

from jupyter_mcp_server.tools.use_notebook_tool import UseNotebookTool

LISTING = [
    {"name": "nb.ipynb", "type": "notebook"},
    {"name": "subdir", "type": "directory"},
    {"name": "plain.txt", "type": "file"},
    {"name": "script.py", "type": "file"},
]


class _HttpContents:
    def __init__(self):
        self.listed = []

    def list_directory(self, path):
        self.listed.append(path)
        return [SimpleNamespace(**entry) for entry in LISTING]


class _LocalContentsManager:
    def __init__(self):
        self.gets = []

    async def get(self, path, content=True, type=None):  # noqa: A002
        self.gets.append((path, type))
        return {"type": "directory", "content": [dict(entry) for entry in LISTING]}


async def _check_http(path, mode):
    contents = _HttpContents()
    client = SimpleNamespace(contents=contents)
    result = await UseNotebookTool()._check_path_http(client, path, mode)
    return result, contents.listed


async def _check_local(path, mode):
    manager = _LocalContentsManager()
    result = await UseNotebookTool()._check_path_local(manager, path, mode)
    return result, manager.gets


CHECKS = [pytest.param(_check_http, id="http"), pytest.param(_check_local, id="local")]


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_connect_accepts_a_notebook(check):
    (ok, error), calls = await check("nb.ipynb", "connect")
    assert ok is True
    assert error is None
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize(
    ("path", "kind"),
    [("subdir", "directory"), ("plain.txt", "file"), ("script.py", "file")],
)
async def test_connect_refuses_what_is_not_a_notebook(check, path, kind):
    (ok, error), calls = await check(path, "connect")
    assert ok is False
    assert error == (
        f"'{path}' is a {kind}, not a notebook: use_notebook opens .ipynb notebooks only."
    )
    # The type comes from the one listing the existence check makes.
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_connect_refuses_a_missing_path(check):
    (ok, error), _ = await check("missing.ipynb", "connect")
    assert ok is False
    assert "not found in jupyter server" in error


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("path", ["new", "new.py", "subdir", "notes.txt"])
async def test_create_refuses_a_path_not_ending_in_ipynb(check, path):
    (ok, error), calls = await check(path, "create")
    assert ok is False
    assert error == (f"'{path}' is not a notebook path: a notebook to create must end in .ipynb.")
    # Refused from the path alone, before any contents request.
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_create_accepts_a_free_ipynb_path(check):
    (ok, error), calls = await check("new.ipynb", "create")
    assert ok is True
    assert error is None
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_create_refuses_an_existing_notebook(check):
    (ok, error), _ = await check("nb.ipynb", "create")
    assert ok is False
    assert "already exists in jupyter server" in error
