---
title: "capabilities_resource"
description: "What this server can do, and where each answer came from."
---

# capabilities_resource

What this server can do, and where each answer came from.

A server does things a client cannot see and did not ask for — replacing
a dead kernel with an empty one is the clearest case. Reading this is how
a client finds out which of those are on, and an operator finds out *why*
a capability is on, which is the first question asked when one surprises
somebody.

A resource as well as a `server/discover` field, because a client may
want to re-read it without re-discovering the server, and because a
person can open a resource and look.

## Read it

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "resources/read",
  "params": {
    "uri": "capabilities://"
  }
}
```

MIME type: `text/plain`

## Source

Served by the host as a server resource with URI `capabilities://` — see [jupyter_mcp_server/server.py](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

