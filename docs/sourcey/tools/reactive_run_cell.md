---
title: "reactive_run_cell"
description: "Run a cell of the notebook, then every cell that reads what it defines."
---

# reactive_run_cell

Run a cell of the notebook, then every cell that reads what it defines.

The names each code cell defines and reads are read from its source. The
cell runs, then the cells that read a name it defines, then the cells
that read theirs, each after the cells it reads from. A cell that fails
stops the run: nothing after it runs on a half-made state, and what did
not run is listed in `stale`.

Refused, before anything runs, when the cell or a cell that would run
after it defines a name another cell also defines, or when cells read
from each other in a circle: reactive_graph shows both.

The answer carries the cell's outputs, one entry in `reactions` for each
cell that ran after it, and `stale`, the cells whose output still does
not hold.

> destructive: **yes** · idempotent: **no** · open-world: **yes**

## Parameters

| Parameter | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `cell_index` | integer \| null | no | `null` | Index of the cell to run (0-based). Omit when passing cell_id. |
| `cell_source` | string \| null | no | `null` | New complete source for the cell, written before it runs. Omit to run the cell as it is. |
| `react` | boolean | no | `true` | Whether to run again the cells that read what this one defines. False runs this cell alone and leaves them stale. |
| `timeout` | integer | no | `0` | Maximum seconds each cell of the run may take (0 = use config default) |
| `stream` | boolean | no | `true` | Enable streaming progress updates for long-running cells |
| `progress_interval` | integer | no | `5` | Seconds between progress updates |
| `notebook_name` | string \| null | no | `null` | Target this specific connected notebook instead of the currently activated one. Use when multiple clients share this server, to avoid racing the shared 'current notebook' pointer. Omit to use the currently activated notebook. |
| `cell_id` | string \| null | no | `null` | Address the cell by its notebook cell id instead of its index. Given both, the id wins. |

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
    "name": "reactive_run_cell",
    "arguments": {
      "cell_index": null,
      "cell_source": null,
      "react": true,
      "timeout": 0,
      "stream": true,
      "progress_interval": 5,
      "notebook_name": null,
      "cell_id": null
    }
  }
}
```

```python
result = await session.call_tool("reactive_run_cell", arguments={"cell_index": None, "cell_source": None, "react": True, "timeout": 0, "stream": True, "progress_interval": 5, "notebook_name": None, "cell_id": None})
```

## Source

Registered by the `@mcp.tool` decorator on `reactive_run_cell` in [`jupyter_mcp_server/server.py`](https://github.com/datalayer/jupyter-mcp-server/blob/main/jupyter_mcp_server/server.py).

