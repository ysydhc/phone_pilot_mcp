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


def _run_cov_cli(argv: list[str]) -> int:
    """CLI handler for `phone-pilot cov <collect|ping>`."""
    p = argparse.ArgumentParser(
        prog="phone-pilot cov",
        description="Collect and report real-device & merged Diff Code Coverage.",
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    p_ping = sub.add_parser("ping", help="Ping the companion probe `/pp/v1/ping` endpoint.")
    p_ping.add_argument("--host", default="127.0.0.1", help="Probe host (default: 127.0.0.1).")
    p_ping.add_argument("--port", type=int, default=18999, help="Probe port (default: 18999).")

    p_col = sub.add_parser("collect", help="Collect coverage, intersect with git diff, and render reports.")
    p_col.add_argument("--platform", default="android", choices=["android", "ios"], help="Target platform.")
    p_col.add_argument("--repo", default=".", help="Git repository path (default: current directory).")
    p_col.add_argument("--base", default="HEAD", help="Git base ref for `git diff -U0` (default: HEAD).")
    p_col.add_argument("--host", default="127.0.0.1", help="Probe host (default: 127.0.0.1).")
    p_col.add_argument("--port", type=int, default=18999, help="Probe port (default: 18999).")
    p_col.add_argument("--reset-probe", action="store_true", help="Reset device counters after dump.")
    p_col.add_argument("--exec-file", default="", help="Offline JaCoCo .exec file path.")
    p_col.add_argument("--profraw-file", default="", help="Offline LLVM .profraw file path.")
    p_col.add_argument("--jacoco-xml", default="", help="Offline JaCoCo XML file path.")
    p_col.add_argument("--lcov-file", default="", help="Offline LCOV file path (real-device E2E).")
    p_col.add_argument("--merge-lcov", default="", help="Unit test LCOV file to merge for dual metrics.")
    p_col.add_argument("--merge-jacoco-xml", default="", help="Unit test JaCoCo XML to merge.")
    p_col.add_argument("--class-dir", action="append", default=[], help="Compiled .class dir(s) for JaCoCo.")
    p_col.add_argument("--source-dir", action="append", default=[], help="Source dir(s) for JaCoCo.")
    p_col.add_argument("--binary", action="append", default=[], help="Mach-O executable/bundle path(s) for iOS llvm-cov (repeatable).")
    p_col.add_argument("--jacococli-jar", default="", help="Explicit path to jacococli.jar.")
    p_col.add_argument("--include-tests", action="store_true", help="Include unit/UI test source files in diff denominator.")
    p_col.add_argument("--no-untracked", action="store_true", help="Skip untracked new source files when diffing working tree.")
    p_col.add_argument("--out", default="", help="Output standalone HTML report path.")
    p_col.add_argument("--json-out", default="", help="Output structured JSON report path.")
    p_col.add_argument("--run-dir", default="", help="RunSession dir to save diff_coverage.json for 4-in-1 report.")
    p_col.add_argument("--min-diff-cov", type=float, default=0.0, help="Fail with exit 2 if merged diff %% < threshold.")
    p_col.add_argument("--json", action="store_true", help="Print full JSON report to stdout.")

    ns = p.parse_args(argv)
    from phone_pilot.core.diff_coverage import ProbeCoverageClient, collect_diff_coverage

    if ns.subcmd == "ping":
        res = ProbeCoverageClient(host=ns.host, port=ns.port).ping()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    bins = [b for b in (ns.binary or []) if str(b).strip()]
    report = collect_diff_coverage(
        repo_path=ns.repo,
        platform=ns.platform,
        base_ref=ns.base,
        host=ns.host,
        port=ns.port,
        reset_probe=bool(ns.reset_probe),
        exec_file=ns.exec_file or None,
        profraw_file=ns.profraw_file or None,
        jacoco_xml=ns.jacoco_xml or None,
        lcov_file=ns.lcov_file or None,
        merge_lcov=ns.merge_lcov or None,
        merge_jacoco_xml=ns.merge_jacoco_xml or None,
        class_dirs=ns.class_dir or None,
        source_dirs=ns.source_dir or None,
        binary_path=bins[0] if bins else None,
        extra_binaries=bins[1:] if len(bins) > 1 else None,
        jacococli_jar=ns.jacococli_jar or None,
        out_html=ns.out or None,
        out_json=ns.json_out or None,
        run_dir=ns.run_dir or None,
        include_untracked=(False if ns.no_untracked else None),
        exclude_tests=(not bool(ns.include_tests)),
    )

    if ns.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif not report.get("ok"):
        print(f"[ERROR] coverage collect failed ({report.get('stage')}): {report.get('error') or report.get('probe')}", file=sys.stderr)
        return 1
    elif not report.get("enabled", True):
        print(f"[SKIP] device coverage probe disabled: {report.get('probe', {}).get('reason', 'unknown')}")
        return 0
    else:
        s = report["summary"]
        print(
            f"[DIFF-COV] platform={report['platform']} | "
            f"E2E={s['e2e_diff_pct']}% ({s['e2e_covered_lines']}/{s['executable_lines']}) | "
            f"Merged={s['merged_diff_pct']}% ({s['merged_covered_lines']}/{s['executable_lines']}) | "
            f"Uncovered={s['uncovered_line_count']} lines ({s['uncovered_hunk_count']} hunks)"
        )
        if report.get("html_path"):
            print(f"  HTML: {report['html_path']}")
        if report.get("json_path"):
            print(f"  JSON: {report['json_path']}")

    if not report.get("ok"):
        return 1
    if report.get("enabled", True) and ns.min_diff_cov > 0:
        merged_pct = float((report.get("summary") or {}).get("merged_diff_pct", 0.0))
        if merged_pct < ns.min_diff_cov:
            return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    """
    Start the MCP stdio server, run storage/cache GC, coverage collector, or generate telemetry dashboard.
    """
    raw_args = list(argv) if argv is not None else sys.argv[1:]

    if raw_args:
        cmd0 = raw_args[0]
        if cmd0 == "cov":
            return _run_cov_cli(raw_args[1:])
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
                default="",
                help="Dashboard HTML output path (default: <PHONE_PILOT_HOME>/telemetry/pp_dashboard.html).",
            )
            p.add_argument(
                "--telemetry",
                default="",
                help="Path to telemetry JSONL file (default: <PHONE_PILOT_HOME>/telemetry/pp_telemetry.jsonl).",
            )
            p.add_argument(
                "--graph",
                default="",
                help="Optional UI knowledge graph JSON file to embed.",
            )
            ns = p.parse_args(raw_args[1:])
            from phone_pilot.core.telemetry.dashboard import DashboardGenerator

            gen = DashboardGenerator(telemetry_path=ns.telemetry or None)
            out = gen.generate_html(output_path=ns.output or None, graph_path=ns.graph or None)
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
