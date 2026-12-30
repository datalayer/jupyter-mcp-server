---
title: "download_file"
description: "Return the contents of a file on the Jupyter server, so the agent can read it directly."
---

# download_file

Return the contents of a file on the Jupyter server, so the agent can read it directly.
Text files, notebooks included (as raw JSON), are returned as text; other files are
base64-encoded. Files larger than max_bytes are refused. Use list_files to find paths.

> read-only: **yes** · idempotent: **yes** · open-world: **no**

## Parameters

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `path` | string | yes | — | Path of the file, relative to the Jupyter server root |
| `max_bytes` | integer | no | `1000000` | Largest file size to return, in bytes; larger files are refused |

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
      "max_bytes": 1000000
    }
  }
}
```

```python
result = await session.call_tool("download_file", arguments={"path": "<path>", "max_bytes": 1000000})
```

## Source

Registered by the `@mcp.tool` decorator on `download_file` in [`jupyter_mcp_server/server.py`](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

