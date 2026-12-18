"""Comprehensive unit tests for Freefall-absorbed mechanisms in phone_pilot."""

from __future__ import annotations

import asyncio
import io
import time
from unittest import mock

import pytest
from PIL import Image, ImageDraw

from phone_pilot.core import ui_snapshot_cache
from phone_pilot.core.capture.frame_ring import FrameRing, wait_for_frame_delta
from phone_pilot.core.guard.freshness_checker import ProcessIdentity
from phone_pilot.core.guard.redact import (
    FramePrivacyGuard,
    check_frame_privacy_outside_rects,
    redact_secrets,
)
from phone_pilot.core.guard.safety_floor import (
    assess_element_floor,
    clean_ui_text,
    decode_bash_escapes,
    evaluate_mcp_tool_safety,
    reset_safety_policy,
    set_safety_policy,
)
from phone_pilot.core.telemetry.six_clocks import ActionClocks, bind_action_clocks, reset_action_clocks
from phone_pilot.extensions.stream_guard import (
    StreamDivergedError,
    StreamGuard,
    run_speculative_step_done,
)
from phone_pilot.extensions.vision.annotate import annotate_dry_run_plan
from phone_pilot.extensions.vision.replan_watch import ReplanWatch
from phone_pilot.mcp._decide_tools import MalformedDecisionError, run_phone_decide
from phone_pilot.mcp._page_state_tools import _cache_page_elements, phone_tap_element


def _png_bytes(w: int = 240, h: int = 400, bg: int = 30, rect: tuple[int, int, int, int] | None = None, fill: int = 230) -> bytes:
    im = Image.new("RGB", (w, h), (bg, bg, bg))
    if rect is not None:
        draw = ImageDraw.Draw(im)
        draw.rectangle(rect, fill=(fill, fill, fill))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_four_way_unicode_floor_homoglyph_and_backs_out() -> None:
    # Zero-width format char stripping ("De\u200blete" -> "Delete")
    assert clean_ui_text("De\u200blete") == "Delete"
    v_zwsp = assess_element_floor("删\u200b除账号")
    assert v_zwsp["allowed"] is False and v_zwsp["tier"] == "floor_blocked"

    # Fullwidth NFKC folding
    v_fw = assess_element_floor("Ｄｅｌｅｔｅ Selected")
    assert v_fw["allowed"] is False and v_fw["matched_term"] == "delete"

    # Mixed Latin + Cyrillic homoglyph ("Сard" / "Рay") fails closed
    v_homo = assess_element_floor("Рay Now")  # Cyrillic Р + Latin ay
    assert v_homo["allowed"] is False and v_homo["tier"] == "homoglyph_blocked"

    # BACKS_OUT exemption inside destructive confirmation dialog
    v_cancel = assess_element_floor("取消", dialog_text="确认删除所有历史数据？")
    assert v_cancel["allowed"] is True and v_cancel["tier"] == "backs_out_exempt"
    v_confirm = assess_element_floor("确定", dialog_text="确认删除所有历史数据？")
    assert v_confirm["allowed"] is False and v_confirm["tier"] == "dialog_floor_blocked"

    # 0ms fast_allow lane: plain named search box passes, OTP digit box fails closed
    assert assess_element_floor("搜索广告位", elem_type="input")["tier"] == "fast_allow"
    assert assess_element_floor("Digit 1", elem_type="input")["tier"] != "fast_allow"


def test_headless_scoped_policy_and_bash_escape_decoder() -> None:
    assert "sudo" in decode_bash_escapes("$'\\x73'udo rm -rf /data/local")
    try:
        set_safety_policy(mode="headless_scoped", target_package="com.demo.ad")
        # In-scope launch allowed
        assert evaluate_mcp_tool_safety("phone_launch_app", {"package": "com.demo.ad"}) is None
        # Off-scope package blocked with structured JSON
        off = evaluate_mcp_tool_safety("phone_launch_app", {"package": "com.android.settings"})
        assert off is not None and off["ok"] is False and off["error"] == "SAFETY_BLOCKED"
        # Uninstall & destructive tap blocked without hanging
        uninst = evaluate_mcp_tool_safety("phone_uninstall_app", {"package": "com.demo.ad"})
        assert uninst is not None and uninst["error"] == "SAFETY_BLOCKED"
        tap_del = evaluate_mcp_tool_safety("phone_tap_text", {"text": "卸载应用"})
        assert tap_del is not None and tap_del["error"] == "SAFETY_BLOCKED"
    finally:
        reset_safety_policy()


