from __future__ import annotations

import argparse
import json
import os
import sys


def _run_gc_cli(scope: str, argv: list[str]) -> int:
    """CLI handler for `phone-pilot [runs|cache] gc`."""
    is_cache = scope == "cache"
    prog = f"phone-pilot {scope} gc" if scope in ("runs", "cache") else "phone-pilot gc"
    p = argparse.ArgumentParser(
        prog=prog,
        description="Garbage-collect .recordings runs, standalone captures, temp staging, and WDA logs.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview candidate deletions and reclaimed space without modifying disk.",
    )
    p.add_argument(
        "--recordings-dir",
        default="",
        help="Explicit .recordings directory (defaults to current project or global cache).",
    )
    p.add_argument(
        "--all-projects",
        action="store_true",
        default=is_cache,
        help="Scan all ~/.cache/phone_pilot/*/.recordings and $AGENT_DOC_ROOT/*/.recordings roots.",
    )
    p.add_argument(
        "--max-days",
        type=float,
        default=None,
        help="Evict runs older than N days (default: 7; 0 disables age eviction).",
    )
    p.add_argument(
        "--max-mb",
        type=float,
        default=None,
        help="LRU quota cap in MB (overrides --max-gb; 0 disables size quota).",
    )
    p.add_argument(
        "--max-gb",
        type=float,
        default=None,
        help="LRU quota cap in GB (default: 1.0 single repo / 2.0 global).",
    )
    p.add_argument(
        "--empty-ttl-hours",
        type=float,
        default=None,
        help="Purge incomplete/empty aborted runs older than H hours (default: 2.0).",
    )
    p.add_argument(
        "--min-keep",
        type=int,
        default=None,
        help="Minimum recent completed runs to keep per project during age eviction (default: 3).",
    )
    p.add_argument(
        "--include-tmp",
        dest="include_tmp",
        action="store_true",
        default=is_cache,
        help="Also sweep stale /tmp pp-record-* / pp-log-* / pp-console-* staging artifacts.",
    )
    p.add_argument(
        "--no-tmp",
        dest="include_tmp",
        action="store_false",
        help="Skip sweeping /tmp staging artifacts.",
    )
    p.add_argument(
        "--include-wda",
        dest="include_wda",
        action="store_true",
        default=is_cache,
        help="Also sweep stale WDA DerivedData/Logs/Test and orphan Xcode DerivedData/temporary-*.",
    )
    p.add_argument(
        "--no-wda",
        dest="include_wda",
        action="store_false",
        help="Skip sweeping WDA DerivedData logs.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output.",
    )
    ns = p.parse_args(argv)

    max_total_mb = ns.max_mb
    if max_total_mb is None and ns.max_gb is not None:
        max_total_mb = float(ns.max_gb) * 1024.0

    from phone_pilot.core.storage_gc import run_storage_gc

    report = run_storage_gc(
        recordings_dir=ns.recordings_dir or None,
        all_projects=bool(ns.all_projects and not ns.recordings_dir),
        dry_run=bool(ns.dry_run),
        max_days=ns.max_days,
        max_total_mb=max_total_mb,
        empty_ttl_hours=ns.empty_ttl_hours,
        min_keep_runs=ns.min_keep,
        include_tmp=bool(ns.include_tmp),
        include_wda=bool(ns.include_wda),
    )

    if ns.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    mode_tag = "[DRY-RUN]" if report["dry_run"] else "[EXECUTED]"
    print(
        f"{mode_tag} phone-pilot {scope} gc | roots={len(report['roots'])} "
        f"| scanned={report['scanned_items']} | deleted={report['deleted_count']} "
        f"| kept={report['kept_count']} (active={report['active_protected_count']}, pinned={report['pinned_protected_count']}) "
        f"| reclaimed={report['reclaimed_mb']} MB"
    )
    for item in report["items"][:30]:
        sz_kb = round(int(item.get("size_bytes") or 0) / 1024.0, 1)
        print(f"  - [{item['reason']}] {item['path']} ({sz_kb} KB, {item.get('age_hours', 0)}h)")
    if len(report["items"]) > 30:
        print(f"  ... and {len(report['items']) - 30} more items")
    return 0


def main(argv: list[str] | None = None) -> int:
    """
    Start the MCP stdio server, run storage/cache GC, or generate telemetry dashboard.
    """
    raw_args = list(argv) if argv is not None else sys.argv[1:]

    if raw_args:
        cmd0 = raw_args[0]
        if cmd0 == "gc":
            return _run_gc_cli("cache", raw_args[1:])
        if cmd0 in ("runs", "cache"):
            if len(raw_args) >= 2 and raw_args[1] == "gc":
                return _run_gc_cli(cmd0, raw_args[2:])
            if len(raw_args) == 1 or raw_args[1] in ("-h", "--help"):
                return _run_gc_cli(cmd0, ["--help"])
        if cmd0 == "dashboard":
            p = argparse.ArgumentParser(
                prog="phone-pilot dashboard",
                description="Generate Telemetry & Scoring Dashboard HTML report.",
            )
            p.add_argument(
                "--output",
                default=".recordings/pp_dashboard.html",
                help="Dashboard HTML output path.",
            )
            p.add_argument(
                "--telemetry",
                default="",
                help="Path to telemetry JSONL file.",
            )
            p.add_argument(
                "--graph",
                default="",
                help="Optional UI knowledge graph JSON file to embed.",
            )
            ns = p.parse_args(raw_args[1:])
            from phone_pilot.core.telemetry.dashboard import DashboardGenerator

            gen = DashboardGenerator(telemetry_path=ns.telemetry or None)
            out = gen.generate_html(output_path=ns.output, graph_path=ns.graph or None)
            print(f"Phone Pilot Dashboard generated successfully: {out}")
            return 0

    p = argparse.ArgumentParser(
        description="Start phone-pilot MCP server (stdio by default), or run `gc` / `runs gc` / `cache gc` / `dashboard`."
    )
    p.add_argument(
        "--transport",
        default=os.environ.get("PHONE_PILOT_MCP_TRANSPORT", "stdio"),
        choices=["stdio"],
        help="MCP transport (currently only stdio is supported).",
    )
    ns = p.parse_args(raw_args)

    # Import at runtime to avoid import-time side effects for tooling.
    import phone_pilot.mcp.server as mcp

    mcp.run_server(transport=ns.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
