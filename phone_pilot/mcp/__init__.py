"""
MCP Server module - Model Context Protocol integration.

Provides unified MCP tools with phone_* prefix for multi-platform support.

Usage:
    # Run the server
    python -m phone_pilot.mcp.server

    # Or via mcp CLI
    mcp dev phone_pilot/mcp/server.py
"""

_LAZY_EXPORTS = ("mcp", "get_driver", "get_skills", "run_server")

__all__ = ["mcp", "get_driver", "get_skills", "run_server"]


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        import importlib

        srv = importlib.import_module("phone_pilot.mcp.server")
        val = getattr(srv, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