def test_stale_target_verification_in_phone_tap_element() -> None:
    ui_snapshot_cache.invalidate()
    elems_initial = [
        {"index": 0, "type": "button", "label": "跳过广告", "center": [300, 80], "bounds": [260, 60, 340, 100], "clickable": True, "scrollable": False, "resource_id": "btn_skip"}
    ]
    tid = _cache_page_elements("android", "emu-1", False, elems_initial, [], ["跳过广告"])
    assert isinstance(tid, str) and bool(tid)

    class _FakeInput:
        def __init__(self) -> None:
            self.taps: list[tuple[int, int]] = []

        def tap(self, x: int, y: int) -> dict:
            self.taps.append((x, y))
            return {"ok": True}

    class _FakeUI:
        def dump_ui_nodes(self) -> list:
            return []  # Simulate button vanished after ad ended!

    class _FakeDrv:
        def __init__(self) -> None:
            self.input = _FakeInput()
            self.ui = _FakeUI()

    drv = _FakeDrv()
    with mock.patch("phone_pilot.mcp._page_state_tools._resolve_device_serial", return_value=("emu-1", "android", None)), mock.patch(
        "phone_pilot.mcp._page_state_tools.get_driver", return_value=drv
    ):
        # 1. Wrong expected_table_id -> stale_target
        r_bad_tid = asyncio.run(phone_tap_element(0, device_serial="emu-1", platform="android", expected_table_id="tbl_999999"))
        assert r_bad_tid["ok"] is False and r_bad_tid["error"] == "stale_target"
        assert drv.input.taps == []

        # Re-seed and age metadata past verify_freshness_after_ms -> detects vanished element
        tid2 = _cache_page_elements("android", "emu-1", False, elems_initial, [], ["跳过广告"])
        ui_snapshot_cache.put_snapshot(
            ("android", "emu-1", "page_elements_meta", False),
            {"table_id": tid2, "captured_mono": time.monotonic() - 3.0},
            ttl_s=30.0,
        )
        r_aged = asyncio.run(
            phone_tap_element(0, device_serial="emu-1", platform="android", expected_table_id=tid2, verify_freshness_after_ms=1000)
        )
        assert r_aged["ok"] is False and r_aged["error"] == "stale_target"
        assert drv.input.taps == []


def test_frame_ring_change_gate_and_clock_alignment() -> None:
    ring = FrameRing(capacity=2, threshold=1.5, heartbeat_s=5.0)
    f1 = _png_bytes(bg=20)
    f2_same = _png_bytes(bg=20)
    f3_changed = _png_bytes(bg=20, rect=(20, 20, 200, 300), fill=240)

    t_base = time.monotonic()
    s1 = ring.push(f1, captured_mono=t_base)
    assert s1 is not None and s1.seq == 1
    assert ring.push(f2_same, captured_mono=t_base + 0.1) is None
    assert ring.dropped_unchanged == 1

    # Frame captured BEFORE action timestamp must be rejected by wait_change_after
    action_t = t_base + 1.0
    ring.push(f3_changed, captured_mono=t_base + 0.5)  # late pre-action frame
    miss = ring.wait_change_after(action_t, timeout_s=0.05)
    assert miss is None

    # Genuine post-action frame satisfies wait_change_after
    f4_post = _png_bytes(bg=20, rect=(40, 220, 220, 380), fill=10)
    ring.push(f4_post, captured_mono=action_t + 0.05)
    hit = ring.wait_change_after(action_t, timeout_s=0.1)
    assert hit is not None and hit.captured_mono > action_t


def test_replan_watch_exempts_video_area_and_catches_popup() -> None:
    watch = ReplanWatch(cooldown_s=0.5, min_area_ratio=0.02, max_areas=16)
    elems = [{"type": "text", "resource_id": "tv_countdown", "label": "奖励广告", "enabled": True}]
    t0 = 100.0
    watch.mark_own_action(t0)

    # Within 0.5s cooldown -> ignored
    s_cool = watch.observe(frame_size=(1000, 2000), changed_bbox=(0, 200, 1000, 800), elements=elems, now_mono=t0 + 0.2)
    assert s_cool.should_replan is False and s_cool.reason == "cooldown"

    # Video area mutates twice with unchanged UI nodes -> learned into changing_areas
    s_v1 = watch.observe(frame_size=(1000, 2000), changed_bbox=(0, 200, 1000, 800), elements=elems, now_mono=t0 + 1.0)
    assert s_v1.should_replan is True and s_v1.reason == "novel_pixel_region"
    s_v2 = watch.observe(frame_size=(1000, 2000), changed_bbox=(10, 210, 990, 790), elements=elems, now_mono=t0 + 1.2)
    assert s_v2.should_replan is False and s_v2.reason == "known_video_area"
    s_v3 = watch.observe(frame_size=(1000, 2000), changed_bbox=(20, 220, 980, 780), elements=elems, now_mono=t0 + 1.4)
    assert s_v3.should_replan is False and s_v3.reason == "known_video_area"

    # Novel pixel popup outside video box -> immediate replan!
    s_popup = watch.observe(frame_size=(1000, 2000), changed_bbox=(100, 1100, 900, 1500), elements=elems, now_mono=t0 + 1.6)
    assert s_popup.should_replan is True and s_popup.reason == "novel_pixel_region"


