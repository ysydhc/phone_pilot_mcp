"""Comprehensive regression tests for Phase 3 full-scale optimizations in phone_pilot.

Covers all 5 architectural upgrades:
1. Full-entrypoint SafetyGate (coordinate reverse-lookup, dialog prompt context, split input buffer).
2. ScrcpyFramePoller MJPEG stream ingestion & sub-30ms FrameRing delta wakeup.
3. BackgroundReplanMonitor & smart_wait_with_replan (video area exemption + mid-wait popup interrupt).
4. 0-LLM pure-graphic icon detector ([icon:close_x], [icon:menu]) & phone_tap_text fast-path.
5. Endogenous StreamingDSLExplorer (first-newline TTFA, mid-stream stale abort, 0-LLM solidification).
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from unittest import mock

from PIL import Image, ImageDraw

from phone_pilot.core import ui_snapshot_cache
from phone_pilot.core.capture.frame_ring import (
    FrameRing,
    ScrcpyFramePoller,
    get_device_frame_ring,
)
from phone_pilot.core.guard.safety_floor import (
    evaluate_mcp_tool_safety,
    reset_safety_policy,
    set_safety_policy,
)
from phone_pilot.extensions.streaming_explorer import (
    StreamingDSLExplorer,
    parse_dsl_line,
)
from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons
from phone_pilot.extensions.vision.replan_watch import (
    ReplanWatch,
    smart_wait_with_replan,
)
from phone_pilot.mcp._input_tools import (
    phone_tap,
    phone_tap_text,
)
from phone_pilot.mcp._page_state_tools import _cache_page_elements, phone_tap_element
from phone_pilot.mcp.tool_contracts import validate_response


def _make_canvas_icons_png(w: int = 540, h: int = 1200) -> bytes:
    """Create a dark textless <canvas> frame with a crisp [X] in top-right and [menu] in top-left."""
    im = Image.new("RGB", (w, h), (22, 24, 28))
    draw = ImageDraw.Draw(im)
    # Top-right X close icon at (460, 80) -> (504, 124)
    draw.line((462, 82, 502, 122), fill=(245, 245, 245), width=4)
    draw.line((502, 82, 462, 122), fill=(245, 245, 245), width=4)
    # Top-left 3-bar hamburger menu at (36, 82) -> (80, 120)
    for y_bar in (85, 101, 117):
        draw.line((38, y_bar, 78, y_bar), fill=(240, 240, 240), width=4)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_frame_jpeg(w: int = 240, h: int = 400, bg: int = 25, box: tuple[int, int, int, int] | None = None, fill: int = 235) -> bytes:
    im = Image.new("RGB", (w, h), (bg, bg, bg))
    if box is not None:
        draw = ImageDraw.Draw(im)
        draw.rectangle(box, fill=(fill, fill, fill))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_full_entrypoint_safety_gate_coordinate_and_dialog_and_split_input() -> None:
    ui_snapshot_cache.invalidate()
    elems = [
        {
            "index": 0,
            "type": "text",
            "label": "确认删除所有历史数据？此操作不可恢复",
            "center": [540, 1050],
            "bounds": [140, 960, 940, 1140],
            "clickable": False,
            "scrollable": False,
            "resource_id": "alertTitle",
            "layer": "dialog",
        },
        {
            "index": 1,
            "type": "button",
            "label": "取消",
            "center": [330, 1280],
            "bounds": [200, 1220, 460, 1340],
            "clickable": True,
            "scrollable": False,
            "resource_id": "button2",
            "layer": "dialog",
        },
        {
            "index": 2,
            "type": "button",
            "label": "确定",
            "center": [750, 1280],
            "bounds": [620, 1220, 880, 1340],
            "clickable": True,
            "scrollable": False,
            "resource_id": "button1",
            "layer": "dialog",
        },
        {
            "index": 3,
            "type": "button",
            "label": "确认支付 ¥99.00",
            "center": [540, 2100],
            "bounds": [120, 2020, 960, 2180],
            "clickable": True,
            "scrollable": False,
            "resource_id": "btn_pay",
        },
    ]
    _cache_page_elements("android", "dev-safe", False, elems, [], [e["label"] for e in elems])

    taps: list[tuple[int, int]] = []

    class _FakeIn:
        def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
            taps.append((x, y))
            return {"ok": True}

    class _FakeUI:
        def dump_ui_nodes(self) -> list:
            return []

    class _FakeScreen:
        def get_screen_size(self) -> tuple[int, int]:
            return (1080, 2400)

    drv = type("_Drv", (), {"input": _FakeIn(), "ui": _FakeUI(), "screen": _FakeScreen()})()

    try:
        set_safety_policy(mode="standard", enforce_floor=True)

        with mock.patch("phone_pilot.mcp._input_tools.get_driver", return_value=drv), mock.patch(
            "phone_pilot.mcp._input_tools._with_device", side_effect=lambda fn, s, p: fn(s or "dev-safe", p if p != "auto" else "android")
        ):
            # 1. Raw coordinate bypass attempt on "确认支付 ¥99.00" -> MUST BLOCK!
            r_coord = asyncio.run(phone_tap("dev-safe", 540, 2100, platform="android"))
            assert r_coord["ok"] is False and r_coord["error"] == "SAFETY_BLOCKED"
            assert taps == []

            # 2. norm1000 coordinate bypass attempt on "确定" inside destructive dialog -> MUST BLOCK!
            r_norm = asyncio.run(phone_tap("dev-safe", 700, 533, platform="android", coord_space="norm1000"))
            assert r_norm["ok"] is False and r_norm["error"] == "SAFETY_BLOCKED"
            assert r_norm["tier"] == "dialog_floor_blocked"
            assert taps == []

        with mock.patch("phone_pilot.mcp._page_state_tools._resolve_device_serial", return_value=("dev-safe", "android", None)), mock.patch(
            "phone_pilot.mcp._page_state_tools.get_driver", return_value=drv
        ):
            # 3. phone_tap_element on "确定" (#2) inside destructive dialog -> BLOCKED!
            r_el_ok = asyncio.run(phone_tap_element(2, device_serial="dev-safe", platform="android", verify_freshness_after_ms=0))
            assert r_el_ok["ok"] is False and r_el_ok["error"] == "SAFETY_BLOCKED"
            assert taps == []

            # 4. phone_tap_element on "取消" (#1) inside destructive dialog -> ALLOWED (backs_out_exempt)!
            r_el_cancel = asyncio.run(phone_tap_element(1, device_serial="dev-safe", platform="android", wait_ms=0, verify_freshness_after_ms=0))
            assert r_el_cancel["ok"] is True
            assert taps == [(330, 1280)]

        # 5. Split multi-step typed command ("rm " + "-rf /sdcard/DCIM") -> BLOCKED!
        assert evaluate_mcp_tool_safety("phone_input_text", {"device_serial": "dev-safe", "text": "rm ", "enter": False}) is None
        split_blk = evaluate_mcp_tool_safety("phone_input_text", {"device_serial": "dev-safe", "text": "-rf /sdcard/DCIM", "enter": False})
        assert split_blk is not None and split_blk["error"] == "SAFETY_BLOCKED" and split_blk["tier"] == "split_shell_blocked"

        # 6. Destructive phrase typed across steps then submitted via KEYCODE_ENTER -> BLOCKED!
        assert evaluate_mcp_tool_safety("phone_input_text", {"device_serial": "dev-safe", "text": "Delete ", "enter": False}) is None
        assert evaluate_mcp_tool_safety("phone_input_text", {"device_serial": "dev-safe", "text": "Account", "enter": False}) is None
        enter_blk = evaluate_mcp_tool_safety("phone_keyevent", {"device_serial": "dev-safe", "keycode": "KEYCODE_ENTER"})
        assert enter_blk is not None and enter_blk["error"] == "SAFETY_BLOCKED"
    finally:
        reset_safety_policy()


def test_scrcpy_frame_poller_mjpeg_reader_and_smart_wait_replan_interrupt() -> None:
    ring = FrameRing(capacity=2, threshold=1.2)
    poller = ScrcpyFramePoller("dev-ring", ring, server_jar="/nonexistent", ffmpeg_bin="")
    f1 = _make_frame_jpeg(box=(20, 60, 200, 180), fill=220)
    f2 = _make_frame_jpeg(box=(24, 62, 198, 178), fill=80)
    stream_bytes = b"junk" + f1 + b"pad" + f2
    poller._ff_proc = type("_FF", (), {"stdout": io.BytesIO(stream_bytes), "kill": lambda self: None})()  # type: ignore[assignment]
    poller._reader_loop()
    assert poller.frames_received == 2
    assert ring.latest() is not None and ring.latest().seq >= 1  # type: ignore[union-attr]

    # Verify smart_wait_with_replan exempts video region churn then interrupts early on static-region popup
    dev_ring = get_device_frame_ring("dev-smart-wait")
    dev_ring.clear()
    base = _make_frame_jpeg(bg=20)
    dev_ring.push(base, captured_mono=time.monotonic() - 1.0, force=True)

    watch = ReplanWatch(cooldown_s=0.05, min_area_ratio=0.02)
    watch.mark_own_action(time.monotonic() - 2.0)

    def _producer() -> None:
        # Frame 1 & 2: video box (20, 40, 220, 160) mutating -> learned into changing_areas
        time.sleep(0.04)
        dev_ring.push(_make_frame_jpeg(bg=20, box=(20, 40, 220, 160), fill=210), captured_mono=time.monotonic())
        time.sleep(0.04)
        dev_ring.push(_make_frame_jpeg(bg=20, box=(22, 42, 218, 158), fill=60), captured_mono=time.monotonic())
        time.sleep(0.04)
        dev_ring.push(_make_frame_jpeg(bg=20, box=(20, 40, 220, 160), fill=230), captured_mono=time.monotonic())
        # Frame 4: novel popup appears in bottom static area (20, 240, 220, 360) -> MUST interrupt wait early!
        time.sleep(0.05)
        dev_ring.push(_make_frame_jpeg(bg=20, box=(20, 240, 220, 360), fill=250), captured_mono=time.monotonic())

    t_prod = threading.Thread(target=_producer, daemon=True)
    t_prod.start()
    drv = type("_WaitDrv", (), {"device_serial": "dev-smart-wait", "screen": None})()
    res = smart_wait_with_replan(drv, 2.5, watch=watch, poll_interval_s=0.03, warmup_learn_frames=1)
    t_prod.join(timeout=1.0)

    assert res["ok"] is True
    assert res["interrupted"] is True
    assert res["reason"] == "novel_pixel_region"
    assert res["elapsed_ms"] < 1200.0  # Interrupted well before 2500ms!
    assert len(res["known_video_areas"]) >= 1
    ok_contract, missing = validate_response("phone_smart_wait", res)
    assert ok_contract, f"contract mismatch: {missing}"


def test_zero_llm_pure_graphic_icon_detector_and_tap_text_fallback() -> None:
    png = _make_canvas_icons_png(540, 1200)
    detect_pure_graphic_icons(png, max_icons=2)  # warm lazy cv2/numpy import
    t0 = time.monotonic()
    icons = detect_pure_graphic_icons(png, max_icons=8)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert elapsed_ms < 250.0
    kinds = {ic["icon_kind"] for ic in icons}
    assert "close_x" in kinds
    assert "menu" in kinds

    ok_c, miss_c = validate_response("phone_detect_icons", {"ok": True, "icon_count": len(icons), "icons": icons})
    assert ok_c, f"contract mismatch: {miss_c}"

    # Verify phone_tap_text("close_x") taps the pure-pixel [X] icon on a ui_not_idle <canvas> page in 0-LLM!
    tapped_pts: list[tuple[int, int]] = []

    class _NoIdleUI:
        _last_dump_error = "ui_not_idle"

        def find_elements(self, _sel: dict) -> list:
            raise RuntimeError("ui_not_idle")

    class _CanvasScreen:
        def screenshot(self) -> bytes:
            return png

    class _CanvasInput:
        def tap(self, x: int, y: int, wait_s: float = 0.2) -> dict:
            tapped_pts.append((x, y))
            return {"ok": True}

    canvas_drv = type("_CDrv", (), {"ui": _NoIdleUI(), "screen": _CanvasScreen(), "input": _CanvasInput()})()
    with mock.patch(
        "phone_pilot.mcp._input_tools._resolve_driver_and_platform",
        return_value=(canvas_drv, "dev-canvas", "android"),
    ):
        # Works EVEN when real Tesseract OCR runs and emits 1-char 'X' noise on the graphic [X]!
        res_tap = asyncio.run(phone_tap_text("dev-canvas", "close_x", platform="android", wait_s=0.01, ocr_fallback=True))
        assert res_tap["ok"] is True
        assert res_tap["matched_by"] == "ocr_fallback"
        assert len(tapped_pts) == 1
        tx, ty = tapped_pts[0]
        assert 450 <= tx <= 515 and 70 <= ty <= 135


def test_endogenous_streaming_dsl_explorer_ttfa_stale_abort_and_solidification() -> None:
    assert parse_dsl_line('note "SoC=Snapdragon 8 Elite"').op == "note"  # type: ignore[union-attr]
    assert parse_dsl_line("tap #2").args == {"index": 2}  # type: ignore[union-attr]
    assert parse_dsl_line("click 500 250").args == {"x": 500, "y": 250}  # type: ignore[union-attr]

    taps: list[tuple[int, int]] = []
    typed: list[str] = []
    pkg_holder = {"pkg": "com.demo.store"}

    class _Node:
        def __init__(self) -> None:
            self.resource_id = "com.demo.store:id/btn_install"
            self.text = "Install"
            self.content_desc = ""
            self.class_name = "android.widget.Button"
            self.clickable = True
            self.scrollable = False
            self.long_clickable = False
            self.checkable = False
            self.focusable = True
            self.enabled = True
            self.hint = ""

        def bounds_tuple(self) -> tuple[int, int, int, int]:
            return (400, 500, 680, 600)

        def center(self) -> tuple[int, int]:
            return (540, 550)

    class _ExpUI:
        def get_current_activity(self) -> dict:
            return {"package": pkg_holder["pkg"], "activity": ".MainActivity"}

        def dump_ui_nodes(self) -> list:
            return [_Node()]

    class _ExpScreen:
        def get_screen_size(self) -> tuple[int, int]:
            return (1080, 2400)

        def screenshot(self) -> bytes:
            return _make_canvas_icons_png(270, 600)

    class _ExpInput:
        def tap(self, x: int, y: int, wait_s: float = 0.1) -> dict:
            taps.append((x, y))
            # Simulate unexpected jump to external browser right after tap #0!
            pkg_holder["pkg"] = "com.android.chrome"
            return {"ok": True}

        def input_text(self, text: str, enter: bool = False) -> dict:
            typed.append(text)
            return {"ok": True}

    drv = type("_EDrv", (), {"ui": _ExpUI(), "screen": _ExpScreen(), "input": _ExpInput()})()

    round_num = {"n": 0}

    async def _fake_stream(_msgs: list[dict]):
        round_num["n"] += 1
        if round_num["n"] == 1:
            # First two lines arrive immediately (<20ms); 3rd line arrives after 180ms
            yield 'note "App=CPU-Z"\ntap #0\n'
            await asyncio.sleep(0.18)
            yield 'type "should_be_aborted_due_to_package_jump"\n'
        else:
            yield 'done "Verified install redirect"\n'

    explorer = StreamingDSLExplorer(
        drv,
        device_serial="dev-stream",
        platform="android",
        stream_fn=_fake_stream,
    )
    out = asyncio.run(explorer.run_goal("Click Install and verify redirect", max_rounds=3, include_screenshot=False))

    assert out["ok"] is True and out["done"] is True
    assert out["answer"] == "Verified install redirect"
    # First action dispatched BEFORE the 180ms delayed chunk!
    assert out["first_action_ttfa_ms"] is not None and out["first_action_ttfa_ms"] < 150.0
    # Stale-plan guard aborted `type "should_be_aborted..."` after package jump!
    assert out["stale_aborts"] == 1
    assert typed == []
    assert taps == [(540, 550)]
    assert "App=CPU-Z" in out["working_notes"]
    # Auto 0-LLM solidification bound tap #0 to unique resource_id!
    assert len(out["solidified_replay_steps"]) == 1
    assert out["solidified_replay_steps"][0]["locator"]["strategy"] == "resource_id"
    ok_sc, miss_sc = validate_response("phone_stream_explore", out)
    assert ok_sc, f"contract mismatch: {miss_sc}"


def test_streaming_explorer_pre_tap_solidification_ios_go_back_and_max_tokens() -> None:
    import inspect

    from phone_pilot.extensions.streaming_explorer import stream_openai_sse_deltas

    sig = inspect.signature(stream_openai_sse_deltas)
    assert sig.parameters["max_tokens"].default >= 1024

    # Simulate navigation immediately upon tap(): destination screen replaces source screen.
    nav_state = {"page": "settings"}
    go_back_calls: list[str] = []
    keyevent_calls: list[str] = []

    def _mk_node(rid: str, text: str, bounds: tuple[int, int, int, int], center: tuple[int, int]):
        class _N:
            resource_id = rid
            class_name = "android.widget.TextView"
            content_desc = ""
            clickable = True
            scrollable = False
            long_clickable = False
            checkable = False
            focusable = True
            enabled = True
            hint = ""

            def __init__(self) -> None:
                self.text = text

            def bounds_tuple(self) -> tuple[int, int, int, int]:
                return bounds

            def center(self) -> tuple[int, int]:
                return center

        return _N()

    class _NavUI:
        def get_current_activity(self) -> dict:
            return {"package": "com.apple.Preferences", "activity": ""}

        def dump_ui_nodes(self) -> list:
            if nav_state["page"] == "settings":
                return [_mk_node("wifi_row", "Wi-Fi", (0, 400, 1000, 560), (500, 480))]
            return [_mk_node("add_net_row", "Add network", (0, 400, 1000, 560), (500, 480))]

    class _NavScreen:
        def get_screen_size(self) -> tuple[int, int]:
            return (1000, 2000)

        def screenshot(self) -> bytes:
            return _make_canvas_icons_png(250, 500)

    class _NavInput:
        def tap(self, x: int, y: int, wait_s: float = 0.2) -> dict:
            # Flip page synchronously to simulate navigation during tap().
            nav_state["page"] = "wifi"
            return {"ok": True}

        def keyevent(self, code: str) -> dict:
            keyevent_calls.append(code)
            return {"ok": False, "error": "not_supported"}

    class _NavDrv:
        ui = _NavUI()
        screen = _NavScreen()
        input = _NavInput()

        def go_back(self) -> dict:
            go_back_calls.append("go_back")
            nav_state["page"] = "settings"
            return {"ok": True, "engine": "wda", "method": "edge_swipe"}

    round_i = {"n": 0}

    async def _ios_stream(_msgs: list[dict]):
        round_i["n"] += 1
        if round_i["n"] == 1:
            yield 'click 500 240\nback\n'
        else:
            yield 'done "ok"\n'

    explorer = StreamingDSLExplorer(_NavDrv(), device_serial="ios-test", platform="ios", stream_fn=_ios_stream)
    out = asyncio.run(explorer.run_goal("Open Wi-Fi then go back", max_rounds=3, include_screenshot=False))
    assert out["ok"] is True and out["done"] is True
    assert out["stale_aborts"] == 0
    assert keyevent_calls == []
    assert go_back_calls == ["go_back"]
    # MUST solidify source element "wifi_row", NOT destination "add_net_row"!
    assert out["solidified_replay_steps"][0]["locator"]["value"] == "wifi_row"
    assert out["solidified_replay_steps"][1]["action"] == "back"
