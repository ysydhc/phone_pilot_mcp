"""
Regression tests covering the 8 iOS acceptance fixes from the
'iOS SDK Parity Gap Alignment' session:
  1. WDA multi-device / multi-simulator port isolation & 3-layer target validation
  2. iOS real-device MJPEG recording & devicectl --console unredacted logs
  3. WDA /source 512-byte UITextView truncation detection & /element/<id>/text hydration
  4. .recordings/ CWD isolation inside external Git business repositories
  5. run_script bool-vs-int return code ordering (True -> exit 0, False -> exit 1)
  6. e2e_hub.py unified iOS device serial routing & real-device recorder dispatch
  7. PopupGuard Japanese/multilingual wireless data permission dialog auto-dismiss
  8. Sandbox Fail-Fast diagnostics ([SANDBOX_BLOCKED]) in pmd runner & wda_bridge
"""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from phone_pilot.core import run_store, storage
from phone_pilot.core.telemetry.score_engine import TelemetryScoreEngine
from phone_pilot.ios import wda_bridge
from phone_pilot.ios.device import log_capture
from phone_pilot.ios.driver import iOSDriver, iOSScreenDriver, iOSUIDriver
from phone_pilot.ios.pmd import runner as pmd_runner
from phone_pilot.ios.ui import automator
from phone_pilot.script_api import popup_guard, runner as script_runner


REAL_UDID = "00008120-000E6CD63AE2201E"
SIM_A = "872D400E-B7C7-44A9-B74B-943F7930C05F"
SIM_B = "E9320CB9-C21D-4AFD-BBC6-ECBA85AA56B9"


@pytest.fixture(autouse=True)
def _reset_wda_state():
    wda_bridge._WdaClient = object
    wda_bridge._cache.clear()
    wda_bridge._failed_serials.clear()
    wda_bridge._serial_urls.clear()
    wda_bridge._serial_mjpeg_urls.clear()
    wda_bridge._forward_procs.clear()
    yield
    wda_bridge.release_all()
    wda_bridge._WdaClient = None
    wda_bridge._serial_urls.clear()
    wda_bridge._serial_mjpeg_urls.clear()


# ---------------------------------------------------------------------------
# 1. WDA port isolation & 3-layer target validation
# ---------------------------------------------------------------------------


def test_verify_client_serial_rejects_real_device_hitting_simulator_wda():
    """Real device serial hitting a simulator WDA (simulatorVersion present) must fail fast."""

    class SimWdaClient:
        def __init__(self, url):
            self.url = url

        def status(self):
            return {
                "os": {"name": "iOS", "version": "18.4"},
                "ios": {"simulatorVersion": "18.4", "ip": "127.0.0.1"},
            }

    wda_bridge._WdaClient = SimWdaClient
    with patch(
        "phone_pilot.ios.wda_bridge.pmd_utils.detect_form_factor",
        return_value="real",
    ):
        with pytest.raises(RuntimeError, match="WDA target mismatch.*real device"):
            wda_bridge.get_wda(REAL_UDID)


def test_verify_client_serial_rejects_simulator_hitting_real_wda():
    """Simulator serial hitting a physical device WDA (no simulatorVersion) must fail fast."""

    class RealWdaClient:
        def __init__(self, url):
            self.url = url

        def status(self):
            return {
                "os": {"name": "iOS", "version": "27.2.1"},
                "ios": {"ip": "192.168.1.10"},
            }

    wda_bridge._WdaClient = RealWdaClient
    with (
        patch(
            "phone_pilot.ios.wda_bridge.pmd_utils.detect_form_factor",
            return_value="simulator",
        ),
        patch(
            "phone_pilot.ios.wda_bridge._detect_simulator_wda_owner_udid",
            return_value=None,
        ),
    ):
        with pytest.raises(RuntimeError, match="WDA target mismatch.*simulator"):
            wda_bridge.get_wda(SIM_A)


