"""Regression tests for real-device arena Bad Case fixes in phone_pilot."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from phone_pilot.android.device.lock import wake_and_unlock
from phone_pilot.android.driver import AndroidDriver
from phone_pilot.android.ui import automator
from phone_pilot.core import ui_snapshot_cache
from phone_pilot.core.ui_node import UINode
from phone_pilot.mcp._input_tools import phone_tap
from phone_pilot.mcp._page_state_tools import (
    _collect_page_elements,
    _detect_element_drift,
    phone_get_page_state,
)


def _solid_png_bytes(color: tuple[int, int, int], w: int = 120, h: int = 200) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_dump_ui_xml_ui_not_idle_never_reads_stale_file_or_poisons_tty() -> None:
    serial = "emu-dynamic-01"
    automator._tty_dump_supported.pop(serial, None)
    seen_cmds: list[list[str]] = []

    def _fake_tty_busy(cmd: list[str], **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout="ERROR: could not get idle state.\n",
            stderr="",
        )

    with mock.patch.object(automator, "keep_screen_alive", return_value=None), mock.patch.object(
        automator.CommandRunner, "run", side_effect=_fake_tty_busy
    ):
        res = automator.dump_ui_xml(serial, compressed=True)

    assert res["ok"] is False
    assert res["error"] == "ui_not_idle"
    assert automator._tty_dump_supported.get(serial) is None
    assert not any("cat" in c for c in seen_cmds)

    # Also verify CommandRunner timeout (returncode=124) is classified as ui_not_idle and reaps stuck uiautomator
    seen_cmds.clear()

    def _fake_tty_rc124(cmd: list[str], **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            returncode=124 if "dump" in cmd else 0,
            stdout="",
            stderr="[agent] timeout after 3.2s" if "dump" in cmd else "",
        )

    with mock.patch.object(automator, "keep_screen_alive", return_value=None), mock.patch.object(
        automator.CommandRunner, "run", side_effect=_fake_tty_rc124
    ):
        res_124 = automator.dump_ui_xml(serial, compressed=True)

    assert res_124["ok"] is False and res_124["error"] == "ui_not_idle"
    assert any("pkill" in c for c in seen_cmds)

    # Also verify file fallback path uses unique temp path and never cats stale /sdcard/window_dump.xml
    automator._tty_dump_supported[serial] = False
    seen_cmds.clear()

    def _fake_file_busy(cmd: list[str], **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout="ERROR: could not get idle state.\n",
            stderr="",
        )

    try:
        with mock.patch.object(automator, "keep_screen_alive", return_value=None), mock.patch.object(
            automator.CommandRunner, "run", side_effect=_fake_file_busy
        ):
            res_file = automator.dump_ui_xml(serial, compressed=True)
    finally:
        automator._tty_dump_supported.pop(serial, None)

    assert res_file["ok"] is False
    assert res_file["error"] == "ui_not_idle"
    assert res_file["dump_path"] != "/sdcard/window_dump.xml"
    assert not any("cat" in c for c in seen_cmds)


def test_page_state_degrades_to_ocr_fast_path_on_ui_not_idle() -> None:
    ui_snapshot_cache.invalidate()
    driver = mock.MagicMock()
    driver.ui.get_current_activity.return_value = {"package": "com.example.sysinfo", "activity": ".MainActivity"}
    driver.screen.get_screen_size.return_value = (1080, 2400)
    driver.ui.dump_ui_nodes.side_effect = RuntimeError("Failed to dump UI: ui_not_idle")
    driver.ui._last_dump_error = "ui_not_idle"
    driver.screen.screenshot.return_value = _solid_png_bytes((240, 240, 240))

    fake_ocr_boxes = [
        {"text": "SOC", "x": 40, "y": 295, "w": 90, "h": 40, "conf": 95.0, "center_x": 85, "center_y": 315},
        {"text": "DEVICE", "x": 240, "y": 295, "w": 130, "h": 40, "conf": 96.0, "center_x": 305, "center_y": 315},
        {"text": "Total", "x": 40, "y": 620, "w": 90, "h": 36, "conf": 93.0, "center_x": 85, "center_y": 638},
        {"text": "RAM", "x": 142, "y": 620, "w": 80, "h": 36, "conf": 94.0, "center_x": 182, "center_y": 638},
        {"text": "日", "x": 40, "y": 720, "w": 32, "h": 34, "conf": 92.0, "center_x": 56, "center_y": 737},
        {"text": "本", "x": 78, "y": 720, "w": 32, "h": 34, "conf": 92.0, "center_x": 94, "center_y": 737},
    ]

    with (
        mock.patch("phone_pilot.mcp._page_state_tools._resolve_device_serial", return_value=("emu-ocr", "android", None)),
        mock.patch("phone_pilot.mcp._page_state_tools.get_driver", return_value=driver),
        mock.patch("phone_pilot.extensions.ocr.tesseract.ocr_image", return_value=fake_ocr_boxes),
    ):
        state = asyncio.run(phone_get_page_state(device_serial="emu-ocr", platform="android"))

    assert state["ok"] is True
    assert state["ui_not_idle"] is True
    assert state["ui_source"] == "ocr_fallback"
    labels = [e["label"] for e in state["elements"]]
    assert "DEVICE" in labels
    assert "Total RAM" in labels
    assert "日本" in labels
    assert driver.screen.screenshot.call_count == 1


def test_wake_and_unlock_without_pin_rejects_locked_keyguard_and_page_state_black_frame() -> None:
    locked_state = {
        "ok": True,
        "device_serial": "emu-lock",
        "screen_on": True,
        "screen_state": "locked",
        "locked": True,
    }
    with (
        mock.patch("phone_pilot.android.device.lock.get_device_state", return_value=locked_state),
        mock.patch("phone_pilot.android.device.lock.input_keyevent", return_value={"ok": True}),
        mock.patch("phone_pilot.android.device.lock.input_swipe", return_value={"ok": True}),
        mock.patch("phone_pilot.android.device.lock.get_screen_size", return_value=(1080, 2400)),
    ):
        unlock_res = wake_and_unlock("emu-lock", pin=None, swipe_wait_s=0.0, settle_s=0.0)

    assert unlock_res["ok"] is False
    assert unlock_res["error"] == "keyguard_locked_pin_required"

    # Also verify awake, keyguard_locked, and FLAG_SECURE solid-black screenshot detection in phone_get_page_state
    ui_snapshot_cache.invalidate()
    driver = mock.MagicMock()
    driver.ui.get_current_activity.return_value = {"package": "com.android.systemui", "activity": ".Keyguard"}
    driver.screen.get_screen_size.return_value = (1080, 2400)
    driver.ui.dump_ui_nodes.return_value = []
    driver.get_lock_state.return_value = {"ok": True, "screen_on": False, "locked": True, "screen_state": "screen_off"}
    driver.screen.screenshot.return_value = _solid_png_bytes((0, 0, 0))

    with (
        mock.patch("phone_pilot.mcp._page_state_tools._resolve_device_serial", return_value=("emu-lock", "android", None)),
        mock.patch("phone_pilot.mcp._page_state_tools.get_driver", return_value=driver),
    ):
        ps = asyncio.run(phone_get_page_state(device_serial="emu-lock", platform="android", include_screenshot=True))

    assert ps["ok"] is True
    assert ps["awake"] is False
    assert ps["keyguard_locked"] is True
    assert ps["is_black_frame"] is True
    assert "FLAG_SECURE" in ps["diagnostic_hint"]


def test_launch_app_resolves_activity_via_cmd_package_and_checks_foreground() -> None:
    drv = AndroidDriver("emu-launch")
    dispatched: list[list[str]] = []

    def _run_ok(cmd: list[str], **_kw):
        dispatched.append(list(cmd))
        if "resolve-activity" in cmd:
            return SimpleNamespace(returncode=0, stdout="priority=0 preferredOrder=0\ncom.example.demo/.MainActivity\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="Status: ok\nLaunchState: COLD\n", stderr="")

    with (
        mock.patch("phone_pilot.android.adb.runner.CommandRunner.run", side_effect=_run_ok),
        mock.patch("phone_pilot.android.driver.get_current_focus", return_value={"package": "com.example.demo", "activity": ".MainActivity"}),
    ):
        ok_res = drv.app.launch_app("com.example.demo")

    assert ok_res["ok"] is True
    assert ok_res["component"] == "com.example.demo/.MainActivity"
    assert not any("monkey" in c for c in dispatched)
    assert any("am" in c and "-W" in c and "com.example.demo/.MainActivity" in c for c in dispatched)

    # Mismatched foreground (stuck on launcher) must return ok=False
    with (
        mock.patch("phone_pilot.android.adb.runner.CommandRunner.run", side_effect=_run_ok),
        mock.patch("phone_pilot.android.driver.get_current_focus", return_value={"package": "com.miui.home", "activity": ".launcher.Launcher"}),
        mock.patch("time.sleep", return_value=None),
    ):
        bad_res = drv.app.launch_app("com.example.demo")

    assert bad_res["ok"] is False
    assert "launch_foreground_mismatch" in bad_res["error"]


def test_unnamed_clickable_card_child_text_aggregation_drift_and_norm1000_tap() -> None:
    driver = mock.MagicMock()
    driver.ui.dump_ui_nodes.return_value = [
        UINode(text="", bounds="[0,400][1080,580]", clickable=True, class_name="android.widget.LinearLayout"),
        UINode(text="Detailed info and specs", bounds="[60,430][680,490]", clickable=False, class_name="android.widget.TextView"),
        UINode(text="RAM, CPU, Android version", bounds="[60,495][680,545]", clickable=False, class_name="android.widget.TextView"),
        UINode(text="Copy", bounds="[880,440][1040,540]", clickable=True, class_name="android.widget.Button"),
    ]
    elems, _, _ = _collect_page_elements(driver, include_invisible=False)
    card_el = next(e for e in elems if e["bounds"] == [0, 400, 1080, 580])
    copy_el = next(e for e in elems if e["bounds"] == [880, 440, 1040, 540])
    assert "Detailed info and specs" in card_el["label"]
    assert "Copy" not in card_el["label"]
    assert copy_el["label"] == "Copy"

    # Stationary unnamed control does not misfire stale_target, while replaced non-empty label still blocks
    expected_unnamed = {"type": "view", "label": "", "center": [100, 100], "bounds": [50, 50, 150, 150], "clickable": True}
    live_unnamed = [{"type": "view", "label": "Aggregated Title", "center": [100, 100], "bounds": [52, 50, 150, 150], "clickable": True}]
    assert _detect_element_drift(expected_unnamed, live_unnamed, 0) is not None

    expected_skip = {"type": "button", "label": "Skip Ad", "center": [950, 100], "bounds": [900, 70, 1000, 130], "clickable": True}
    live_hijack = [{"type": "button", "label": "Install Now", "center": [950, 100], "bounds": [900, 70, 1000, 130], "clickable": True}]
    assert _detect_element_drift(expected_skip, live_hijack, 0) is None

    # norm1000 coordinate space scaling on 1080x2400 screen
    tap_drv = mock.MagicMock()
    tap_drv.screen.get_screen_size.return_value = (1080, 2400)
    tap_drv.input.tap.return_value = {"ok": True}
    with (
        mock.patch("phone_pilot.mcp._input_tools._with_device", side_effect=lambda fn, s, p: fn(s, p)),
        mock.patch("phone_pilot.mcp._input_tools.get_driver", return_value=tap_drv),
    ):
        tap_ok = asyncio.run(phone_tap("emu-norm", 500, 250, platform="android", wait_s=0.0, coord_space="norm1000"))
        tap_oob = asyncio.run(phone_tap("emu-norm", 1200, 250, platform="android", wait_s=0.0, coord_space="norm1000"))

    assert tap_ok["ok"] is True and tap_ok["x"] == 540 and tap_ok["y"] == 600
    assert tap_oob["ok"] is False and "0..1000" in tap_oob["error"]


def test_round2_xml_unescape_compose_tap_text_desc_fallback_and_multiline_drift() -> None:
    xml_raw = (
        '<hierarchy><node index="0" text="What&#39;s new" '
        'content-desc="Device Info: System &amp; CPU Info&#10;Star rating: 4.8&#10;1\u202fCr+" '
        'class="android.view.View" clickable="true" bounds="[0,400][1080,720]" /></hierarchy>'
    )
    nodes = automator.parse_uiautomator_nodes(xml_raw)
    assert len(nodes) == 1
    assert nodes[0].text == "What's new"
    assert nodes[0].content_desc is not None
    assert "System & CPU Info\nStar rating: 4.8\n1 Cr+" in nodes[0].content_desc

    # Compose content-desc fallback in phone_tap_text + clickable wrapper priority
    drv = mock.MagicMock()

    def _find(sel):
        if "text" in sel or "text_contains" in sel:
            return []
        if sel.get("desc_contains") == "Rating":
            return [
                {"center_x": 607, "center_y": 336, "clickable": False, "content_desc": "Rating"},
                {"center_x": 607, "center_y": 336, "clickable": True, "content_desc": "Rating"},
            ]
        return []

    drv.ui.find_elements.side_effect = _find
    drv.input.tap.return_value = {"ok": True}
    with (
        mock.patch("phone_pilot.mcp._input_tools._resolve_driver_and_platform", return_value=(drv, "emu-gp", "android")),
    ):
        from phone_pilot.mcp._input_tools import phone_tap_text

        res_tap = asyncio.run(phone_tap_text("emu-gp", "Rating", platform="android", wait_s=0.0))
    assert res_tap["ok"] is True
    assert res_tap["element"]["clickable"] is True

    # Multi-line Compose card keeps identical first-line title while badge text refreshes -> NOT stale
    exp_card = {
        "type": "view",
        "label": "[Device Info: System & CPU Info\nStar rating: 4.8\n1 Cr+]",
        "center": [540, 560],
        "bounds": [0, 400, 1080, 720],
        "clickable": True,
    }
    live_card = [
        {
            "type": "view",
            "label": "[Device Info: System & CPU Info\nStar rating: 4.9\n1 Cr+]",
            "center": [540, 562],
            "bounds": [0, 402, 1080, 722],
            "clickable": True,
        }
    ]
    assert _detect_element_drift(exp_card, live_card, 0) is not None


def test_round3_tap_text_canvas_ocr_fallback_and_roi_crop() -> None:
    from PIL import Image
    import io
    from phone_pilot.mcp._input_tools import phone_tap_text

    buf = io.BytesIO()
    Image.new("RGB", (1080, 2400), (248, 250, 252)).save(buf, format="PNG")
    fake_png = buf.getvalue()

    drv = mock.MagicMock()
    drv.ui.find_elements.side_effect = RuntimeError("Failed to dump UI: ui_not_idle")
    drv.screen.screenshot.return_value = fake_png
    drv.input.tap.return_value = {"ok": True}

    fake_ocr_boxes = [
        {"text": "Claim", "x": 110, "y": 50, "w": 90, "h": 34, "conf": 93.0, "center_x": 155, "center_y": 67},
        {"text": "Bonus", "x": 212, "y": 50, "w": 92, "h": 34, "conf": 91.0, "center_x": 258, "center_y": 67},
    ]
    with (
        mock.patch("phone_pilot.mcp._input_tools._resolve_driver_and_platform", return_value=(drv, "emu-canvas", "android")),
        mock.patch("phone_pilot.extensions.ocr.tesseract.ocr_image", return_value=fake_ocr_boxes),
    ):
        res = asyncio.run(
            phone_tap_text(
                "emu-canvas",
                "Claim Bonus",
                platform="android",
                wait_s=0.0,
                ocr_fallback=True,
                roi=[100, 600, 600, 900],
            )
        )
    assert res["ok"] is True
    assert res["matched_by"] == "ocr_fallback"
    # Cropped ROI origin (100, 600) + merged box [110..304, 50..84] -> center (307, 667)
    assert res["center_x"] == 307
    assert res["center_y"] == 667


def test_round3_ocr_no_short_query_hallucination_and_lang_cache_isolation() -> None:
    from phone_pilot.script_api.context import ScriptContext
    from phone_pilot.script_api._ocr import _ocr_find_text_boxes

    ctx = ScriptContext(device_serial="emu-ocr", platform="android")
    drv = mock.MagicMock()
    drv.screen.screenshot.return_value = b"FAKE_PNG_BYTES_FOR_CACHE"
    ctx._driver = drv

    ocr_calls: list[tuple[str, int]] = []

    def _fake_ocr(_data: bytes, *, lang: str = "eng", psm: int = 6):
        ocr_calls.append((lang, psm))
        if lang == "eng":
            return [{"text": "2X", "x": 240, "y": 40, "w": 36, "h": 20, "conf": 85.0, "center_x": 258, "center_y": 50}]
        return [{"text": "立即领取", "x": 400, "y": 800, "w": 160, "h": 44, "conf": 92.0, "center_x": 480, "center_y": 822}]

    with mock.patch("phone_pilot.script_api._ocr.ocr_image", side_effect=_fake_ocr):
        # 2-char query 'ZX' MUST NOT hallucinate on '2X' (ratio=0.50) and only runs psm 6 + psm 11
        miss = _ocr_find_text_boxes(ctx, texts=["ZX"], lang="eng", exact=False, psm=6)
        assert miss == []
        assert ocr_calls == [("eng", 6), ("eng", 11)]

        # Second call with 'chi_sim' reuses cached screenshot (1 screenshot total!) without colliding with 'eng' boxes
        cjk_hit = _ocr_find_text_boxes(ctx, texts=["立即领取"], lang="chi_sim", exact=False, psm=6)
        assert len(cjk_hit) == 1
        assert cjk_hit[0]["center_x"] == 480
        assert drv.screen.screenshot.call_count == 1


def test_round3_hyperos_roundcorner_passthrough_and_external_chooser_guard() -> None:
    from phone_pilot.script_api.context import ScriptContext
    from phone_pilot.script_api.popup_guard import (
        PopupGuard,
        TwoStrikeOcclusionGuard,
        inspect_window_occlusion,
    )

    dumpsys_hyperos_with_chooser = """
  Window #0 Window{aa11 u0 RoundCornerTop}:
    mOwnerUid=1000 package=com.android.systemui
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=false
    mFrame=[0,0][1080,104]
  Window #1 Window{bb22 u0 RoundCornerBottom}:
    mOwnerUid=1000 package=com.android.systemui
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=false
    mFrame=[0,1900][1080,2400]
  Window #2 Window{cc33 u0 com.vendor.chooser/com.vendor.chooser.AppChooserActivity}:
    mOwnerUid=10120 package=com.vendor.chooser
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=true
    mFrame=[0,1200][1080,2400]
  Window #3 Window{dd44 u0 com.example.target/com.example.target.MainActivity}:
    mOwnerUid=10255 package=com.example.target
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=false
    mFrame=[0,0][1080,2400]
