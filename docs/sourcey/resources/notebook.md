---
title: "notebook"
description: "A notebook in use, as nbformat JSON."
---

# notebook

A notebook in use, as nbformat JSON. Cells and outputs are resources of their own.

## URI template

`notebook://{name}`

MIME type: `application/x-ipynb+json`

Intended audience: `assistant`, `user`.

Cacheable for 5s (private scope).

## Read it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "resources/read",
  "params": {
    "uri": "notebook://example"
  }
}
```

## Source

Registered as a resource template `notebook://{name}` — see [jupyter_mcp_server/server.py](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

