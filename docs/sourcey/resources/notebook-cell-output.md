---
title: "notebook-cell-output"
description: "One output of one cell, with its own MIME type."
---

# notebook-cell-output

One output of one cell, with its own MIME type. Read it only if you need the bytes.

## URI template

`notebook://{name}/cells/{cell_id}/outputs/{index}`

MIME type: `text/plain`

Intended audience: `assistant`.

Cacheable for 60s (private scope).

## Read it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "resources/read",
  "params": {
    "uri": "notebook://example/cells/example/outputs/example"
  }
}
```

## Source

Registered as a resource template `notebook://{name}/cells/{cell_id}/outputs/{index}` — see [jupyter_mcp_server/server.py](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