"""
    occ = inspect_window_occlusion(
        "emu-hyperos",
        "com.example.target",
        (350, 2000),
        dumpsys_output=dumpsys_hyperos_with_chooser,
    )
    assert occ.occluded is True
    assert occ.occluder_package == "com.vendor.chooser"
    assert occ.is_heads_up_banner is False

    drv = mock.MagicMock()
    drv.ui.dump_ui_nodes.return_value = [
        UINode(text="Getting app info…", bounds="[200,1600][880,1700]", clickable=False, class_name="android.widget.TextView")
    ]
    ctx = ScriptContext(device_serial="emu-hyperos", platform="android")
    ctx._driver = drv
    pg = PopupGuard(ctx)
    guard = TwoStrikeOcclusionGuard(
        serial="emu-hyperos",
        target_package="com.example.target",
        driver=drv,
        popup_guard=pg,
    )
    assert guard.record_no_progress_tap((350, 2000), dumpsys_output=dumpsys_hyperos_with_chooser)["decision"] == "CONTINUE"
    s2 = guard.record_no_progress_tap((350, 2000), dumpsys_output=dumpsys_hyperos_with_chooser)
    assert s2["decision"] == "CLEARED_RETRY"
    assert s2["event"]["occluder"] == "com.vendor.chooser"
    assert s2["event"]["action"] == "back_external_overlay"
    drv.input.keyevent.assert_called_once_with("KEYCODE_BACK")

    # Video ad ui_not_idle -> PopupGuard OCR fallback taps 'Skip Ad'
    drv_video = mock.MagicMock()
    drv_video.ui.dump_ui_nodes.side_effect = RuntimeError("ui_not_idle: could not get idle state")
    drv_video.ui._last_dump_error = "ui_not_idle"
    drv_video.screen.screenshot.return_value = b"X" * 128
    ctx_v = ScriptContext(device_serial="emu-video", platform="android")
    ctx_v._driver = drv_video
    pg_v = PopupGuard(ctx_v)
    with (
        mock.patch.object(pg_v, "_check_window_layer", return_value=False),
        mock.patch(
            "phone_pilot.mcp._page_state_tools._ocr_fallback_elements_and_texts",
            return_value=([{"label": "Skip Ad", "center": [960, 140]}], ["Skip Ad"]),
        ),
        mock.patch("time.sleep", return_value=None),
    ):
        dismissed = pg_v.check_and_dismiss(max_rounds=1)
    assert dismissed is not None
    assert dismissed["detect_method"] == "ocr_fallback"
    drv_video.input.tap.assert_called_once_with(960, 140)


def test_round5_webview_vs_address_bar_tagging_and_focus_projection_fallback() -> None:
    from phone_pilot.core.ui.projection import project_page_state

    drv = mock.MagicMock()
    drv.ui.dump_ui_nodes.return_value = [
        UINode(
            text="127.0.0.1:18925/chaos_verify.html",
            resource_id="com.android.chrome:id/url_bar",
            bounds="[140,110][880,210]",
            clickable=True,
            focusable=True,
            class_name="android.widget.EditText",
        ),
        UINode(
            text="",
            bounds="[0,240][1080,2280]",
            clickable=False,
            scrollable=True,
            class_name="android.webkit.WebView",
        ),
        UINode(
            text="",
            hint="DeviceOS",
            resource_id="ver_in",
            bounds="[60,420][960,520]",
            clickable=True,
            focusable=True,
            class_name="android.widget.EditText",
        ),
    ]
    elems, _, _ = _collect_page_elements(drv, include_invisible=False)
    omnibox = next(e for e in elems if e["resource_id"] == "url_bar")
    web_in = next(e for e in elems if e["resource_id"] == "ver_in")
    assert omnibox.get("role") == "address_bar"
    assert "in_webview" not in omnibox
    assert web_in.get("in_webview") is True

    # Focus projection: 'CPU-Z' must NOT pollute tokens with single ASCII 'z', and total focus miss returns fallback elements
    ps_raw = {
        "ok": True,
        "activity": {"package": "com.android.vending", "activity": ".AssetBrowserActivity"},
        "screen": {"width": 1080, "height": 2400},
        "elements": [
            {"index": 0, "type": "text", "label": "Size 4.2 MB", "center": [200, 400], "bounds": [40, 380, 360, 420], "clickable": False},
            {"index": 1, "type": "button", "label": "打开", "center": [800, 600], "bounds": [640, 560, 960, 640], "clickable": True},
        ],
        "scrollable_areas": [],
        "all_texts": ["Size 4.2 MB", "打开"],
    }
    proj = project_page_state(ps_raw, focus="CPU-Z", max_elements=10, compact=True)
    # Neither 'Size 4.2 MB' nor '打开' matches 'CPU-Z' ('z' in 'Size' is NOT a token match!), so focus_miss fallback kicks in!
    assert proj.get("focus_miss") is True
    assert len(proj["elements"]) >= 1


def test_round6_admob_interstitial_detection_and_popup_guard_corner_or_back_dismiss() -> None:
    from phone_pilot.script_api.context import ScriptContext
    from phone_pilot.script_api.popup_guard import PopupGuard

    drv = mock.MagicMock()
    drv.ui.get_current_activity.return_value = {
        "package": "com.example.sysinfo",
        "activity": "com.google.android.gms.ads.AdActivity",
    }
    drv.screen.get_screen_size.return_value = (1080, 2400)
    # Simulate AdMob 5s countdown: first dump has no close button yet, second dump unlocks '×'
    drv.ui.dump_ui_nodes.side_effect = [
        [UINode(text="aclk?sa=l&ai=SAMPLE_AD_URL", bounds="[0,0][1080,2400]", clickable=True, class_name="android.webkit.WebView")],
        [
            UINode(text="aclk?sa=l&ai=SAMPLE_AD_URL", bounds="[0,0][1080,2400]", clickable=True, class_name="android.webkit.WebView"),
            UINode(text="×", bounds="[960,90][1050,180]", clickable=True, class_name="android.widget.Button"),
        ],
    ]
    drv.screen.screenshot.return_value = b""
    ctx = ScriptContext(device_serial="emu-ad", platform="android")
    ctx._driver = drv
    pg = PopupGuard(ctx)
    with (
        mock.patch.object(pg, "_check_window_layer", return_value=False),
        mock.patch("time.sleep", return_value=None),
    ):
        res = pg.check_and_dismiss(max_rounds=1)
    assert res is not None
    assert res["popup_type"] == "ad_interstitial"
    assert res["detect_method"] == "ad_activity_close"
    drv.input.tap.assert_called_once_with(1005, 135)


def test_round8_working_notes_raw_pixel_denorm_norm1000_swipe_and_vision_solidify() -> None:
    from phone_pilot.extensions.vision.grounding import (
        denormalize_box,
        parse_vlm_grounding_response,
        solidify_point_to_semantic_locator,
    )
    from phone_pilot.mcp._decide_tools import format_compact_state_text
    from phone_pilot.mcp._input_tools import phone_long_press, phone_swipe
    from phone_pilot.mcp._state import append_working_note, clear_working_notes, get_working_notes

    # 1. Per-device cross-tab working memory scratchpad (`working_notes`)
    clear_working_notes("emu-notes")
    assert get_working_notes("emu-notes") == []
    append_working_note("emu-notes", "Tab1: Model=SamplePhone")
    notes_after = append_working_note("emu-notes", "Tab2: Android=14")
    assert notes_after == ["Tab1: Model=SamplePhone", "Tab2: Android=14"]
    st_txt = format_compact_state_text({"activity": {"package": "pkg", "activity": ".Main"}, "working_notes": notes_after, "elements": []})
    assert "notes=Tab1: Model=SamplePhone | Tab2: Android=14" in st_txt
    clear_working_notes("emu-notes")

    # 2. Explicit raw_pixels=True vs norm1000 + Freefall DSL parser
    x1, y1, x2, y2, center = denormalize_box([1600, 300, 1720, 780], 1080, 2400, raw_pixels=True)
    assert (x1, y1, x2, y2) == (300, 1600, 780, 1720)
    assert center == (540, 1660)

    dsl_parsed = parse_vlm_grounding_response('note "Model=SamplePhone"\nclick 500 250')
    assert dsl_parsed is not None and dsl_parsed["found"] is True
    assert dsl_parsed["note"] == "Model=SamplePhone"
    _, _, _, _, dsl_c = denormalize_box(dsl_parsed["box"], 1080, 2400, scale=1000.0)
    assert dsl_c == (540, 600)

    # 3. norm1000 support in phone_swipe & phone_long_press
    in_drv = mock.MagicMock()
    in_drv.screen.get_screen_size.return_value = (1080, 2400)
    in_drv.input.swipe.return_value = {"ok": True}
    in_drv.input.long_press.return_value = {"ok": True}
    with (
        mock.patch("phone_pilot.mcp._input_tools._with_device", side_effect=lambda fn, s, p: fn(s, p)),
        mock.patch("phone_pilot.mcp._input_tools.get_driver", return_value=in_drv),
    ):
        sw_res = asyncio.run(phone_swipe("emu-s", 500, 750, 500, 250, platform="android", coord_space="norm1000"))
        lp_res = asyncio.run(phone_long_press("emu-s", 500, 500, platform="android", coord_space="norm1000"))
    assert sw_res["ok"] is True and (sw_res["x1"], sw_res["y1"], sw_res["x2"], sw_res["y2"]) == (540, 1800, 540, 600)
    assert lp_res["ok"] is True and (lp_res["x"], lp_res["y"]) == (540, 1200)

    # 4. Vision-to-0-LLM semantic locator solidification
    uia_nodes = [
        UINode(text="", bounds="[0,0][1080,2400]", clickable=False, class_name="android.widget.FrameLayout"),
        UINode(text="", content_desc="Rating", resource_id="chip_rating", bounds="[478,270][737,402]", clickable=True, class_name="android.view.View"),
    ]
    solid = solidify_point_to_semantic_locator(uia_nodes, (607, 336))
    assert solid is not None
    assert solid["strategy"] == "resource_id"
    assert solid["value"] == "chip_rating"
