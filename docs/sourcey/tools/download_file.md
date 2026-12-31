---
title: "download_file"
description: "Return a file on the Jupyter server."
---

# download_file

Return a file on the Jupyter server. Text files, notebooks included (as raw JSON), are
returned as text for you to read. Other files (images, archives, data) are returned as an
embedded resource with their MIME type, or as a link to it when larger than max_bytes, so
the client can save them. Text larger than max_bytes is refused. Use list_files to find paths.

> read-only: **yes** · idempotent: **yes** · open-world: **no**

## Parameters

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `path` | string | yes | — | Path of the file, relative to the Jupyter server root |
| `max_bytes` | integer | no | `262144` | Largest file to return inline, in bytes; larger non-text files are linked and larger text files are refused |

## Output

```json
{
  "properties": {
    "kind": {
      "description": "What this result is — 'cell.read', 'notebooks.list' and so on. Lets a client tell one answer from another without matching prose.",
      "type": "string"
    },
    "result": {
      "default": null,
      "description": "The answer itself: a message, the rows of a listing, or the outputs of an execution in order."
    }
  },
  "required": [
    "kind"
  ],
  "type": "object",
  "additionalProperties": true,
  "description": "What every tool of this server answers with.\n\nDeclared so the shape is *advertised* rather than merely produced. A tool\nthat returns structure without saying what it will return leaves a client\nnothing to validate against and the generated reference nothing to show —\nthe call works and the contract is invisible, which is the worst of both.\n\nExtra fields are allowed on purpose. A tool that already answers with a\nmapping keeps its own keys (see :func:`_default_shape`), and those are the\ninteresting part of its answer; forbidding them would mean either\nflattening every tool into one shape or declaring nothing at all.",
  "title": "ToolAnswer"
}
```

## Call it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "download_file",
    "arguments": {
      "path": "<path>",
      "max_bytes": 262144
    }
  }
}
```

```python
result = await session.call_tool("download_file", arguments={"path": "<path>", "max_bytes": 262144})
```

## Source

Registered by the `@mcp.tool` decorator on `download_file` in [`jupyter_mcp_server/server.py`](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

