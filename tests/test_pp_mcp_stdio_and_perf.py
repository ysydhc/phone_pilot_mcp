"""Contract & regression tests for Phase 2 performance optimizations and Rust `pp-mcp-stdio`."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from xml.etree import ElementTree as etree

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
RUST_BIN = REPO_ROOT / "adapters" / "pp-mcp-stdio" / "target" / "release" / "pp-mcp-stdio"
WRAPPER_SH = REPO_ROOT / "scripts" / "run_mcp_stdio.sh"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_mcp_stdio_schemas.py"


def _clean_env(**overrides: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PHONE_PILOT_LOAD_ALL_TOOLS", None)
    env.pop("PP_USE_PYTHON_MCP", None)
    env.pop("PHONE_PILOT_EAGER_IMPORTS", None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    )
    env["PP_PYTHON"] = sys.executable
    env["PP_REPO_ROOT"] = str(REPO_ROOT)
    for k, v in overrides.items():
        env[k] = v
    return env


def _ensure_rust_binary() -> pathlib.Path:
    if RUST_BIN.is_file() and os.access(RUST_BIN, os.X_OK):
        return RUST_BIN
    cargo = "/opt/homebrew/bin/cargo" if pathlib.Path("/opt/homebrew/bin/cargo").is_file() else "cargo"
    subprocess.run(
        [cargo, "build", "--release", "--manifest-path", str(REPO_ROOT / "adapters" / "pp-mcp-stdio" / "Cargo.toml")],
        check=True,
    )
    return RUST_BIN


def _child_pids(parent_pid: int) -> list[int]:
    proc = subprocess.run(
        ["pgrep", "-P", str(parent_pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return [int(x) for x in (proc.stdout or "").split() if x.strip().isdigit()]


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _fetch_stdio_tools_list(cmd: list[str], env: dict[str, str], check_zero_children: bool = False) -> list[dict]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()

        r_init = json.loads(proc.stdout.readline())
        r_ping = json.loads(proc.stdout.readline())
        r_tools = json.loads(proc.stdout.readline())

        assert r_init["id"] == 1 and r_init["result"]["serverInfo"]["name"] == "phone_pilot"
        assert r_ping == {"jsonrpc": "2.0", "id": 2, "result": {}}
        if check_zero_children:
            assert _child_pids(proc.pid) == [], "Dormant Rust proxy must not spawn Python before tools/call"
        return r_tools["result"]["tools"]
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)


def test_rust_core_tools_schema_matches_python_server_verbatim():
    """Contract guard: Rust initial `tools/list` == Python `phone_pilot.mcp.server` wire `tools/list` with zero Python child."""
    bin_path = _ensure_rust_binary()
    env = _clean_env()
    chk = subprocess.run(
        [sys.executable, str(SYNC_SCRIPT), "--check"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert chk.returncode == 0, f"Schema drift detected: {chk.stderr or chk.stdout}"

    rust_tools = _fetch_stdio_tools_list([str(bin_path)], env, check_zero_children=True)
    py_tools = _fetch_stdio_tools_list([sys.executable, "-m", "phone_pilot.mcp.server"], env)

    assert [t["name"] for t in rust_tools] == [t["name"] for t in py_tools]
    assert rust_tools == py_tools


def test_lazy_spawn_discover_tools_and_stateful_eof_teardown():
    """First `tools/call` lazily spawns Python, forwards `tools/list_changed`, persists state, and reaps child on EOF."""
    proc = subprocess.Popen(
        [str(WRAPPER_SH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_clean_env(),
    )
    backend_pids: list[int] = []
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            })
            + "\n"
        )
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        _ = json.loads(proc.stdout.readline())
        assert _child_pids(proc.pid) == []

        # Trigger lazy spawn via phone_discover_tools(category="recording,script_record")
        proc.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "phone_discover_tools", "arguments": {"category": "recording,script_record"}},
            })
            + "\n"
        )
        proc.stdin.flush()

        saw_list_changed = False
        discover_resp = None
        for _ in range(5):
            msg = json.loads(proc.stdout.readline())
            if msg.get("method") == "notifications/tools/list_changed":
                saw_list_changed = True
            elif msg.get("id") == 10:
                discover_resp = msg
                break

        assert discover_resp is not None
        assert saw_list_changed is True, "Server notification notifications/tools/list_changed must pass through"
        payload = json.loads(discover_resp["result"]["content"][0]["text"])
        assert payload["ok"] is True and payload["activated_count"] >= 8

        backend_pids = _child_pids(proc.pid)
        assert len(backend_pids) == 1, f"Expected 1 stateful Python child, got {backend_pids}"

        # Subsequent tools/list must come from the live Python backend (21 core + recording + script_record)
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        tools_after = json.loads(proc.stdout.readline())["result"]["tools"]
        names_after = {t["name"] for t in tools_after}
        assert len(tools_after) > 21
        assert {"phone_start_recording", "phone_record_script_start"} <= names_after

        # Verify stateful session persistence across consecutive tools/call requests
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "phone_record_script_start", "arguments": {}}})
            + "\n"
        )
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "phone_record_script_status", "arguments": {}}})
            + "\n"
        )
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "phone_record_script_stop", "arguments": {}}})
            + "\n"
        )
        proc.stdin.flush()
        _ = json.loads(proc.stdout.readline())
        st_payload = json.loads(json.loads(proc.stdout.readline())["result"]["content"][0]["text"])
        stop_payload = json.loads(json.loads(proc.stdout.readline())["result"]["content"][0]["text"])
        assert st_payload["recording"] is True
        assert stop_payload["recording"] is False
        assert _child_pids(proc.pid) == backend_pids

        # Stdin EOF must cleanly exit proxy AND reap Python backend child
        proc.stdin.close()
        rc = proc.wait(timeout=6)
        assert rc == 0
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and any(_is_pid_alive(p) for p in backend_pids):
            time.sleep(0.05)
        assert not any(_is_pid_alive(p) for p in backend_pids)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_escape_hatches_load_all_tools_and_content_length_framing():
    """PHONE_PILOT_LOAD_ALL_TOOLS=1 eagerly exposes 60+ tools; Content-Length framing works."""
    bin_path = _ensure_rust_binary()
    # 1. Content-Length framing on dormant proxy
    proc = subprocess.Popen(
        [str(bin_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_clean_env(),
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        proc.stdin.flush()
        hdr = proc.stdout.readline().decode("ascii")
        assert hdr.lower().startswith("content-length:")
        clen = int(hdr.split(":", 1)[1].strip())
        assert proc.stdout.readline() in (b"\r\n", b"\n")
        resp = json.loads(proc.stdout.read(clen).decode("utf-8"))
        assert resp == {"jsonrpc": "2.0", "id": 99, "result": {}}
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)

    # 2. PHONE_PILOT_LOAD_ALL_TOOLS=1 eager backend
    proc_all = subprocess.Popen(
        [str(bin_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_clean_env(PHONE_PILOT_LOAD_ALL_TOOLS="1"),
    )
    try:
        assert proc_all.stdin is not None and proc_all.stdout is not None
        proc_all.stdin.write(
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "all", "version": "1"}},
            })
            + "\n"
        )
        proc_all.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc_all.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc_all.stdin.flush()
        _ = json.loads(proc_all.stdout.readline())
        all_tools = json.loads(proc_all.stdout.readline())["result"]["tools"]
        assert len(all_tools) >= 60
    finally:
        if proc_all.stdin:
            proc_all.stdin.close()
        proc_all.wait(timeout=6)


def test_python_phase2_hotspots_lazy_imports_and_streaming_contracts(tmp_path, monkeypatch):
    """Verify A1-A4 contracts: JPEG draft+BILINEAR, template zero-numpy import, streaming APK hash, server lazy imports."""
    # A2 & A4: Subprocess cold import check
    code = (
        "import json, sys; "
        "import phone_pilot.extensions.vision.template; "
        "np_after_tpl = 'numpy' in sys.modules; "
        "import phone_pilot.mcp.server as srv; "
        "forbidden = ['rich', 'pygments', 'jinja2', 'numpy', 'cv2', 'PIL', 'androguard', "
        "'phone_pilot.android', 'phone_pilot.harmony', 'phone_pilot.ios', 'phone_pilot.mock', "
        "'phone_pilot.mcp._mock_tools', 'phone_pilot.mcp._system_tools']; "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "from phone_pilot.mcp.server import phone_mock_start, phone_set_safety_policy; "
        "print(json.dumps({'np_after_tpl': np_after_tpl, 'loaded': loaded, "
        "'core_count': len(srv.mcp._tool_manager._tools), 'callable': callable(phone_mock_start) and callable(phone_set_safety_policy)}))"
    )
    out = subprocess.check_output([sys.executable, "-c", code], text=True, env=_clean_env())
    info = json.loads(out.strip())
    assert info["np_after_tpl"] is False
    assert info["loaded"] == []
    assert info["core_count"] == 21
    assert info["callable"] is True

    # A1: _encode_screenshot_b64 on JPEG + RGBA PNG
    from PIL import Image
    from phone_pilot.mcp._page_state_tools import _encode_screenshot_b64

    src_jpg = io.BytesIO()
    Image.new("RGB", (1080, 2400), color=(30, 120, 200)).save(src_jpg, format="JPEG", quality=90)
    b64_out = _encode_screenshot_b64(src_jpg.getvalue(), compress=True, max_side=1080, quality=75)
    with Image.open(io.BytesIO(base64.b64decode(b64_out))) as dec:
        assert dec.format == "JPEG"
        assert dec.size == (486, 1080)

    # A3: Streaming APK SHA256 + single-entry Manifest validation without Path.read_bytes()
    from phone_pilot.core import scene_restore as scene

    apk_path = tmp_path / "streaming_demo.apk"
    manifest_xml = (
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.stream">'
        '<application android:debuggable="true" /></manifest>'
    ).encode("utf-8")
    with zipfile.ZipFile(apk_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("AndroidManifest.xml", manifest_xml)
        zf.writestr("classes.dex", b"\x64\x65\x78\x0a" * 65536)

    expected_sha = hashlib.sha256(apk_path.read_bytes()).hexdigest()
    monkeypatch.setattr(pathlib.Path, "read_bytes", lambda _self: pytest.fail("Path.read_bytes must not be called"))
    monkeypatch.setenv("PHONE_PILOT_SCENE_ALLOW_PERMISSIONS", "1")

    axml_mod = pytest.importorskip("androguard.core.axml", reason="optional androguard not installed") if False else None
    del axml_mod
    try:
        import androguard.core.axml as axml

        class _StubAXML:
            def __init__(self, raw):
                assert raw == manifest_xml

            def is_valid(self):
                return True

            def get_xml_obj(self):
                return etree.fromstring(manifest_xml)

        monkeypatch.setattr(axml, "AXMLPrinter", _StubAXML)
    except ImportError:
        pass

    scene._apk_preflight(apk_path, "com.example.stream", expected_sha)

    # Also verify _Android.apk_file streams chunks without whole-APK capture_output
    adapter = scene._Android("emu-5554")

    @contextmanager
    def _noop_guard():
        yield

    adapter.guard = _noop_guard
    real_cat_bytes = open(apk_path, "rb").read()

    class _FakeStreamProc:
        def __init__(self):
            self.stdout = io.BytesIO(real_cat_bytes)

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(scene.subprocess, "Popen", lambda *a, **kw: _FakeStreamProc())
    with adapter.apk_file("/data/app/demo/base.apk") as streamed_fh:
        scene._apk_preflight(streamed_fh, "com.example.stream", expected_sha)


def test_multiscale_template_and_shape_matching_equivalence():
    """Verify A2: multi-scale ccoeff_normed, auto fallback, and shape matching find multiple targets without res.copy()."""
    from phone_pilot.extensions.vision.template import (
        _match_template_shape,
        encode_bgr_to_png_bytes,
        match_template,
    )
    import cv2
    import numpy as np

    screen = np.full((600, 400, 3), 240, dtype=np.uint8)
    tmpl = np.full((48, 48, 3), 240, dtype=np.uint8)
    cv2.rectangle(tmpl, (6, 6), (42, 42), (20, 40, 180), 3)
    cv2.line(tmpl, (10, 24), (38, 24), (20, 40, 180), 2)
    cv2.circle(tmpl, (24, 24), 8, (180, 30, 30), -1)

    screen[80 : 80 + 48, 60 : 60 + 48] = tmpl
    screen[320 : 320 + 48, 210 : 210 + 48] = tmpl

    screen_png = encode_bgr_to_png_bytes(screen)
    tmpl_png = encode_bgr_to_png_bytes(tmpl)

    res = match_template(
        screen_png,
        tmpl_png,
        threshold=0.85,
        grayscale=True,
        scales=[0.9, 1.0, 1.1],
        method="auto",
        max_results=2,
    )
    assert res["ok"] is True
    assert res["count"] == 2
    coords = sorted((m["x"], m["y"]) for m in res["matches"])
    assert coords == [(60, 80), (210, 320)]

    shape_boxes, shape_meta = _match_template_shape(
        screen_bgr=screen,
        tmpl_bgr=tmpl,
        threshold=0.75,
        roi=None,
        scales=[0.9, 1.0, 1.1],
        max_results=2,
    )
    assert shape_meta["method"] == "shape"
    assert len(shape_boxes) == 2

