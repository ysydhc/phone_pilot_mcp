"""Advanced script/interaction MCP tools.

Covers scroll-to-find, wait-for-element, dismiss-popup, smart-find,
launch-from-home, install/uninstall app, memory analysis, and file
transfer (pull/push).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from phone_pilot.mcp.server import mcp
from phone_pilot.mcp._helpers import (
    get_driver,
    _with_device,
    _resolve_device_serial,
    _make_script_context,
)

_LAZY_SCRIPT_SYMS = {
    "scroll_to_find": ("phone_pilot.script_api.runner", "scroll_to_find"),
    "PopupGuard": ("phone_pilot.script_api.popup_guard", "PopupGuard"),
    "find_text": ("phone_pilot.script_api.find", "find_text"),
    "find_vision": ("phone_pilot.script_api.find", "find_vision"),
    "find_ime_element": ("phone_pilot.script_api.find", "find_ime_element"),
    "get_ime_state": ("phone_pilot.script_api.find", "get_ime_state"),
    "vision_scan": ("phone_pilot.script_api.find", "vision_scan"),
    "perform_element_action": ("phone_pilot.script_api.find", "perform_element_action"),
    "launch_from_home": ("phone_pilot.script_api.actions", "launch_from_home"),
    "RetryExhausted": ("phone_pilot.script_api.context", "RetryExhausted"),
}


def __getattr__(name: str):
    target = _LAZY_SCRIPT_SYMS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod = importlib.import_module(target[0])
    val = getattr(mod, target[1])
    globals()[name] = val
    return val


def _sym(name: str):
    if name in globals():
        return globals()[name]
    return __getattr__(name)


# =============================================================================
# Page Interaction Tools (scroll / wait / dismiss)
# =============================================================================


def _phone_scroll_to_find_sync(
    device_serial: str | None,
    text: str,
    direction: str,
    max_count: int,
    use_ocr: bool,
    exact: bool,
    platform: str,
) -> dict:
    """Sync body for phone_scroll_to_find."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        ctx = _make_script_context(resolved, plat)
        elem = _sym("scroll_to_find")(
            ctx,
            text,
            direction=direction,
            max_count=max_count,
            use_ocr=use_ocr,
            exact=exact,
        )
        if elem is None:
            return {
                "ok": False,
                "error": f"text '{text}' not found after scrolling",
                "device_serial": resolved,
            }
        center = (
            elem.center() if hasattr(elem, "center") and callable(elem.center) else None
        )
        bounds = (
            elem.bounds() if hasattr(elem, "bounds") and callable(elem.bounds) else None
        )
        display_text = getattr(elem, "display_text", None) or getattr(
            elem, "text", str(elem)
        )
        return {
            "ok": True,
            "center": list(center) if center else None,
            "bounds": list(bounds) if bounds else None,
            "text": display_text,
            "device_serial": resolved,
            "platform": plat,
        }
    except Exception as e:
        if type(e).__name__ == "RetryExhausted" or isinstance(e, _sym("RetryExhausted")):
            return {
                "ok": False,
                "error": str(e),
                "device_serial": resolved,
            }
        return {"ok": False, "error": str(e), "device_serial": resolved}


@mcp.tool()
async def phone_scroll_to_find(
    text: str,
    device_serial: str = "",
    direction: str = "up_down",
    max_count: int = 10,
    use_ocr: bool = False,
    exact: bool = False,
    platform: str = "auto",
) -> dict:
    """滚动查找页面中的文本元素。
    Scroll to find a text element on the page.

    Parameters / 参数:
        text: 要查找的文本 / Text to find
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        direction: 滚动方向 "up_down"/"left_right" / Scroll direction
        max_count: 单方向最大滚动次数 / Max scrolls per direction
        use_ocr: 是否使用 OCR 识别 / Use OCR for text recognition
        exact: 精确匹配文本 / Exact text match
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "center": [x, y], "bounds": [...], "text": str}
        或 {"ok": False, "error": str}
    """
    return await asyncio.to_thread(
        _phone_scroll_to_find_sync,
        device_serial or None,
        text,
        direction,
        max_count,
        use_ocr,
        exact,
        platform,
    )


