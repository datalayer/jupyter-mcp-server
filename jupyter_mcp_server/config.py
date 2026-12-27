# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

import os

from code_sandboxes import normalize_variant
from pydantic import BaseModel, ConfigDict, Field, field_validator

#: The two names the notebook tools are offered under. The name is the choice
#: of how the shared notebooks are held: `notebooks-loro` opens them in Loro
#: rooms, `notebooks-yjs` in the Yjs rooms of jupyter-collaboration. One of
#: the two holds a notebook at a time: a server on the other one is refused
#: the room (close code 4009). There is no bare `notebooks`.
NOTEBOOKS_LORO = "notebooks-loro"
NOTEBOOKS_YJS = "notebooks-yjs"
NOTEBOOK_TOOLSETS = (NOTEBOOKS_LORO, NOTEBOOKS_YJS)
#: Environment variable naming the notebook toolset, one of the two above.
NOTEBOOK_TOOLSET_ENV = "JUPYTER_MCP_NOTEBOOK_TOOLSET"
#: What jupyter-nbmodel-client calls the backend of each toolset.
BACKEND_OF_TOOLSET = {NOTEBOOKS_LORO: "loro", NOTEBOOKS_YJS: "yjs"}


def known_notebook_toolset(value: str) -> str:
    """`value` when it names a notebook toolset; a `ValueError` naming the two
    otherwise. Nothing else is accepted: not `notebooks`, not `loro`."""
    if value not in NOTEBOOK_TOOLSETS:
        raise ValueError(
            f"There is no {value!r} notebook toolset: choose {NOTEBOOKS_LORO!r} "
            f"(Loro rooms, the default) or {NOTEBOOKS_YJS!r} (Yjs rooms)."
        )
    return value

#: The variant that is NOT routed through a sandbox client: the Jupyter
#: Server this MCP server is already talking to. Its canonical name in
#: `code_sandboxes` is `jupyter-server`; `jupyter` names nothing there.
JUPYTER_SERVER_VARIANT = "jupyter-server"


def caller_token() -> str | None:
    """The credential of the request being served, when there is one.

    Imported inside the function because :mod:`identity` is a small leaf
    module and this keeps the import graph acyclic; the cost is a dictionary
    lookup on an already-imported module.

    Never raises: a configuration read is not the place to fail a request, and
    "no caller" is the ordinary single-user case rather than an error.
    """
    try:
        from jupyter_mcp_server.identity import current_identity

        identity = current_identity()
    except Exception:  # noqa: BLE001 - absence of an identity is not a failure
        return None
    return (identity.token or None) if identity else None


