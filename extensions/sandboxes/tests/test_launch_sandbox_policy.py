# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""What a caller may make `launch_sandbox` do without the operator opting in.

GHSA-qqgh-px6p-h8fm: `launch_sandbox` let a client (or a prompt-injected
agent) do the repoint `connect_to_jupyter` keeps behind `jupyter.connect`,
and fell back to the in-process `eval` variant, which runs code inside the
MCP server process with its environment.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from jupyter_mcp_sandboxes import extension
from jupyter_mcp_sandboxes.extension import resolve_launch_variant


def _connect(enabled: bool):
    return patch.object(extension, "capabilities_enabled", lambda name: enabled)


class TestCallerSuppliedEndpoints:
    @pytest.mark.parametrize(
        "argument", ["server_url", "kernel_id", "proxy_token", "channels_url"]
    )
    def test_are_refused_without_jupyter_connect(self, argument):
        with _connect(False), pytest.raises(PermissionError, match="jupyter.connect"):
            resolve_launch_variant("jupyter-server", "docker", **{argument: "x"})

    def test_are_allowed_when_the_operator_enabled_jupyter_connect(self):
        with _connect(True):
            assert (
                resolve_launch_variant(
                    "jupyter-server", "docker", server_url="http://host:8888"
                )
                == "jupyter-server"
            )

    def test_a_launch_without_them_needs_no_capability(self):
        with _connect(False):
            assert resolve_launch_variant("docker", "jupyter-server") == "docker"


class TestInProcessVariants:
    def test_eval_is_no_longer_the_implicit_fallback(self):
        with _connect(False), pytest.raises(PermissionError, match="no sandbox variant"):
            resolve_launch_variant(None, "jupyter-server")

    @pytest.mark.parametrize("variant", ["eval", "monty"])
    def test_a_caller_cannot_pick_one(self, variant):
        with _connect(True), pytest.raises(PermissionError, match="SANDBOX_VARIANT"):
            resolve_launch_variant(variant, "docker")

    @pytest.mark.parametrize("variant", ["eval", "monty"])
    def test_the_operator_can_configure_one(self, variant):
        with _connect(False):
            assert resolve_launch_variant(variant, variant) == variant
            assert resolve_launch_variant(None, variant) == variant

    def test_the_configured_variant_is_still_the_default(self):
        with _connect(False):
            assert resolve_launch_variant(None, "docker") == "docker"
