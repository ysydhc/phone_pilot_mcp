"""Input tools for the phone_pilot MCP server.

Provides touch/input interaction tools:
- phone_tap: tap at screen coordinates
- phone_tap_text: find a UI element by text and tap it
- phone_swipe: swipe between two coordinates
- phone_long_press: long press at coordinates
- phone_input_text: input text into the focused field
- phone_keyevent: send a key event
"""

from __future__ import annotations

import asyncio
from typing import Any

from phone_pilot.core import ui_snapshot_cache
from phone_pilot.mcp.server import mcp
from phone_pilot.mcp._helpers import (
    get_driver,
    _with_device,
    _resolve_driver_and_platform,
)


@mcp.tool()
async def phone_tap(
    device_serial: str,
    x: int,
    y: int,
    platform: str = "auto",
    wait_s: float = 0.15,
    coord_space: str = "pixels",
) -> dict:
    """点击屏幕坐标（支持像素或 0..1000 归一化网格坐标）。
    Tap at screen coordinates (supports raw pixels or 0..1000 normalized grid).

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        x: X 坐标（pixels 模式为像素；norm1000 模式为 0..1000） / X coordinate
        y: Y 坐标（pixels 模式为像素；norm1000 模式为 0..1000） / Y coordinate
        platform: 平台类型 / Platform type
        wait_s: 点击后等待秒数，默认 0.15 / Wait seconds after tap, default 0.15
        coord_space: 坐标空间："pixels"（默认）| "norm1000"（0..1000 归一化网格）/ Coordinate space

    Returns / 返回值:
        dict: {"ok": True, "x", "y", "platform", ...} 或 {"ok": False, "error": str}
    """
    space = (coord_space or "pixels").strip().lower()
    if space not in ("pixels", "norm1000"):
        return {
            "ok": False,
            "error": f"invalid coord_space: {coord_space!r} (expected 'pixels' or 'norm1000')",
        }
    if x < 0 or y < 0:
        return {
            "ok": False,
            "error": f"invalid coordinates: x={x}, y={y} (must be >= 0)",
        }
    if space == "norm1000" and (x > 1000 or y > 1000):
        return {
            "ok": False,
            "error": f"invalid norm1000 coordinates: x={x}, y={y} (must be in 0..1000)",
        }

    def _do(s, p):
        drv = get_driver(s, p)
        tx, ty = int(x), int(y)
        if space == "norm1000":
            w, h = drv.screen.get_screen_size()
            if w <= 0 or h <= 0:
                return {"ok": False, "error": "failed_to_get_screen_size"}
            tx = max(0, min(int(w) - 1, int(min(999, tx) / 1000.0 * int(w)) if tx < 1000 else int(w) - 1))
            ty = max(0, min(int(h) - 1, int(min(999, ty) / 1000.0 * int(h)) if ty < 1000 else int(h) - 1))
        from phone_pilot.core.guard.safety_floor import check_point_tap_safety

        safety_block = check_point_tap_safety(
            plat=p,
            serial=s,
            x=tx,
            y=ty,
            tool_name="phone_tap",
            driver=drv,
        )
        if safety_block is not None:
            return safety_block
        result = drv.input.tap(tx, ty, wait_s=wait_s)
        result["x"] = tx
        result["y"] = ty
        result["coord_space"] = space
        if space == "norm1000":
            result["norm_x"] = int(x)
            result["norm_y"] = int(y)
        return result

    return await asyncio.to_thread(_with_device, _do, device_serial, platform)


