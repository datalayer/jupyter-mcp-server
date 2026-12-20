<!--
  ~ Copyright (c) 2024- Datalayer, Inc.
  ~
  ~ BSD 3-Clause License
-->

# Battle Training Streamable HTTP MCP Example

This example shows how to pair a local **Jupyter MCP Server** (`http://127.0.0.1:4040/mcp`)
with an external Streamable HTTP MCP server — [Battle Training](https://battle.training)
(`https://api.battle.training/mcp`, 21 tools) — in a Python / Jupyter notebook workflow.

Users can fetch competition rules, starter bot templates, ladders, and match data from
`battle.training` via Streamable HTTP MCP, then prototype and evaluate bot logic inside
JupyterLab using `jupyter-mcp-server`.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│               Jupyter Notebook / Python Client              │
│               (examples/battle_training/client.py)          │
└──────────────┬──────────────────────────────┬───────────────┘
               │ Streamable HTTP              │ Streamable HTTP
               ▼                              ▼
┌──────────────────────────────┐  ┌───────────────────────────┐
│     Jupyter MCP Server       │  │   Battle Training MCP     │
│  http://127.0.0.1:4040/mcp   │  │ api.battle.training/mcp   │
└──────────────────────────────┘  └───────────────────────────┘
```

## Quick Start

No extra third-party packages are required to run the client (Python 3.11+ stdlib only):

```bash
# List all 21 tools exposed by https://api.battle.training/mcp
python3 examples/battle_training/client.py --list-tools

# Call a read-only tool
python3 examples/battle_training/client.py --call get_rules
```

## Running Tests

The unit tests are fully offline and deterministic:

```bash
PYTHONPATH=examples/battle_training pytest examples/battle_training/test_client.py
```

## Security & Read-Only Allowlist

`BattleTrainingMCPClient` enforces a strict `READ_ONLY_TOOLS` allowlist by default
(`get_started`, `controller_api`, `get_starter`, `get_starter_sub`, `get_rules`,
`whoami`, `get_bot`, `get_ladder`, `list_matches`, `get_match`, `list_ladders`,
`get_cup`, `get_live`).

Mutating tools (`create_account`, `create_bot`, `set_bot_x`, `set_operator_x`,
`upload_version`, `enrol_ladder`, `set_payout_wallet`, `scrimmage`) raise
`PermissionError` unless the caller explicitly sets `allow_mutating=True`.
