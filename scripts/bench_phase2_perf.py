#!/usr/bin/env python3
"""End-to-end Phase 2 performance benchmark for `phone_pilot` & Rust `pp-mcp-stdio`.

Compares a baseline checkout (`--baseline-repo`, e.g. master @ c2691fbd) against
the optimized checkout (`--optimized-repo`, defaults to this repo root) across:
1. Idle MCP stdio session handshake latency, 1-session RSS, and 10-concurrent-session RSS
   (Baseline Python vs Optimized Python vs Rust `pp-mcp-stdio`).
2. Rust `pp-mcp-stdio` first `tools/call` lazy-spawn latency, dynamic `phone_discover_tools`
   unlock + `tools/list` roundtrip, and warm consecutive `tools/call` latency.
3. Pure Python 4 hotspots:
   - `phone_pilot.mcp.server` & `template.py` cold import module count + RSS + latency
   - `_encode_screenshot_b64` on 1080x2400 PNG & JPEG screenshots
   - `template.py` 8-scale `auto` + `_match_template_shape` matching on 1080x2400 screen
   - `scene_restore._apk_preflight` peak heap (`tracemalloc`) & latency on 32MB APK
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


def _rss_mb_of_pid(pid: int) -> float:
    proc = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    return round(int(raw) / 1024.0, 2) if raw.isdigit() else 0.0


def _env_for_repo(repo: Path, python_bin: str, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PHONE_PILOT_LOAD_ALL_TOOLS", None)
    env.pop("PP_USE_PYTHON_MCP", None)
    env.pop("PHONE_PILOT_EAGER_IMPORTS", None)
    env["PYTHONPATH"] = str(repo)
    env["PP_REPO_ROOT"] = str(repo)
    env["PP_PYTHON"] = python_bin
    env["PYTHONUNBUFFERED"] = "1"
    for k, v in extra.items():
        env[k] = v
    return env


def _bench_mcp_idle_and_10x(cmd: list[str], env: dict[str, str], runs: int = 5) -> dict:
    handshake_ms: list[float] = []
    single_rss_mb: list[float] = []

    init_line = (
        json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "bench", "version": "1.0"},
            },
        })
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )

    for _ in range(runs):
        t0 = time.perf_counter()
        p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env
        )
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(init_line)
        p.stdin.flush()
        _ = p.stdout.readline()
        tools_line = p.stdout.readline()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert '"tools"' in tools_line
        rss = _rss_mb_of_pid(p.pid)
        p.stdin.close()
        p.wait(timeout=5)
        handshake_ms.append(dt_ms)
        single_rss_mb.append(rss)

    # Spawn 10 concurrent idle MCP sessions simultaneously and sum real OS RSS
    procs: list[subprocess.Popen] = []
    try:
        for _ in range(10):
            p = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env
            )
            assert p.stdin is not None
            p.stdin.write(init_line)
            p.stdin.flush()
            procs.append(p)
        for p in procs:
            assert p.stdout is not None
            _ = p.stdout.readline()
            _ = p.stdout.readline()
        time.sleep(0.05)
        ten_rss_list = [_rss_mb_of_pid(p.pid) for p in procs]
        ten_total_rss_mb = round(sum(ten_rss_list), 2)
    finally:
        for p in procs:
            if p.stdin:
                try:
                    p.stdin.close()
                except Exception:
                    pass
        for p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()

    return {
        "handshake_median_ms": round(statistics.median(handshake_ms), 2),
        "handshake_p95_ms": round(max(handshake_ms), 2),
        "single_rss_median_mb": round(statistics.median(single_rss_mb), 2),
        "ten_sessions_total_rss_mb": ten_total_rss_mb,
    }


def _bench_rust_stateful_flow(rust_bin: Path, env: dict[str, str], warm_iters: int = 20) -> dict:
    p = subprocess.Popen(
        [str(rust_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=env,
    )
    try:
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "b", "version": "1"}},
            })
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
        )
        p.stdin.flush()
        _ = p.stdout.readline()
        pre_call_rss = _rss_mb_of_pid(p.pid)

        # 1. First tools/call -> triggers lazy Python spawn + silent handshake + notifications/tools/list_changed
        t_lazy0 = time.perf_counter()
        p.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "phone_discover_tools", "arguments": {"category": "recording,script_record"}},
            })
            + "\n"
        )
        p.stdin.flush()
        saw_notif = False
        while True:
            msg = json.loads(p.stdout.readline())
            if msg.get("method") == "notifications/tools/list_changed":
                saw_notif = True
            elif msg.get("id") == 2:
                break
        lazy_first_call_ms = round((time.perf_counter() - t_lazy0) * 1000.0, 2)

        # 2. Dynamic tools/list after discover_tools
        t_list0 = time.perf_counter()
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}) + "\n")
        p.stdin.flush()
        tools_after = json.loads(p.stdout.readline())["result"]["tools"]
        unlocked_list_ms = round((time.perf_counter() - t_list0) * 1000.0, 2)

        # 3. Warm consecutive stateful tools/call
        warm_samples: list[float] = []
        for idx in range(warm_iters):
            req_id = 100 + idx
            t_w0 = time.perf_counter()
            p.stdin.write(
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "phone_record_script_status", "arguments": {}},
                })
                + "\n"
            )
            p.stdin.flush()
            resp = json.loads(p.stdout.readline())
            assert resp.get("id") == req_id
            warm_samples.append((time.perf_counter() - t_w0) * 1000.0)

        p.stdin.close()
        p.wait(timeout=5)
        return {
            "pre_call_proxy_rss_mb": pre_call_rss,
            "first_lazy_call_ms": lazy_first_call_ms,
            "list_changed_notification_received": saw_notif,
            "unlocked_tools_count": len(tools_after),
            "unlocked_tools_list_ms": unlocked_list_ms,
            "warm_call_median_ms": round(statistics.median(warm_samples), 2),
        }
    finally:
        if p.poll() is None:
            p.kill()


def _bench_python_hotspots_in_repo(repo: Path, python_bin: str, apk_file: Path, png_file: Path, jpg_file: Path) -> dict:
    env = _env_for_repo(repo, python_bin)
    # 1. Cold import of phone_pilot.mcp.server (1 warmup for .pyc + median of 5 runs)
    srv_probe = (
        "import json, resource, sys, time; "
        "t0 = time.perf_counter(); "
        "import phone_pilot.mcp.server; "
        "dt = (time.perf_counter() - t0) * 1000.0; "
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024); "
        "print(json.dumps({'import_ms': round(dt, 2), 'modules': len(sys.modules), 'rss_mb': round(rss, 2)}))"
    )
    subprocess.check_output([python_bin, "-c", srv_probe], text=True, env=env)
    srv_runs = [
        json.loads(subprocess.check_output([python_bin, "-c", srv_probe], text=True, env=env).strip())
        for _ in range(5)
    ]
    srv_stats = {
        "import_ms": round(statistics.median([r["import_ms"] for r in srv_runs]), 2),
        "modules": srv_runs[0]["modules"],
        "rss_mb": round(statistics.median([r["rss_mb"] for r in srv_runs]), 2),
    }

    # 2. Cold import of phone_pilot.extensions.vision.template (1 warmup + median of 5 runs)
    tpl_probe = (
        "import json, resource, sys, time; "
        "t0 = time.perf_counter(); "
        "import phone_pilot.extensions.vision.template; "
        "dt = (time.perf_counter() - t0) * 1000.0; "
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024); "
        "print(json.dumps({'import_ms': round(dt, 2), 'modules': len(sys.modules), 'rss_mb': round(rss, 2), 'numpy_loaded': 'numpy' in sys.modules}))"
    )
    subprocess.check_output([python_bin, "-c", tpl_probe], text=True, env=env)
    tpl_runs = [
        json.loads(subprocess.check_output([python_bin, "-c", tpl_probe], text=True, env=env).strip())
        for _ in range(5)
    ]
    tpl_stats = {
        "import_ms": round(statistics.median([r["import_ms"] for r in tpl_runs]), 2),
        "modules": tpl_runs[0]["modules"],
        "rss_mb": round(statistics.median([r["rss_mb"] for r in tpl_runs]), 2),
        "numpy_loaded": tpl_runs[0]["numpy_loaded"],
    }

    # 3. Runtime microbenchmarks (_encode_screenshot_b64, template matching, APK preflight)
    micro_code = f"""
