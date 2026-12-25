"""Unit tests for IME (soft keyboard) perception and ROI visual grounding."""

from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from phone_pilot.android.device.utils import _parse_ime_state_from_dumpsys
from phone_pilot.extensions.vision.grounding import (
    VisionGroundingClient,
    VisionGroundingConfig,
    clamp_roi,
)
from phone_pilot.ios.ui.automator import extract_keyboard_state
from phone_pilot.mcp.server import phone_get_page_state, phone_ime_find
from phone_pilot.mcp.tool_contracts import get_contract, validate_response
from phone_pilot.script_api.find import find_ime_element, find_vision


def _run(coro):
    return asyncio.run(coro)


def _make_png_bytes(width: int = 1080, height: int = 2400) -> bytes:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


class TestAndroidImeDumpsysParser:
    """Test Android dumpsys input_method + window windows parsing."""

    def test_visible_third_party_ime_android_14_format(self):
        ime_dump = """
          mCurMethodId=com.thirdparty.ime/.KeyboardService
          mShowRequested=true mShowExplicitlyRequested=false mShowForced=false mInputShown=true
        """
        win_dump = """
          Window #3 Window{abc123 u0 InputMethod}:
            mHasSurface=true isOnScreen=true isVisible=true
            Frames: parent=[0,0][1080,2400] display=[0,0][1080,2400] frame=[0,1380][1080,2400]
          Window #4 Window{def456 u0 com.example.app/MainActivity}:
            frame=[0,0][1080,2400]
        """
        state = _parse_ime_state_from_dumpsys(ime_dump, win_dump, screen_size=(1080, 2400))
        assert state["ok"] is True
        assert state["visible"] is True
        assert state["package"] == "com.thirdparty.ime"
        assert state["service"] == "com.thirdparty.ime/.KeyboardService"
        assert state["bounds"] == [0, 1380, 1080, 2400]
        assert state["height"] == 1020
        assert state["source"] == "dumpsys"

    def test_visible_ime_legacy_mframe_format(self):
        ime_dump = "mId=com.vendor.keyboard/.LatinIME\nmInputShown=true"
        win_dump = """
          Window #5 Window{999 u0 InputMethod}:
            mHasSurface=true
            mFrame=[0,1440][1080,2340]
        """
        state = _parse_ime_state_from_dumpsys(ime_dump, win_dump)
        assert state["visible"] is True
        assert state["package"] == "com.vendor.keyboard"
        assert state["bounds"] == [0, 1440, 1080, 2340]
        assert state["height"] == 900

    def test_hidden_ime(self):
        ime_dump = "mCurMethodId=com.thirdparty.ime/.KeyboardService\nmInputShown=false"
        state = _parse_ime_state_from_dumpsys(ime_dump, "")
        assert state["visible"] is False
        assert state["package"] == "com.thirdparty.ime"
        assert state["bounds"] is None
        assert state["height"] == 0

    def test_visible_ime_missing_window_frame_uses_heuristic(self):
        ime_dump = "mCurMethodId=com.thirdparty.ime/.KeyboardService\nmInputShown=true"
        state = _parse_ime_state_from_dumpsys(ime_dump, "", screen_size=(1080, 2400))
        assert state["visible"] is True
        assert state["source"] == "fallback_heuristic"
        assert state["bounds"] == [0, 1392, 1080, 2400]
        assert state["height"] == 1008

    def test_visible_ime_fullscreen_frame_uses_touchable_region(self):
        ime_dump = "mCurMethodId=com.thirdparty.ime/.KeyboardService\nmInputShown=true"
        win_dump = """
          Window #11 Window{e175bc7 u0 InputMethod}:
            mGivenContentInsets=[0,1356][0,0] mGivenVisibleInsets=[0,1356][0,0]
            touchable region=SkRegion((0,1447,1080,2296))
            Frames: parent=[0,91][1080,2340] display=[0,91][1080,2340] frame=[0,91][1080,2340]
        """
        state = _parse_ime_state_from_dumpsys(ime_dump, win_dump, screen_size=(1080, 2340))
        assert state["visible"] is True
        assert state["bounds"] == [0, 1447, 1080, 2296]
        assert state["height"] == 849

    def test_visible_ime_fullscreen_frame_applies_given_visible_insets(self):
        ime_dump = "mCurMethodId=com.thirdparty.ime/.KeyboardService\nmInputShown=true"
        win_dump = """
          Window #11 Window{e175bc7 u0 InputMethod}:
            mGivenVisibleInsets=[0,1356][0,0]
            Frames: frame=[0,91][1080,2340]
        """
        state = _parse_ime_state_from_dumpsys(ime_dump, win_dump, screen_size=(1080, 2340))
        assert state["visible"] is True
        assert state["bounds"] == [0, 1447, 1080, 2340]
        assert state["height"] == 893


