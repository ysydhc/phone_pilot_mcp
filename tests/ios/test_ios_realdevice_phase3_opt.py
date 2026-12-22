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


def test_ios_scrollable_derivation_and_offscreen_ghost_pruning():
    """[pp #1] ScrollView/Table/CollectionView must map scrollable=True and prune offscreen negative-Y nodes."""
    from phone_pilot.ios.ui import automator
    from phone_pilot.mcp._page_state_tools import _collect_page_elements

    wda_tree = {
        "type": "XCUIElementTypeApplication",
        "rect": {"x": 0, "y": 0, "width": 440, "height": 956},
        "children": [
            {
                "type": "XCUIElementTypeCollectionView",
                "rect": {"x": 0, "y": 80, "width": 440, "height": 800},
                "children": [
                    {
                        "type": "XCUIElementTypeStaticText",
                        "label": "GhostHotOffscreen",
                        "rect": {"x": 185, "y": -293, "width": 30, "height": 17},
                    },
                    {
                        "type": "XCUIElementTypeCell",
                        "label": "Anime Theme",
                        "rect": {"x": 20, "y": 150, "width": 180, "height": 220},
                    },
                ],
            }
        ],
    }
    ui_nodes = automator.wda_source_to_ui_nodes(wda_tree, scale=3.0)
    assert any(n.scrollable for n in ui_nodes)

    fake_drv = type(
        "_Drv",
        (),
        {
            "ui": type("_UI", (), {"dump_ui_nodes": lambda self: ui_nodes})(),
            "screen": type("_Scr", (), {"get_screen_size": lambda self: (1320, 2868)})(),
        },
    )()
    elems, scroll_areas, _ = _collect_page_elements(fake_drv, include_invisible=False, allow_ocr_fallback=False)
    assert len(scroll_areas) == 1
    assert scroll_areas[0]["direction"] == "vertical"
    labels = [e["label"] for e in elems]
    assert "Anime Theme" in labels
    assert "GhostHotOffscreen" not in labels


def test_go_back_same_bundle_ui_delta_no_false_warning_and_navbar_fallback():
    """[pp #2] go_back must clear false warning on intra-app UI delta and tap Back button when swipe is ignored."""
    # Case A: Edge swipe changes top-bar signature inside same bundle -> NO false warning!
    c1 = MagicMock()
    c1.window_size.return_value = (440, 956)
    c1.app_current.side_effect = [{"bundleId": "com.demo.app"}, {"bundleId": "com.demo.app"}]
    c1.find_elements_by_predicate.side_effect = [
        [{"type": "XCUIElementTypeButton", "name": "Back", "label": "Back", "rect": {"x": 12, "y": 54, "width": 60, "height": 36}}],
        [{"type": "XCUIElementTypeStaticText", "name": "Home", "label": "Home", "rect": {"x": 180, "y": 54, "width": 80, "height": 36}}],
    ]
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(c1)):
        r1 = iOSDriver(FAKE_UDID).go_back()
    assert r1["ok"] is True
    assert "warning" not in r1
    assert r1["method"] == "edge_swipe"

    # Case B: Edge swipe is ignored (same top-bar signature) -> auto-taps top-left Back button!
    c2 = MagicMock()
    c2.window_size.return_value = (440, 956)
    c2.app_current.side_effect = [{"bundleId": "com.demo.app"}, {"bundleId": "com.demo.app"}]
    subpage_bar = [{"type": "XCUIElementTypeButton", "name": "Back", "label": "Back", "rect": {"x": 12, "y": 54, "width": 60, "height": 36}}]
    home_bar = [{"type": "XCUIElementTypeStaticText", "name": "Settings", "label": "Settings", "rect": {"x": 170, "y": 54, "width": 100, "height": 36}}]
    c2.find_elements_by_predicate.side_effect = [subpage_bar, subpage_bar, home_bar]
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(c2)):
        r2 = iOSDriver(FAKE_UDID).go_back()
    assert r2["ok"] is True
    assert "warning" not in r2
    assert r2["method"] == "navbar_or_modal_back"
    c2.tap.assert_called_once_with(42, 72)

    # Case C: Verify redundant app_current() & window_size() roundtrips are skipped when top-bar delta proves navigation.
    c3 = MagicMock()
    c3.window_size.return_value = (440, 956)
    c3.find_elements_by_predicate.side_effect = [
        [{"type": "XCUIElementTypeButton", "name": "Back", "label": "Back", "rect": {"x": 12, "y": 54, "width": 60, "height": 36}}],
        [{"type": "XCUIElementTypeStaticText", "name": "General", "label": "General", "rect": {"x": 170, "y": 54, "width": 100, "height": 36}}],
        [{"type": "XCUIElementTypeButton", "name": "Back", "label": "Back", "rect": {"x": 12, "y": 54, "width": 60, "height": 36}}],
        [{"type": "XCUIElementTypeStaticText", "name": "Settings", "label": "Settings", "rect": {"x": 170, "y": 54, "width": 100, "height": 36}}],
    ]
    drv3 = iOSDriver(FAKE_UDID)
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(c3)):
        assert drv3.go_back()["method"] == "edge_swipe"
        assert drv3.go_back()["method"] == "edge_swipe"
    assert c3.window_size.call_count == 1
    assert c3.app_current.call_count == 0
    # Must NOT use slow compound `visible == 1 AND (... OR ...)` predicate that stalls iOS 27 WDA.
    first_pred = c3.find_elements_by_predicate.call_args_list[0].args[0]
    assert "visible == 1" not in first_pred and " OR " not in first_pred