def _phone_wait_for_element_sync(
    device_serial: str | None,
    text: str,
    resource_id: str,
    timeout_s: float,
    platform: str,
    require_clickable: bool = False,
    require_enabled: bool = False,
    require_visible: bool = False,
) -> dict:
    """Sync body for phone_wait_for_element."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err

    def _node_ready(node) -> bool:
        # When a state is required, the node must explicitly satisfy it.
        if require_clickable and not getattr(node, "clickable", False):
            return False
        if require_enabled and not getattr(node, "enabled", False):
            return False
        if require_visible:
            # 检查 bounds 有效且尺寸 > 0（不判断遮挡）
            b = (
                node.bounds_tuple()
                if hasattr(node, "bounds_tuple") and callable(node.bounds_tuple)
                else None
            )
            if not b or (b[2] - b[0]) <= 0 or (b[3] - b[1]) <= 0:
                return False
        return True

    def _node_payload(node, node_text, node_desc, node_rid) -> dict:
        bounds = (
            node.bounds_tuple()
            if hasattr(node, "bounds_tuple") and callable(node.bounds_tuple)
            else None
        )
        center = (
            node.center() if hasattr(node, "center") and callable(node.center) else None
        )
        cx, cy = center if center else (0, 0)
        return {
            "text": node_text,
            "content_desc": node_desc,
            "resource_id": node_rid,
            "center": [cx, cy],
            "bounds": list(bounds) if bounds else None,
            "clickable": bool(getattr(node, "clickable", False)),
            "enabled": bool(getattr(node, "enabled", False)),
        }

    try:
        driver = get_driver(resolved, plat)
        deadline = time.monotonic() + timeout_s
        seen_not_ready = False
        while time.monotonic() < deadline:
            try:
                nodes = driver.ui.dump_ui_nodes()
            except Exception:
                time.sleep(0.8)
                continue
            for node in nodes:
                node_text = getattr(node, "text", "") or ""
                node_desc = getattr(node, "content_desc", "") or ""
                node_rid = getattr(node, "resource_id", "") or ""
                matched = (text and (text in node_text or text in node_desc)) or (
                    resource_id and resource_id in node_rid
                )
                if not matched:
                    continue
                if not _node_ready(node):
                    seen_not_ready = True
                    continue
                return {
                    "ok": True,
                    "found": True,
                    "element": _node_payload(node, node_text, node_desc, node_rid),
                    "device_serial": resolved,
                    "platform": plat,
                }
            time.sleep(0.8)
        return {
            "ok": True,
            "found": False,
            "present_but_not_ready": seen_not_ready,
            "device_serial": resolved,
            "platform": plat,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved}


@mcp.tool()
async def phone_wait_for_element(
    text: str = "",
    resource_id: str = "",
    timeout_s: float = 10.0,
    device_serial: str = "",
    platform: str = "auto",
    require_clickable: bool = False,
    require_enabled: bool = False,
    require_visible: bool = False,
) -> dict:
    """等待元素出现在页面上。
    Wait for an element to appear on the page.

    Parameters / 参数:
        text: 等待出现的文本 / Text to wait for
        resource_id: 等待出现的资源 ID / Resource ID to wait for
        timeout_s: 超时秒数，默认 10 / Timeout in seconds, default 10
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        platform: 平台类型 / Platform type
        require_clickable: 必须可点击才算找到 / Element must be clickable to count
        require_enabled: 必须 enabled 才算找到 / Element must be enabled to count
        require_visible: 必须有有效非零 bounds 才算找到 / Element must have valid non-zero bounds

    Returns / 返回值:
        dict: {"ok": True, "found": True, "element": {...}} 如果找到
        dict: {"ok": True, "found": False, "present_but_not_ready": bool} 如果超时
        dict: {"ok": False, "error": str} 如果出错

    Notes / 说明:
        - require_clickable/require_enabled 解决"元素已出现但尚不可点"的时序问题。
          超时时 present_but_not_ready=True 表示元素在但状态未就绪。
        - require_visible 检查 bounds 有效且尺寸 > 0；不判断遮挡。
    """
    return await asyncio.to_thread(
        _phone_wait_for_element_sync,
        device_serial or None,
        text,
        resource_id,
        timeout_s,
        platform,
        require_clickable,
        require_enabled,
        require_visible,
    )


def _phone_dismiss_popup_sync(
    device_serial: str | None,
    platform: str,
) -> dict:
    """Sync body for phone_dismiss_popup."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        ctx = _make_script_context(resolved, plat)
        guard = _sym("PopupGuard")(ctx)
        detail = guard.check_and_dismiss()
        return {
            "ok": True,
            "dismissed": detail is not None,
            "detail": detail or {},
            "device_serial": resolved,
            "platform": plat,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved}


