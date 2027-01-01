<!--
  ~ Copyright (c) 2024- Datalayer, Inc.
  ~
  ~ BSD 3-Clause License
-->

[![Datalayer](https://images.datalayer.io/brand/logos/datalayer-horizontal.svg)](https://datalayer.io)

[![Become a Sponsor](https://img.shields.io/static/v1?label=Become%20a%20Sponsor&message=%E2%9D%A4&logo=GitHub&style=flat&color=1ABC9C)](https://github.com/sponsors/datalayer)

<div align="center">

<!-- omit in toc -->

# 🪐🔧 Jupyter MCP Server Sandboxes Extension

</div>

`jupyter_mcp_sandboxes` is an optional extension for
[jupyter-mcp-server](https://github.com/datalayer/jupyter-mcp-server) that adds
sandbox-backed code execution. It is discovered automatically through the
`reactor.mcp.extensions` entry point (powered by
[`reactor`](https://github.com/datalayer/reactor) and
[`reactor_mcp_server`](https://pypi.org/project/reactor-mcp-server/)) once
installed. Its four tools are in the `sandboxes` toolset, so a client that
wants them and nothing else connects to `/mcp?only=sandboxes`.

## Features

Installing this extension exposes four additional MCP tools:

- `launch_sandbox` — launch a code sandbox (`eval`, `docker`, `jupyter-server`,
  `datalayer`, `daytona`, `e2b`, `coreweave`, `cloudflare`, `google-colab`,
  `kaggle`, `monty`, `modal`).
- `list_sandboxes` — list launched sandboxes and their state. One that an execution
  found deleted by its provider is `expired`.
- `use_sandbox` — select (or clear) the active sandbox used by `execute_code`. An
  expired one is refused: `launch_sandbox` with the same name replaces it.
- `terminate_sandbox` — stop and unregister a sandbox.

It also lets `SANDBOX_VARIANT` route the standard notebook/cell execution tools
through a non-`jupyter` backend via the sandbox's plain kernel client when the
selected variant exposes one.

## Installation

```bash
pip install jupyter_mcp_sandboxes
```

Backend-specific extras are provided by the underlying
[`code-sandboxes`](https://github.com/datalayer/code-sandboxes) package, e.g.:

```bash
pip install "code-sandboxes[modal]"       # Modal
pip install "code-sandboxes"              # Google Colab (included in base)
pip install "code-sandboxes[kaggle]"      # Kaggle
pip install "code-sandboxes[daytona]"     # Daytona
pip install "code-sandboxes[e2b]"         # E2B
pip install "code-sandboxes[coreweave]"   # CoreWeave
pip install "code-sandboxes[cloudflare]"  # Cloudflare
```

## Usage

Once installed, start `jupyter-mcp-server` as usual — no flag is required. The
sandbox tools appear automatically. To route `execute_code` through a specific
backend by default, set `SANDBOX_VARIANT`:

```bash
SANDBOX_VARIANT=monty jupyter-mcp-server start --transport streamable-http
```

## License

BSD 3-Clause License. Copyright (c) 2024- Datalayer, Inc.
