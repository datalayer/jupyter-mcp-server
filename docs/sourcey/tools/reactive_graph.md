---
title: "reactive_graph"
description: "The notebook's dependency graph, and which outputs are stale."
---

# reactive_graph

The notebook's dependency graph, and which outputs are stale.

One entry for each code cell: the names it defines (`defs`) and reads
(`refs`), the cells it reads from (`parents`) and that read from it
(`children`), and its `status`: fresh, stale, failed or not_run, with
the `reason`. Also the `conflicts` (a name two cells define) and the
`cycles`, which is what to read when a run was refused. Runs nothing.

> read-only: **yes** · destructive: **no** · idempotent: **yes** · open-world: **no**

## Parameters

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `notebook_name` | string \| null | no | `null` | Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook. |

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
    "name": "reactive_graph",
    "arguments": {
      "notebook_name": null
    }
  }
}
```

```python
result = await session.call_tool("reactive_graph", arguments={"notebook_name": None})
```

## Source

Registered by the `@mcp.tool` decorator on `reactive_graph` in [`jupyter_mcp_server/server.py`](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