def test_verify_client_serial_rejects_wrong_simulator_port_owner():
    """Multi-simulator guard: port 8100 owned by SIM_B must be rejected when targeting SIM_A."""

    class SimWdaClient:
        def __init__(self, url):
            self.url = url

        def status(self):
            return {
                "os": {"name": "iOS", "version": "18.4"},
                "ios": {"simulatorVersion": "18.4"},
            }

    wda_bridge._WdaClient = SimWdaClient
    with (
        patch(
            "phone_pilot.ios.wda_bridge.pmd_utils.detect_form_factor",
            return_value="simulator",
        ),
        patch(
            "phone_pilot.ios.wda_bridge._detect_simulator_wda_owner_udid",
            return_value=SIM_B,
        ),
    ):
        with pytest.raises(RuntimeError, match=f"owned by simulator \\[{SIM_B}\\]"):
            wda_bridge.get_wda(SIM_A)


def test_wda_mjpeg_url_derivation_and_real_device_forward():
    wda_bridge.set_wda_url(REAL_UDID, "8200")
    assert wda_bridge.wda_mjpeg_url(REAL_UDID) == "http://127.0.0.1:9200"

    wda_bridge.set_wda_mjpeg_url(REAL_UDID, "9255")
    assert wda_bridge.wda_mjpeg_url(REAL_UDID) == "http://127.0.0.1:9255"

    p_wda = MagicMock()
    p_wda.poll.return_value = None
    p_mjpeg = MagicMock()
    p_mjpeg.poll.return_value = None
    with (
        patch(
            "phone_pilot.ios.wda_bridge.pmd_utils.pmd_executable",
            return_value="/usr/local/bin/pymobiledevice3",
        ),
        patch("subprocess.Popen", side_effect=[p_wda, p_mjpeg]) as popen,
    ):
        res = wda_bridge.ensure_real_device_wda_forward(
            REAL_UDID, wda_port=8234, mjpeg_port=9234
        )
    assert res["ok"] is True
    assert res["wda_url"] == "http://127.0.0.1:8234"
    assert res["mjpeg_url"] == "http://127.0.0.1:9234"
    assert popen.call_count == 2

    # Second call reuses live forwarders
    res2 = wda_bridge.ensure_real_device_wda_forward(REAL_UDID)
    assert res2["ok"] is True and res2["reused"] is True

    wda_bridge.stop_wda_forward(REAL_UDID)
    p_wda.terminate.assert_called_once()
    p_mjpeg.terminate.assert_called_once()


# ---------------------------------------------------------------------------
# 2. Real-device devicectl --console unredacted logs & MJPEG stop
# ---------------------------------------------------------------------------


def test_log_capture_devicectl_console_command_and_udid():
    with (
        patch(
            "phone_pilot.ios.device.log_capture.pmd_utils.detect_form_factor",
            return_value="real",
        ),
        patch(
            "phone_pilot.ios.device.log_capture.pmd_utils.xcrun_executable",
            return_value="xcrun",
        ),
    ):
        cmd = log_capture._build_cmd(
            REAL_UDID,
            level="",
            engine="devicectl",
            bundle_id="com.example.demo",
            launch_args=["-Env", "staging"],
        )
    assert cmd == [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        REAL_UDID,
        "--console",
        "--terminate-existing",
        "com.example.demo",
        "-Env",
        "staging",
    ]

    # Default syslog on real device includes --udid
    with (
        patch(
            "phone_pilot.ios.device.log_capture.pmd_utils.detect_form_factor",
            return_value="real",
        ),
        patch(
            "phone_pilot.ios.device.log_capture.pmd_utils.pmd_executable",
            return_value="pymobiledevice3",
        ),
    ):
        cmd_syslog = log_capture._build_cmd(REAL_UDID, level="info")
    assert cmd_syslog == [
        "pymobiledevice3",
        "syslog",
        "--udid",
        REAL_UDID,
        "--level",
        "info",
    ]


def test_stop_screenrecord_real_device_sends_quit_and_sigint():
    import signal

    drv = iOSScreenDriver(REAL_UDID)
    fake_proc = MagicMock()
    drv._record_proc = fake_proc
    drv._record_path = "/tmp/real.mp4"
    drv._record_engine = "wda_mjpeg_ffmpeg"

    res = drv.stop_screenrecord()
    assert res["ok"] is True
    assert res["engine"] == "wda_mjpeg_ffmpeg"
    fake_proc.stdin.write.assert_called_once_with(b"q\n")
    fake_proc.send_signal.assert_called_once_with(signal.SIGINT)


