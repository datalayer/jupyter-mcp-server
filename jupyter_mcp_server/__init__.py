# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Jupyter MCP Server."""

from jupyter_mcp_server.__version__ import __version__


def _jupyter_server_extension_points():
    """The Jupyter Server extension of this package.

    Jupyter Server calls this when it loads the extension. The extension is
    imported here and not with the package: it brings Jupyter Server with it,
    which the standalone server does not use and should not wait for at each
    start.
    """
    from jupyter_mcp_server.jupyter_extension.extension import (
        _jupyter_server_extension_points as extension_points,
    )

    return extension_points()


__all__ = [
    "__version__",
    "_jupyter_server_extension_points",
]
