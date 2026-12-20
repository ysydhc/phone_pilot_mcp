#!/usr/bin/env python3
"""Synchronize or verify embedded core tool schemas for Rust `pp-mcp-stdio`.

Usage:
    python scripts/sync_mcp_stdio_schemas.py           # write adapters/pp-mcp-stdio/src/core_tools.json
    python scripts/sync_mcp_stdio_schemas.py --check   # exit 1 if embedded JSON drifts from server.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def collect_python_core_tools() -> list[dict]:
    """Return the exact default `tools/list` entries exposed by `phone_pilot.mcp.server`."""
    os.environ.pop("PHONE_PILOT_LOAD_ALL_TOOLS", None)
    root = _repo_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from phone_pilot.mcp.server import mcp

    raw_tools = mcp.list_tools()
    if asyncio.iscoroutine(raw_tools):
        raw_tools = asyncio.run(raw_tools)

    items: list[dict] = []
    for t in raw_tools:
        if hasattr(t, "model_dump"):
            dumped = t.model_dump(by_alias=True, exclude_none=True)
        else:
            dumped = dict(t)
        # Normalize to exact MCP wire fields emitted by stdio server
        entry: dict = {
            "name": dumped["name"],
            "description": dumped.get("description", ""),
            "inputSchema": dumped["inputSchema"],
        }
        if "annotations" in dumped:
            entry["annotations"] = dumped["annotations"]
        if "outputSchema" in dumped:
            entry["outputSchema"] = dumped["outputSchema"]
        items.append(entry)
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify core_tools.json matches Python server without modifying files.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional custom output path (defaults to adapters/pp-mcp-stdio/src/core_tools.json).",
    )
    args = parser.parse_args(argv)

    root = _repo_root()
    out_path = (
        Path(args.output).resolve()
        if args.output
        else root / "adapters" / "pp-mcp-stdio" / "src" / "core_tools.json"
    )

    tools = collect_python_core_tools()
    rendered = json.dumps(tools, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    if args.check:
        if not out_path.is_file():
            print(f"ERROR: missing schema file: {out_path}", file=sys.stderr)
            return 1
        existing = json.loads(out_path.read_text(encoding="utf-8"))
        expected = json.loads(rendered)
        if existing != expected:
            print(
                "ERROR: adapters/pp-mcp-stdio/src/core_tools.json is out of sync with phone_pilot.mcp.server.\n"
                "Run `python scripts/sync_mcp_stdio_schemas.py` to regenerate.",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(tools)} core tools match {out_path}")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Synced {len(tools)} core tool schemas -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