import hashlib, json, pathlib, statistics, time, tracemalloc
import cv2, numpy as np
from phone_pilot.mcp._page_state_tools import _encode_screenshot_b64
from phone_pilot.extensions.vision.template import _match_template_shape, encode_bgr_to_png_bytes, match_template
from phone_pilot.core import scene_restore as scene

png_bytes = pathlib.Path({str(png_file)!r}).read_bytes()
jpg_bytes = pathlib.Path({str(jpg_file)!r}).read_bytes()

# Warmup + 15 runs of _encode_screenshot_b64 (1080x2400 PNG & JPEG -> downscaled JPEG)
_encode_screenshot_b64(png_bytes, compress=True, max_side=720, quality=75)
_encode_screenshot_b64(jpg_bytes, compress=True, max_side=720, quality=75)
png_times = []
jpg_times = []
for _ in range(15):
    t0 = time.perf_counter()
    _encode_screenshot_b64(png_bytes, compress=True, max_side=720, quality=75)
    png_times.append((time.perf_counter() - t0) * 1000.0)
    t1 = time.perf_counter()
    _encode_screenshot_b64(jpg_bytes, compress=True, max_side=720, quality=75)
    jpg_times.append((time.perf_counter() - t1) * 1000.0)

# Multi-scale template matching (1080x2400 screen, 96x96 icon, 8 scales, auto fallback to shape)
rng = np.random.default_rng(42)
screen = rng.integers(200, 245, size=(2400, 1080, 3), dtype=np.uint8)
tmpl = np.full((96, 96, 3), 235, dtype=np.uint8)
cv2.rectangle(tmpl, (10, 10), (86, 86), (30, 60, 190), 4)
cv2.circle(tmpl, (48, 48), 18, (190, 40, 40), -1)
# Place scaled (1.15x) target so auto mode exercises Step 1 -> Step 2 multi-scale
scaled = cv2.resize(tmpl, (110, 110))
screen[900:1010, 420:530] = scaled
s_png = encode_bgr_to_png_bytes(screen)
t_png = encode_bgr_to_png_bytes(tmpl)