@mcp.tool()
async def phone_dismiss_popup(
    device_serial: str = "",
    platform: str = "auto",
) -> dict:
    """检测并关闭弹窗。
    Detect and dismiss popup dialogs.

    Parameters / 参数:
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "dismissed": True, "detail": {...}} 如果关闭了弹窗
        dict: {"ok": True, "dismissed": False} 如果无弹窗
        dict: {"ok": False, "error": str} 如果出错
    """
    return await asyncio.to_thread(
        _phone_dismiss_popup_sync,
        device_serial or None,
        platform,
    )


def _phone_smart_find_sync(
    device_serial: str | None,
    text: str,
    use_ocr: bool,
    exact: bool,
    try_dismiss_popup: bool,
    platform: str,
    use_vision: bool = False,
) -> dict:
    """Sync body for phone_smart_find."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        ctx = _make_script_context(resolved, plat)
        elem = _sym("find_text")(
            ctx,
            text,
            use_ocr=use_ocr,
            exact=exact,
            retry_attempts=1,
            use_vision=use_vision,
        )
        # 首次未找到且启用弹窗重试时，尝试关闭弹窗再查找 / Retry after dismiss if not found
        if elem is None and try_dismiss_popup:
            _sym("PopupGuard")(ctx).check_and_dismiss()
            elem = _sym("find_text")(
                ctx,
                text,
                use_ocr=use_ocr,
                exact=exact,
                retry_attempts=1,
                use_vision=use_vision,
            )
        if elem:
            center = (
                elem.center()
                if hasattr(elem, "center") and callable(elem.center)
                else None
            )
            bounds = (
                elem.bounds()
                if hasattr(elem, "bounds") and callable(elem.bounds)
                else None
            )
            display_text = getattr(elem, "display_text", None) or getattr(
                elem, "text", str(elem)
            )
            return {
                "ok": True,
                "center": list(center) if center else None,
                "bounds": list(bounds) if bounds else None,
                "text": display_text,
                "device_serial": resolved,
                "platform": plat,
            }
        return {"ok": False, "error": "not_found", "device_serial": resolved, "platform": plat}
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved, "platform": plat}


@mcp.tool()
async def phone_smart_find(
    text: str,
    device_serial: str = "",
    use_ocr: bool = False,
    exact: bool = False,
    try_dismiss_popup: bool = True,
    platform: str = "auto",
    use_vision: bool = False,
) -> dict:
    """智能查找：UIA + OCR + 弹窗重试 + 可选视觉定位兜底。
    Smart find: UIA, OCR, popup retry, and optional vision grounding fallback.

    Parameters / 参数:
        text: 要查找的文本 / Text to search for
        device_serial: 设备序列号 / Device serial
        use_ocr: 是否使用 OCR / Use OCR recognition
        exact: 精确匹配 / Exact match
        try_dismiss_popup: 首次未找到时尝试关闭弹窗再查找 / Dismiss popup and retry if not found
        platform: 平台类型 / Platform type
        use_vision: 是否在 UIA/OCR 失败后启用多模态视觉定位兜底 / Enable multimodal vision grounding fallback

    Returns / 返回值:
        dict: {"ok": True, "center": [x,y], "bounds": [...], "text": str}
        或 {"ok": False, "error": "not_found"}
    """
    return await asyncio.to_thread(
        _phone_smart_find_sync,
        device_serial or None,
        text,
        use_ocr,
        exact,
        try_dismiss_popup,
        platform,
        use_vision,
    )


def _phone_vision_find_sync(
    device_serial: str | None,
    prompt: str,
    platform: str,
    roi: str = "auto",
    tap: bool = False,
    action: str = "",
    use_cache: bool = True,
) -> dict:
    """Sync body for phone_vision_find."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        from phone_pilot.extensions.vision.grounding import VisionGroundingClient

        client = VisionGroundingClient()
        if not client.is_available():
            return {
                "ok": False,
                "error": "vision_api_not_configured",
                "hint": "Set PHONE_PILOT_VISION_API_KEY environment variable to enable multimodal vision grounding.",
                "device_serial": resolved,
                "platform": plat,
            }

        ctx = _make_script_context(resolved, plat)
        roi_arg = roi.strip() if isinstance(roi, str) else roi
        if roi_arg:
            elem = _sym("find_vision")(ctx, prompt, roi=roi_arg, use_cache=use_cache, client=client)
        else:
            elem = _sym("find_vision")(ctx, prompt, use_cache=use_cache, client=client)
        if elem:
            center = (
                elem.center()
                if hasattr(elem, "center") and callable(elem.center)
                else None
            )
            bounds = (
                elem.bounds()
                if hasattr(elem, "bounds") and callable(elem.bounds)
                else None
            )
            display_text = getattr(elem, "display_text", None) or getattr(
                elem, "text", str(elem)
            )
            meta = getattr(elem, "meta", None) or {}
            res: dict = {
                "ok": True,
                "center": list(center) if center else None,
                "bounds": list(bounds) if bounds else None,
                "text": display_text,
                "device_serial": resolved,
                "platform": plat,
            }
            if isinstance(meta, dict):
                if meta.get("roi") is not None:
                    res["roi"] = meta["roi"]
                if meta.get("ime") is not None:
                    res["ime"] = meta["ime"]
                if "cache_hit" in meta:
                    res["cache_hit"] = bool(meta["cache_hit"])
                if meta.get("solidified_locator") is not None:
                    res["solidified_locator"] = meta["solidified_locator"]
            eff_action = (action or "").strip().lower()
            if not eff_action and tap:
                eff_action = "tap"
            if eff_action and center:
                from phone_pilot.core.guard.safety_floor import check_point_tap_safety

                safety_block = check_point_tap_safety(
                    plat=plat,
                    serial=resolved or "",
                    x=int(center[0]),
                    y=int(center[1]),
                    tool_name="phone_vision_find",
                    driver=getattr(ctx, "driver", None),
                    explicit_label=str(res.get("text") or prompt or ""),
                )
                if safety_block is not None:
                    return safety_block
                act_res = _sym("perform_element_action")(ctx, center, action=eff_action, bounds=bounds)
                res["action_result"] = act_res
                if eff_action == "tap":
                    res["tapped"] = bool(act_res.get("ok"))
            return res
        return {
            "ok": False,
            "error": "not_found",
            "device_serial": resolved,
            "platform": plat,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved, "platform": plat}