# ---------------------------------------------------------------------------
# 3. WDA /source 512-byte truncation hydration
# ---------------------------------------------------------------------------


def test_wda_source_512_byte_truncation_hydrated_via_element_text():
    full_json = '{"cloud_control": "' + ("x" * 1200) + '"}'
    truncated_json = full_json[:509]

    source = {
        "type": "XCUIElementTypeApplication",
        "children": [
            {
                "type": "XCUIElementTypeTextView",
                "name": "demo_cloud_config_json_editor",
                "label": "",
                "value": truncated_json,
                "isEnabled": True,
                "rect": {"x": 0, "y": 100, "width": 390, "height": 300},
            }
        ],
    }

    fake_http = MagicMock()
    fake_http.post.return_value = {"value": {"ELEMENT": "elem-123"}}
    fake_http.get.return_value = {"value": full_json}
    fake_client = MagicMock()
    fake_client.http = fake_http
    fake_client.session_id = "sess-1"
    fake_client.source.return_value = source
    fake_client.scale = 1.0
    fake_client.window_size.return_value = (390, 844)

    ui = iOSUIDriver(REAL_UDID)
    with patch(
        "phone_pilot.ios.driver._wda_call",
        side_effect=lambda serial, fn: fn(fake_client),
    ):
        elems = ui.find_elements({"resource_id": "demo_cloud_config_json_editor"})
        assert len(elems) == 1
        assert elems[0]["value"] == full_json
        assert elems[0].get("text_hydrated") is True

        direct = ui.get_element_full_text("demo_cloud_config_json_editor")
        assert direct == full_json


# ---------------------------------------------------------------------------
# 4. .recordings/ external Git repository CWD isolation
# ---------------------------------------------------------------------------


def test_recordings_root_isolates_external_git_repo(tmp_path, monkeypatch):
    ext_repo = tmp_path / "external-client-repo"
    (ext_repo / ".git").mkdir(parents=True)
    subdir = ext_repo / "sub"
    subdir.mkdir()

    monkeypatch.chdir(subdir)
    monkeypatch.delenv("PHONE_PILOT_RECORDINGS_DIR", raising=False)
    monkeypatch.delenv("PHONE_PILOT_CACHE_DIR", raising=False)
    monkeypatch.delenv("PHONE_PILOT_ALLOW_REPO_RECORDINGS", raising=False)
    monkeypatch.setenv("AGENT_DOC_ROOT", str(tmp_path / "external_docs"))

    expected = (
        tmp_path / "external_docs" / "external-client-repo" / ".recordings"
    ).resolve()

    assert storage.recordings_root(None) == expected
    assert storage.recordings_root("./.recordings") == expected
    assert run_store.run_recordings_root(None) == expected
    assert run_store.run_recordings_root("./.recordings") == expected

    monkeypatch.delenv("PHONE_PILOT_TELEMETRY_PATH", raising=False)
    engine = TelemetryScoreEngine()
    assert engine.log_path == (expected / "pp_telemetry.jsonl").resolve()
    # Business repo remains 100% untouched
    assert not (ext_repo / ".recordings").exists()
    assert not (subdir / ".recordings").exists()


def test_recordings_root_keeps_cwd_for_non_git_temp_dir(tmp_path, monkeypatch):
    plain_dir = tmp_path / "e2e-out"
    plain_dir.mkdir()
    monkeypatch.chdir(plain_dir)
    monkeypatch.delenv("PHONE_PILOT_RECORDINGS_DIR", raising=False)
    monkeypatch.delenv("PHONE_PILOT_CACHE_DIR", raising=False)

    assert storage.recordings_root(None) == (plain_dir / ".recordings").resolve()
    assert run_store.run_recordings_root(None) == (plain_dir / ".recordings").resolve()


# ---------------------------------------------------------------------------
# 5. run_script bool vs int return code ordering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ret_val,expected_code",
    [
        (True, 0),
        (False, 1),
        (0, 0),
        (2, 2),
        ({"ok": True}, 0),
        ({"ok": False}, 1),
    ],
)
def test_run_script_bool_and_int_exit_codes(ret_val, expected_code):
    fake_ctx = MagicMock()
    fake_ctx.auto_meminfo = False
    fake_ctx.meminfo_interval_s = 0
    fake_ctx.perfetto_heap_profile = False
    fake_ctx.auto_dump_hprof = False
    fake_ctx._finalized = False

    with (
        patch.object(script_runner, "_finalize_run") as mock_finalize,
        pytest.raises(SystemExit) as exc_info,
    ):
        script_runner.run_script(lambda: ret_val, ctx=fake_ctx)

    assert exc_info.value.code == expected_code
    assert mock_finalize.call_args.args[1] == expected_code


