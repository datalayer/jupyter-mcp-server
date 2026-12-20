# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Floo code sandbox implementation.

`Floo <https://getfloo.com>`_ runs isolated code-execution sandboxes through
its API. The Python SDK, `floo-sandbox <https://pypi.org/project/floo-sandbox/>`_,
hands out a sandbox whose files live in a workspace (so reading and editing
them needs no machine) and attaches a micro-VM only while a command runs.

This provider mirrors the contract the other cloud providers in
`code-sandboxes` implement (it is modeled on the E2B and Modal providers):
`start` creates the sandbox, `run_code` executes one snippet, `stop`
terminates it. Each `run_code` call is a fresh `python3 -c` process in the
sandbox, so Python variables do not persist across calls; files written to
the sandbox do persist, because the sandbox keeps its workspace, env and id
between machines. Rich display outputs (figures, HTML) are not captured;
stdout, stderr and the exit code are.
"""

from __future__ import annotations

import os
import time
from typing import Any

from code_sandboxes.base import Sandbox, marks_execution
from code_sandboxes.exceptions import SandboxConfigurationError, SandboxNotStartedError
from code_sandboxes.models import (
    CodeError,
    Context,
    ExecutionResult,
    Logs,
    OutputHandler,
    OutputMessage,
    Result,
    SandboxConfig,
    SandboxInfo,
    SandboxStatus,
)

#: The Floo app (a named group of sandboxes) created sandboxes belong to,
#: unless the caller names another one through the sandbox environment.
DEFAULT_APP_NAME = "jupyter-mcp-server"

#: How long a sandbox lives when the config names no lifetime. The SDK's own
#: default for `Sandbox.create` is 300 seconds; a notebook session wants at
#: least that, and termination is explicit (`stop`) either way.
DEFAULT_SANDBOX_TIMEOUT = 300


class FlooSandbox(Sandbox):
    """A Floo sandbox, behind the variant-neutral `code-sandboxes` contract.

    Credentials come from the environment, the way the SDK reads them:
    `FLOO_API_KEY` is the Floo API key the SDK looks for, and `FLOO_KEY` is
    accepted as an alias (the name the rest of Floo's surfaces use). For a
    person's key, `FLOO_ORG_ID` names the org the sandbox is created in; a
    key that belongs to one org needs no org id.

    Example:
        with FlooSandbox() as sandbox:
            sandbox.run_code("print('hello from Floo')")
    """

    def __init__(
        self,
        config: SandboxConfig | None = None,
        *,
        app_name: str | None = None,
        **kwargs: Any,
    ):
        """Initialize the Floo sandbox.

        Args:
            config: Sandbox configuration. `timeout` is the per-execution
                timeout; a `sandbox_timeout` entry, when present, is the
                sandbox lifetime in seconds.
            app_name: Floo app the sandbox is created on. Defaults to
                `jupyter-mcp-server`.
            **kwargs: Additional arguments (ignored, for parity with the
                other providers' constructors).
        """
        super().__init__(config)
        del kwargs
        self._app_name = app_name or DEFAULT_APP_NAME
        self._sandbox: Any = None
        self._sandbox_id: str | None = None
        self._execution_count: dict[str, int] = {}

    def start(self) -> None:
        """Create the Floo sandbox this provider executes in."""
        if self._started:
            return

        try:
            import floo_sandbox
        except ImportError as exc:
            raise SandboxConfigurationError(
                'The Floo sandbox provider needs the floo-sandbox SDK: '
                'pip install "jupyter-mcp-server[floo]"'
            ) from exc

        # The SDK reads FLOO_API_KEY; Floo's other surfaces call the same
        # credential FLOO_KEY, so accept that name too rather than making a
        # caller set both.
        if not os.environ.get("FLOO_API_KEY") and os.environ.get("FLOO_KEY"):
            os.environ["FLOO_API_KEY"] = os.environ["FLOO_KEY"]
        if not os.environ.get("FLOO_API_KEY"):
            raise SandboxConfigurationError(
                "No Floo API key: set FLOO_API_KEY (or FLOO_KEY) to a Floo API key, "
                "and FLOO_ORG_ID to the org to create sandboxes in when the key "
                "belongs to a person rather than to one org."
            )

        app = floo_sandbox.App.lookup(self._app_name, create_if_missing=True)
        create_kwargs: dict[str, Any] = {
            "app": app,
            "image": floo_sandbox.Image.debian_slim(),
            "timeout": int(
                getattr(self.config, "sandbox_timeout", None) or DEFAULT_SANDBOX_TIMEOUT
            ),
        }
        if self.config.name:
            create_kwargs["name"] = self.config.name
        if self.config.env_vars:
            create_kwargs["env"] = dict(self.config.env_vars)
        if self.config.gpu:
            create_kwargs["gpu"] = self.config.gpu

        self._sandbox = floo_sandbox.Sandbox.create(**create_kwargs)
        self._sandbox_id = self._sandbox.object_id
        self._default_context = self.create_context("default")
        self._info = SandboxInfo(
            id=self._sandbox_id,
            variant="floo",
            status=SandboxStatus.RUNNING,
            created_at=time.time(),
            config=self.config,
            name=self.config.name,
        )
        self._started = True

    def stop(self) -> None:
        """Terminate the Floo sandbox and release it."""
        if not self._started:
            return
        try:
            if self._sandbox is not None:
                self._sandbox.terminate()
        finally:
            self._sandbox = None
            self._started = False
            if self._info:
                self._info.status = SandboxStatus.STOPPED

    @marks_execution
    def run_code(
        self,
        code: str,
        language: str = "python",
        context: Context | None = None,
        on_stdout: OutputHandler[OutputMessage] | None = None,
        on_stderr: OutputHandler[OutputMessage] | None = None,
        on_result: OutputHandler[Result] | None = None,
        on_error: OutputHandler[CodeError] | None = None,
        envs: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ExecutionResult:
        """Execute one Python snippet in the Floo sandbox.

        The snippet runs as a fresh `python3 -c` process, so it does not see
        variables from earlier calls; files it writes to the sandbox are
        still there for the next call. A non-zero exit is a code-level error
        (`code_error`), not an infrastructure failure.
        """
        if not self._started or self._sandbox is None:
            raise SandboxNotStartedError()
        if language != "python":
            raise ValueError(f"FlooSandbox only supports Python, got: {language}")
        del on_result

        ctx = context or self._default_context
        context_id = ctx.id if ctx is not None else None
        if context_id is not None:
            self._execution_count[context_id] = self._execution_count.get(context_id, 0) + 1

        started_at = time.time()
        exec_kwargs: dict[str, Any] = {}
        if timeout is not None:
            exec_kwargs["timeout"] = int(timeout)
        elif self.config.timeout:
            exec_kwargs["timeout"] = int(self.config.timeout)
        if envs:
            exec_kwargs["env"] = dict(envs)
        if self.config.working_dir:
            exec_kwargs["workdir"] = self.config.working_dir

        process = self._sandbox.exec("python3", "-c", code, **exec_kwargs)
        stdout_text = process.stdout.read()
        stderr_text = process.stderr.read()
        process.wait()
        returncode = process.returncode

        def _messages(text: str, *, error: bool) -> list[OutputMessage]:
            return [
                OutputMessage(line=line, timestamp=time.time(), error=error)
                for line in text.splitlines()
            ]

        stdout_messages = _messages(stdout_text, error=False)
        stderr_messages = _messages(stderr_text, error=True)
        if on_stdout is not None:
            for message in stdout_messages:
                on_stdout(message)
        if on_stderr is not None:
            for message in stderr_messages:
                on_stderr(message)

        code_error: CodeError | None = None
        if returncode != 0:
            lines = stderr_text.strip().splitlines()
            code_error = CodeError(
                name="SandboxExecutionError",
                value=lines[-1] if lines else f"python3 exited with code {returncode}",
                traceback=stderr_text,
            )
            if on_error is not None:
                on_error(code_error)

        return ExecutionResult(
            results=[],
            logs=Logs(stdout=stdout_messages, stderr=stderr_messages),
            execution_ok=True,
            code_error=code_error,
            execution_count=self._execution_count.get(context_id, 0) if context_id else 0,
            context_id=context_id,
            started_at=started_at,
            completed_at=time.time(),
            exit_code=returncode,
        )

    def _get_internal_variable(self, name: str, context: Context | None = None) -> Any:
        raise NotImplementedError(
            "FlooSandbox runs each snippet in a fresh process; read a variable by "
            f"running code, e.g. run_code(f'print({name})')."
        )

    def _set_internal_variable(
        self, name: str, value: Any, context: Context | None = None
    ) -> None:
        raise NotImplementedError(
            "FlooSandbox runs each snippet in a fresh process; set a variable by "
            f"running code, e.g. run_code(f'{name} = ...')."
        )