@mcp.tool()
async def phone_vision_find(
    prompt: str,
    device_serial: str = "",
    platform: str = "auto",
    roi: str = "auto",
    tap: bool = False,
    action: str = "",
    use_cache: bool = True,
) -> dict:
    """多模态视觉定位查找：通过自然语言语义定位界面元素（支持多窗口 ROI 裁剪、持久化视觉锚点缓存与中/英/日多语种）。
    Multimodal vision grounding with multi-window ROI crop, persistent anchor cache, and universal actions.

    Parameters / 参数:
        prompt: 目标视觉语义描述（支持中/英/日）/ Target visual semantic description
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type
        roi: 感兴趣区域："auto"（默认）、"top"（顶层窗口）、"ime"、"dialog"、"overlay"、"full"、或 "x1,y1,x2,y2"
        tap: 定位成功后是否直接点击（等价于 action="tap"）/ Tap immediately when located
        action: 可选定位后动作："tap" | "long_press" | "flick_up" | "flick_down" | "flick_left" | "flick_right"
        use_cache: 是否启用持久化视觉锚点缓存（含像素校验），默认 True / Enable visual anchor cache

    Returns / 返回值:
        dict: {"ok": True, "center": [x,y], "bounds": [x1,y1,x2,y2], "text": str, "roi": [...], "cache_hit": bool}
        或 {"ok": False, "error": "vision_api_not_configured" | "not_found"}
    """
    return await asyncio.to_thread(
        _phone_vision_find_sync,
        device_serial or None,
        prompt,
        platform,
        roi,
        tap,
        action,
        use_cache,
    )


