#!/usr/bin/env python3
"""
MCP entrypoint for phone_touch.

This file is intentionally kept small for readability.
The full MCP implementation lives in:
  `phone_touch/mcp/server.py`

MCP / Cursor expects this module to export a FastMCP instance named `mcp`.
"""

from __future__ import annotations

# IMPORTANT:
# `mcp dev mcp_phone.py` will look for a FastMCP server object exported as `mcp`.
# Do not `import mcp` in this module, otherwise `mcp_phone.py:mcp` becomes the `mcp` module
# (not a FastMCP instance) and the CLI will error.
from phone_touch.mcp.server import mcp


if __name__ == "__main__":
    # For Cursor / MCP clients: run as a stdio server:
    #   uv run mcp_phone.py
    mcp.run(transport="stdio")
