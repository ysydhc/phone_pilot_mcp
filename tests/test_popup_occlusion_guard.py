"""Unit tests for Z-axis window occlusion probe, heads-up banner swipe, and 2-Strike circuit breaker."""

from __future__ import annotations

from types import SimpleNamespace

from phone_pilot.script_api.popup_guard import (
    TwoStrikeOcclusionGuard,
    dismiss_heads_up_banner,
    inspect_window_occlusion,
    parse_dumpsys_windows,
)

DUMPSYS_WITH_HEADS_UP = """
  Window #0 Window{a1b2c3 u0 NotificationShade}:
    mOwnerUid=10042 package=com.android.systemui
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=false
    Frames: containing=[0,0][1080,2400] parent=[0,0][1080,2400]
    mFrame=[0,0][1080,260]
  Window #1 Window{d4e5f6 u0 com.example.demo/com.example.demo.FullscreenActivity}:
    mOwnerUid=10250 package=com.example.demo
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=true
    mFrame=[0,0][1080,2400]
"""

DUMPSYS_APP_ON_TOP = """
  Window #0 Window{d4e5f6 u0 com.example.demo/com.example.demo.FullscreenActivity}:
    mOwnerUid=10250 package=com.example.demo
    mHasSurface=true isOnScreen=true isVisible=true mHasFocus=true
    mFrame=[0,0][1080,2400]
"""


class _FakeInput:
    def __init__(self) -> None:
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.keys: list[str] = []

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 120) -> None:
        self.swipes.append((x1, y1, x2, y2, duration_ms))

    def keyevent(self, code: str) -> None:
        self.keys.append(code)


class _FakeScreen:
    def get_screen_size(self) -> tuple[int, int]:
        return (1080, 2400)


class _FakeDriver:
    def __init__(self) -> None:
        self.input = _FakeInput()
        self.screen = _FakeScreen()
        self.device_serial = "FAKE-SERIAL-001"


def test_parse_and_inspect_systemui_heads_up_occlusion() -> None:
    wins = parse_dumpsys_windows(DUMPSYS_WITH_HEADS_UP)
    assert len(wins) == 2
    assert wins[0]["package"] == "com.android.systemui"
    assert wins[0]["bounds"] == (0, 0, 1080, 260)

    # Top-right close button at (990, 174) IS occluded by SystemUI heads-up banner
    occ = inspect_window_occlusion(
        "FAKE-SERIAL-001",
        "com.example.demo",
        (990, 174),
        dumpsys_output=DUMPSYS_WITH_HEADS_UP,
    )
    assert occ.occluded is True
    assert occ.is_external_window is True
    assert occ.is_heads_up_banner is True
    assert occ.occluder_package == "com.android.systemui"

    # Center screen tap at (540, 1200) is NOT occluded by the [0,0][1080,260] banner
    occ_center = inspect_window_occlusion(
        "FAKE-SERIAL-001",
        "com.example.demo",
        (540, 1200),
        dumpsys_output=DUMPSYS_WITH_HEADS_UP,
    )
    assert occ_center.occluded is False


def test_two_strike_guard_clears_heads_up_by_upward_swipe_without_tapping_banner() -> None:
    driver = _FakeDriver()
    adb_cmds: list[list[str]] = []

    def _fake_runner(cmd, **_kwargs):
        adb_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    guard = TwoStrikeOcclusionGuard(
        serial="FAKE-SERIAL-001",
        target_package="com.example.demo",
        driver=driver,
        runner=_fake_runner,
    )

    r1 = guard.record_no_progress_tap((990, 174), dumpsys_output=DUMPSYS_WITH_HEADS_UP)
    assert r1["decision"] == "CONTINUE"

    r2 = guard.record_no_progress_tap((992, 172), dumpsys_output=DUMPSYS_WITH_HEADS_UP)
    assert r2["decision"] == "CLEARED_RETRY"
    assert r2["event"]["type"] == "ENV_NOISE_CLEARED"
    assert r2["event"]["occluder"] == "com.android.systemui"
    assert r2["event"]["action"] == "swipe_up_heads_up"

    # Must NEVER tap the banner, MUST swipe upward (y2 == 10 < y1)
    assert driver.input.taps == []
    assert len(driver.input.swipes) == 1
    sx, sy, ex, ey, dur = driver.input.swipes[0]
    assert sx == ex
    assert ey == 10 and sy > ey
    assert dur == 120
    assert any("statusbar" in c and "collapse" in c for c in adb_cmds)


def test_two_strike_guard_fails_fast_when_own_app_control_unresponsive() -> None:
    driver = _FakeDriver()
    guard = TwoStrikeOcclusionGuard(
        serial="FAKE-SERIAL-001",
        target_package="com.example.demo",
        driver=driver,
    )

    r1 = guard.record_no_progress_tap((990, 174), dumpsys_output=DUMPSYS_APP_ON_TOP)
    assert r1["decision"] == "CONTINUE"

    r2 = guard.record_no_progress_tap((990, 174), dumpsys_output=DUMPSYS_APP_ON_TOP)
    assert r2["decision"] == "CONTINUE"

    # 3rd unresponsive tap with own app on top -> immediate FAIL_FAST, no Back key!
    r3 = guard.record_no_progress_tap((990, 174), dumpsys_output=DUMPSYS_APP_ON_TOP)
    assert r3["decision"] == "FAIL_FAST"
    assert r3["error_code"] == "TARGET_CONTROL_UNRESPONSIVE"
    assert driver.input.keys == []
    assert driver.input.swipes == []
    assert guard.events == []


def test_dismiss_heads_up_banner_fallback_adb_swipe() -> None:
    cmds: list[list[str]] = []

    def _fake_runner(cmd, **_kwargs):
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = dismiss_heads_up_banner(None, banner_bounds=(0, 0, 1080, 240), serial="DEV1", runner=_fake_runner)
    assert res["swiped"] is True
    assert res["to_xy"][1] == 10
    assert any("swipe" in c for c in cmds)