def _phone_vision_scan_sync(
    device_serial: str | None,
    platform: str,
    roi: str = "auto",
    max_elements: int = 30,
) -> dict:
    """Sync body for phone_vision_scan."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        from phone_pilot.extensions.vision.grounding import VisionGroundingClient

        client = VisionGroundingClient()
        if not client.is_available():
            return {
                "ok": False,
                "error": "vision_api_not_configured",
                "hint": "Set PHONE_PILOT_VISION_API_KEY environment variable to enable visual scanning.",
                "elements": [],
                "device_serial": resolved,
                "platform": plat,
            }
        ctx = _make_script_context(resolved, plat)
        res = _sym("vision_scan")(
            ctx,
            roi=roi.strip() if isinstance(roi, str) else roi,
            max_elements=max_elements,
            client=client,
        )
        res["device_serial"] = resolved
        res["platform"] = plat
        return res
    except Exception as e:
        return {"ok": False, "error": str(e), "elements": [], "device_serial": resolved, "platform": plat}


@mcp.tool()
async def phone_vision_scan(
    device_serial: str = "",
    platform: str = "auto",
    roi: str = "auto",
    max_elements: int = 30,
) -> dict:
    """一次 VLM 调用批量扫描整页或指定窗口 ROI 内的所有可交互元素并编号返回。
    Enumerate all interactive elements inside the full screen or a target window ROI in a single VLM call.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type
        roi: 扫描区域："auto" | "top" | "ime" | "dialog" | "overlay" | "full" | "x1,y1,x2,y2"
        max_elements: 最大返回元素数量，默认 30

    Returns / 返回值:
        dict: {"ok": True, "elements": [{"index": 0, "label": ..., "type": ..., "center": [x,y], "bounds": [...]}], "element_count": int, "roi": [...]}
    """
    return await asyncio.to_thread(
        _phone_vision_scan_sync,
        device_serial or None,
        platform,
        roi,
        max_elements,
    )


def _phone_ime_find_sync(
    device_serial: str | None,
    prompt: str,
    platform: str,
    tap: bool = False,
    action: str = "",
    fallback_bottom_ratio: float = 0.45,
    use_cache: bool = True,
) -> dict:
    """Sync body for phone_ime_find."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        from phone_pilot.extensions.vision.grounding import VisionGroundingClient

        client = VisionGroundingClient()
        if not client.is_available():
            return {
                "ok": False,
                "error": "vision_api_not_configured",
                "hint": "Set PHONE_PILOT_VISION_API_KEY environment variable to enable IME ROI visual grounding.",
                "device_serial": resolved,
                "platform": plat,
            }

        ctx = _make_script_context(resolved, plat)
        elem = _sym("find_ime_element")(
            ctx,
            prompt,
            client=client,
            fallback_bottom_ratio=fallback_bottom_ratio,
            use_cache=use_cache,
        )
        if elem:
            center = (
                elem.center()
                if hasattr(elem, "center") and callable(elem.center)
                else None
            )
            bounds = (
                elem.bounds()
                if hasattr(elem, "bounds") and callable(elem.bounds)
                else None
            )
            display_text = getattr(elem, "display_text", None) or getattr(
                elem, "text", str(elem)
            )
            meta = getattr(elem, "meta", None) or {}
            ime_state = meta.get("ime") if isinstance(meta, dict) and meta.get("ime") is not None else _sym("get_ime_state")(ctx)
            res: dict = {
                "ok": True,
                "center": list(center) if center else None,
                "bounds": list(bounds) if bounds else None,
                "text": display_text,
                "ime": ime_state,
                "roi": meta.get("roi") if isinstance(meta, dict) else None,
                "device_serial": resolved,
                "platform": plat,
            }
            if isinstance(meta, dict) and "cache_hit" in meta:
                res["cache_hit"] = bool(meta["cache_hit"])
            eff_action = (action or "").strip().lower()
            if not eff_action and tap:
                eff_action = "tap"
            if eff_action and center:
                from phone_pilot.core.guard.safety_floor import check_point_tap_safety

                safety_block = check_point_tap_safety(
                    plat=plat,
                    serial=resolved or "",
                    x=int(center[0]),
                    y=int(center[1]),
                    tool_name="phone_ime_find",
                    driver=getattr(ctx, "driver", None),
                    explicit_label=str(res.get("text") or prompt or ""),
                )
                if safety_block is not None:
                    return safety_block
                act_res = _sym("perform_element_action")(ctx, center, action=eff_action, bounds=bounds)
                res["action_result"] = act_res
                if eff_action == "tap":
                    res["tapped"] = bool(act_res.get("ok"))
            return res
        ime_state = _sym("get_ime_state")(ctx)
        return {
            "ok": False,
            "error": "not_found",
            "ime": ime_state,
            "device_serial": resolved,
            "platform": plat,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved, "platform": plat}


