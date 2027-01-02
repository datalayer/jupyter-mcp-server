# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Lifecycle manager for code-sandboxes code sandboxes used by MCP tools.

This manager is intentionally independent from notebook/kernel management so that
agents can run code through sandbox backends as an alternative to Jupyter
kernels.
"""

from __future__ import annotations

import logging
from typing import Any

from code_sandboxes import CodeSandboxClient, SandboxNotFoundError, normalize_variant
from jupyter_mcp_server.config import JUPYTER_SERVER_VARIANT
from jupyter_mcp_server.utils import safe_extract_outputs

logger = logging.getLogger(__name__)

#: The mark the server leaves on a client whose sandbox its provider has ended
#: (`jupyter_mcp_server.sandbox_client`). A notebook can run on a sandbox of
#: this manager, and it is the same client: a cell that finds the sandbox
#: deleted is what tells this manager, and the other way round. The name is
#: written here rather than imported, so the extension still loads beside an
#: older server.
_GONE = "_mcp_gone"

#: The status `list_sandboxes` gives a sandbox its provider has ended.
EXPIRED = "expired"


class SandboxExpiredError(RuntimeError):
    """The sandbox of this name was ended by its provider.

    Not a `ValueError`, which is how an unknown name is said and what
    `use_sandbox` answers by looking the name up at the provider.
    """


class CodeSandboxManager:
    """Track launched sandboxes and optional active sandbox selection."""

    def __init__(self):
        self._sandboxes: dict[str, CodeSandboxClient] = {}
        self._active_name: str | None = None

    def launch(
        self,
        *,
        sandbox_name: str,
        variant: str,
        timeout: float,
        environment: str | None = None,
        environment_version: str | int | None = None,
        gpu: str | None = None,
        server_url: str | None = None,
        kernel_id: str | None = None,
        proxy_token: str | None = None,
        channels_url: str | None = None,
        token: str | None = None,
        run_url: str | None = None,
        python_version: str | None = None,
        snapshot_name: str | None = None,
        max_lifetime: float | None = None,
    ) -> dict[str, Any]:
        """Launch and register a new code sandbox."""
        # A name whose sandbox was ended by its provider is free again: what is
        # launched under it is its replacement.
        replaced = self._sandboxes.get(sandbox_name)
        if replaced is not None and self.expired_reason(replaced) is None:
            raise ValueError(f"Sandbox '{sandbox_name}' already exists.")
        if max_lifetime is not None and max_lifetime <= 0:
            raise ValueError(f"max_lifetime is {max_lifetime}: a number of seconds above 0.")

        # Read the way `code_sandboxes` reads it, so that a caller naming a
        # variant with an underscore or in capitals lands on the same branch
        # below as one naming it canonically.
        variant = normalize_variant(variant)
        # Decided once, so the two places that ask "was a snapshot wanted"
        # cannot answer differently. An empty string means the argument was
        # not given — the same reading `environment` and `gpu` get, and the
        # one the hosted gateway relies on when it turns its own empty
        # strings into `None`. Whitespace means the same and used to mean
        # something else: `"  "` is truthy, so it was refused on one variant
        # and handed to the Datalayer constructor as a snapshot name on the
        # other, where nothing can be called that and the caller found out
        # from two packages away.
        wanted_snapshot = (snapshot_name or "").strip()
        # A version pins which build of a user environment runs (PLAN_ENV.md,
        # D-2, E1-19). Read the way the snapshot is — an empty or blank value
        # means it was not given — but kept in the type it arrived as: the
        # platform reads a number as a version number and a string as a
        # version uid, so turning `2` into `"2"` here would change what is
        # asked for.
        wanted_version: str | int | None = (
            environment_version.strip() if isinstance(environment_version, str) else environment_version
        )
        if wanted_version in (None, ""):
            wanted_version = None
        create_kwargs: dict[str, Any] = {
            "variant": variant,
            "timeout": timeout,
            # The name the caller gave this sandbox, so the platform records
            # it too. Without it a sandbox is `welcome-sbx` here and
            # `sandbox-d786c04d` in the runtimes table, and nothing connects
            # the two — the same object appearing to be two.
            "name": sandbox_name,
        }
        if environment:
            create_kwargs["environment"] = environment
        if wanted_version is not None:
            create_kwargs["environment_version"] = wanted_version
        if gpu:
            create_kwargs["gpu"] = gpu
        if python_version and variant == "modal":
            create_kwargs["python_version"] = python_version

        if variant == "google-colab":
            if server_url:
                create_kwargs["server_url"] = server_url
            if kernel_id:
                create_kwargs["kernel_id"] = kernel_id
            if proxy_token:
                create_kwargs["proxy_token"] = proxy_token
            if channels_url:
                create_kwargs["channels_url"] = channels_url

        if variant == "kaggle":
            if server_url:
                create_kwargs["server_url"] = server_url
            if kernel_id:
                create_kwargs["kernel_id"] = kernel_id
            if channels_url:
                create_kwargs["channels_url"] = channels_url
            if token:
                create_kwargs["token"] = token

        if variant == JUPYTER_SERVER_VARIANT:
            if server_url:
                create_kwargs["server_url"] = server_url
            if kernel_id:
                create_kwargs["kernel_id"] = kernel_id
            if token:
                create_kwargs["token"] = token
            # Align with core behavior: creating through extension tools should
            # not silently reuse arbitrary existing kernels.
            create_kwargs["reuse_kernel"] = False

        if variant == "datalayer":
            if token:
                create_kwargs["token"] = token
            if run_url:
                create_kwargs["run_url"] = run_url
            # Start from a saved state rather than an empty one. Named per
            # variant rather than passed for all of them because a variant
            # that does not know the argument would take it as an unexpected
            # keyword and fail the launch — a caller who asked for a snapshot
            # on a backend without them should be told that, not handed a
            # TypeError from a constructor.
            if wanted_snapshot:
                create_kwargs["snapshot_name"] = wanted_snapshot

        if wanted_snapshot and variant != "datalayer":
            raise ValueError(
                f"Sandbox variant '{variant}' cannot start from a snapshot; "
                "only 'datalayer' can."
            )

        if wanted_version is not None and variant != "datalayer":
            # Said plainly, for the same reason a snapshot is: a caller who
            # pinned a version and got the provider's own latest image would
            # have no way of knowing, and the run would be unreproducible in
            # exactly the way pinning exists to prevent.
            raise ValueError(
                f"Sandbox variant '{variant}' has no environment versions; only 'datalayer' has. "
                "Launch it without environment_version, or name the datalayer variant."
            )

        sandbox = CodeSandboxClient.create(**create_kwargs)
        if max_lifetime is not None:
            # How long the provider keeps the sandbox, in seconds. Set on the
            # configuration the sandbox starts from: a provider reads it at
            # its start (on Datalayer it is the time reserved), and one the
            # caller did not give is the library's default.
            sandbox.config.max_lifetime = float(max_lifetime)
        sandbox.start()

        self._sandboxes[sandbox_name] = sandbox
        if self._active_name is None:
            self._active_name = sandbox_name
        if replaced is not None:
            try:
                replaced.stop()
            except Exception:
                logger.debug("Could not release the expired sandbox", exc_info=True)

        return self._serialize(sandbox_name, sandbox)

    @staticmethod
    def expired_reason(sandbox: Any) -> str | None:
        """What the provider said when it reported this sandbox ended, else ``None``.

        What an execution already learned: the provider is asked nothing.
        """
        reason = getattr(sandbox, _GONE, None)
        return reason if isinstance(reason, str) else None

    def _expired(self, sandbox_name: str, reason: str) -> SandboxExpiredError:
        return SandboxExpiredError(
            f"Sandbox '{sandbox_name}' has expired: {reason} Its session went with it, every "
            "variable, import and definition. To start a replacement under the same name, call "
            f"launch_sandbox with sandbox_name '{sandbox_name}'. To go back to Jupyter kernels, "
            "call use_sandbox with no name."
        )

    def attach(
        self,
        sandbox_name: str,
        *,
        variant: str = "datalayer",
        token: str | None = None,
        run_url: str | None = None,
    ) -> dict[str, Any]:
        """Register a sandbox this server did not launch, by its name.

        What `use_sandbox` reaches for when the name is not one this server
        launched: a sandbox somebody else shared, or one launched from
        another session. The sandbox is *borrowed* — terminating the client
        releases it and leaves the sandbox running for whoever owns it.

        Only the Datalayer variant can be attached: it is the one whose
        provider answers "which sandbox is this" by name. The lookup is made
        with `token`, or with the credential in the environment.
        """
        if sandbox_name in self._sandboxes:
            return self._serialize(sandbox_name, self._sandboxes[sandbox_name])
        if normalize_variant(variant) != "datalayer":
            raise ValueError(f"Sandbox variant '{variant}' cannot be attached by name; only 'datalayer' can.")
        from code_sandboxes import DatalayerSandbox  # noqa: PLC0415

        sandbox = CodeSandboxClient(
            DatalayerSandbox.from_id(sandbox_name, token=token, run_url=run_url),
            owns_sandbox=False,
        )
        sandbox.start()
        self._sandboxes[sandbox_name] = sandbox
        if self._active_name is None:
            self._active_name = sandbox_name
        return self._serialize(sandbox_name, sandbox)

    def list(self) -> list[dict[str, Any]]:
        """Return all known sandboxes with summary metadata."""
        return [
            self._serialize(name, sandbox)
            for name, sandbox in sorted(self._sandboxes.items(), key=lambda item: item[0])
        ]

    def terminate(self, sandbox_name: str) -> bool:
        """Terminate and unregister a sandbox."""
        sandbox = self._sandboxes.pop(sandbox_name, None)
        if sandbox is None:
            return False

        try:
            sandbox.stop()
        finally:
            if self._active_name == sandbox_name:
                self._active_name = next(iter(self._sandboxes.keys()), None)
        return True

    def terminate_all(self) -> None:
        """Terminate every tracked sandbox."""
        names = list(self._sandboxes.keys())
        for name in names:
            self.terminate(name)

    def use(self, sandbox_name: str | None) -> str | None:
        """Set active sandbox name. Passing None disables sandbox routing."""
        if sandbox_name is None or sandbox_name == "":
            self._active_name = None
            return None
        if sandbox_name not in self._sandboxes:
            raise ValueError(f"Sandbox '{sandbox_name}' not found.")
        reason = self.expired_reason(self._sandboxes[sandbox_name])
        if reason is not None:
            raise self._expired(sandbox_name, reason)
        self._active_name = sandbox_name
        return sandbox_name

    def get_active_name(self) -> str | None:
        return self._active_name

    def get_active(self):
        """The active sandbox's client, or ``None`` when none is selected."""
        if not self._active_name:
            return None
        return self._sandboxes.get(self._active_name)

    def execute_on_active(self, code: str, timeout: int) -> list[str | Any]:
        """Execute code on the active sandbox and return display-ready outputs.

        The code is sent once. A run that printed nothing has no outputs, and
        one whose sandbox turns out to be deleted is not sent again: it may
        have run before the sandbox ended.

        Raises:
            SandboxExpiredError: The provider has ended the sandbox. It stays
                selected, so that the code is never quietly run elsewhere.
        """
        if not self._active_name or self._active_name not in self._sandboxes:
            raise ValueError("No active sandbox selected.")
        return self.execute_on(self._active_name, code, timeout)

    def execute_on(self, sandbox_name: str, code: str, timeout: int) -> list[str | Any]:
        """Execute code on the sandbox of this name, as `execute_on_active` does."""
        sandbox = self._sandboxes.get(sandbox_name)
        if sandbox is None:
            raise ValueError(f"Sandbox '{sandbox_name}' not found.")
        reason = self.expired_reason(sandbox)
        if reason is not None:
            raise self._expired(sandbox_name, reason)
        try:
            return self._run(sandbox, code, timeout)
        except SandboxNotFoundError as error:
            setattr(sandbox, _GONE, str(error))
            raise SandboxExpiredError(
                f"{self._expired(sandbox_name, str(error))} The code was not sent again: it may "
                "have run, in whole or in part, before the sandbox ended."
            ) from error

    @staticmethod
    def _run(sandbox: CodeSandboxClient, code: str, timeout: int) -> list[str | Any]:
        """Run code on a sandbox, once."""
        # Streamed, to surface provider progress updates (for example Kaggle
        # batch status transitions).
        outputs: list[dict[str, Any]] = []
        for event in sandbox.execute_code_streaming(code, timeout=timeout):
            if hasattr(event, "line"):
                outputs.append(
                    {
                        "output_type": "stream",
                        "name": "stderr" if bool(getattr(event, "error", False)) else "stdout",
                        "text": f"{getattr(event, 'line', '')}\n",
                    }
                )
            elif hasattr(event, "data"):
                outputs.append(
                    {
                        "output_type": "execute_result"
                        if bool(getattr(event, "is_main_result", False))
                        else "display_data",
                        "data": getattr(event, "data", {}) or {},
                        "metadata": getattr(event, "extra", {}) or {},
                    }
                )
            elif hasattr(event, "name") and hasattr(event, "value"):
                traceback = (getattr(event, "traceback", "") or "").split("\n")
                if traceback == [""]:
                    traceback = []
                outputs.append(
                    {
                        "output_type": "error",
                        "ename": getattr(event, "name", "Error"),
                        "evalue": getattr(event, "value", ""),
                        "traceback": traceback,
                    }
                )

        return safe_extract_outputs(outputs)

    def _serialize(self, name: str, sandbox: CodeSandboxClient) -> dict[str, Any]:
        info = sandbox.info
        config = sandbox.config
        reason = self.expired_reason(sandbox)
        answer = {
            "name": name,
            "active": name == self._active_name,
            "sandbox_id": sandbox.id,
            "variant": getattr(info, "variant", None),
            "status": getattr(info, "status", None) if reason is None else EXPIRED,
            "environment": getattr(config, "environment", None) if config else None,
            "gpu": getattr(config, "gpu", None) if config else None,
        }
        if reason is not None:
            answer["status_reason"] = reason
        return answer