def _phone_tap_text_sync(
    device_serial: str,
    text: str,
    platform: str,
    match_mode: str,
    index: int,
    wait_s: float,
    ocr_fallback: bool = True,
    roi: list[int] | None = None,
) -> dict:
    """Sync body for phone_tap_text (run in thread to avoid blocking event loop)."""
    if not text or not text.strip():
        return {
            "ok": False,
            "error": "text is required",
            "device_serial": device_serial,
        }
    roi_tuple: tuple[int, int, int, int] | None = None
    if roi is not None:
        if not isinstance(roi, (list, tuple)) or len(roi) != 4:
            return {
                "ok": False,
                "error": f"invalid roi: {roi!r} (expected [x1, y1, x2, y2])",
                "device_serial": device_serial,
            }
        rx1, ry1, rx2, ry2 = (int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3]))
        if rx2 <= rx1 or ry2 <= ry1 or rx1 < 0 or ry1 < 0:
            return {
                "ok": False,
                "error": f"invalid roi bounds: {roi!r}",
                "device_serial": device_serial,
            }
        roi_tuple = (rx1, ry1, rx2, ry2)

    def _in_roi(el: dict) -> bool:
        if roi_tuple is None:
            return True
        cx = el.get("center_x") if el.get("center_x") is not None else (el.get("center") or [0, 0])[0]
        cy = el.get("center_y") if el.get("center_y") is not None else (el.get("center") or [0, 0])[1]
        return roi_tuple[0] <= int(cx) <= roi_tuple[2] and roi_tuple[1] <= int(cy) <= roi_tuple[3]

    try:
        driver, resolved_serial, resolved_plat = _resolve_driver_and_platform(
            device_serial, platform, get_driver
        )

        selector: dict[str, Any] = {}
        desc_selector: dict[str, Any] = {}
        if match_mode == "exact":
            selector["text"] = text
            desc_selector["desc"] = text
        else:
            selector["text_contains"] = text
            desc_selector["desc_contains"] = text

        matched_by = "uia"
        elements: list[dict[str, Any]] = []
        try:
            elements = [e for e in (driver.ui.find_elements(selector) or []) if _in_roi(e)]
            last_dump_err = getattr(driver.ui, "_last_dump_error", None)
            if not elements and last_dump_err != "ui_not_idle":
                # Jetpack Compose / Material icon-chips store visible text in content-desc
                elements = [e for e in (driver.ui.find_elements(desc_selector) or []) if _in_roi(e)]
        except Exception as ui_exc:
            if not ocr_fallback:
                raise ui_exc
            elements = []

        if not elements and ocr_fallback:
            # Fast single-pass OCR fallback for Canvas / WebView / dynamic ui_not_idle pages
            try:
                from phone_pilot.mcp._page_state_tools import _ocr_fallback_elements_and_texts

                png_bytes = driver.screen.screenshot()
                if isinstance(png_bytes, (bytes, bytearray)) and len(png_bytes) >= 64:
                    fast_lang = "eng" if all(ord(ch) < 128 for ch in text) else None
                    ocr_elems, _ = _ocr_fallback_elements_and_texts(
                        bytes(png_bytes), lang=fast_lang, roi=roi_tuple
                    )
                    q_low = text.strip().lower()
                    q_nospace = "".join(q_low.split())
                    icon_alias = f"[icon:{q_low}]" if q_low in ("close_x", "menu", "more", "back") else ""
                    ocr_hits: list[dict[str, Any]] = []
                    for oe in ocr_elems:
                        lbl = str(oe.get("label") or "").strip()
                        lbl_low = lbl.lower()
                        lbl_nospace = "".join(lbl_low.split())
                        is_hit = (
                            (lbl_low == q_low or lbl_nospace == q_nospace or (bool(icon_alias) and lbl_low == icon_alias))
                            if match_mode == "exact"
                            else (
                                q_low in lbl_low
                                or (bool(icon_alias) and lbl_low == icon_alias)
                                or (len(q_nospace) >= 2 and q_nospace in lbl_nospace)
                            )
                        )
                        if is_hit:
                            c = oe.get("center") or [0, 0]
                            ocr_hits.append(
                                {
                                    **oe,
                                    "text": lbl,
                                    "center_x": int(c[0]),
                                    "center_y": int(c[1]),
                                }
                            )
                    if ocr_hits:
                        elements = ocr_hits
                        matched_by = "ocr_fallback"
            except Exception:
                pass

        if len(elements) > 1 and index == 0:
            # Prefer clickable wrapper over non-clickable inner label at identical position
            clickable_first = [e for e in elements if e.get("clickable") is True]
            if clickable_first:
                rest = [e for e in elements if e.get("clickable") is not True]
                elements = clickable_first + rest

        if not elements:
            return {
                "ok": False,
                "error": "element_not_found",
                "text": text,
                "match_mode": match_mode,
                "ocr_fallback": ocr_fallback,
                "device_serial": resolved_serial,
                "platform": resolved_plat,
            }

        if index < 0 or index >= len(elements):
            return {
                "ok": False,
                "error": "index_out_of_range",
                "text": text,
                "index": index,
                "matched_count": len(elements),
                "device_serial": resolved_serial,
                "platform": resolved_plat,
            }

        elem = elements[index]
        cx = elem.get("center_x") or elem.get("center", [0, 0])[0]
        cy = elem.get("center_y") or elem.get("center", [0, 0])[1]

        from phone_pilot.core.guard.safety_floor import check_point_tap_safety

        safety_block = check_point_tap_safety(
            plat=resolved_plat,
            serial=resolved_serial,
            x=int(cx),
            y=int(cy),
            tool_name="phone_tap_text",
            driver=driver,
            explicit_elem=elem,
            explicit_label=text,
        )
        if safety_block is not None:
            return safety_block

        tap_res = driver.input.tap(cx, cy, wait_s=wait_s)
        ui_snapshot_cache.invalidate_device_ui(resolved_serial, platform=resolved_plat)
        tap_ok = tap_res.get("ok", True) if isinstance(tap_res, dict) else True

        return {
            "ok": bool(tap_ok),
            "text": text,
            "match_mode": match_mode,
            "matched_by": matched_by,
            "matched_count": len(elements),
            "index": index,
            "center_x": cx,
            "center_y": cy,
            "element": elem,
            "device_serial": resolved_serial,
            "platform": resolved_plat,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": device_serial}


@mcp.tool()
async def phone_tap_text(
    device_serial: str,
    text: str,
    platform: str = "auto",
    match_mode: str = "contains",
    index: int = 0,
    wait_s: float = 0.5,
    return_page_state: bool = False,
    wait_ms: int = 500,
    ocr_fallback: bool = True,
    roi: list[int] | None = None,
) -> dict:
    """通过文本查找 UI 元素并点击（UIA + content-desc + 可选单次 OCR 视觉快路合一）。
    Find a UI element by text and tap it (UIA + content-desc + fast single-pass OCR fallback).

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        text: 要查找的文本 / Text to search for
        platform: 平台类型 / Platform type
        match_mode: "exact" 精确匹配 | "contains" 包含匹配（默认）/ Match mode
        index: 匹配到多个元素时点击第几个（0-based，默认 0）/ Which match to tap
        wait_s: 点击后等待秒数，默认 0.5 / Wait seconds after tap
        return_page_state: 点击后是否采集并返回新页面状态，默认 False / Return post-tap page state
        wait_ms: return_page_state=True 时点击后额外等待毫秒数，默认 500 / Wait ms before post-tap page state
        ocr_fallback: UIA 未命中时是否自动启用单帧 OCR 视觉兜底（覆盖 Canvas/WebView/动态页），默认 True / Enable fast OCR fallback
        roi: 可选局部搜索区域 [x1, y1, x2, y2]（像素）/ Optional pixel ROI [x1, y1, x2, y2]

    Returns / 返回值:
        dict: {"ok": True, "text", "center_x", "center_y", "matched_by", "matched_count", ...}
        或 {"ok": False, "error": str}
    """
    res = await asyncio.to_thread(
        _phone_tap_text_sync,
        device_serial,
        text,
        platform,
        match_mode,
        index,
        wait_s,
        ocr_fallback,
        roi,
    )
    if return_page_state and res.get("ok", False):
        await asyncio.sleep(max(wait_ms, 0) / 1000.0)
        from phone_pilot.mcp._page_state_tools import _build_post_action_page_state

        resolved_serial = res.get("device_serial") or device_serial
        resolved_plat = res.get("platform") or platform
        driver = get_driver(resolved_serial, resolved_plat)
        res["page_state"] = _build_post_action_page_state(
            driver, resolved_plat, resolved_serial
        )
        res["page_state_updated"] = True
    return res


@mcp.tool()
async def phone_swipe(
    device_serial: str,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    platform: str = "auto",
    duration_ms: int = 300,
    coord_space: str = "pixels",
) -> dict:
    """从 (x1, y1) 滑动到 (x2, y2)（支持像素或 0..1000 归一化坐标）。
    Swipe from start coordinates to end coordinates (supports pixels or norm1000).

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        x1, y1: 起始坐标（pixels 或 norm1000） / Start coordinates
        x2, y2: 结束坐标（pixels 或 norm1000） / End coordinates
        platform: 平台类型 / Platform type
        duration_ms: 滑动持续时间（毫秒），默认 300 / Swipe duration ms, default 300
        coord_space: 坐标空间："pixels"（默认）| "norm1000"（0..1000 归一化网格）/ Coordinate space

    Returns / 返回值:
        dict: {"ok": True, "x1", "y1", "x2", "y2", "platform"} 或 {"ok": False, "error": str}
    """
    space = (coord_space or "pixels").strip().lower()
    if space not in ("pixels", "norm1000"):
        return {
            "ok": False,
            "error": f"invalid coord_space: {coord_space!r} (expected 'pixels' or 'norm1000')",
        }
    if any(v < 0 for v in (x1, y1, x2, y2)):
        return {
            "ok": False,
            "error": f"invalid coordinates: ({x1},{y1})->({x2},{y2}) (must be >= 0)",
        }
    if space == "norm1000" and any(v > 1000 for v in (x1, y1, x2, y2)):
        return {
            "ok": False,
            "error": f"invalid norm1000 coordinates: ({x1},{y1})->({x2},{y2}) (must be in 0..1000)",
        }

    def _do(s, p):
        drv = get_driver(s, p)
        sx1, sy1, sx2, sy2 = int(x1), int(y1), int(x2), int(y2)
        if space == "norm1000":
            w, h = drv.screen.get_screen_size()
            if w <= 0 or h <= 0:
                return {"ok": False, "error": "failed_to_get_screen_size"}
            sx1 = max(0, min(int(w) - 1, int(min(999, sx1) / 1000.0 * int(w)) if sx1 < 1000 else int(w) - 1))
            sy1 = max(0, min(int(h) - 1, int(min(999, sy1) / 1000.0 * int(h)) if sy1 < 1000 else int(h) - 1))
            sx2 = max(0, min(int(w) - 1, int(min(999, sx2) / 1000.0 * int(w)) if sx2 < 1000 else int(w) - 1))
            sy2 = max(0, min(int(h) - 1, int(min(999, sy2) / 1000.0 * int(h)) if sy2 < 1000 else int(h) - 1))
        res = drv.input.swipe(sx1, sy1, sx2, sy2, duration_ms=duration_ms)
        res["x1"], res["y1"], res["x2"], res["y2"] = sx1, sy1, sx2, sy2
        res["coord_space"] = space
        return res

    return await asyncio.to_thread(_with_device, _do, device_serial, platform)


@mcp.tool()
async def phone_long_press(
    device_serial: str,
    x: int,
    y: int,
    platform: str = "auto",
    duration_ms: int = 500,
    coord_space: str = "pixels",
) -> dict:
    """在指定坐标长按（支持像素或 0..1000 归一化坐标）。
    Long press at coordinates (supports pixels or norm1000).

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        x, y: 坐标（pixels 或 norm1000） / Coordinates
        platform: 平台类型 / Platform type
        duration_ms: 按压持续时间（毫秒），默认 500 / Press duration ms, default 500
        coord_space: 坐标空间："pixels"（默认）| "norm1000"（0..1000 归一化网格）/ Coordinate space

    Returns / 返回值:
        dict: {"ok": True, "x", "y", "platform"} 或 {"ok": False, "error": str}
    """
    space = (coord_space or "pixels").strip().lower()
    if space not in ("pixels", "norm1000"):
        return {
            "ok": False,
            "error": f"invalid coord_space: {coord_space!r} (expected 'pixels' or 'norm1000')",
        }
    if x < 0 or y < 0:
        return {
            "ok": False,
            "error": f"invalid coordinates: x={x}, y={y} (must be >= 0)",
        }
    if space == "norm1000" and (x > 1000 or y > 1000):
        return {
            "ok": False,
            "error": f"invalid norm1000 coordinates: x={x}, y={y} (must be in 0..1000)",
        }

    def _do(s, p):
        drv = get_driver(s, p)
        lx, ly = int(x), int(y)
        if space == "norm1000":
            w, h = drv.screen.get_screen_size()
            if w <= 0 or h <= 0:
                return {"ok": False, "error": "failed_to_get_screen_size"}
            lx = max(0, min(int(w) - 1, int(min(999, lx) / 1000.0 * int(w)) if lx < 1000 else int(w) - 1))
            ly = max(0, min(int(h) - 1, int(min(999, ly) / 1000.0 * int(h)) if ly < 1000 else int(h) - 1))
        from phone_pilot.core.guard.safety_floor import check_point_tap_safety

        safety_block = check_point_tap_safety(
            plat=p,
            serial=s,
            x=lx,
            y=ly,
            tool_name="phone_long_press",
            driver=drv,
        )
        if safety_block is not None:
            return safety_block
        res = drv.input.long_press(lx, ly, duration_ms=duration_ms)
        res["x"], res["y"] = lx, ly
        res["coord_space"] = space
        return res

    return await asyncio.to_thread(_with_device, _do, device_serial, platform)


@mcp.tool()
async def phone_input_text(
    device_serial: str,
    text: str,
    platform: str = "auto",
    enter: bool = False,
) -> dict:
    """在焦点输入框中输入文本。
    Input text into the focused input field.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        text: 要输入的文本 / Text to input
        platform: 平台类型 / Platform type
        enter: 输入后是否按回车，默认 False / Press Enter after input, default False

    Returns / 返回值:
        dict: {"ok": True, "text", "platform"} 或 {"ok": False, "error": str}

    Notes / 特殊逻辑:
        - 需先使目标输入框获得焦点（如先点击）
    """
    if not text:
        return {"ok": False, "error": "text is required"}

    def _do(s, p):
        result = get_driver(s, p).input.input_text(text, enter=enter)
        result["text"] = text
        return result

    return await asyncio.to_thread(_with_device, _do, device_serial, platform)


@mcp.tool()
async def phone_keyevent(
    device_serial: str,
    keycode: str,
    platform: str = "auto",
) -> dict:
    """发送按键事件。
    Send a key event.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        keycode: 按键代码，如 KEYCODE_HOME / Key code (e.g. KEYCODE_HOME)
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "key", "platform"} 或 {"ok": False, "error": str}

    Notes / 特殊逻辑:
        - 常用: KEYCODE_HOME(主页), KEYCODE_BACK(返回), KEYCODE_ENTER(确认),
          KEYCODE_VOLUME_UP/DOWN(音量)
    """

    def _do(s, p):
        result = get_driver(s, p).input.keyevent(keycode)
        result["key"] = keycode
        return result

    return await asyncio.to_thread(_with_device, _do, device_serial, platform)
