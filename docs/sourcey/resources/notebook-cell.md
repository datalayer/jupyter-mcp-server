---
title: "notebook-cell"
description: "One cell by its nbformat id, with its outputs listed rather than inlined."
---

# notebook-cell

One cell by its nbformat id, with its outputs listed rather than inlined.

## URI template

`notebook://{name}/cells/{cell_id}`

MIME type: `application/json`

Intended audience: `assistant`, `user`.

Cacheable for 5s (private scope).

## Read it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "resources/read",
  "params": {
    "uri": "notebook://example/cells/example"
  }
}
```

## Source

Registered as a resource template `notebook://{name}/cells/{cell_id}` — see [jupyter_mcp_server/server.py](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

