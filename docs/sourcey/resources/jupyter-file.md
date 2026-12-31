---
title: "jupyter-file"
description: "A file on the Jupyter server, by its path from the server root."
---

# jupyter-file

A file on the Jupyter server, by its path from the server root. download_file links here for a non-text file too large to embed.

## URI template

`jupyter-file://{+path}`

MIME type: `application/octet-stream`

Intended audience: `user`, `assistant`.

## Read it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "resources/read",
  "params": {
    "uri": "jupyter-file://example"
  }
}
```

## Source

Registered as a resource template `jupyter-file://{+path}` — see [jupyter_mcp_server/server.py](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