@mcp.tool()
async def phone_ime_find(
    prompt: str,
    device_serial: str = "",
    platform: str = "auto",
    tap: bool = False,
    action: str = "",
    fallback_bottom_ratio: float = 0.45,
    use_cache: bool = True,
) -> dict:
    """第三方输入法/软键盘元素定位（默认：IME 感知 + ROI 裁剪 + 锚点缓存 + VLM 视觉定位，支持中/英/日及 Flick 滑动）。
    Locate elements inside third-party or system soft keyboards (keys, Japanese 12-key flick,
    toolbar icons, emoji/sticker tabs, candidate bar, embedded banners).

    Parameters / 参数:
        prompt: 目标键盘元素描述（如'键盘上的发送键'、'假名 あ 键'、'表情图标'）
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 ("android" | "ios" | "auto")
        tap: 定位成功后是否直接点击，默认 False / Tap immediately when located
        action: 可选定位后动作："tap" | "long_press" | "flick_up" | "flick_down" | "flick_left" | "flick_right"
        fallback_bottom_ratio: 未检测到精确键盘边界时的屏幕底部兜底比例，默认 0.45
        use_cache: 是否启用视觉锚点缓存，默认 True

    Returns / 返回值:
        dict: {"ok": True, "center": [x,y], "bounds": [x1,y1,x2,y2], "text": str, "ime": {...}, "roi": [...]}
        或 {"ok": False, "error": "vision_api_not_configured" | "not_found"}
    """
    return await asyncio.to_thread(
        _phone_ime_find_sync,
        device_serial or None,
        prompt,
        platform,
        tap,
        action,
        fallback_bottom_ratio,
        use_cache,
    )


def _phone_launch_from_home_sync(
    device_serial: str | None,
    query: str,
    platform: str,
) -> dict:
    """Sync body for phone_launch_from_home."""
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    try:
        ctx = _make_script_context(resolved, plat)
        return _sym("launch_from_home")(ctx, query)
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved}