def test_wda_predicate_preserves_attribute_name_and_empty_fast_hits_falls_back_to_source():
    client = StdlibWdaClient("http://127.0.0.1:8299")

    def _fake_http(method: str, path: str, data=None, *, timeout_s=None):
        if path == "/session":
            return {"sessionId": "sid-1", "value": {"sessionId": "sid-1"}}
        if path.endswith("/elements"):
            return {"value": [{"ELEMENT": "e1"}]}
        if path.endswith("/rect"):
            return {"value": {"x": 20, "y": 380, "width": 400, "height": 52}}
        if path.endswith("/text"):
            return {"value": "About"}
        if path.endswith("/attribute/name"):
            return {"value": "com.apple.settings.general.about"}
        if path.endswith("/name"):
            return {"value": "XCUIElementTypeCell"}
        return {"value": {}}

    with patch.object(client.http, "request", side_effect=_fake_http):
        hits = client.find_elements_by_predicate('name == "com.apple.settings.general.about"')
    assert len(hits) == 1
    assert hits[0]["name"] == "com.apple.settings.general.about"
    assert hits[0]["label"] == "About"

    # When predicate fast-path returns [], iOSUIDriver.find_elements must fall back to /source!
    ui_drv = iOSUIDriver(FAKE_UDID)
    fallback_src = {
        "type": "XCUIElementTypeApplication",
        "name": "Settings",
        "rect": {"x": 0, "y": 0, "width": 440, "height": 956},
        "isVisible": True,
        "children": [
            {
                "type": "XCUIElementTypeCell",
                "name": "com.apple.settings.general.about",
                "label": "About",
                "isEnabled": True,
                "isVisible": True,
                "rect": {"x": 20, "y": 380, "width": 400, "height": 52},
            }
        ],
    }
    with (
        patch("phone_pilot.ios.driver.automator.find_elements_fast_predicate", return_value=[]),
        patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(MagicMock())),
        patch.object(ui_drv, "_source", return_value=fallback_src) as mock_src,
        patch.object(ui_drv, "_get_scale", return_value=3.0),
    ):
        found = ui_drv.find_elements({"resource_id": "com.apple.settings.general.about"})
    assert mock_src.call_count == 1
    assert len(found) == 1
    assert found[0]["name"] == "com.apple.settings.general.about"