class JupyterMCPConfig(BaseModel):
    """Singleton configuration object for Jupyter MCP Server."""

    # Transport configuration
    transport: str = Field(default="stdio", description="The transport to use for the MCP server")

    # Document backend configuration
    document_provider: str = Field(
        default="jupyter",
        description="Which backend holds the notebook documents: 'jupyter' or 'datalayer'",
    )

    notebook_toolset: str = Field(
        # Read from the environment when the config is built, so the Jupyter
        # extension and embedding hosts follow it without a flag of their own.
        default_factory=lambda: os.environ.get(NOTEBOOK_TOOLSET_ENV) or NOTEBOOKS_LORO,
        # What the environment names is checked like a value passed in.
        validate_default=True,
        description=(
            "The toolset the notebook tools are offered in, which is also how the "
            "shared notebooks are opened: 'notebooks-loro' (default), the Loro rooms "
            "of jupyter-server-nbmodel on a Jupyter server and of spacer on Datalayer, "
            "or 'notebooks-yjs', the Yjs rooms of jupyter-collaboration. It must be "
            "the one the document server holds the notebook in."
        ),
    )

    @field_validator("notebook_toolset")
    @classmethod
    def _known_notebook_toolset(cls, value: str) -> str:
        return known_notebook_toolset(value)

    @property
    def collaboration_backend(self) -> str:
        """The backend of the notebook toolset, as jupyter-nbmodel-client
        names it: `loro` or `yjs`. Read only: the toolset is the setting."""
        return BACKEND_OF_TOOLSET[self.notebook_toolset]

    # Code Sandbox configuration
    code_sandbox_url: str = Field(
        default="http://localhost:8888",
        description="The code sandbox URL to use, or 'local' for direct serverapp access",
    )
    start_new_code_sandbox: bool = Field(
        default=False, description="Start a new code sandbox or use an existing one"
    )
    code_sandbox_id: str | None = Field(default=None, description="The kernel ID to use")
    code_sandbox_token: str | None = Field(
        default=None, description="The code sandbox token to use for authentication"
    )
    code_sandbox_password: str | None = Field(
        default=None,
        description="Password for Jupyter server authentication (alternative to token)",
    )

    # Sandbox variant configuration
    sandbox_variant: str = Field(
        default=JUPYTER_SERVER_VARIANT,
        description=(
            "Code execution sandbox variant. 'jupyter-server' (default) uses the "
            "code-sandboxes Jupyter Server engine. Any other value "
            "('google-colab', 'kaggle', 'monty', 'modal', 'docker', 'eval', "
            "'daytona', 'e2b', 'coreweave', 'cloudflare', 'datalayer') routes "
            "execution through the code-sandboxes package. The spelling is not "
            "fussy: 'google_colab' and 'GOOGLE-COLAB' name the same variant."
        ),
    )
    code_sandbox_proxy_token: str | None = Field(
        default=None,
        description="Proxy token for the Google Colab sandbox variant (colab-runtime-proxy-token).",
    )
    code_sandbox_channels_url: str | None = Field(
        default=None,
        description=(
            "For the 'google-colab' and 'kaggle' sandbox "
            "variants, the WebSocket "
            "channels URL of a running notebook session. When set, server_url "
            "and kernel_id are parsed from it."
        ),
    )
    sandbox_environment: str | None = Field(
        default=None,
        description="Environment name for cloud sandboxes (e.g. Datalayer/Modal).",
    )
    sandbox_gpu: str | None = Field(
        default=None,
        description=(
            "GPU flavor / accelerator for sandbox engines that support it. "
            "Examples: Modal/Datalayer -> T4, A10G, A100, H100; "
            "Daytona -> H100, H200, RTX-4090; CoreWeave -> H100; "
            "Kaggle batch -> NvidiaTeslaT4, NvidiaTeslaP100 (aliases T4/P100)."
        ),
    )

    # Document configuration
    document_url: str | None = Field(
        default=None,
        description=(
            "The document URL to use, or 'local' for direct serverapp access. "
            "Falls back to code_sandbox_url when unset."
        ),
    )
    document_id: str | None = Field(
        default=None,
        description=(
            "The document id to use. Optional - if omitted, can list and select "
            "notebooks interactively"
        ),
    )
    document_token: str | None = Field(
        default=None, description="The document token to use for authentication"
    )
    document_password: str | None = Field(
        default=None,
        description="Password for Jupyter document server authentication (alternative to token)",
    )

    # Server configuration
    port: int = Field(default=4040, description="The port to use for the Streamable HTTP transport")
    jupyterlab: bool = Field(default=True, description="Enable JupyterLab mode (defaults to True)")
    open_notebook_in_ui: bool = Field(
        default=False,
        description=(
            "Open the notebook in the JupyterLab UI when using it, which activates "
            "its tab (defaults to False)"
        ),
    )
    allowed_jupyter_mcp_tools: str = Field(
        default="notebook_run-all-cells,notebook_get-selected-cell",
        description="Comma-separated list of jupyter-mcp-tools to enable",
    )
    jupyter_mcp_tools_timeout: int = Field(
        default=5,
        gt=0,
        description=(
            "Seconds to wait for jupyter-mcp-tools to answer a tools query. "
            "Deployments with many JupyterLab commands need more than a few "
            "seconds; the default stays at 5 so a missing frontend still fails fast."
        ),
    )
    reconnect_interval: int = Field(
        default=0,
        description=(
            "Seconds to wait before reconnecting a dropped WebSocket connection "
            "to the kernel. 0 disables auto-reconnect."
        ),
    )

    # Execution timeout configuration
    execution_timeout: int = Field(
        default=120, gt=0, description="Default timeout in seconds for code execution."
    )
    max_execution_timeout: int = Field(
        default=3600, gt=0, description="Maximum allowed timeout in seconds for code execution."
    )
    execute_via_http: bool = Field(
        # Read from the environment by default so a deployment can turn it on
        # with JUPYTER_MCP_EXECUTE_VIA_HTTP without threading a flag through
        # every set_config caller; an explicit set_config(execute_via_http=...)
        # still wins. Evaluated per-construction, so the env is read when the
        # worker builds its config, not at import time.
        default_factory=lambda: _get_env_bool("JUPYTER_MCP_EXECUTE_VIA_HTTP", False),
        description=(
            "In MCP_SERVER mode, run cell execution through the runtime's own "
            "HTTP /api/kernels/{id}/execute route instead of driving the kernel "
            "from this worker. The runtime then writes the outputs into the "
            "collaborative document server-side, so a run's outputs survive the "
            "loss of this worker. Only the default 'jupyter-server' variant has "
            "that route; other sandbox variants ignore the flag and keep the "
            "WebSocket path. Off by default; set JUPYTER_MCP_EXECUTE_VIA_HTTP."
        ),
    )

    model_config = ConfigDict(validate_assignment=True, arbitrary_types_allowed=True)

    def is_local_document(self) -> bool:
        """Check if document URL is set to local."""
        return self.document_url == "local"

    # When document_url is unset, the document server is the code sandbox server.
    # These resolvers keep that fallback rule in one place; consumers that need an
    # actual endpoint call them, while split decisions ("did the operator ask for a
    # separate document server?") keep reading the raw fields.
    def resolved_document_url(self) -> str:
        """Document server URL, falling back to the code sandbox server when unset."""
        return self.document_url or self.code_sandbox_url

    def resolved_document_token(self) -> str | None:
        """Document server token; follows code_sandbox_token when document_url is unset.

        The credential of the caller being served wins over the configured
        one. A single-user server configures a token once and every request
        uses it; a server accepting many users cannot do that, because the
        configured token belongs to one person and would then act for
        everyone. Reading it here rather than at each call site means a tool
        cannot forget to ask.
        """
        return caller_token() or self.configured_document_token()

    def configured_document_token(self) -> str | None:
        """Document server token as configured, without the caller's.

        What the server was started with, for the places that must remember a
        token rather than resolve one per request.
        """
        return self.code_sandbox_token if not self.document_url else self.document_token

    def resolved_code_sandbox_token(self) -> str | None:
        """Code sandbox token, with the caller's credential taking precedence.

        The same rule as the document token, for the server that runs code.
        """
        return caller_token() or self.code_sandbox_token

    def is_local_code_sandbox(self) -> bool:
        """Check if code sandbox URL is set to local."""
        return self.code_sandbox_url == "local"

    def uses_sandbox_variant(self) -> bool:
        """Check if execution should be routed through code-sandboxes.

        Any sandbox variant other than the default 'jupyter-server' is served
        by the code-sandboxes package via a sandbox-backed kernel client.

        Read through `code_sandboxes`' own `normalize_variant`, so the answer
        does not depend on whether the value was written with a dash, an
        underscore or in capitals, and so this package and that one always
        agree on which variant a name means.
        """
        variant = self.sandbox_variant or JUPYTER_SERVER_VARIANT
        return normalize_variant(variant) != JUPYTER_SERVER_VARIANT

    def is_jupyterlab_mode(self) -> bool:
        """Check if JupyterLab mode is enabled."""
        return self.jupyterlab

    def get_allowed_jupyter_mcp_tools(self) -> list[str]:
        """Get allowed jupyter mcp tools as a list."""
        if not self.allowed_jupyter_mcp_tools:
            return []
        return [tool.strip() for tool in self.allowed_jupyter_mcp_tools.split(",") if tool.strip()]


