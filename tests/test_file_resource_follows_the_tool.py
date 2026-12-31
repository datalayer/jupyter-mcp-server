# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`jupyter-file://` is served where `download_file` is offered, and nowhere else
unless the deployment says so.

The resource reaches every file the tool reaches. A deployment that took the
tool away did not mean to leave those files readable another way.
"""

import pytest
from mcp.server.mcpserver import MCPServer

from jupyter_mcp_server import resources, server
from jupyter_mcp_server.tools.download_file_tool import FILE_RESOURCE, file_uri


@pytest.fixture(autouse=True)
def _no_gate_no_override(monkeypatch):
    resources.use_gate(None)
    monkeypatch.delenv(resources.FILE_RESOURCE_WITHOUT_TOOL_ENV, raising=False)

    async def read(mode, path, client, manager):
        return b"bytes of " + path.encode()

    monkeypatch.setattr(server, "read_file_resource", read)
    yield
    resources.use_gate(None)


def _a_server(*, with_tool: bool) -> MCPServer:
    """A server holding the file resource, with or without the tool."""
    mcp = MCPServer("t")
    mcp.resource(FILE_RESOURCE, mime_type="application/octet-stream")(server.file_resource)
    if with_tool:

        @mcp.tool(name=resources.FILE_TOOL)
        def download_file(path: str) -> str:
            return path

    return mcp


async def _read(mcp: MCPServer, path: str = "data/fig.png"):
    return await mcp.read_resource(file_uri(path))


async def _withheld(mcp: MCPServer) -> str:
    """The refusal, under however the SDK wraps a template's error."""
    with pytest.raises(Exception) as caught:
        await _read(mcp)
    cause = caught.value
    while cause is not None and not isinstance(cause, resources.ResourceWithheld):
        cause = cause.__cause__
    assert isinstance(cause, resources.ResourceWithheld), caught.value
    return str(cause)


@pytest.mark.asyncio
async def test_a_server_offering_the_tool_serves_the_resource():
    [content] = await _read(_a_server(with_tool=True))
    assert content.content == b"bytes of data/fig.png"


@pytest.mark.asyncio
async def test_a_server_without_the_tool_withholds_the_resource():
    assert resources.FILE_TOOL in await _withheld(_a_server(with_tool=False))


@pytest.mark.asyncio
async def test_a_tool_taken_off_later_takes_the_resource_with_it():
    mcp = _a_server(with_tool=True)
    mcp.remove_tool(resources.FILE_TOOL)
    assert resources.FILE_TOOL in await _withheld(mcp)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["true", "1", "yes", "on"])
async def test_a_deployment_can_serve_it_without_the_tool(monkeypatch, value):
    monkeypatch.setenv(resources.FILE_RESOURCE_WITHOUT_TOOL_ENV, value)
    [content] = await _read(_a_server(with_tool=False))
    assert content.content == b"bytes of data/fig.png"


@pytest.mark.asyncio
async def test_the_gate_still_has_the_last_word():
    class _Gate:
        def serves(self, uri_template: str) -> bool:
            return uri_template != FILE_RESOURCE

    resources.use_gate(_Gate())
    await _withheld(_a_server(with_tool=True))


def test_the_override_is_named_like_the_other_seams():
    assert resources.FILE_RESOURCE_WITHOUT_TOOL_ENV.startswith("JUPYTER_MCP_")


def test_the_module_server_offers_both():
    """Unconfigured, the tool and the resource come together."""
    import asyncio

    names = [tool.name for tool in asyncio.run(server.mcp.list_tools())]
    templates = [t.uri_template for t in asyncio.run(server.mcp.list_resource_templates())]
    assert resources.FILE_TOOL in names
    assert FILE_RESOURCE in templates
