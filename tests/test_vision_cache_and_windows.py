"""Unit tests for VisionAnchorCache, VLM compression/batch/scan, multi-window stack, and flick actions."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from phone_pilot.android.device.utils import _parse_window_stack_from_dumpsys
from phone_pilot.extensions.vision.cache import VisionAnchorCache
from phone_pilot.extensions.vision.grounding import (
    VisionGroundingClient,
    VisionGroundingConfig,
    _prepare_image_for_vlm,
)
from phone_pilot.ios.ui.automator import extract_window_stack
from phone_pilot.mcp.server import phone_get_page_state, phone_ime_find, phone_vision_scan
from phone_pilot.mcp.tool_contracts import get_contract, validate_response
from phone_pilot.script_api.find import find_vision, perform_element_action


def _run(coro):
    return asyncio.run(coro)


def _make_textured_png(width: int = 1080, height: int = 2400, *, variant: str = "key") -> bytes:
    img = np.full((height, width, 3), 240 if variant == "key" else 20, dtype=np.uint8)
    if variant == "key":
        cv2.rectangle(img, (200, 1600), (420, 1760), (30, 120, 220), -1)
        cv2.putText(img, "KEY", (235, 1705), cv2.FONT_HERSHEY_SIMPLEX, 2.0, (255, 255, 255), 4)
    else:
        # Completely different control / inverted theme at the same coordinates
        cv2.rectangle(img, (200, 1600), (420, 1760), (245, 245, 245), -1)
        cv2.circle(img, (310, 1680), 55, (10, 10, 10), -1)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


class TestVisionAnchorCache:
    """Test persistent visual anchor cache with pixel similarity validation."""

    def test_store_persist_and_reload_hit(self, tmp_path):
        cache_file = tmp_path / "vision_cache.json"
        png = _make_textured_png(1080, 2400, variant="key")

        c1 = VisionAnchorCache(cache_path=cache_file, persist=True)
        assert c1.store(
            png,
            prompt="KEY button",
            screen_size=(1080, 2400),
            bounds=(200, 1600, 420, 1760),
            label="KEY",
            roi=(0, 1400, 1080, 2400),
            scope="android:com.demo",
        )
        assert cache_file.exists()

        # Reload in a fresh cache instance (simulates cross-session reuse)
        c2 = VisionAnchorCache(cache_path=cache_file, persist=True)
        hit = c2.lookup(
            png,
            prompt="  key   button ",
            screen_size=(1080, 2400),
            roi=(0, 1400, 1080, 2400),
            scope="android:com.demo",
        )
        assert hit is not None
        assert hit.bounds == (200, 1600, 420, 1760)
        assert hit.center == (310, 1680)
        assert hit.similarity >= 0.95

    def test_theme_change_invalidates_cache(self, tmp_path):
        cache_file = tmp_path / "vision_cache.json"
        png_light = _make_textured_png(1080, 2400, variant="key")
        png_dark = _make_textured_png(1080, 2400, variant="other")

        cache = VisionAnchorCache(cache_path=cache_file, persist=True)
        cache.store(
            png_light,
            prompt="KEY button",
            screen_size=(1080, 2400),
            bounds=(200, 1600, 420, 1760),
            scope="android:com.demo",
        )

        # When theme changes dramatically, pixel verification must reject stale entry
        miss = cache.lookup(
            png_dark,
            prompt="KEY button",
            screen_size=(1080, 2400),
            scope="android:com.demo",
        )
        assert miss is None


class TestVlmCompressionBatchAndScan:
    """Test JPEG downscaling, batch grounding, and single-call element scan."""

    def test_prepare_image_downscales_and_compresses_jpeg(self):
        big_png = _make_textured_png(1290, 2796)
        out_bytes, mime = _prepare_image_for_vlm(big_png, max_side=1080, jpeg_quality=85)
        assert mime == "image/jpeg"
        arr = np.frombuffer(out_bytes, np.uint8)
        decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        assert max(decoded.shape[:2]) == 1080

    def test_ground_batch_maps_multiple_targets_from_roi(self):
        png = _make_textured_png(1080, 2400)

        def fake_transport(url, headers, data, timeout):
            resp = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "results": {
                                        "あ": {
                                            "found": True,
                                            "box": {"ymin": 100, "xmin": 200, "ymax": 300, "xmax": 400},
                                            "confidence": 0.95,
                                            "description": "あ key",
                                        },
                                        "missing_icon": {
                                            "found": False,
                                            "box": None,
                                            "confidence": 0.0,
                                            "description": "not found",
                                        },
                                    }
                                }
                            )
                        }
                    }
                ]
            }
            return json.dumps(resp).encode("utf-8")

        client = VisionGroundingClient(
            config=VisionGroundingConfig(enabled=True, api_key="sk-test"),
            http_transport=fake_transport,
        )
        res = client.ground_batch(
            png,
            ["あ", "missing_icon"],
            (1080, 2400),
            roi=(0, 1400, 1080, 2400),
        )
        assert res["あ"].ok is True
        assert res["あ"].bounds == (216, 1500, 432, 1700)
        assert res["missing_icon"].ok is False

    def test_scan_elements_returns_indexed_sorted_elements(self):
        png = _make_textured_png(1080, 2400)

        def fake_transport(url, headers, data, timeout):
            resp = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "elements": [
                                        {
                                            "label": "Send",
                                            "type": "button",
                                            "box": {"ymin": 700, "xmin": 800, "ymax": 900, "xmax": 950},
                                            "confidence": 0.93,
                                        },
                                        {
                                            "label": "Emoji",
                                            "type": "icon",
                                            "box": {"ymin": 100, "xmin": 100, "ymax": 200, "xmax": 200},
                                            "confidence": 0.91,
                                        },
                                    ]
                                }
                            )
                        }
                    }
                ]
            }
            return json.dumps(resp).encode("utf-8")

        client = VisionGroundingClient(
            config=VisionGroundingConfig(enabled=True, api_key="sk-test"),
            http_transport=fake_transport,
        )
        scanned = client.scan_elements(png, (1080, 2400), roi=(0, 1400, 1080, 2400))
        assert scanned["ok"] is True
        assert scanned["element_count"] == 2
        # Sorted top-to-bottom: Emoji first, Send second
        assert scanned["elements"][0]["label"] == "Emoji"
        assert scanned["elements"][0]["index"] == 0
        assert scanned["elements"][1]["label"] == "Send"
        assert scanned["elements"][1]["index"] == 1


class TestMultiWindowStack:
    """Test Android and iOS multi-window stack extraction."""

    def test_android_window_stack_classifies_ime_overlay_dialog_app(self):
        dump = """
          Window #1 Window{111 u0 StatusBar}:
            mHasSurface=true isOnScreen=true ty=STATUS_BAR
            frame=[0,0][1080,91]
          Window #2 Window{222 u0 InputMethod}:
            package=com.thirdparty.ime ty=INPUT_METHOD mHasSurface=true isOnScreen=true
            touchable region=SkRegion((0,1447,1080,2296))
            Frames: frame=[0,91][1080,2340]
          Window #3 Window{333 u0 FloatingBall}:
            package=com.tool.overlay ty=APPLICATION_OVERLAY mHasSurface=true isOnScreen=true
            Frames: frame=[900,800][1060,960]
          Window #4 Window{444 u0 PopupWindow:abcd}:
            package=com.example.app ty=APPLICATION_SUB_PANEL mHasSurface=true isOnScreen=true
            Frames: frame=[100,600][980,1400]
          Window #5 Window{555 u0 com.example.app/.MainActivity}:
            package=com.example.app ty=BASE_APPLICATION mHasSurface=true isOnScreen=true
            Frames: frame=[0,0][1080,2340]
        """
        wins = _parse_window_stack_from_dumpsys(dump, screen_size=(1080, 2340))
        types = [w["type"] for w in wins]
        assert types == ["ime", "overlay", "dialog", "application"]
        assert wins[0]["bounds"] == [0, 1447, 1080, 2296]
        assert wins[1]["bounds"] == [900, 800, 1060, 960]
        assert wins[2]["bounds"] == [100, 600, 980, 1400]

    def test_ios_window_stack_extracts_ime_dialog_app(self):
        wda_source = {
            "type": "Application",
            "label": "Safari",
            "rect": {"x": 0, "y": 0, "width": 430, "height": 932},
            "children": [
                {
                    "type": "Alert",
                    "label": "Memory Leak",
                    "rect": {"x": 40, "y": 300, "width": 350, "height": 220},
                    "children": [],
                },
                {
                    "type": "Keyboard",
                    "rect": {"x": 0, "y": 537, "width": 430, "height": 395},
                    "children": [],
                },
            ],
        }
        wins = extract_window_stack(wda_source, scale=3.0, screen_size=(1290, 2796))
        types = [w["type"] for w in wins]
        assert types == ["ime", "dialog", "application"]
        assert wins[0]["bounds"] == [0, 1611, 1290, 2796]
        assert wins[1]["bounds"] == [120, 900, 1170, 1560]


class TestFlickActionsAndMcpTools:
    """Test flick directional gestures, cache integration in find_vision, and MCP tools."""

    def test_perform_element_action_flick_directions(self):
        ctx = MagicMock()
        ctx.driver.screen.get_screen_size.return_value = (1290, 2796)
        ctx.driver.input.swipe.return_value = {"ok": True}

        res_left = perform_element_action(
            ctx, (400, 1950), action="flick_left", bounds=(300, 1880, 500, 2020)
        )
        assert res_left["ok"] is True
        assert res_left["to"][0] < 400 and res_left["to"][1] == 1950
        ctx.driver.input.swipe.assert_called_once()

        ctx.driver.input.swipe.reset_mock()
        res_up = perform_element_action(ctx, (400, 1950), action="flick_up", flick_distance_px=120)
        assert res_up["ok"] is True
        assert res_up["to"] == [400, 1830]

    def test_find_vision_uses_cache_on_second_call(self, tmp_path):
        png = _make_textured_png(1080, 2400)
        ctx = MagicMock()
        ctx.driver.platform = "android"
        ctx.driver.screen.screenshot.return_value = png
        ctx.driver.screen.screenshot_bytes.return_value = png
        ctx.driver.screen.get_screen_size.return_value = (1080, 2400)
        ctx.driver.ui.get_current_activity.return_value = {"package": "com.demo"}

        mock_client = MagicMock()
        mock_client.is_available.return_value = True
        mock_client.ground.return_value = MagicMock(
            ok=True,
            bounds=(200, 1600, 420, 1760),
            normalized_box=[667, 185, 733, 389],
            confidence=0.95,
            label="KEY",
            reason=None,
            roi=None,
        )

        cache = VisionAnchorCache(cache_path=tmp_path / "cache.json", persist=True)
        # First call -> VLM
        e1 = find_vision(ctx, "KEY button", use_cache=True, cache=cache, client=mock_client)
        assert e1 is not None
        assert e1.meta["cache_hit"] is False
        assert mock_client.ground.call_count == 1

        # Second call on identical screen -> cache hit, VLM not called again!
        e2 = find_vision(ctx, "KEY button", use_cache=True, cache=cache, client=mock_client)
        assert e2 is not None
        assert e2.meta["cache_hit"] is True
        assert mock_client.ground.call_count == 1

    def test_phone_vision_scan_contract(self, monkeypatch):
        assert get_contract("phone_vision_scan") is not None
        monkeypatch.setenv("PHONE_PILOT_VISION_API_KEY", "sk-mock")

        with (
            patch(
                "phone_pilot.mcp._script_tools._resolve_device_serial",
                return_value=("dev-1", "android", None),
            ),
            patch("phone_pilot.mcp._script_tools._make_script_context", return_value=MagicMock()),
            patch(
                "phone_pilot.mcp._script_tools.vision_scan",
                return_value={
                    "ok": True,
                    "elements": [
                        {"index": 0, "label": "あ", "type": "key", "center": [387, 1956], "bounds": [267, 1878, 507, 2034]}
                    ],
                    "element_count": 1,
                    "roi": [0, 1611, 1290, 2796],
                },
            ),
        ):
            res = _run(phone_vision_scan(device_serial="dev-1", roi="ime"))

        assert res["ok"] is True
        assert res["element_count"] == 1
        ok, missing = validate_response("phone_vision_scan", res)
        assert ok, f"Contract validation failed: {missing}"

    def test_phone_ime_find_with_flick_action(self, monkeypatch):
        monkeypatch.setenv("PHONE_PILOT_VISION_API_KEY", "sk-mock")
        dummy_ctx = MagicMock()
        dummy_ctx.driver.screen.get_screen_size.return_value = (1290, 2796)
        dummy_ctx.driver.input.swipe.return_value = {"ok": True}

        mock_elem = MagicMock()
        mock_elem.center.return_value = (387, 1956)
        mock_elem.bounds.return_value = (267, 1878, 507, 2034)
        mock_elem.display_text = "あ"
        mock_elem.text = "あ"
        mock_elem.meta = {"roi": [0, 1611, 1290, 2796], "cache_hit": True}

        with (
            patch(
                "phone_pilot.mcp._script_tools._resolve_device_serial",
                return_value=("ios-1", "ios", None),
            ),
            patch("phone_pilot.mcp._script_tools._make_script_context", return_value=dummy_ctx),
            patch(
                "phone_pilot.mcp._script_tools.get_ime_state",
                return_value={"ok": True, "visible": True, "bounds": [0, 1611, 1290, 2796]},
            ),
            patch("phone_pilot.mcp._script_tools.find_ime_element", return_value=mock_elem),
        ):
            res = _run(
                phone_ime_find(prompt="あ", device_serial="ios-1", platform="ios", action="flick_left")
            )

        assert res["ok"] is True
        assert res["cache_hit"] is True
        assert res["action_result"]["action"] == "flick_left"
        dummy_ctx.driver.input.swipe.assert_called_once()
        ok, missing = validate_response("phone_ime_find", res)
        assert ok, f"Contract validation failed: {missing}"

    def test_phone_get_page_state_includes_windows(self):
        mock_driver = MagicMock()
        mock_driver.ui.get_current_activity.return_value = {"package": "com.app", "activity": ".Main"}
        mock_driver.screen.get_screen_size.return_value = (1080, 2340)
        mock_driver.ui.dump_ui_nodes.return_value = []
        mock_driver.ui.get_ime_state.return_value = {
            "ok": True,
            "visible": False,
            "package": "",
            "service": "",
            "bounds": None,
            "height": 0,
            "source": "dumpsys",
        }
        mock_driver.ui.get_window_stack.return_value = [
            {"type": "overlay", "name": "FloatingBall", "package": "com.tool", "bounds": [900, 800, 1060, 960]},
            {"type": "application", "name": ".Main", "package": "com.app", "bounds": [0, 0, 1080, 2340]},
        ]
        with (
            patch(
                "phone_pilot.mcp._page_state_tools._resolve_device_serial",
                return_value=("dev-1", "android", None),
            ),
            patch("phone_pilot.mcp._page_state_tools.get_driver", return_value=mock_driver),
        ):
            res = _run(phone_get_page_state(device_serial="dev-1"))

        assert res["ok"] is True
        assert len(res["windows"]) == 2
        assert res["windows"][0]["type"] == "overlay"
        ok, missing = validate_response("phone_get_page_state", res)
        assert ok, f"Contract validation failed: {missing}"
