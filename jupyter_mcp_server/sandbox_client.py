# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Create variant-neutral Code Sandbox clients for Jupyter connections."""

from __future__ import annotations

import logging
from typing import Any

from code_sandboxes import CodeSandboxClient

#: Set on a client once its provider has said the sandbox no longer exists. It
#: is on the client, and not in a registry, because the notebooks and the
#: sandboxes extension hold the same client: what one learns, both know. The
#: extension reads and writes this name too (`jupyter_mcp_sandboxes.manager`).
_GONE = "_mcp_gone"


def mark_code_sandbox_gone(code_sandbox: Any, reason: str) -> None:
    """Remember that the provider has ended this sandbox, and what it said."""
    setattr(code_sandbox, _GONE, reason)


def code_sandbox_gone(code_sandbox: Any) -> str | None:
    """What the provider said when it reported this sandbox ended, else ``None``.

    Reads what an execution already learned, and asks the provider nothing.
    """
    reason = getattr(code_sandbox, _GONE, None)
    return reason if isinstance(reason, str) else None


def forget_code_sandbox_gone(code_sandbox: Any) -> None:
    """Forget the mark, for a client that was started again."""
    if code_sandbox_gone(code_sandbox) is not None:
        setattr(code_sandbox, _GONE, None)


def create_jupyter_sandbox_client(
    *,
    server_url: str | None,
    token: str | None,
    kernel_id: str | None = None,
    path: str | None = None,
    timeout: float | None = None,
    reconnect_interval: int = 0,
    headers: dict[str, str] | None = None,
    logger: logging.Logger | None = None,
) -> CodeSandboxClient:
    """Build and start a `jupyter-server` variant Code Sandbox client."""
    client_kwargs: dict[str, Any] = {}
    if reconnect_interval:
        client_kwargs["reconnect_interval"] = reconnect_interval

    create_kwargs: dict[str, Any] = {
        "variant": "jupyter-server",
        "server_url": server_url,
        "token": token,
        "kernel_id": kernel_id,
        "kernel_path": path,
        "reuse_kernel": False,
    }
    if timeout is not None:
        create_kwargs["timeout"] = float(timeout)
    if client_kwargs:
        create_kwargs["client_kwargs"] = client_kwargs
    if headers:
        create_kwargs["headers"] = dict(headers)

    client = CodeSandboxClient.create(**create_kwargs)
    try:
        client.start()
        return client
    except Exception:
        try:
            client.close()
        except Exception:
            (logger or logging.getLogger(__name__)).debug(
                "Error stopping code sandbox after startup failure",
                exc_info=True,
            )
        raise