auto_times = []
shape_times = []
scales8 = [0.9, 0.95, 1.0, 1.05, 1.1, 1.15, 1.2, 1.25]
for _ in range(8):
    t0 = time.perf_counter()
    r = match_template(s_png, t_png, threshold=0.92, grayscale=True, method="auto", max_results=3)
    auto_times.append((time.perf_counter() - t0) * 1000.0)
    assert r["ok"] and r["count"] >= 1
    t1 = time.perf_counter()
    sb, _ = _match_template_shape(screen_bgr=screen, tmpl_bgr=tmpl, threshold=0.65, roi=None, scales=scales8, max_results=3)
    shape_times.append((time.perf_counter() - t1) * 1000.0)

# APK SHA256 + Manifest preflight peak heap (32MB APK)
apk_p = pathlib.Path({str(apk_file)!r})
digest = hashlib.sha256(apk_p.read_bytes()).hexdigest()
import os
os.environ["PHONE_PILOT_SCENE_ALLOW_PERMISSIONS"] = "1"
tracemalloc.start()
t_apk0 = time.perf_counter()
try:
    scene._apk_preflight(apk_p, "com.example.bench", digest)
except TypeError:
    raw = apk_p.read_bytes()
    scene._apk_preflight(raw, "com.example.bench", digest)
apk_ms = (time.perf_counter() - t_apk0) * 1000.0
_, peak_bytes = tracemalloc.get_traced_memory()
tracemalloc.stop()

