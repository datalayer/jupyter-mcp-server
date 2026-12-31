# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""download_file's non-text answers, over the wire, in both deployment modes.

A non-text file comes back as an embedded blob resource, or as a link to the
`jupyter-file://` resource when it is larger than `max_bytes`. Both only help
if a client can actually reach the bytes, so this goes through the protocol:
the template is offered, the link reads back to the same bytes, the blob's
base64 stays out of the structured answer, and a URI that climbs out of the
server root is refused.
"""

import base64
import json
import sys

import pytest
from mcp.types import EmbeddedResource, ResourceLink

from jupyter_mcp_server.tools.download_file_tool import FILE_RESOURCE, file_uri

from .test_common import MCPClient, timeout_wrapper

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


def _write(content_dir) -> None:
    (content_dir / "file_resource").mkdir(exist_ok=True)
    (content_dir / "file_resource" / "fig.png").write_bytes(PNG)
    (content_dir / "file_resource" / "note.txt").write_bytes(b"hello\n")


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_the_file_template_is_offered(mcp_client_parametrized: MCPClient):
    async with mcp_client_parametrized as client:
        result = await client._session.list_resource_templates()
    assert FILE_RESOURCE in [template.uri_template for template in result.resource_templates]


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_a_binary_file_is_embedded_and_kept_out_of_structured_content(
    mcp_client_parametrized: MCPClient, content_dir
):
    _write(content_dir)
    async with mcp_client_parametrized as client:
        result = await client._session.call_tool("download_file", {"path": "file_resource/fig.png"})
    [blob] = [block for block in result.content if isinstance(block, EmbeddedResource)]
    assert blob.resource.mime_type == "image/png"
    assert base64.b64decode(blob.resource.blob) == PNG
    assert base64.b64encode(PNG).decode()[:64] not in json.dumps(result.structured_content)


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_a_large_binary_file_is_linked_and_the_link_reads_back(
    mcp_client_parametrized: MCPClient, content_dir
):
    _write(content_dir)
    async with mcp_client_parametrized as client:
        result = await client._session.call_tool(
            "download_file", {"path": "file_resource/fig.png", "max_bytes": 100}
        )
        [link] = [block for block in result.content if isinstance(block, ResourceLink)]
        assert (str(link.uri), link.mime_type, link.size) == (
            "jupyter-file://file_resource/fig.png",
            "image/png",
            len(PNG),
        )
        read = await client._session.read_resource(str(link.uri))
    assert base64.b64decode(read.contents[0].blob) == PNG


@pytest.mark.asyncio
@timeout_wrapper(60)
async def test_a_text_file_reads_back_as_text(mcp_client_parametrized: MCPClient, content_dir):
    _write(content_dir)
    async with mcp_client_parametrized as client:
        read = await client._session.read_resource("jupyter-file://file_resource/note.txt")
    assert read.contents[0].text == "hello\n"


@pytest.mark.asyncio
@timeout_wrapper(60)
@pytest.mark.parametrize(
    "uri",
    [
        "jupyter-file://../outside.txt",
        "jupyter-file://file_resource/%2E%2E/%2E%2E/outside.txt",
        "jupyter-file:///etc/passwd",
    ],
)
async def test_a_uri_outside_the_server_root_is_refused(
    mcp_client_parametrized: MCPClient, uri: str
):
    async with mcp_client_parametrized as client:
        with pytest.raises(Exception):  # noqa: B017 - refused, however the transport says it
            await client._session.read_resource(uri)


#: Names a URI must carry intact: reserved characters, a space, a percent sign
#: (whose escape a careless decoder would decode twice), an upper-case first
#: folder (it sits where a URI's host sits, and hosts are case-insensitive),
#: and a file at the root (the whole path is then the "host").
AWKWARD_PATHS = [
    "file_resource/plots/a#1.png",
    "file_resource/with space/b c.png",
    "file_resource/100%41.png",
    "Data/fig.png",
    "fig.png",
    pytest.param(
        "file_resource/what?.png",
        marks=pytest.mark.skipif(sys.platform == "win32", reason="Windows names cannot hold '?'"),
    ),
]


@pytest.mark.asyncio
@timeout_wrapper(60)
@pytest.mark.parametrize("path", AWKWARD_PATHS)
async def test_an_awkward_path_is_linked_and_read_back_unchanged(
    mcp_client_parametrized: MCPClient, content_dir, path: str
):
    target = content_dir.joinpath(*path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(PNG)
    async with mcp_client_parametrized as client:
        result = await client._session.call_tool("download_file", {"path": path, "max_bytes": 100})
        [link] = [block for block in result.content if isinstance(block, ResourceLink)]
        assert str(link.uri) == file_uri(path)
        read = await client._session.read_resource(str(link.uri))
    assert base64.b64decode(read.contents[0].blob) == PNG
