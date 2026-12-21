"""Unit tests for iOS real-device Phase 3 optimizations (zero-dep WDA HTTP, devicectl, MJPEG ring, Retina scale)."""

from __future__ import annotations

import base64
import io
import json
import plistlib
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from phone_pilot.core.capture.frame_ring import FrameRing, MJPEGStreamPoller
from phone_pilot.extensions.vision.replan_watch import ReplanWatch, smart_wait_with_replan
from phone_pilot.ios import wda_bridge
from phone_pilot.ios.driver import iOSAppDriver, iOSDriver, iOSUIDriver
from phone_pilot.ios.pmd import runner as pmd_runner
from phone_pilot.ios.pmd import utils as pmd_utils
from phone_pilot.ios.wda_http_client import StdlibWdaClient


FAKE_UDID = "00008150-0011223344556677"


def _make_png(w: int = 1320, h: int = 2868) -> bytes:
    im = Image.new("RGB", (w, h), (30, 35, 45))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_stdlib_wda_client_session_and_retina_scale_calibration() -> None:
    png_3x = _make_png(1320, 2868)
    b64_png = base64.b64encode(png_3x).decode("ascii")

    client = StdlibWdaClient("http://127.0.0.1:8299")
    calls: list[tuple[str, str]] = []

    def _fake_req(method: str, path: str, data=None, *, timeout_s=None):
        calls.append((method, path))
        if path == "/status":
            return {"value": {"ready": True, "ios": {"udid": FAKE_UDID}}}
        if path == "/session":
            return {"sessionId": "sid-123", "value": {"sessionId": "sid-123"}}
        if path.endswith("/appium/settings"):
            return {"value": {}}
        if path.endswith("/wda/screen"):
            # Simulate a new iPhone model where /wda/screen omits or reports scale=1.0
            return {"value": {"scale": 1.0}}
        if path.endswith("/window/size"):
            return {"value": {"width": 440, "height": 956}}
        if path == "/screenshot":
            return {"value": b64_png}
        if path.endswith("/actions"):
            return {"value": None}
        return {"value": {}}

    with patch.object(client.http, "request", side_effect=_fake_req):
        assert client.window_size() == (440, 956)
        # Auto-calibrated from 1320px / 440pt == 3.0x!
        assert client.scale == 3.0
        client.tap(220, 400)
        assert any(p.endswith("/actions") for _, p in calls)


def test_devicectl_tunnel_probe_and_fake_rc0_launch_fallback(tmp_path: Path) -> None:
    pmd_utils.invalidate_device_cache()
    devicectl_list = f"MyTestPhone   host   {FAKE_UDID} (UDID)   connected   iPhone (iPhone18,2)   physical\n"
    with (
        patch.object(pmd_utils, "detect_form_factor", return_value="real"),
        patch.object(pmd_utils, "pmd_executable", return_value="pmd"),
        patch.object(pmd_utils, "devicectl_prefix", return_value=["xcrun", "devicectl"]),
        patch.object(
            pmd_runner,
            "run",
            side_effect=[
                subprocess.CompletedProcess(["pmd"], 1, "", ""),
                subprocess.CompletedProcess(["pmd"], 1, "", ""),
                subprocess.CompletedProcess(["devicectl"], 0, devicectl_list, ""),
            ],
        ),
    ):
        tun = pmd_utils.probe_tunnel(FAKE_UDID)
        assert tun["ok"] is True and tun["engine"] == "devicectl"

    # Simulate pymobiledevice3 dvt launch exiting with rc=0 while printing Tunneld ERROR
    fake_rc0_tunnel_err = subprocess.CompletedProcess(
        ["pmd"],
        0,
        "",
        "ERROR Unable to connect to Tunneld. You can start one using: sudo python3 -m pymobiledevice3 remote tunneld",
    )
    devicectl_ok = subprocess.CompletedProcess(
        ["devicectl"], 0, "Launched application with com.demo.app bundle identifier.", ""
    )
    with (
        patch("phone_pilot.ios.driver.pmd_utils.detect_form_factor", return_value="real"),
        patch("phone_pilot.ios.driver.pmd_utils.pmd_executable", return_value="pmd"),
        patch("phone_pilot.ios.driver.pmd_utils.devicectl_prefix", return_value=["xcrun", "devicectl"]),
        patch("phone_pilot.ios.driver.pmd_runner.run", side_effect=[fake_rc0_tunnel_err, devicectl_ok]),
    ):
        res = iOSAppDriver(FAKE_UDID).launch_app("com.demo.app")
        assert res["ok"] is True and res["engine"] == "devicectl"