def test_vip_paywall_occluded_feed_pruning_and_mislabeled_corner_close():
    """[pp #3] overFullScreen VIP paywall must prune occluded feed cells and dismiss mislabeled corner [X]."""
    from phone_pilot.ios.ui import automator
    from phone_pilot.script_api.popup_guard import PopupGuard

    paywall_tree = {
        "type": "XCUIElementTypeApplication",
        "rect": {"x": 0, "y": 0, "width": 440, "height": 956},
        "children": [
            {
                "type": "XCUIElementTypeWindow",
                "rect": {"x": 0, "y": 0, "width": 440, "height": 956},
                "children": [
                    {
                        "type": "XCUIElementTypeCollectionView",
                        "rect": {"x": 0, "y": 80, "width": 440, "height": 820},
                        "children": [
                            {"type": "XCUIElementTypeCell", "label": "OccludedFontCell", "rect": {"x": 20, "y": 200, "width": 180, "height": 90}},
                        ],
                    },
                    {
                        "type": "XCUIElementTypeOther",
                        "rect": {"x": 0, "y": 0, "width": 440, "height": 956},
                        "children": [
                            # Top-left [X] mislabeled as 'Fonts' (exact commercial app pattern)
                            {"type": "XCUIElementTypeButton", "label": "Fonts", "rect": {"x": 22, "y": 64, "width": 22, "height": 22}},
                            {"type": "XCUIElementTypeButton", "label": "Restore", "rect": {"x": 350, "y": 64, "width": 70, "height": 24}},
                            {"type": "XCUIElementTypeStaticText", "label": "Unlock VIP Pro Features", "rect": {"x": 60, "y": 320, "width": 320, "height": 40}},
                            {"type": "XCUIElementTypeButton", "label": "Start Free Trial", "rect": {"x": 40, "y": 780, "width": 360, "height": 56}},
                        ],
                    },
                ],
            }
        ],
    }
    pruned_nodes = automator.wda_source_to_ui_nodes(paywall_tree, scale=3.0, prune_occluded_modals=True)
    pruned_texts = [n.text for n in pruned_nodes]
    assert "OccludedFontCell" not in pruned_texts
    assert "Unlock VIP Pro Features" in pruned_texts

    tapped: list[tuple[int, int]] = []
    ctx = type(
        "_Ctx",
        (),
        {
            "driver": type(
                "_PDrv",
                (),
                {
                    "platform": "ios",
                    "ui": type("_PUI", (), {"dump_ui_nodes": lambda self: pruned_nodes, "get_current_activity": lambda self: {"package": "com.demo.kb", "activity": ""}})(),
                    "screen": type("_PScr", (), {"get_screen_size": lambda self: (1320, 2868), "screenshot": lambda self: b""})(),
                    "input": type("_PIn", (), {"tap": lambda self, x, y: tapped.append((x, y))})(),
                },
            )()
        },
    )()
    guard = PopupGuard(ctx)
    dismissed = guard._dismiss_vip_paywall(pruned_nodes)
    assert dismissed is not None
    assert dismissed["popup_type"] == "vip_paywall"
    # Tapped top-left mislabeled [X] (~99, 225), NEVER Restore (~1155, 228) or Start Free Trial!
    assert len(tapped) == 1
    assert tapped[0][0] < 200 and tapped[0][1] < 320


