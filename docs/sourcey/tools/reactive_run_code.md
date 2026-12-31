---
title: "reactive_run_code"
description: "Insert code as a new cell of the notebook and run it reactively."
---

# reactive_run_code

Insert code as a new cell of the notebook and run it reactively.

Like reactive_run_cell for a cell that does not exist yet. The code is
checked first: when it defines a name another cell defines, or closes a
circle of cells reading from each other, it is refused and nothing is
inserted. The answer names the new cell (`cell_index`, `cell_id`): use
them with reactive_run_cell to change it later.

> destructive: **yes** · idempotent: **no** · open-world: **yes**

## Parameters

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `code` | string | yes | — | Python source of the new code cell |
| `cell_index` | integer | no | `-1` | Where to insert the cell (0-based); -1 appends it |
| `react` | boolean | no | `true` | Whether to run again the cells that read what the new cell defines |
| `timeout` | integer | no | `0` | Maximum seconds each cell of the run may take (0 = use config default) |
| `stream` | boolean | no | `true` | Enable streaming progress updates for long-running cells |
| `progress_interval` | integer | no | `5` | Seconds between progress updates |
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
    "name": "reactive_run_code",
    "arguments": {
      "code": "<code>",
      "cell_index": -1,
      "react": true,
      "timeout": 0,
      "stream": true,
      "progress_interval": 5,
      "notebook_name": null
    }
  }
}
```

```python
result = await session.call_tool("reactive_run_code", arguments={"code": "<code>", "cell_index": -1, "react": True, "timeout": 0, "stream": True, "progress_interval": 5, "notebook_name": None})
```

## Source

Registered by the `@mcp.tool` decorator on `reactive_run_code` in [`jupyter_mcp_server/server.py`](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

