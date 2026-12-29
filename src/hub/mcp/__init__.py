"""A local MCP server: an AI client starts it as a process, and it talks to the hub's REST API only.

``docs/clients/MCP.md`` describes how to install and use it.
"""

from __future__ import annotations

import sys


def main() -> None:
    """The command ``hdmi-hub-mcp``. Everything a person reads goes to stderr: stdout belongs to the protocol."""
    try:
        from .server import serve
    except ModuleNotFoundError as error:
        # Version 1 of the SDK has "mcp" but not the modules used here.
        if (error.name or "").split(".")[0] not in ("anyio", "mcp", "pydantic"):
            raise
        sys.exit('The MCP server needs the optional "mcp" packages. In the hub\'s folder run: pip install ".[mcp]"')
    serve()