class TestIOSKeyboardExtractor:
    """Test iOS WDA XCUIElementTypeKeyboard extraction."""

    def test_visible_keyboard_scaled_to_pixels(self):
        wda_source = {
            "type": "XCUIElementTypeApplication",
            "children": [
                {
                    "type": "XCUIElementTypeWindow",
                    "children": [
                        {
                            "type": "XCUIElementTypeKeyboard",
                            "isVisible": True,
                            "rect": {"x": 0, "y": 544, "width": 390, "height": 300},
                            "children": [],
                        }
                    ],
                }
            ],
        }
        state = extract_keyboard_state(wda_source, scale=3.0, screen_size=(1170, 2532))
        assert state["ok"] is True
        assert state["visible"] is True
        assert state["bounds"] == [0, 1632, 1170, 2532]
        assert state["height"] == 900
        assert state["source"] == "wda"

    def test_third_party_extension_zero_rect_falls_back_to_heuristic(self):
        wda_source = {
            "type": "XCUIElementTypeApplication",
            "children": [
                {
                    "type": "XCUIElementTypeKeyboard",
                    "rect": {"x": 0, "y": 0, "width": 0, "height": 0},
                    "children": [],
                }
            ],
        }
        state = extract_keyboard_state(wda_source, scale=3.0, screen_size=(1170, 2532))
        assert state["visible"] is True
        assert state["source"] == "wda_heuristic"
        assert state["bounds"] is not None
        assert state["height"] > 0

    def test_no_keyboard_present(self):
        wda_source = {"type": "XCUIElementTypeApplication", "children": []}
        state = extract_keyboard_state(wda_source, scale=3.0)
        assert state["visible"] is False
        assert state["bounds"] is None

    def test_ios_27_third_party_keyboard_without_keyboard_type_uses_container(self):
        wda_source = {
            "type": "Application",
            "rect": {"x": 0, "y": 0, "width": 430, "height": 932},
            "children": [
                {
                    "type": "Window",
                    "rect": {"x": 0, "y": 0, "width": 430, "height": 932},
                    "children": [
                        {
                            "type": "Other",
                            "rect": {"x": 0, "y": 537, "width": 430, "height": 395},
                            "children": [
                                {
                                    "type": "Button",
                                    "label": "次のキーボード",
                                    "value": "Simeji",
                                    "traits": "KeyboardKey, Button",
                                    "isVisible": "1",
                                    "rect": {"x": 2, "y": 863, "width": 81, "height": 70},
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        state = extract_keyboard_state(wda_source, scale=3.0, screen_size=(1290, 2796))
        assert state["visible"] is True
        assert state["source"] == "wda_container"
        assert state["bounds"] == [0, 1611, 1290, 2796]
        assert state["height"] == 1185


class TestVisionRoiGrounding:
    """Test ROI crop + coordinate mapping back to full screen physical pixels."""

    def test_clamp_roi(self):
        assert clamp_roi([-10, 1400, 1200, 2500], 1080, 2400) == (0, 1400, 1080, 2400)
        assert clamp_roi([100, 1400, 500, 1800], 1080, 2400, padding=20) == (80, 1380, 520, 1820)

    def test_ground_with_roi_crops_and_maps_back_to_fullscreen(self):
        full_png = _make_png_bytes(1080, 2400)
        captured_payload = {}

        def fake_transport(url, headers, data, timeout):
            payload = json.loads(data.decode("utf-8"))
            user_msg = next(m for m in payload["messages"] if m["role"] == "user")
            captured_payload["prompt"] = user_msg["content"][0]["text"]
            img_url = user_msg["content"][1]["image_url"]["url"]
            raw = base64.b64decode(img_url.split(",", 1)[1])
            arr = np.frombuffer(raw, np.uint8)
            decoded = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
            captured_payload["sent_shape"] = decoded.shape[:2]  # (h, w)

            resp = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "found": True,
                                    "box": {"ymin": 200, "xmin": 100, "ymax": 400, "xmax": 300},
                                    "confidence": 0.94,
                                    "description": "emoji tab icon",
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
        res = client.ground(
            full_png,
            "emoji tab icon",
            (1080, 2400),
            roi=(0, 1400, 1080, 2400),
            context_hint="Cropped IME keyboard",
        )

        assert res.ok is True
        assert captured_payload["sent_shape"] == (1000, 1080)
        assert "Cropped IME keyboard" in captured_payload["prompt"]
        assert res.roi == (0, 1400, 1080, 2400)
        # x1 = 0.1 * 1080 = 108, x2 = 0.3 * 1080 = 324
        # y1 = 1400 + 0.2 * 1000 = 1600, y2 = 1400 + 0.4 * 1000 = 1800
        assert res.bounds == (108, 1600, 324, 1800)
        assert res.center == (216, 1700)


class TestScriptApiAndMcpImeTools:
    """Test find_ime_element, phone_ime_find, and phone_get_page_state IME integration."""

    def test_find_ime_element_uses_ime_bounds(self):
        png = _make_png_bytes(1080, 2400)
        ctx = MagicMock()
        ctx.driver.screen.screenshot.return_value = png
        ctx.driver.screen.screenshot_bytes.return_value = png
        ctx.driver.screen.get_screen_size.return_value = (1080, 2400)
        ctx.driver.ui.get_ime_state.return_value = {
            "ok": True,
            "visible": True,
            "package": "com.thirdparty.ime",
            "service": "com.thirdparty.ime/.Service",
            "bounds": [0, 1400, 1080, 2400],
            "height": 1000,
            "source": "dumpsys",
        }

        def fake_transport(url, headers, data, timeout):
            resp = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "found": True,
                                    "box": {"ymin": 500, "xmin": 500, "ymax": 600, "xmax": 600},
                                    "confidence": 0.92,
                                    "description": "send key",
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
        elem = find_ime_element(ctx, "send key", client=client)
        assert elem is not None
        assert elem.meta["roi"] == [0, 1400, 1080, 2400]
        assert elem.meta["ime"]["package"] == "com.thirdparty.ime"
        cx, cy = elem.center()
        assert 540 <= cx <= 650
        assert 1900 <= cy <= 2000

    def test_find_vision_auto_roi_skips_crop_when_ime_hidden(self):
        ctx = MagicMock()
        ctx.driver.screen.screenshot.return_value = _make_png_bytes(1080, 2400)
        ctx.driver.screen.get_screen_size.return_value = (1080, 2400)
        ctx.driver.ui.get_ime_state.return_value = {
            "ok": True,
            "visible": False,
            "package": "",
            "service": "",
            "bounds": None,
            "height": 0,
            "source": "dumpsys",
        }
        mock_client = MagicMock()
        mock_client.is_available.return_value = True
        mock_client.ground.return_value = MagicMock(
            ok=True,
            bounds=(100, 200, 300, 400),
            normalized_box=[83, 93, 167, 278],
            confidence=0.9,
            label="btn",
            reason=None,
            roi=None,
        )

        elem = find_vision(ctx, "btn", roi="auto", client=mock_client)
        assert elem is not None
        # When IME is hidden, ground() is called without roi
        _, kwargs = mock_client.ground.call_args
        assert "roi" not in kwargs

    def test_phone_ime_find_contract_and_tap(self, monkeypatch):
        contract = get_contract("phone_ime_find")
        assert contract is not None
        monkeypatch.setenv("PHONE_PILOT_VISION_API_KEY", "sk-mock")

        dummy_ctx = MagicMock()
        mock_elem = MagicMock()
        mock_elem.center.return_value = (920, 2200)
        mock_elem.bounds.return_value = (860, 2140, 980, 2260)
        mock_elem.display_text = "Send"
        mock_elem.text = "Send"
        mock_elem.meta = {"roi": [0, 1400, 1080, 2400]}

        ime_state = {
            "ok": True,
            "visible": True,
            "package": "com.thirdparty.ime",
            "service": "com.thirdparty.ime/.KeyboardService",
            "bounds": [0, 1400, 1080, 2400],
            "height": 1000,
            "source": "dumpsys",
        }

        with (
            patch(
                "phone_pilot.mcp._script_tools._resolve_device_serial",
                return_value=("dev-1", "android", None),
            ),
            patch("phone_pilot.mcp._script_tools._make_script_context", return_value=dummy_ctx),
            patch("phone_pilot.mcp._script_tools.get_ime_state", return_value=ime_state),
            patch("phone_pilot.mcp._script_tools.find_ime_element", return_value=mock_elem),
        ):
            res = _run(phone_ime_find(prompt="Send button", device_serial="dev-1", tap=True))

        assert res["ok"] is True
        assert res["center"] == [920, 2200]
        assert res["roi"] == [0, 1400, 1080, 2400]
        assert res["ime"]["visible"] is True
        assert res["tapped"] is True
        dummy_ctx.driver.input.tap.assert_called_once_with(920, 2200)
        ok, missing = validate_response("phone_ime_find", res)
        assert ok, f"Contract validation failed: {missing}"

    def test_phone_get_page_state_includes_ime(self):
        mock_driver = MagicMock()
        mock_driver.ui.get_current_activity.return_value = {"package": "com.app", "activity": ".Main"}
        mock_driver.screen.get_screen_size.return_value = (1080, 2400)
        mock_driver.ui.dump_ui_nodes.return_value = []
        mock_driver.ui.get_ime_state.return_value = {
            "ok": True,
            "visible": True,
            "package": "com.thirdparty.ime",
            "service": "com.thirdparty.ime/.KeyboardService",
            "bounds": [0, 1400, 1080, 2400],
            "height": 1000,
            "source": "dumpsys",
        }

        with (
            patch(
                "phone_pilot.mcp._page_state_tools._resolve_device_serial",
                return_value=("dev-1", "android", None),
            ),
            patch("phone_pilot.mcp._page_state_tools.get_driver", return_value=mock_driver),
        ):
            res = _run(phone_get_page_state(device_serial="dev-1"))

        assert res["ok"] is True
        assert res["ime"]["visible"] is True
        assert res["ime"]["package"] == "com.thirdparty.ime"
        assert res["ime"]["bounds"] == [0, 1400, 1080, 2400]
        ok, missing = validate_response("phone_get_page_state", res)
        assert ok, f"Contract validation failed: {missing}"
