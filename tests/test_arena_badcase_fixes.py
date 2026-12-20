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