def test_real_device_xctestrun_uses_iphoneos_platform_and_runner_plist_bundle_id(tmp_path: Path) -> None:
    runner_dir = tmp_path / "WebDriverAgentRunner-Runner.app"
    (runner_dir / "PlugIns" / "WebDriverAgentRunner.xctest").mkdir(parents=True)
    with (runner_dir / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": "com.custom.team.WDARunner.xctrunner"}, fh)

    out_xctest = tmp_path / "real_wda.xctestrun"
    wda_bridge.build_wda_xctestrun(
        runner_dir,
        port=8100,
        mjpeg_port=9100,
        is_real_device=True,
        out_path=out_xctest,
    )
    parsed = plistlib.loads(out_xctest.read_bytes())["WebDriverAgentRunner"]
    assert parsed["TestHostBundleIdentifier"] == "com.custom.team.WDARunner.xctrunner"
    assert "iPhoneOS.platform" in parsed["TestingEnvironmentVariables"]["DYLD_FRAMEWORK_PATH"]
    assert parsed["EnvironmentVariables"]["USE_IP"] == "127.0.0.1"
    assert parsed["EnvironmentVariables"]["MJPEG_SERVER_PORT"] == "9100"
    assert "UITargetAppPath" not in parsed
    assert parsed["UseUITargetAppProvidedByTests"] is True

    # Simulator locator must NEVER return a CoreSimulator bundle when form_factor == 'real'
    with patch.object(wda_bridge.pmd_utils, "detect_form_factor", return_value="real"):
        assert wda_bridge.locate_simulator_wda_runner_app(FAKE_UDID) is None


def test_go_recents_converts_retina_pixels_to_logical_points() -> None:
    client = MagicMock()
    client.scale = 3.0
    client.window_size.return_value = (440, 956)
    drv = iOSDriver(FAKE_UDID)
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(client)):
        res = drv.go_recents()
    assert res["ok"] is True
    args = client.swipe.call_args.args
    # Must swipe in logical points (~220, 948 -> ~220, 573), NOT 3x pixels (660, 2858)!
    assert args[0] == 220 and args[1] < 960


def test_ios_ui_not_idle_sets_flag_and_wda_mjpeg_smart_wait() -> None:
    client = MagicMock()
    client.scale = 3.0
    client.source.side_effect = RuntimeError("WDA HTTP 500: Cannot snapshot view hierarchy within quiescence timeout")
    ui_drv = iOSUIDriver(FAKE_UDID)
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(client)):
        assert ui_drv.dump_ui_nodes() == []
        assert ui_drv._last_dump_error == "ui_not_idle"

    # Verify smart_wait_with_replan uses wda_mjpeg_ring on platform='ios'
    ring = FrameRing(capacity=2, threshold=1.2)
    im1 = Image.new("RGB", (200, 400), (20, 20, 20))
    im2 = Image.new("RGB", (200, 400), (20, 20, 20))
    from PIL import ImageDraw

    ImageDraw.Draw(im2).rectangle((20, 200, 180, 340), fill=(240, 240, 240))
    b1, b2 = io.BytesIO(), io.BytesIO()
    im1.save(b1, format="JPEG")
    im2.save(b2, format="JPEG")

    fake_poller = MJPEGStreamPoller("http://127.0.0.1:9299", ring)
    fake_poller._thread = threading.current_thread()  # mark alive

    with (
        patch("phone_pilot.core.capture.frame_ring.get_device_frame_ring", return_value=ring),
        patch("phone_pilot.core.capture.frame_ring.ensure_ios_frame_stream", return_value=fake_poller),
    ):
        ring.push(b1.getvalue(), captured_mono=time.monotonic() - 1.0, force=True)

        def _push_popup():
            time.sleep(0.05)
            ring.push(b2.getvalue(), captured_mono=time.monotonic())
            time.sleep(0.05)
            im3 = Image.new("RGB", (200, 400), (20, 20, 20))
            ImageDraw.Draw(im3).rectangle((10, 20, 190, 140), fill=(250, 250, 250))
            b3 = io.BytesIO()
            im3.save(b3, format="JPEG")
            ring.push(b3.getvalue(), captured_mono=time.monotonic())

        t = threading.Thread(target=_push_popup, daemon=True)
        t.start()
        watch = ReplanWatch(cooldown_s=0.01, min_area_ratio=0.02)
        watch.mark_own_action(time.monotonic() - 2.0)
        ios_drv = type("_IOSDrv", (), {"device_serial": FAKE_UDID, "platform": "ios", "screen": None})()
        out = smart_wait_with_replan(ios_drv, 2.0, watch=watch, prefer_stream=True, poll_interval_s=0.03)
        t.join(timeout=1.0)
    assert out["via"] == "wda_mjpeg_ring"
    assert out["interrupted"] is True
    assert json.dumps(out)


def test_screenrecord_fresh_process_auto_bootstraps_mjpeg_forward(tmp_path):
    """Fresh process calling start_screenrecord before _wda_call must auto-forward WDA MJPEG."""
    from phone_pilot.ios.driver import iOSScreenDriver

    fake_proc = MagicMock()
    probe_calls: list[str] = []

    def _probe(url: str) -> bool:
        probe_calls.append(url)
        return url == "http://127.0.0.1:19100"

    with (
        patch("phone_pilot.ios.driver.pmd_utils.detect_form_factor", return_value="real"),
        patch("shutil.which", return_value="/usr/local/bin/ffmpeg"),
        patch("phone_pilot.ios.driver.wda_bridge.wda_mjpeg_url", side_effect=["http://127.0.0.1:9100", "http://127.0.0.1:19100"]),
        patch("phone_pilot.ios.driver.wda_bridge._try_bootstrap_real_device_wda", return_value=True) as boot_mock,
        patch.object(iOSScreenDriver, "_probe_tcp_endpoint", side_effect=_probe),
        patch("subprocess.Popen", return_value=fake_proc),
    ):
        res = iOSScreenDriver(FAKE_UDID).start_screenrecord(str(tmp_path / "out.mp4"))

    assert res["ok"] is True
    boot_mock.assert_called_once_with(FAKE_UDID)
    assert probe_calls == ["http://127.0.0.1:9100", "http://127.0.0.1:19100"]