print(json.dumps({{
    "encode_png_1080x2400_ms": round(statistics.median(png_times), 2),
    "encode_jpg_1080x2400_ms": round(statistics.median(jpg_times), 2),
    "template_auto_8scale_ms": round(statistics.median(auto_times), 2),
    "template_shape_8scale_ms": round(statistics.median(shape_times), 2),
    "apk_32mb_preflight_ms": round(apk_ms, 2),
    "apk_32mb_peak_heap_kb": round(peak_bytes / 1024.0, 2),
}}))
"""
    micro_stats = json.loads(subprocess.check_output([python_bin, "-c", micro_code], text=True, env=env).strip())
    return {"server_import": srv_stats, "template_import": tpl_stats, "hotspots": micro_stats}


def main(argv: list[str] | None = None) -> int:
    opt_default = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline-repo", required=True, help="Path to baseline phone_pilot checkout.")
    p.add_argument("--optimized-repo", default=str(opt_default), help="Path to optimized phone_pilot checkout.")
    p.add_argument("--python", default=sys.executable, help="Python interpreter for benchmarks.")
    p.add_argument("--out-dir", default="/tmp/opencode", help="Directory for output JSON reports.")
    args = p.parse_args(argv)

    base_repo = Path(args.baseline_repo).resolve()
    opt_repo = Path(args.optimized_repo).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    rust_bin = opt_repo / "adapters" / "pp-mcp-stdio" / "target" / "release" / "pp-mcp-stdio"

    with tempfile.TemporaryDirectory(prefix="pp_bench_fixtures_") as tmp_s:
        tmp = Path(tmp_s)
        from PIL import Image
        import numpy as np

        rng = np.random.default_rng(7)
        arr = rng.integers(0, 255, size=(2400, 1080, 4), dtype=np.uint8)
        arr[:, :, 3] = 255
        img_rgba = Image.fromarray(arr, mode="RGBA")
        png_file = tmp / "shot_1080x2400.png"
        jpg_file = tmp / "shot_1080x2400.jpg"
        img_rgba.save(png_file, format="PNG", compress_level=1)
        img_rgba.convert("RGB").save(jpg_file, format="JPEG", quality=92)

        apk_file = tmp / "bench_32mb.apk"
        manifest_bytes = (
            b'<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.bench">'
            b'<application android:debuggable="true" /></manifest>'
        )
        with zipfile.ZipFile(apk_file, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("AndroidManifest.xml", manifest_bytes)
            zf.writestr("classes.dex", os.urandom(32 * 1024 * 1024))

        base_mcp = _bench_mcp_idle_and_10x(
            [args.python, "-m", "phone_pilot.mcp.server"], _env_for_repo(base_repo, args.python)
        )
        opt_py_mcp = _bench_mcp_idle_and_10x(
            [args.python, "-m", "phone_pilot.mcp.server"], _env_for_repo(opt_repo, args.python)
        )
        rust_mcp = _bench_mcp_idle_and_10x([str(rust_bin)], _env_for_repo(opt_repo, args.python))
        rust_stateful = _bench_rust_stateful_flow(rust_bin, _env_for_repo(opt_repo, args.python))

        base_hot = _bench_python_hotspots_in_repo(base_repo, args.python, apk_file, png_file, jpg_file)
        opt_hot = _bench_python_hotspots_in_repo(opt_repo, args.python, apk_file, png_file, jpg_file)

    summary = {
        "rust_binary_kb": round(rust_bin.stat().st_size / 1024.0, 1),
        "mcp_idle": {
            "baseline_python": base_mcp,
            "optimized_python": opt_py_mcp,
            "rust_pp_mcp_stdio": rust_mcp,
        },
        "rust_stateful_flow": rust_stateful,
        "python_before": base_hot,
        "python_after": opt_hot,
    }

    bench_rows = [
        {
            "name": "MCP 单会话常驻内存 RSS (Python -> Rust 薄壳)",
            "before": base_mcp["single_rss_median_mb"],
            "after": rust_mcp["single_rss_median_mb"],
            "unit": "MB",
            "better": "lower",
            "context": f"纯 Python 优化后为 {opt_py_mcp['single_rss_median_mb']} MB",
        },
        {
            "name": "10 并发空闲会话总物理内存 RSS",
            "before": base_mcp["ten_sessions_total_rss_mb"],
            "after": rust_mcp["ten_sessions_total_rss_mb"],
            "unit": "MB",
            "better": "lower",
            "context": f"省下 {round(base_mcp['ten_sessions_total_rss_mb'] - rust_mcp['ten_sessions_total_rss_mb'], 1)} MB 常驻内存",
        },
        {
            "name": "MCP 冷启动握手 + tools/list 延迟",
            "before": base_mcp["handshake_median_ms"],
            "after": rust_mcp["handshake_median_ms"],
            "unit": "ms",
            "better": "lower",
            "context": f"懒拉起首调 {rust_stateful['first_lazy_call_ms']} ms · 热态调用 {rust_stateful['warm_call_median_ms']} ms",
        },
        {
            "name": "Python server.py 导入模块数",
            "before": base_hot["server_import"]["modules"],
            "after": opt_hot["server_import"]["modules"],
            "unit": "mods",
            "better": "lower",
            "context": f"Python 侧 RSS {base_hot['server_import']['rss_mb']} -> {opt_hot['server_import']['rss_mb']} MB",
        },
        {
            "name": "template.py 导入模块数 (消除顶层 numpy)",
            "before": base_hot["template_import"]["modules"],
            "after": opt_hot["template_import"]["modules"],
            "unit": "mods",
            "better": "lower",
            "context": f"冷导入耗时 {base_hot['template_import']['import_ms']} -> {opt_hot['template_import']['import_ms']} ms",
        },
        {
            "name": "_encode_screenshot_b64 (1080x2400 JPEG 缩图)",
            "before": base_hot["hotspots"]["encode_jpg_1080x2400_ms"],
            "after": opt_hot["hotspots"]["encode_jpg_1080x2400_ms"],
            "unit": "ms",
            "better": "lower",
            "context": f"1080x2400 PNG 缩图 {base_hot['hotspots']['encode_png_1080x2400_ms']} -> {opt_hot['hotspots']['encode_png_1080x2400_ms']} ms",
        },
        {
            "name": "template.py 多尺度 Auto 匹配 (1080x2400)",
            "before": base_hot["hotspots"]["template_auto_8scale_ms"],
            "after": opt_hot["hotspots"]["template_auto_8scale_ms"],
            "unit": "ms",
            "better": "lower",
            "context": "消除冗余灰度转换/数组拷贝与 1.0x 重复尺度扫描",
        },
        {
            "name": "32MB APK SHA256+Manifest 校验堆峰值 (tracemalloc)",
            "before": base_hot["hotspots"]["apk_32mb_peak_heap_kb"],
            "after": opt_hot["hotspots"]["apk_32mb_peak_heap_kb"],
            "unit": "KB",
            "better": "lower",
            "context": "流式 hashlib.file_digest + zipfile 单条目按需读取",
        },
    ]

    (out_dir / "pp_phase2_bench_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "pp_phase2_benchmarks.json").write_text(
        json.dumps(bench_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