@mcp.tool()
async def phone_launch_from_home(
    query: str,
    device_serial: str = "",
    platform: str = "auto",
) -> dict:
    """从桌面搜索并启动应用。
    Search and launch app from home screen.

    Parameters / 参数:
        query: 应用名称关键词 / App name keyword to search
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, ...} 或 {"ok": False, "error": str}
    """
    return await asyncio.to_thread(
        _phone_launch_from_home_sync,
        device_serial or None,
        query,
        platform,
    )


def _phone_install_app_sync(
    device_serial: str | None,
    platform: str,
    apk_path: str,
) -> dict:
    """Sync body for phone_install_app (Android .apk / iOS .app/.ipa)."""
    pkg = Path(apk_path).expanduser().resolve()
    if not pkg.exists():
        return {"ok": False, "error": f"package not found: {apk_path}"}
    resolved, plat, err = _resolve_device_serial(
        device_serial if device_serial and str(device_serial).strip() else None,
        platform,
    )
    if err:
        return err
    if plat == "ios":
        if pkg.suffix.lower() not in (".app", ".ipa"):
            return {
                "ok": False,
                "error": f"invalid iOS bundle: {pkg.suffix} (expected .app/.ipa)",
                "platform": plat,
            }
        from phone_pilot.ios.system import install_app as ios_install

        result = ios_install(resolved, str(pkg))
        result.setdefault("apk_path", str(pkg))
        result["device_serial"] = resolved
        result["platform"] = plat
        return result
    if plat != "android":
        return {
            "ok": False,
            "error": "install_app supports Android (.apk) and iOS (.app/.ipa)",
            "platform": plat,
        }
    if pkg.suffix.lower() not in (".apk", ".xapk", ".apks"):
        return {
            "ok": False,
            "error": f"invalid file type: {pkg.suffix} (expected .apk/.xapk/.apks)",
        }
    try:
        from phone_pilot.android.touch.agent import install_apk

        install_apk(resolved, pkg)
        return {"ok": True, "apk_path": str(pkg), "device_serial": resolved}
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": resolved}


@mcp.tool()
async def phone_install_app(
    apk_path: str,
    device_serial: str = "",
    platform: str = "auto",
) -> dict:
    """安装 APK 到设备。
    Install APK on device.

    Parameters / 参数:
        apk_path: APK 文件本地路径 / Local APK file path
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "apk_path": str} 或 {"ok": False, "error": str}
    """
    return await asyncio.to_thread(
        _phone_install_app_sync,
        device_serial or None,
        platform,
        apk_path,
    )


@mcp.tool()
async def phone_uninstall_app(
    package: str,
    device_serial: str = "",
    keep_data: bool = False,
    platform: str = "auto",
) -> dict:
    """卸载应用。
    Uninstall an application.

    Parameters / 参数:
        package: 应用包名 / Package name
        device_serial: 设备序列号 / Device serial
        keep_data: 是否保留数据 / Keep app data
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "package": str} 或 {"ok": False, "error": str}
    """
    if not package or not package.strip():
        return {"ok": False, "error": "package is required"}
    return await asyncio.to_thread(
        _with_device,
        lambda s, p: (lambda r: {**r, "package": package})(
            get_driver(s, p).app.uninstall(package, keep_data=keep_data)
        ),
        device_serial or None,
        platform,
    )


@mcp.tool()
async def phone_memory_snapshot(
    package: str,
    device_serial: str = "",
    platform: str = "auto",
) -> dict:
    """获取应用内存快照。
    Capture application memory snapshot.

    Parameters / 参数:
        package: 应用包名 / Package name
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "summary": {...}, ...} 或 {"ok": False, "error": str}
    支持 Android 与 HarmonyOS / Supports Android and HarmonyOS.
    """

    def _do(s: str, p: str) -> dict:
        if p not in ("android", "harmony"):
            return {
                "ok": False,
                "error": "memory_snapshot only supports Android and HarmonyOS",
                "platform": p,
            }
        from phone_pilot.memory_analyze.meminfo import capture_meminfo

        return capture_meminfo(s, package, platform=p)

    return await asyncio.to_thread(_with_device, _do, device_serial or None, platform)