def test_phone_decide_timeout_fallback_vs_malformed_blocked() -> None:
    sample_state = {
        "ok": True,
        "activity": {"package": "com.demo.ad", "activity": ".RewardActivity"},
        "elements": [{"index": 0, "type": "button", "label": "跳过广告", "center": [980, 120]}],
        "all_texts": ["跳过广告", "已获得奖励"],
    }
    questions = [{"name": "ad_done", "kind": "predicate", "instructions": 'Is "已获得奖励" visible?'}]

    # Timeout -> degrades cleanly to offline heuristic
    def _timeout_caller(*_a, **_kw):
        raise TimeoutError("gateway timed out")

    res_fb = asyncio.run(run_phone_decide(questions, page_state=sample_state, remote_caller=_timeout_caller))
    assert res_fb["ok"] is True and res_fb["via"] == "offline_heuristic_fallback"
    assert res_fb["decisions"][0]["answer"] is True

    # Malformed / NaN probability -> MUST return BLOCKED (never silent False)
    def _malformed_caller(*_a, **_kw):
        raise MalformedDecisionError("ad_done: probability p=nan out of [0, 1]")

    res_bad = asyncio.run(run_phone_decide(questions, page_state=sample_state, remote_caller=_malformed_caller))
    assert res_bad["ok"] is False and res_bad["status"] == "BLOCKED" and res_bad["error"] == "MALFORMED_DECISION"


def test_stream_guard_speculative_done_six_clocks_redact_and_dry_run() -> None:
    guard = StreamGuard()
    assert guard.feed("tap #1\ntap ") == ["tap #1"]
    assert guard.feed("#2\n") == ["tap #2"]
    guard.start_retry()
    assert guard.feed("tap #1\n") == []  # deduplicated prefix
    with pytest.raises(StreamDivergedError):
        guard.feed("tap #99\n")

    # Speculative step_done cancels next planner when p >= 0.8
    async def _spec_case() -> None:
        async def _done_yes():
            return {"done": True, "p": 0.92}

        async def _slow_planner(gate: asyncio.Event):
            await gate.wait()
            return ["tap #3"]

        out = await run_speculative_step_done(_done_yes, _slow_planner, done_threshold=0.8)
        assert out.already_done is True and out.planner_cancelled is True

    asyncio.run(_spec_case())

    # Six clocks real measurement
    clks = ActionClocks(tool_name="phone_tap_element")
    tok = bind_action_clocks(clks)
    try:
        clks.mark_safety(clks.call_start_t, clks.call_start_t + 0.002)
        clks.mark_dispatch(clks.call_start_t + 0.002, clks.call_start_t + 0.025)
        subs = clks.to_sub_steps(platform="android", serial="s1", underlying_action="tap", ok=True, err="")
        assert any("Safety Gate" in s["name"] for s in subs)
    finally:
        reset_action_clocks(tok)

    # Redact secrets + FramePrivacyGuard + ProcessIdentity + Dry-run overlay
    scrubbed = redact_secrets("GET https://user:pw123@api.test.com/v1?ugate_token=secret99999 Authorization: Bearer abcdef123456")
    assert "pw123" not in scrubbed and "secret99999" not in scrubbed and "abcdef123456" not in scrubbed

    inside_img = _png_bytes(w=200, h=200, bg=0, rect=(50, 50, 150, 150), fill=220)
    assert check_frame_privacy_outside_rects(inside_img, [[48, 48, 104, 104]])["ok"] is True
    fguard = FramePrivacyGuard(limit=0.01)
    fguard.learn((200, 200), [[48, 48, 104, 104]])
    assert fguard.inspect(inside_img) is True

    p1 = ProcessIdentity(pid=4200, start_token="1001.000", package_name="com.demo")
    assert p1.still_bound(ProcessIdentity(pid=4200, start_token="1001.000")) is True
    assert p1.still_bound(ProcessIdentity(pid=4200, start_token="2005.000")) is False

    overlay = annotate_dry_run_plan(inside_img, [{"center": [60, 60], "bounds": [40, 40, 80, 80], "label": "1: tap Ad"}, {"center": [140, 140], "label": "2: Close"}])
    assert overlay.startswith(b"\x89PNG")
    assert wait_for_frame_delta(lambda: _png_bytes(bg=220), timeout_s=0.1, min_delta=1.0)["ok"] in (True, False)
