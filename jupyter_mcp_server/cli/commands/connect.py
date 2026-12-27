# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Connect command handler for the Typer CLI."""

from enum import Enum
from typing import Annotated

import httpx
import typer

from jupyter_mcp_server.config import get_config, set_config
from jupyter_mcp_server.log import logger
from jupyter_mcp_server.models import DocumentCodeSandbox
from jupyter_mcp_server.utils import (
    mcp_auth_headers,
    parse_bool_option,
    resolve_url_and_token_variables,
)


class DocumentProvider(str, Enum):
    jupyter = "jupyter"
    datalayer = "datalayer"


class NotebookToolset(str, Enum):
    """The toolset the notebook tools are offered in: the name is the choice
    of how the shared notebooks are opened."""

    loro = "notebooks-loro"
    yjs = "notebooks-yjs"


def _update_extension_server_context(config) -> None:
    try:
        from jupyter_mcp_server.jupyter_extension.context import get_server_context

        extension_context = get_server_context()
        extension_context.update(
            context_type="MCP_SERVER",
            serverapp=None,
            document_url=config.document_url,
            code_sandbox_url=config.code_sandbox_url,
            jupyterlab=config.jupyterlab,
        )
        logger.info(f"Updated jupyter_extension ServerContext with jupyterlab={config.jupyterlab}")
    except Exception as error:
        logger.warning(f"Failed to update jupyter_extension ServerContext: {error}")


def connect_command(
    jupyter_mcp_server_url: Annotated[
        str,
        typer.Option(
            "--jupyter-mcp-server-url",
            envvar="JUPYTER_MCP_SERVER_URL",
            help="The URL of the Jupyter MCP Server to connect to. Defaults to 'http://localhost:4040'.",
        ),
    ] = "http://localhost:4040",
    document_provider: Annotated[
        DocumentProvider,
        typer.Option(
            "--document-provider",
            # `--provider` / PROVIDER stay accepted: they named this before v1.3.2.
            "--provider",
            envvar=["DOCUMENT_PROVIDER", "PROVIDER"],
        ),
    ] = DocumentProvider.jupyter,
    jupyterlab: Annotated[
        str,
        typer.Option("--jupyterlab", envvar="JUPYTERLAB"),
    ] = "True",
    open_notebook_in_ui: Annotated[
        str,
        typer.Option("--open-notebook-in-ui", envvar="OPEN_NOTEBOOK_IN_UI"),
    ] = "False",
    code_sandbox_url: Annotated[
        str | None,
        typer.Option("--code-sandbox-url", envvar="CODE_SANDBOX_URL"),
    ] = None,
    code_sandbox_id: Annotated[
        str | None,
        typer.Option("--code-sandbox-id", envvar="CODE_SANDBOX_ID"),
    ] = None,
    code_sandbox_token: Annotated[
        str | None,
        typer.Option("--code-sandbox-token", envvar="CODE_SANDBOX_TOKEN"),
    ] = None,
    mcp_token: Annotated[
        str | None,
        typer.Option("--mcp-token", envvar="MCP_TOKEN"),
    ] = None,
    document_url: Annotated[
        str | None,
        typer.Option("--document-url", envvar="DOCUMENT_URL"),
    ] = None,
    document_id: Annotated[
        str | None,
        typer.Option("--document-id", envvar="DOCUMENT_ID"),
    ] = None,
    document_token: Annotated[
        str | None,
        typer.Option("--document-token", envvar="DOCUMENT_TOKEN"),
    ] = None,
    jupyter_url: Annotated[
        str | None,
        typer.Option("--jupyter-url", envvar="JUPYTER_URL"),
    ] = None,
    jupyter_token: Annotated[
        str | None,
        typer.Option("--jupyter-token", envvar="JUPYTER_TOKEN"),
    ] = None,
    insecure_mcp_noauth: Annotated[
        bool,
        typer.Option("--insecure-mcp-noauth", envvar="INSECURE_MCP_NOAUTH"),
    ] = False,
    allowed_jupyter_mcp_tools: Annotated[
        str,
        typer.Option(
            "--allowed-jupyter-mcp-tools",
            envvar="ALLOWED_JUPYTER_MCP_TOOLS",
        ),
    ] = "notebook_run-all-cells,notebook_get-selected-cell",
    reconnect_interval: Annotated[
        int,
        typer.Option("--reconnect-interval", envvar="RECONNECT_INTERVAL", min=0),
    ] = 0,
    execution_timeout: Annotated[
        int,
        typer.Option(
            "--execution-timeout",
            envvar="JUPYTER_MCP_EXECUTION_TIMEOUT",
            min=1,
        ),
    ] = 120,
    max_execution_timeout: Annotated[
        int,
        typer.Option(
            "--max-execution-timeout",
            envvar="JUPYTER_MCP_MAX_EXECUTION_TIMEOUT",
            min=1,
        ),
    ] = 3600,
) -> None:
    """Command to connect a Jupyter MCP Server to a document and a code sandbox."""

    (
        resolved_document_url,
        resolved_document_token,
        resolved_code_sandbox_url,
        resolved_code_sandbox_token,
    ) = resolve_url_and_token_variables(
        jupyter_url=jupyter_url,
        jupyter_token=jupyter_token,
        document_url=document_url,
        document_token=document_token,
        code_sandbox_url=code_sandbox_url,
        code_sandbox_token=code_sandbox_token,
        autodiscover=(document_provider == DocumentProvider.jupyter),
    )

    config = set_config(
        document_provider=document_provider.value,
        code_sandbox_url=resolved_code_sandbox_url,
        code_sandbox_id=code_sandbox_id,
        code_sandbox_token=resolved_code_sandbox_token,
        document_url=resolved_document_url,
        document_id=document_id,
        document_token=resolved_document_token,
        jupyterlab=parse_bool_option(jupyterlab, "--jupyterlab"),
        open_notebook_in_ui=parse_bool_option(open_notebook_in_ui, "--open-notebook-in-ui"),
    )

    _update_extension_server_context(config)

    config = get_config()
    document_code_sandbox = DocumentCodeSandbox(
        document_provider=config.document_provider,
        code_sandbox_url=config.code_sandbox_url,
        code_sandbox_id=config.code_sandbox_id,
        code_sandbox_token=config.code_sandbox_token,
        document_url=config.document_url,
        document_id=config.document_id,
        document_token=config.document_token,
    )

    response = httpx.put(
        f"{jupyter_mcp_server_url}/api/connect",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            **mcp_auth_headers(mcp_token),
        },
        content=document_code_sandbox.model_dump_json(),
    )
    response.raise_for_status()