# ---------------------------------------------------------------------------
# 6. e2e_hub.py unified serial routing
# ---------------------------------------------------------------------------


def test_e2e_hub_resolve_ios_serial_precedence(monkeypatch):
    import os

    hub_env = os.environ.get("E2E_HUB_SCRIPT_PATH", "").strip()
    if not hub_env:
        pytest.skip("Set E2E_HUB_SCRIPT_PATH to test external e2e_hub integration")
    hub_path = pathlib.Path(hub_env)
    if not hub_path.is_file():
        pytest.skip("e2e_hub.py not present at E2E_HUB_SCRIPT_PATH")

    import sys

    spec = importlib.util.spec_from_file_location("e2e_hub_under_test", hub_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)

    monkeypatch.setenv("IOS_SIMULATOR_UDID", SIM_A)
    monkeypatch.delenv("IOS_DEVICE_SERIAL", raising=False)
    monkeypatch.delenv("IOS_UDID", raising=False)

    with patch(
        "phone_pilot.ios.pmd.utils.detect_form_factor", return_value="simulator"
    ):
        udid, form = mod._resolve_ios_device_serial()
        assert udid == SIM_A and form == "simulator"

        monkeypatch.setenv("IOS_DEVICE_SERIAL", SIM_B)
        udid2, _ = mod._resolve_ios_device_serial()
        assert udid2 == SIM_B

        udid3, _ = mod._resolve_ios_device_serial(REAL_UDID)
        assert udid3 == REAL_UDID


# ---------------------------------------------------------------------------
# 7. PopupGuard Japanese / multilingual wireless data dialog
# ---------------------------------------------------------------------------


def test_popup_guard_rules_include_japanese_wlan_dialog():
    perm_rule = next(
        r for r in popup_guard.DEFAULT_RULES if r.name == "system_permission"
    )
    assert "WLANとデータ通信" in perm_rule.detect_texts
    assert "WLANとデータ通信" in perm_rule.dismiss_texts
    assert "WLANとモバイルデータ通信" in perm_rule.dismiss_texts
    assert "无线局域网与蜂窝移动数据" in perm_rule.dismiss_texts
    assert "WLAN & Cellular" in perm_rule.dismiss_texts


# ---------------------------------------------------------------------------
# 8. Sandbox Fail-Fast diagnostics
# ---------------------------------------------------------------------------


def test_pmd_runner_appends_sandbox_hint_on_eperm():
    with patch(
        "subprocess.run",
        side_effect=PermissionError(1, "Operation not permitted"),
    ):
        proc = pmd_runner.run(["xcrun", "simctl", "list"])
    assert proc.returncode == 126
    assert "[SANDBOX_BLOCKED]" in proc.stderr

    fake_proc = subprocess.CompletedProcess(
        ["xcrun", "simctl", "list"],
        1,
        stdout="",
        stderr="CoreSimulatorService connection invalid: Operation not permitted",
    )
    with patch("subprocess.run", return_value=fake_proc):
        proc2 = pmd_runner.run(["xcrun", "simctl", "list"])
    assert "[SANDBOX_BLOCKED]" in proc2.stderr


def test_wda_bridge_fail_fast_on_sandbox_block():
    with (
        patch.object(
            wda_bridge,
            "get_wda",
            side_effect=PermissionError("[Errno 1] Operation not permitted"),
        ),
        patch.object(wda_bridge, "probe_tunnel") as mock_probe,
    ):
        res = wda_bridge.with_reconnect(SIM_A, lambda c: {"ok": True})

    assert res["ok"] is False
    assert res["error"] == "wda_connection_refused"
    assert res["sandbox_blocked"] is True
    assert "[SANDBOX_BLOCKED]" in res["hint"]
    # Must fail fast without wasting time probing tunnel or retrying
    mock_probe.assert_not_called()