def _get_env_bool(env_name: str, default_value: bool = True) -> bool:
    """
    Get boolean value from environment variable, supporting multiple formats.

    Args:
        env_name: Environment variable name
        default_value: Default value

    Returns:
        bool: Boolean value
    """
    env_value = os.getenv(env_name)
    if env_value is None:
        return default_value

    # Supported true value formats
    true_values = {"true", "1", "yes", "on", "enable", "enabled"}
    # Supported false value formats
    false_values = {"false", "0", "no", "off", "disable", "disabled"}

    env_value_lower = env_value.lower().strip()

    if env_value_lower in true_values:
        return True
    elif env_value_lower in false_values:
        return False
    else:
        return default_value


# Singleton instance
_config_instance: JupyterMCPConfig | None = None
# Multimodal Output Configuration
# Environment variable controls whether to return actual image content or text placeholder
ALLOW_IMG_OUTPUT: bool = _get_env_bool("ALLOW_IMG_OUTPUT", True)


def get_config() -> JupyterMCPConfig:
    """Get the singleton configuration instance."""
    global _config_instance
    if _config_instance is None:
        _config_instance = JupyterMCPConfig()
    return _config_instance


def set_config(**kwargs) -> JupyterMCPConfig:
    """Set configuration values and return the config instance.

    Automatically handles string representations of None by removing them from kwargs,
    allowing defaults to be used instead. This handles cases where environment variables
    or MCP clients pass "None" as a string.
    """

    def should_skip(value):
        """Check if value is a string representation of None that should be skipped."""
        return isinstance(value, str) and value.lower() in ("none", "null", "")

    # Filter out string "None" values and let defaults be used instead
    # For optional fields (tokens, code_sandbox_id, document_id), convert to actual None
    normalized_kwargs = {}
    for key, value in kwargs.items():
        if should_skip(value):
            # For optional fields, set to None; for required fields, skip (use default)
            if key in (
                "code_sandbox_token",
                "document_token",
                "code_sandbox_id",
                "document_id",
                "code_sandbox_password",
                "document_password",
            ):
                normalized_kwargs[key] = None
            # For required string fields like code_sandbox_url, document_url, skip the key
            # to let the default value be used
            # Do nothing - skip this key
        else:
            normalized_kwargs[key] = value

    global _config_instance
    if _config_instance is None:
        _config_instance = JupyterMCPConfig(**normalized_kwargs)
    else:
        for key, value in normalized_kwargs.items():
            if hasattr(_config_instance, key):
                setattr(_config_instance, key, value)
    return _config_instance


def reset_config() -> JupyterMCPConfig:
    """Reset configuration to defaults."""
    global _config_instance
    _config_instance = JupyterMCPConfig()
    return _config_instance