@mcp.tool()
async def phone_memory_check_leak(
    package: str,
    device_serial: str = "",
    gc_wait_s: float = 5.0,
    save_hprof: bool = False,
    platform: str = "auto",
) -> dict:
    """Activity 泄漏检测。
    Check for Activity memory leaks.

    Parameters / 参数:
        package: 应用包名 / Package name
        device_serial: 设备序列号 / Device serial
        gc_wait_s: GC 后等待时间秒 / Wait after GC in seconds
        save_hprof: 泄漏确认后是否 dump hprof / Dump hprof if leak confirmed
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "leaked": bool, "detail": {...}} 或 {"ok": False, "error": str}
    """

    def _do(s: str, p: str) -> dict:
        if p != "android":
            return {
                "ok": False,
                "error": "memory_check_leak only supports Android",
                "platform": p,
            }
        from phone_pilot.memory_analyze.meminfo import check_activity_leak

        hprof_dir = str(Path("./.recordings").expanduser().resolve() / "meminfo")
        return check_activity_leak(
            s,
            package,
            gc_wait_s=gc_wait_s,
            save_hprof=save_hprof,
            hprof_out_dir=hprof_dir,
        )

    return await asyncio.to_thread(_with_device, _do, device_serial or None, platform)


@mcp.tool()
async def phone_pull_file(
    remote_path: str,
    local_path: str = "",
    device_serial: str = "",
    out_dir: str = "./.recordings",
    platform: str = "auto",
) -> dict:
    """从设备拉取文件到本地。
    Pull a file from device to local.

    Parameters / 参数:
        remote_path: 设备上文件路径 / Remote file path on device
        local_path: 本地保存路径，空则自动生成 / Local save path, auto-generate if empty
        device_serial: 设备序列号 / Device serial
        out_dir: 输出根目录 / Output root directory
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "local_path": str, "remote_path": str} 或 {"ok": False, "error": str}
    """

    def _do(s: str, p: str) -> dict:
        if local_path:
            local = Path(local_path).expanduser().resolve()
        else:
            local = (
                Path(out_dir).expanduser().resolve() / "pulled" / Path(remote_path).name
            )
        local.parent.mkdir(parents=True, exist_ok=True)
        result = get_driver(s, p).pull_file(remote_path, str(local))
        if not result.get("ok"):
            return {
                "ok": False,
                "error": result.get("stderr") or result.get("error", "pull_failed"),
            }
        return {
            "ok": True,
            "local_path": str(local),
            "remote_path": remote_path,
        }

    return await asyncio.to_thread(_with_device, _do, device_serial or None, platform)


@mcp.tool()
async def phone_push_file(
    local_path: str,
    remote_path: str,
    device_serial: str = "",
    platform: str = "auto",
) -> dict:
    """推送本地文件到设备。
    Push a local file to device.

    Parameters / 参数:
        local_path: 本地文件路径 / Local file path
        remote_path: 设备目标路径 / Remote destination path on device
        device_serial: 设备序列号 / Device serial
        platform: 平台类型 / Platform type

    Returns / 返回值:
        dict: {"ok": True, "local_path": str, "remote_path": str} 或 {"ok": False, "error": str}
    """

    def _do(s: str, p: str) -> dict:
        lp = Path(local_path).expanduser().resolve()
        if not lp.exists():
            return {"ok": False, "error": f"local file not found: {local_path}"}
        result = get_driver(s, p).push_file(str(lp), remote_path)
        result["local_path"] = str(lp)
        result["remote_path"] = remote_path
        return result

    return await asyncio.to_thread(_with_device, _do, device_serial or None, platform)
