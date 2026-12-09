"""Comprehensive boundary & failure-mode tests for PhonePilot resource governance (TC-01 ~ TC-14).

Covers:
- TC-01: Normal screen recording start/stop & companion guard cleanup
- TC-02: Hard max-duration recording fuse (SIGINT graceful MP4 finalization)
- TC-03: Android segment-chaining hard cap fuse
- TC-04: Host SIGKILL (kill -9) orphan guard reaping child recorder + pp-record-local-* staging dir
- TC-05: SIGTERM on run_script graceful RunSession & recording finalization
- TC-06: Controlled WDA DerivedData workspace & streaming log size cap
- TC-07: WDA Idle TTL auto-reclaim respecting active DeviceLease locks
- TC-08: Unattached orphan WDA (/status 200 + /source 404) detection & pre-start reap
- TC-09: Storage GC of broken empty run dirs vs fresh runs & live .run_active.json PID beacon
- TC-10: Storage GC age TTL + total-MB LRU quota + .keep pin + index.json sync + CLI --dry-run
- TC-11: MCP server cold-start zero heavy imports (cv2/numpy/PIL/...) & on-demand lazy loading
- TC-12: MCP stdio blank-line tolerance, stdin EOF exit, parent SIGKILL watchdog & phone_run_script timeout
- TC-13: MCP idle memory release (caches + script modules + macOS malloc_zone_pressure_relief)
- TC-14: Emergency rollback switches (PHONE_PILOT_GOVERNANCE_ENABLED=0 & PHONE_PILOT_EAGER_IMPORTS=1)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import signal
import struct
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

from phone_pilot.core import process_guard, runtime_config, storage_gc, ui_snapshot_cache
from phone_pilot.core.device_lease import DeviceLeaseManager
from phone_pilot.core.storage import write_json

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _python_env(**extra: str) -> dict[str, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    )
    for k, v in extra.items():
        env[k] = v
    return env


def _wait_until(predicate, timeout_s: float = 5.0, interval_s: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return bool(predicate())


def _make_valid_png_bytes(width: int = 32, height: int = 32, fill_rgb: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    """Build a valid uncompressed-valid-CRC RGB PNG using only Python stdlib."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    row = b"\x00" + bytes(fill_rgb) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _write_fake_mp4_recorder_script(script_path: pathlib.Path) -> None:
    """Write a real standalone Python recorder that finalizes a 'moov' trailer on SIGINT/SIGTERM."""
    script_path.write_text(
        textwrap.dedent(
            """\
            import pathlib
            import signal
            import sys
            import time

            out_file = pathlib.Path(sys.argv[1])
            pid_file = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else None
            out_file.parent.mkdir(parents=True, exist_ok=True)
            stop = False

            def _on_sig(signum, _frame):
                global stop
                stop = True

            signal.signal(signal.SIGINT, _on_sig)
            signal.signal(signal.SIGTERM, _on_sig)

            with out_file.open("wb") as fh:
                fh.write(b"\\x00\\x00\\x00\\x18ftypmp42\\x00\\x00\\x00\\x00mp42isom")
                fh.flush()
                if pid_file is not None:
                    pid_file.write_text("ready", encoding="utf-8")
                while not stop:
                    fh.write(b"mdat" + b"\\x01" * 256)
                    fh.flush()
                    time.sleep(0.1)
                fh.write(b"\\x00\\x00\\x00\\x08moovDONE")
                fh.flush()
            sys.exit(0)
            """
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# TC-01: Normal recording start/stop & companion guard cleanup
# ---------------------------------------------------------------------------


def test_tc01_normal_recording_and_guard_cleanup(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setenv("PHONE_PILOT_MAX_RECORD_S", "60")
    monkeypatch.setenv("PHONE_PILOT_RECORD_ORPHAN_GUARD", "1")

    rec_script = tmp_path / "fake_rec.py"
    ready_file = tmp_path / "rec.ready"
    _write_fake_mp4_recorder_script(rec_script)
    mp4_out = tmp_path / "normal.mp4"

    proc = subprocess.Popen(
        [sys.executable, "-S", str(rec_script), str(mp4_out), str(ready_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        process_group=0,
    )
    stage_dir = tmp_path / "stage_dir_should_clean"
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "temp.bin").write_bytes(b"123")

    guard = process_guard.RecorderGuardHandle(
        proc=proc,
        max_duration_s=60.0,
        orphan_guard=True,
        cleanup_paths=[str(stage_dir)],
    )

    companion_pid = guard._guard_proc.pid if guard._guard_proc else 0
    assert companion_pid > 0
    assert _wait_until(ready_file.exists, timeout_s=3.0)
    assert process_guard.is_pid_alive(companion_pid)

    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=3.0)
    guard.close()

    assert _wait_until(lambda: not process_guard.is_pid_alive(companion_pid), timeout_s=2.0)
    assert guard.truncated_by_max_duration is False
    data = mp4_out.read_bytes()
    assert b"ftypmp42" in data
    assert data.endswith(b"moovDONE")


# ---------------------------------------------------------------------------
# TC-02: Hard max-duration recording fuse (graceful MP4 finalization)
# ---------------------------------------------------------------------------


def test_tc02_recording_hard_timeout_fuse(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setenv("PHONE_PILOT_MAX_RECORD_S", "2")
    monkeypatch.setenv("PHONE_PILOT_RECORD_ORPHAN_GUARD", "1")

    rec_script = tmp_path / "fake_rec_fuse.py"
    ready_file = tmp_path / "fuse.ready"
    _write_fake_mp4_recorder_script(rec_script)

    from phone_pilot.core.run_store import RunSession
    from phone_pilot.ios.driver import iOSScreenDriver
    from phone_pilot.script_api.context import ScriptContext

    real_popen = subprocess.Popen

    def _redirect_simctl_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "recordVideo" in cmd:
            target_mp4 = cmd[-1]
            return real_popen(
                [sys.executable, "-S", str(rec_script), str(target_mp4), str(ready_file), "recordVideo"],
                *args,
                **kwargs,
            )
        return real_popen(cmd, *args, **kwargs)

    screen_drv = iOSScreenDriver("sim-udid-0002")
    fake_driver = MagicMock()
    fake_driver.platform = "ios"
    fake_driver.device_serial = "sim-udid-0002"
    fake_driver.screen = screen_drv

    out_root = tmp_path / "recordings_out"
    ctx = ScriptContext(
        device_serial="sim-udid-0002",
        platform="ios",
        out_dir=str(out_root),
        recordings_dir=str(out_root),
        auto_report=False,
        popup_guard=False,
    )
    ctx._driver = fake_driver
    ctx._session = RunSession.create(
        "tc02_fuse",
        recordings_dir=str(out_root),
        device_serial="sim-udid-0002",
        platform="ios",
    )

    with (
        patch("phone_pilot.ios.pmd.utils.detect_form_factor", return_value="simulator"),
        patch("phone_pilot.ios.driver.subprocess.Popen", side_effect=_redirect_simctl_popen),
    ):
        start_res = ctx.start_record("tc02_fuse")
        assert start_res.get("ok") is True
        assert start_res.get("max_duration_s") == 2.0
        local_tmp_dir = pathlib.Path(ctx._record_local_temporary.name)
        capture_file = pathlib.Path(ctx._record_local_path)
        assert local_tmp_dir.is_dir()
        assert _wait_until(ready_file.exists, timeout_s=3.0)

        rec_proc = screen_drv._record_proc
        assert rec_proc is not None
        # Wait for the 2.0s hard fuse to auto-SIGINT and finalize the recorder
        assert _wait_until(lambda: rec_proc.poll() is not None, timeout_s=5.0)
        size_after_fuse = capture_file.stat().st_size
        time.sleep(0.25)
        assert capture_file.stat().st_size == size_after_fuse

        stop_res = ctx.stop_record()

    assert stop_res.get("ok") is True
    assert stop_res.get("truncated_by_max_duration") is True
    saved_mp4 = pathlib.Path(stop_res["local_path"])
    assert saved_mp4.is_file()
    payload = saved_mp4.read_bytes()
    assert b"ftypmp42" in payload and payload.endswith(b"moovDONE")
    assert not local_tmp_dir.exists()
    if ctx._session is not None:
        ctx._session.finalize(exit_code=0)


# ---------------------------------------------------------------------------
# TC-03: Android segment-chaining hard cap fuse
# ---------------------------------------------------------------------------


def test_tc03_android_segment_cap_fuse(monkeypatch):
    monkeypatch.setenv("PHONE_PILOT_MAX_RECORD_S", "60")
    monkeypatch.setenv("PHONE_PILOT_ANDROID_MAX_SEGMENTS", "2")
    monkeypatch.setenv("PHONE_PILOT_RECORD_ORPHAN_GUARD", "0")

    from phone_pilot.android.driver import AndroidScreenDriver

    drv = AndroidScreenDriver("emulator-5554")
    spawned_cmds: list[list[str]] = []

    class _FastSegProc:
        def __init__(self, cmd):
            spawned_cmds.append(list(cmd))
            self.pid = 0
            self._polls = 0

        def poll(self):
            self._polls += 1
            return None if self._polls < 2 else 0

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    with (
        patch.object(drv, "get_screen_size", return_value=(720, 1280)),
        patch("phone_pilot.android.driver.adb_prefix", return_value=["adb", "-s", "emulator-5554"]),
        patch("phone_pilot.android.driver.subprocess.Popen", side_effect=lambda c, **kw: _FastSegProc(c)),
        patch("phone_pilot.android.driver.subprocess.run"),
    ):
        res = drv.start_screenrecord("seg_test.mp4", time_limit=1)
        assert res["ok"] is True
        assert res["max_segments"] == 2
        assert _wait_until(
            lambda: drv._recording_thread is not None and not drv._recording_thread.is_alive(),
            timeout_s=4.0,
        )
        assert len(spawned_cmds) == 2
        assert drv._recording_truncated is True
        stop_res = drv.stop_screenrecord()
        assert stop_res["truncated_by_max_duration"] is True
        assert len(stop_res["remote_segments"]) == 2


# ---------------------------------------------------------------------------
# TC-04: Host SIGKILL (kill -9) orphan guard reaps recorder & pp-record-local-*
# ---------------------------------------------------------------------------


def test_tc04_sigkill_host_orphan_guard_reaps_recorder_and_tempdir(tmp_path: pathlib.Path):
    rec_script = tmp_path / "sigkill_rec.py"
    ready_file = tmp_path / "sigkill.ready"
    _write_fake_mp4_recorder_script(rec_script)

    host_script = tmp_path / "host_runner.py"
    host_script.write_text(
        textwrap.dedent(
            f"""\
            import json
            import subprocess
            import sys
            import time
            from unittest.mock import MagicMock, patch
            from phone_pilot.core import process_guard as _pg  # noqa: F401
            from phone_pilot.ios.driver import iOSScreenDriver
            from phone_pilot.script_api.context import ScriptContext

            real_popen = subprocess.Popen
            def _redirect(cmd, *a, **kw):
                if isinstance(cmd, list) and "recordVideo" in cmd:
                    return real_popen(
                        [sys.executable, "-S", {str(rec_script)!r}, str(cmd[-1]), {str(ready_file)!r}, "recordVideo"],
                        *a, **kw,
                    )
                return real_popen(cmd, *a, **kw)

            sdrv = iOSScreenDriver("sim-udid-kill9")
            fdrv = MagicMock()
            fdrv.platform = "ios"
            fdrv.device_serial = "sim-udid-kill9"
            fdrv.screen = sdrv

            ctx = ScriptContext(
                device_serial="sim-udid-kill9",
                platform="ios",
                out_dir={str(tmp_path / "runs")!r},
                recordings_dir={str(tmp_path / "runs")!r},
                auto_report=False,
                popup_guard=False,
            )
            ctx._driver = fdrv

            with patch("phone_pilot.ios.pmd.utils.detect_form_factor", return_value="simulator"), \\
                 patch("phone_pilot.ios.driver.subprocess.Popen", side_effect=_redirect):
                ctx.start_record("kill9_case")

            guard = sdrv._record_guard
            info = {{
                "recorder_pid": sdrv._record_proc.pid,
                "guard_pid": guard._guard_proc.pid if guard and guard._guard_proc else 0,
                "temp_dir": ctx._record_local_temporary.name,
            }}
            print(json.dumps(info), flush=True)
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )

    host_proc = subprocess.Popen(
        [sys.executable, str(host_script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(PHONE_PILOT_RECORD_ORPHAN_GUARD="1", PHONE_PILOT_MAX_RECORD_S="300"),
    )
    try:
        assert host_proc.stdout is not None
        line = host_proc.stdout.readline().strip()
        assert line, f"Host failed to start: {host_proc.stderr.read() if host_proc.stderr else ''}"
        info = json.loads(line)
        rec_pid = int(info["recorder_pid"])
        guard_pid = int(info["guard_pid"])
        temp_dir = pathlib.Path(info["temp_dir"])

        assert _wait_until(ready_file.exists, timeout_s=3.0)
        assert process_guard.is_pid_alive(rec_pid)
        assert guard_pid > 0 and process_guard.is_pid_alive(guard_pid)
        assert temp_dir.exists() and "pp-record-local-" in temp_dir.name

        # Hard kill (-9) the host Python process — bypasses Python finally/atexit!
        os.kill(host_proc.pid, signal.SIGKILL)
        host_proc.wait(timeout=3.0)

        # Companion guard must detect parent death, SIGINT recorder, and wipe pp-record-local-*
        assert _wait_until(lambda: not process_guard.is_pid_alive(rec_pid), timeout_s=5.0)
        assert _wait_until(lambda: not temp_dir.exists(), timeout_s=5.0)
        assert _wait_until(lambda: not process_guard.is_pid_alive(guard_pid), timeout_s=3.0)
    finally:
        if host_proc.poll() is None:
            host_proc.kill()


# ---------------------------------------------------------------------------
# TC-05: SIGTERM on run_script triggers graceful RunSession & recording cleanup
# ---------------------------------------------------------------------------


def test_tc05_sigterm_run_script_graceful_finalization(tmp_path: pathlib.Path):
    rec_script = tmp_path / "sigterm_rec.py"
    ready_file = tmp_path / "sigterm.ready"
    _write_fake_mp4_recorder_script(rec_script)

    worker_script = tmp_path / "run_script_worker.py"
    worker_script.write_text(
        textwrap.dedent(
            f"""\
            import json
            import subprocess
            import sys
            import time
            from unittest.mock import MagicMock, patch
            from phone_pilot.core import process_guard as _pg  # noqa: F401
            from phone_pilot.core.run_store import RunSession
            from phone_pilot.ios.driver import iOSScreenDriver
            from phone_pilot.script_api.context import ScriptContext
            from phone_pilot.script_api.runner import run_script

            real_popen = subprocess.Popen
            def _redirect(cmd, *a, **kw):
                if isinstance(cmd, list) and "recordVideo" in cmd:
                    return real_popen(
                        [sys.executable, "-S", {str(rec_script)!r}, str(cmd[-1]), {str(ready_file)!r}, "recordVideo"],
                        *a, **kw,
                    )
                return real_popen(cmd, *a, **kw)

            sdrv = iOSScreenDriver("sim-udid-term")
            fdrv = MagicMock()
            fdrv.platform = "ios"
            fdrv.device_serial = "sim-udid-term"
            fdrv.screen = sdrv

            ctx = ScriptContext(
                device_serial="sim-udid-term",
                platform="ios",
                out_dir={str(tmp_path / "term_runs")!r},
                recordings_dir={str(tmp_path / "term_runs")!r},
                script_name="tc05_sigterm",
                auto_report=False,
                popup_guard=False,
                clear_logcat_on_start=False,
            )
            ctx._driver = fdrv
            sess = RunSession.create(
                "tc05_sigterm",
                recordings_dir={str(tmp_path / "term_runs")!r},
                device_serial="sim-udid-term",
                platform="ios",
            )
            ctx._session = sess

            def main():
                with patch("phone_pilot.ios.pmd.utils.detect_form_factor", return_value="simulator"), \\
                     patch("phone_pilot.ios.driver.subprocess.Popen", side_effect=_redirect):
                    ctx.start_record("term_vid")
                print(json.dumps({{
                    "run_dir": str(sess.run_dir),
                    "recorder_pid": sdrv._record_proc.pid,
                }}), flush=True)
                time.sleep(60)
                return 0

            run_script(main, ctx=ctx)
            """
        ),
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, str(worker_script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line, f"Worker failed: {proc.stderr.read() if proc.stderr else ''}"
        data = json.loads(line)
        run_dir = pathlib.Path(data["run_dir"])
        rec_pid = int(data["recorder_pid"])
        assert _wait_until(ready_file.exists, timeout_s=3.0)
        assert (run_dir / ".run_active.json").is_file()

        os.kill(proc.pid, signal.SIGTERM)
        rc = proc.wait(timeout=6.0)
        assert rc != 0
        assert (run_dir / "run_meta.json").is_file()
        assert not (run_dir / ".run_active.json").exists()
        assert _wait_until(lambda: not process_guard.is_pid_alive(rec_pid), timeout_s=3.0)
    finally:
        if proc.poll() is None:
            proc.kill()


# ---------------------------------------------------------------------------
# TC-06: Controlled WDA workspace & streaming log size cap
# ---------------------------------------------------------------------------


def test_tc06_wda_controlled_derived_data_and_log_size_cap(tmp_path: pathlib.Path, monkeypatch):
    wda_ws = tmp_path / "wda_workspace"
    monkeypatch.setenv("PHONE_PILOT_WDA_DIR", str(wda_ws))
    monkeypatch.setenv("PHONE_PILOT_WDA_LOG_MAX_MB", "1")
    monkeypatch.setenv("PHONE_PILOT_WDA_OS_ACTIVITY_DT_MODE", "NO")

    from phone_pilot.ios import wda_bridge

    fake_runner = tmp_path / "Build" / "Products" / "Debug-iphonesimulator" / "WebDriverAgentRunner-Runner.app"
    (fake_runner / "PlugIns" / "WebDriverAgentRunner.xctest").mkdir(parents=True)
    xctestrun_p = wda_bridge.build_wda_xctestrun(str(fake_runner), port=18106)
    assert xctestrun_p.is_file()
    assert wda_ws / "runtime" in xctestrun_p.parents

    import plistlib

    pl = plistlib.loads(xctestrun_p.read_bytes())
    env_vars = pl["WebDriverAgentRunner"]["EnvironmentVariables"]
    assert env_vars["OS_ACTIVITY_DT_MODE"] == "NO"
    assert env_vars["USE_PORT"] == "18106"

    # Run wda-supervisor with a noisy producer writing ~2.55 MB to stdout
    noisy_script = tmp_path / "noisy_wda.py"
    noisy_script.write_text(
        textwrap.dedent(
            """\
            import sys
            chunk = ("X" * 1020 + "\\n") * 100  # ~102 KB
            for _ in range(25):  # ~2.55 MB total
                sys.stdout.write(chunk)
                sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    log_file = wda_ws / "logs" / "wda_18106.log"
    hb_file = wda_ws / "state" / "wda_18106.heartbeat"
    meta_file = wda_ws / "state" / "wda_18106.meta.json"
    derived_dir = wda_ws / "DerivedData"
    (derived_dir / "Logs" / "Test").mkdir(parents=True)
    (derived_dir / "Logs" / "Test" / "stale.log").write_text("old", encoding="utf-8")
    cfg_file = wda_ws / "state" / "wda_18106.cfg.json"
    write_json(
        cfg_file,
        {
            "mode": "wda-supervisor",
            "cmd": [sys.executable, "-S", str(noisy_script)],
            "serial": "sim-udid-0006",
            "port": 18106,
            "log_path": str(log_file),
            "log_max_bytes": 1024 * 1024,
            "heartbeat_path": str(hb_file),
            "meta_path": str(meta_file),
            "derived_data_dir": str(derived_dir),
            "idle_ttl_s": 60.0,
            "max_age_s": 120.0,
        },
    )

    res = subprocess.run(
        [
            sys.executable,
            "-S",
            str(pathlib.Path(process_guard.__file__).resolve()),
            "--config-file",
            str(cfg_file),
        ],
        timeout=15,
        check=True,
    )
    assert res.returncode == 0
    assert not (derived_dir / "Logs" / "Test" / "stale.log").exists()
    assert log_file.is_file()
    assert log_file.stat().st_size <= 1024 * 1024
    assert b"truncated at size cap" in log_file.read_bytes()
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["truncated_count"] >= 2


# ---------------------------------------------------------------------------
# TC-07: WDA Idle TTL auto-reclaim respecting active DeviceLease lock
# ---------------------------------------------------------------------------


def test_tc07_wda_idle_ttl_respects_active_device_lease_then_reaps(tmp_path: pathlib.Path):
    lock_dir = tmp_path / "locks"
    wda_ws = tmp_path / "wda_idle"
    serial = "sim-udid-lease-07"

    mgr = DeviceLeaseManager(lock_dir=str(lock_dir))
    lock_res = mgr.acquire_lock(serial, session_id="s-tc07", purpose="holding wda", ttl_s=20.0)
    assert lock_res["ok"] is True

    sleeper = tmp_path / "wda_sleeper.py"
    ready = tmp_path / "wda_sleeper.ready"
    sleeper.write_text(
        textwrap.dedent(
            f"""\
            import pathlib, signal, sys, time
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            pathlib.Path({str(ready)!r}).write_text("1", encoding="utf-8")
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )

    log_file = wda_ws / "logs" / "wda_18107.log"
    hb_file = wda_ws / "state" / "wda_18107.heartbeat"
    meta_file = wda_ws / "state" / "wda_18107.meta.json"
    lease_meta = mgr._get_paths(serial)[1]
    cfg_file = wda_ws / "state" / "wda_18107.cfg.json"
    write_json(
        cfg_file,
        {
            "mode": "wda-supervisor",
            "cmd": [sys.executable, "-S", str(sleeper)],
            "serial": serial,
            "port": 18107,
            "log_path": str(log_file),
            "log_max_bytes": 1024 * 1024,
            "heartbeat_path": str(hb_file),
            "meta_path": str(meta_file),
            "lease_meta_path": str(lease_meta),
            "simctl_prefix": [sys.executable, "-S", "-c", "pass"],
            "idle_ttl_s": 1.6,
            "max_age_s": 60.0,
        },
    )

    sup_proc = subprocess.Popen(
        [
            sys.executable,
            "-S",
            str(pathlib.Path(process_guard.__file__).resolve()),
            "--config-file",
            str(cfg_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_until(ready.exists, timeout_s=3.0)
        # Sleep longer than idle-ttl (1.6s) while DeviceLease is held -> MUST stay alive!
        time.sleep(2.4)
        assert sup_proc.poll() is None

        # Release DeviceLease -> supervisor must reap child after ~1.6s idle!
        mgr.release_lock(serial, session_id="s-tc07")
        assert _wait_until(lambda: sup_proc.poll() is not None, timeout_s=5.0)
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["state"] == "reaped_idle"
    finally:
        mgr.release_lock(serial, force=True)
        if sup_proc.poll() is None:
            sup_proc.kill()


# ---------------------------------------------------------------------------
# TC-08: Unattached orphan WDA (/status 200 + /source 404) detection & reap
# ---------------------------------------------------------------------------


def test_tc08_wda_orphan_unattached_detection_and_prestart_reap(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setenv("PHONE_PILOT_WDA_DIR", str(tmp_path / "wda_08"))
    from phone_pilot.ios import wda_bridge

    class _OrphanWDAHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/status"):
                body = json.dumps({"value": {"ready": True}, "status": 0}).encode("utf-8")
                self.send_response(200)
            else:
                body = json.dumps({"value": {"error": "unknown command"}, "status": 9}).encode("utf-8")
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    srv = None
    port = 18108
    use_mock = False
    try:
        srv = HTTPServer(("127.0.0.1", 0), _OrphanWDAHandler)
        port = int(srv.server_address[1])
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        ok_probe, reason_probe = wda_bridge.is_wda_xctest_healthy(
            f"http://127.0.0.1:{port}", timeout_s=1.0
        )
        if reason_probe.startswith("unreachable:"):
            use_mock = True
    except OSError:
        use_mock = True

    def _mock_urlopen(req, timeout=2.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.endswith("/status"):
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = b'{"value": {"ready": true}, "status": 0}'
            resp.__enter__.return_value = resp
            return resp
        raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]

    ctx_mgr = (
        patch("urllib.request.urlopen", side_effect=_mock_urlopen)
        if use_mock
        else patch("contextlib.nullcontext")
    )
    try:
        with ctx_mgr:
            ok, reason = wda_bridge.is_wda_xctest_healthy(
                f"http://127.0.0.1:{port}", timeout_s=2.0
            )
            assert ok is False
            assert "orphan_unattached" in reason

            reaped_cmds: list[list[str]] = []

            def _fake_exec(cmd, **_kwargs):
                reaped_cmds.append(list(cmd))
                m = MagicMock()
                m.returncode = 0
                return m

            with patch.object(wda_bridge, "locate_simulator_wda_runner_app", return_value=""):
                res = wda_bridge.ensure_simulator_wda_running(
                    "sim-udid-0008",
                    port=port,
                    exec_fn=_fake_exec,
                )
            assert res["reaped_orphan"] is True
            assert any("pkill" in c for c in reaped_cmds)
    finally:
        if srv is not None:
            srv.shutdown()
            srv.server_close()


# ---------------------------------------------------------------------------
# TC-09: Storage GC broken empty runs vs fresh runs & live .run_active.json
# ---------------------------------------------------------------------------


def test_tc09_storage_gc_empty_broken_runs_vs_active_beacon(tmp_path: pathlib.Path):
    rec_root = tmp_path / ".recordings"
    runs_dir = rec_root / "runs"

    # 1) Broken old empty run (> 4h old, no run_meta.json, no active beacon) -> DELETE
    broken = runs_dir / "20261209_010000_broken"
    (broken / "steps").mkdir(parents=True)
    old_ts = time.time() - 4 * 3600
    os.utime(broken / "steps", (old_ts, old_ts))
    os.utime(broken, (old_ts, old_ts))

    # 2) Fresh starting run (1 min old, no run_meta.json yet) -> KEEP
    fresh = runs_dir / "20261209_045900_fresh"
    (fresh / "steps").mkdir(parents=True)

    # 3) Long-running active run (> 4h old, no run_meta.json, live PID in .run_active.json) -> KEEP
    active = runs_dir / "20261209_010500_active"
    (active / "steps").mkdir(parents=True)
    write_json(active / ".run_active.json", {"pid": os.getpid(), "started_at": "2026-12-09T01:05:00"})
    os.utime(active / "steps", (old_ts, old_ts))
    os.utime(active / ".run_active.json", (old_ts, old_ts))
    os.utime(active, (old_ts, old_ts))

    # 4) Live standalone MCP recording under recordings/ with .active.json -> KEEP even under 1MB quota
    live_mp4 = rec_root / "recordings" / "live_rec.mp4"
    live_mp4.parent.mkdir(parents=True, exist_ok=True)
    live_mp4.write_bytes(b"M" * (2 * 1024 * 1024))
    write_json(rec_root / "recordings" / "live_rec.mp4.active.json", {"pid": os.getpid()})
    os.utime(live_mp4, (old_ts, old_ts))

    res = storage_gc.run_storage_gc(
        recordings_dir=str(rec_root),
        dry_run=False,
        max_days=7,
        max_total_mb=1,
        empty_ttl_hours=2.0,
        min_keep_runs=0,
        include_tmp=False,
        include_wda=False,
    )
    assert res["ok"] is True
    assert not broken.exists()
    assert fresh.exists()
    assert active.exists()
    assert live_mp4.exists(), "Active standalone capture with live .active.json must not be evicted"

    # Also verify RunSession.close() preserves .run_active.json until finalize() completes
    from phone_pilot.core.run_store import RunSession

    s_run = RunSession.create("beacon_order", recordings_dir=str(rec_root))
    s_run.close()
    assert (s_run.run_dir / ".run_active.json").is_file()
    s_run.finalize(exit_code=0)
    assert not (s_run.run_dir / ".run_active.json").exists()


# ---------------------------------------------------------------------------
# TC-10: Storage GC age TTL + LRU quota + .keep pin + index.json + CLI --dry-run
# ---------------------------------------------------------------------------


def test_tc10_storage_gc_age_quota_keep_pin_index_and_cli(tmp_path: pathlib.Path):
    rec_root = tmp_path / "proj" / ".recordings"
    runs_dir = rec_root / "runs"
    runs_dir.mkdir(parents=True)

    now = time.time()
    index_entries: list[dict] = []

    def _make_run(name: str, age_s: float, size_bytes: int, keep: bool = False) -> pathlib.Path:
        rd = runs_dir / name
        (rd / "steps").mkdir(parents=True)
        (rd / "recordings").mkdir(parents=True)
        (rd / "recordings" / "video.mp4").write_bytes(b"V" * size_bytes)
        write_json(rd / "run_meta.json", {"run_id": name, "exit_code": 0})
        if keep:
            (rd / ".keep").write_text("pinned", encoding="utf-8")
        ts = now - age_s
        for p in (rd / "recordings" / "video.mp4", rd / "recordings", rd / "run_meta.json", rd):
            os.utime(p, (ts, ts))
        index_entries.append({"run_id": name, "run_dir": name})
        return rd

    pinned_old = _make_run("run_01_pinned_old", age_s=10 * 86400, size_bytes=512 * 1024, keep=True)
    expired_old = _make_run("run_02_expired_old", age_s=10 * 86400, size_bytes=512 * 1024)
    r1 = _make_run("run_03_recent_oldest", age_s=4 * 3600, size_bytes=2 * 1024 * 1024)
    r2 = _make_run("run_04_recent_mid", age_s=3 * 3600, size_bytes=2 * 1024 * 1024)
    r3 = _make_run("run_05_recent_new1", age_s=2 * 3600, size_bytes=2 * 1024 * 1024)
    r4 = _make_run("run_06_recent_new2", age_s=1 * 3600, size_bytes=2 * 1024 * 1024)
    write_json(runs_dir / "index.json", {"runs": index_entries})

    # 1) CLI --dry-run must NOT delete anything on disk
    dry_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "phone_pilot.cli",
            "runs",
            "gc",
            "--recordings-dir",
            str(rec_root),
            "--max-days",
            "7",
            "--max-mb",
            "5",
            "--min-keep",
            "2",
            "--no-tmp",
            "--no-wda",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_python_env(),
    )
    dry_out = json.loads(dry_proc.stdout)
    assert dry_out["dry_run"] is True
    assert dry_out["deleted_count"] >= 3
    for p in (pinned_old, expired_old, r1, r2, r3, r4):
        assert p.exists()

    # 2) Real execution via CLI
    exec_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "phone_pilot.cli",
            "cache",
            "gc",
            "--recordings-dir",
            str(rec_root),
            "--max-days",
            "7",
            "--max-mb",
            "5",
            "--min-keep",
            "2",
            "--no-tmp",
            "--no-wda",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_python_env(),
    )
    exec_out = json.loads(exec_proc.stdout)
    assert exec_out["ok"] is True
    assert pinned_old.exists(), ".keep run must never be evicted"
    assert not expired_old.exists(), "10-day-old unpinned run must expire"
    assert not r1.exists() and not r2.exists(), "LRU oldest runs must be evicted to meet 5MB quota"
    assert r3.exists() and r4.exists(), "Newest min_keep=2 runs must survive"

    idx_after = json.loads((runs_dir / "index.json").read_text(encoding="utf-8"))
    surviving_ids = {item["run_id"] for item in idx_after["runs"]}
    assert surviving_ids == {"run_01_pinned_old", "run_05_recent_new1", "run_06_recent_new2"}


# ---------------------------------------------------------------------------
# TC-11: MCP cold-start zero heavy imports & lazy load on demand
# ---------------------------------------------------------------------------


def test_tc11_mcp_cold_start_zero_heavy_imports_and_lazy_trigger():
    png_b64 = base64.b64encode(_make_valid_png_bytes(16, 16, (0, 0, 0))).decode("ascii")
    probe_code = textwrap.dedent(
        f"""\
        import base64, json, resource, sys
        import phone_pilot.mcp.server as srv

        heavy = ["cv2", "numpy", "PIL", "jinja2", "wda", "pymobiledevice3", "hmdriver2", "langdetect", "deep_translator"]
        cold_loaded = [m for m in heavy if m in sys.modules]
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)

        from phone_pilot.extensions.vision.annotate import is_mostly_black
        png = base64.b64decode({png_b64!r})
        black_res = is_mostly_black(png)
        after_vision = [m for m in ("cv2", "numpy") if m in sys.modules]

        print(json.dumps({{
            "cold_loaded": cold_loaded,
            "rss_mb": round(rss_mb, 2),
            "black_res": black_res,
            "after_vision": after_vision,
        }}))
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        check=True,
        env=_python_env(PHONE_PILOT_EAGER_IMPORTS="0"),
    )
    info = json.loads(proc.stdout.strip())
    assert info["cold_loaded"] == [], f"Unexpected heavy cold-start imports: {info['cold_loaded']}"
    assert info["rss_mb"] < 108.0, f"Cold-start RSS too high: {info['rss_mb']} MB"
    assert info["black_res"]["is_black"] is True
    assert info["after_vision"] == ["cv2", "numpy"]


# ---------------------------------------------------------------------------
# TC-12: MCP stdio blank lines + stdin EOF exit + parent SIGKILL + script timeout
# ---------------------------------------------------------------------------


def test_tc12_mcp_stdio_eof_parent_watchdog_and_script_timeout(tmp_path: pathlib.Path):
    # Part A: Blank lines + initialize + stdin EOF -> clean exit 0 within <= 4s
    mcp_proc = subprocess.Popen(
        [sys.executable, "-m", "phone_pilot.mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(PHONE_PILOT_MCP_WATCHDOG="1", PHONE_PILOT_MCP_EOF_GRACE_S="1.5"),
    )
    try:
        assert mcp_proc.stdin is not None and mcp_proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tc12", "version": "1.0"},
            },
        }
        mcp_proc.stdin.write("\n   \n" + json.dumps(init_req) + "\n\n")
        mcp_proc.stdin.flush()
        resp_line = mcp_proc.stdout.readline().strip()
        assert resp_line
        resp = json.loads(resp_line)
        assert resp["id"] == 1 and "result" in resp

        mcp_proc.stdin.close()
        rc = mcp_proc.wait(timeout=4.0)
        assert rc == 0
    finally:
        if mcp_proc.poll() is None:
            mcp_proc.kill()

    # Part B: Parent SIGKILL -> child MCP server self-terminates via ppid/POLLHUP watchdog
    parent_holder = tmp_path / "mcp_parent_holder.py"
    parent_holder.write_text(
        textwrap.dedent(
            """\
            import json, subprocess, sys, time
            child = subprocess.Popen(
                [sys.executable, "-m", "phone_pilot.mcp.server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            print(json.dumps({"mcp_pid": child.pid}), flush=True)
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )
    holder_proc = subprocess.Popen(
        [sys.executable, str(parent_holder)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(PHONE_PILOT_MCP_WATCHDOG="1", PHONE_PILOT_MCP_EOF_GRACE_S="1.0"),
    )
    try:
        assert holder_proc.stdout is not None
        mcp_pid = int(json.loads(holder_proc.stdout.readline().strip())["mcp_pid"])
        assert process_guard.is_pid_alive(mcp_pid)
        os.kill(holder_proc.pid, signal.SIGKILL)
        holder_proc.wait(timeout=3.0)
        assert _wait_until(lambda: not process_guard.is_pid_alive(mcp_pid), timeout_s=4.5)
    finally:
        if holder_proc.poll() is None:
            holder_proc.kill()

    # Part C: phone_run_script enforces timeout_s, stops active recording on ctx, cancels post-timeout actions & keeps sys.stdout intact
    post_marker = tmp_path / "post_timeout_executed.txt"
    stop_called_marker = tmp_path / "stop_record_called.txt"
    hang_script = tmp_path / "hang_workflow.py"
    hang_script.write_text(
        textwrap.dedent(
            f"""\
            import pathlib, time
            from unittest.mock import MagicMock
            def main(ctx):
                fdrv = MagicMock()
                fdrv.platform = "android"
                fdrv.screen.start_screenrecord.return_value = {{"ok": True, "remote_path": "/sdcard/hang.mp4"}}
                fdrv.screen.stop_screenrecord.side_effect = lambda: (
                    pathlib.Path({str(stop_called_marker)!r}).write_text("stopped", encoding="utf-8"),
                    {{"ok": True}},
                )[1]
                fdrv.pull_file.return_value = {{"ok": False, "error": "mock"}}
                ctx._driver = fdrv
                ctx.start_record("hang_rec")
                print("before_sleep", flush=True)
                time.sleep(5.0)
                ctx.driver.go_home()
                pathlib.Path({str(post_marker)!r}).write_text("bad", encoding="utf-8")
                return {{"ok": True}}
            """
        ),
        encoding="utf-8",
    )
    from phone_pilot.mcp._verify_tools import phone_run_script

    with patch(
        "phone_pilot.mcp._verify_tools._resolve_device_serial",
        return_value=("emu-5554", "android", None),
    ):
        t0 = time.monotonic()
        res = asyncio.run(
            phone_run_script(
                path=str(hang_script),
                device_serial="emu-5554",
                platform="android",
                timeout_s=0.8,
            )
        )
        elapsed = time.monotonic() - t0
    assert elapsed < 3.5
    assert res["ok"] is False
    assert res.get("timed_out") is True
    assert "script_timeout" in res.get("error", "")
    assert "before_sleep" in res.get("stdout", "")
    assert stop_called_marker.exists(), "Timed-out script MUST still stop active recording during teardown"
    assert not post_marker.exists(), "Timed-out script must not execute post-timeout device actions"


# ---------------------------------------------------------------------------
# TC-13: MCP idle memory release (caches, dynamic modules, malloc pressure relief)
# ---------------------------------------------------------------------------


def test_tc13_mcp_idle_memory_release(tmp_path: pathlib.Path, monkeypatch):
    cache_json = tmp_path / "vision_cache.json"
    monkeypatch.setenv("PHONE_PILOT_VISION_CACHE_PATH", str(cache_json))

    from phone_pilot.extensions.vision import cache as vcache_mod
    from phone_pilot.mcp import _helpers, _verify_tools, server

    # 1) Populate UI snapshot cache & device scan cache
    ui_snapshot_cache.put_snapshot(("android", "emu", "xml"), "<hierarchy/>", ttl_s=30.0)
    _helpers._scan_cache["android"] = (time.monotonic(), ["emu"])

    # 2) Populate VisionAnchorCache on disk + memory
    png_bytes = _make_valid_png_bytes(32, 32, (20, 40, 60))
    vc = vcache_mod.VisionAnchorCache(cache_path=cache_json)
    stored = vc.store(
        png_bytes,
        prompt="submit_button",
        screen_size=(32, 32),
        bounds=(4, 4, 28, 28),
        label="btn",
    )
    assert stored is True
    assert cache_json.is_file()
    old_global = vcache_mod._GLOBAL_CACHE
    vcache_mod._GLOBAL_CACHE = vc

    # 3) Register a dynamically loaded helper module under _loaded_script_dirs
    script_dir = tmp_path / "user_scripts"
    script_dir.mkdir()
    helper_py = script_dir / "temp_dyn_helper_tc13.py"
    helper_py.write_text("X = 42\n", encoding="utf-8")
    _verify_tools._isolate_script_modules(script_dir / "main.py")
    import importlib

    importlib.import_module("temp_dyn_helper_tc13")
    assert "temp_dyn_helper_tc13" in sys.modules

    try:
        rel = server.release_idle_mcp_memory()
        assert rel["ok"] is True
        assert ui_snapshot_cache.get_snapshot(("android", "emu", "xml")) is None
        assert _helpers._scan_cache == {}
        assert vc._entries == {} and vc._loaded is False
        assert cache_json.is_file(), "Persistent vision_cache.json on disk must NOT be wiped!"
        assert "temp_dyn_helper_tc13" not in sys.modules
        assert rel["evicted_script_modules"] >= 1
        if sys.platform == "darwin":
            assert rel["malloc_pressure_relieved"] is True
    finally:
        vcache_mod._GLOBAL_CACHE = old_global


# ---------------------------------------------------------------------------
# TC-14: Emergency rollback switches
# ---------------------------------------------------------------------------


def test_tc14_governance_rollback_switches(monkeypatch):
    monkeypatch.setenv("PHONE_PILOT_GOVERNANCE_ENABLED", "0")
    assert runtime_config.is_governance_enabled() is False
    assert runtime_config.get_max_record_duration_s() == 0.0
    assert runtime_config.is_record_orphan_guard_enabled() is False
    assert runtime_config.get_wda_idle_ttl_s() == 0.0
    assert runtime_config.get_wda_max_age_s() == 0.0
    assert runtime_config.is_auto_gc_enabled() is False
    assert runtime_config.is_mcp_watchdog_enabled() is False
    assert runtime_config.get_mcp_idle_gc_s() == 0.0

    # Verify PHONE_PILOT_EAGER_IMPORTS=1 restores legacy eager imports on `import phone_pilot`
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, sys; import phone_pilot; print(json.dumps({'cv2': 'cv2' in sys.modules, 'skills': 'DeviceSkills' in phone_pilot.__dict__}))",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_python_env(PHONE_PILOT_EAGER_IMPORTS="1"),
    )
    info = json.loads(proc.stdout.strip())
    assert info["cv2"] is True
    assert info["skills"] is True