def test_sparse_hybrid_page_auto_enriches_ocr_and_icons():
    """[pp #4] Sparse 6-node hybrid page must auto-run vision enrichment and set ui_source='uia+vision_hybrid'."""
    import asyncio
    from PIL import ImageDraw
    from phone_pilot.core import ui_snapshot_cache
    from phone_pilot.core.ui_node import UINode
    from phone_pilot.mcp._page_state_tools import phone_get_page_state

    ui_snapshot_cache.invalidate()
    sparse_nodes = [
        UINode(text="Back", class_name="XCUIElementTypeButton", bounds="[30,140][150,210]", clickable=True),
        UINode(text="AI Studio", class_name="XCUIElementTypeStaticText", bounds="[480,145][840,205]"),
        UINode(text="Toolbar", class_name="XCUIElementTypeToolbar", bounds="[0,2650][1320,2868]"),
    ]
    canvas_im = Image.new("RGB", (600, 1200), (245, 245, 248))
    draw = ImageDraw.Draw(canvas_im)
    # Draw crisp pure-graphic [X] button in top-right corner
    draw.ellipse((515, 75, 565, 125), fill=(40, 40, 45))
    draw.line((528, 88, 552, 112), fill=(255, 255, 255), width=4)
    draw.line((552, 88, 528, 112), fill=(255, 255, 255), width=4)
    buf = io.BytesIO()
    canvas_im.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    fake_drv = type(
        "_HDrv",
        (),
        {
            "platform": "ios",
            "ui": type(
                "_HUI",
                (),
                {
                    "dump_ui_nodes": lambda self: sparse_nodes,
                    "get_current_activity": lambda self: {"ok": True, "package": "com.demo.hybrid", "activity": ""},
                },
            )(),
            "screen": type(
                "_HScr",
                (),
                {
                    "get_screen_size": lambda self: (600, 1200),
                    "screenshot": lambda self: png_bytes,
                },
            )(),
        },
    )()

    with (
        patch("phone_pilot.mcp._page_state_tools._resolve_device_serial", return_value=("sim-hybrid-1", "ios", None)),
        patch("phone_pilot.mcp._page_state_tools.get_driver", return_value=fake_drv),
        patch(
            "phone_pilot.mcp._page_state_tools._ocr_fallback_elements_and_texts",
            return_value=(
                [
                    {
                        "index": 0,
                        "type": "text",
                        "label": "Generate Custom Sticker",
                        "center": [300, 620],
                        "bounds": [140, 590, 460, 650],
                        "clickable": True,
                        "scrollable": False,
                        "resource_id": "",
                    }
                ],
                ["Generate Custom Sticker"],
            ),
        ),
    ):
        ps = asyncio.run(phone_get_page_state(device_serial="sim-hybrid-1", platform="ios"))

    assert ps["ok"] is True
    assert ps["ui_source"] == "uia+vision_hybrid"
    labels = [e["label"] for e in ps["elements"]]
    assert "Generate Custom Sticker" in labels


def test_wda_server_side_predicate_fast_lookup():
    """[pp #5] Cold-cache find_elements must use server-side predicate without dumping giant /source."""
    from phone_pilot.core import ui_snapshot_cache

    ui_snapshot_cache.invalidate()
    client = MagicMock()
    client.scale = 3.0
    client.find_elements_by_predicate.return_value = [
        {
            "type": "XCUIElementTypeCell",
            "name": "General",
            "label": "通用",
            "value": "",
            "isEnabled": True,
            "isVisible": True,
            "rect": {"x": 16, "y": 280, "width": 408, "height": 48},
        }
    ]
    ui_drv = iOSUIDriver(FAKE_UDID)
    ui_drv._screen_size_cache = (1320, 2868)
    with patch("phone_pilot.ios.driver._wda_call", side_effect=lambda s, fn: fn(client)):
        hits = ui_drv.find_elements({"text_contains": "通用"})

    assert len(hits) == 1
    assert hits[0]["label"] == "通用"
    assert hits[0]["center_x"] == 660
    client.source.assert_not_called()


def test_safety_policy_companion_profile_ios_keyboard_and_extra_packages():
    """[MobileQA #7] companion_profile='ios_keyboard' allows Notes/Preferences while blocking unrelated apps & purchases."""
    from phone_pilot.core.guard.safety_floor import (
        evaluate_mcp_tool_safety,
        reset_safety_policy,
        set_safety_policy,
    )

    try:
        pol = set_safety_policy(
            mode="headless_scoped",
            target_package="com.demo.ime",
            companion_profile="ios_keyboard",
        )
        assert "com.apple.mobilenotes" in pol["allowed_packages"]
        assert "com.apple.Preferences" in pol["allowed_packages"]
        assert evaluate_mcp_tool_safety("phone_launch_app", {"package": "com.apple.mobilenotes"}) is None
        blocked_pkg = evaluate_mcp_tool_safety("phone_launch_app", {"package": "com.unrelated.game"})
        assert blocked_pkg is not None and blocked_pkg["error"] == "SAFETY_BLOCKED"
        blocked_buy = evaluate_mcp_tool_safety("phone_tap_text", {"text": "Confirm Purchase"})
        assert blocked_buy is not None and blocked_buy["error"] == "SAFETY_BLOCKED"
    finally:
        reset_safety_policy()


