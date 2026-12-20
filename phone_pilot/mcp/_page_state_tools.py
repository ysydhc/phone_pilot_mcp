"""Page State Tools (LLM-Optimized).

MCP tools and helpers for querying page state and tapping elements by index.
Extracted from server.py for modularity.
"""

from __future__ import annotations

import asyncio
import base64
import io
import time
from typing import Any, Optional

from phone_pilot.core import ui_snapshot_cache
from phone_pilot.mcp.server import mcp
from phone_pilot.mcp._helpers import get_driver, _resolve_device_serial


PAGE_ELEMENTS_CACHE_TTL_S: float = 30.0
PAGE_ELEMENTS_REVERIFY_AFTER_S: float = 1.5
_SCREEN_SIZE_TTL_S: float = 300.0
_SCREEN_SIZE_CACHE: dict[tuple[str, str], tuple[int, int, float]] = {}
_TABLE_SEQ_COUNTER: int = 0


def _next_table_id() -> str:
    global _TABLE_SEQ_COUNTER
    _TABLE_SEQ_COUNTER += 1
    return f"tbl_{_TABLE_SEQ_COUNTER}"


def _cache_page_elements(
    plat: str,
    serial: str,
    include_invisible: bool,
    elements: list[dict],
    scrollable: list[dict],
    texts: list[str],
    *,
    table_id: str = "",
) -> str:
    """Cache collected page elements with a 30s TTL and monotonic table metadata."""
    tid = table_id or _next_table_id()
    if not serial:
        return tid
    ui_snapshot_cache.put_snapshot(
        (plat, serial, "page_elements", bool(include_invisible)),
        (elements, scrollable, texts),
        ttl_s=PAGE_ELEMENTS_CACHE_TTL_S,
    )
    ui_snapshot_cache.put_snapshot(
        (plat, serial, "page_elements_meta", bool(include_invisible)),
        {"table_id": tid, "captured_mono": time.monotonic()},
        ttl_s=PAGE_ELEMENTS_CACHE_TTL_S,
    )
    return tid


def _get_cached_page_elements_meta(
    plat: str,
    serial: str,
    include_invisible: bool,
) -> Optional[dict[str, Any]]:
    if not serial:
        return None
    meta = ui_snapshot_cache.get_snapshot(
        (plat, serial, "page_elements_meta", bool(include_invisible))
    )
    return meta if isinstance(meta, dict) else None


def _detect_element_drift(expected: dict[str, Any], live_elements: list[dict[str, Any]], index: int) -> Optional[dict[str, Any]]:
    """Verify cached ``expected`` element still matches a live element without dangerous drift.

    Returns the matched live element dict when valid, or ``None`` when stale/drifted
    (inspired by Freefall ``Executor.swift:executeElement`` ``stale_target`` guard).
    """
    exp_type = str(expected.get("type") or "")
    exp_label = str(expected.get("label") or "").strip()
    exp_rid = str(expected.get("resource_id") or "").strip()
    exp_center = expected.get("center") or [0, 0]
    exp_bounds = expected.get("bounds")
    tol_px = 48.0
    if isinstance(exp_bounds, (list, tuple)) and len(exp_bounds) == 4:
        tol_px = max(48.0, abs(float(exp_bounds[2]) - float(exp_bounds[0])) * 0.5)

    def _matches(cand: dict[str, Any]) -> bool:
        if str(cand.get("type") or "") != exp_type:
            return False
        if exp_rid and str(cand.get("resource_id") or "").strip() != exp_rid:
            return False
        if exp_label and str(cand.get("label") or "").strip() != exp_label:
            return False
        c_pt = cand.get("center") or [0, 0]
        if abs(float(c_pt[0]) - float(exp_center[0])) > tol_px or abs(float(c_pt[1]) - float(exp_center[1])) > tol_px:
            return False
        return True

    if 0 <= index < len(live_elements) and _matches(live_elements[index]):
        return live_elements[index]
    for cand in live_elements:
        if _matches(cand):
            return cand
    return None


def _get_cached_page_elements(
    plat: str,
    serial: str,
    include_invisible: bool,
) -> Optional[tuple[list[dict], list[dict], list[str]]]:
    """Retrieve cached (elements, scrollable, texts) if still valid."""
    if not serial:
        return None
    return ui_snapshot_cache.get_snapshot(
        (plat, serial, "page_elements", bool(include_invisible))
    )


def _encode_screenshot_b64(
    img_bytes: bytes,
    compress: bool = True,
    max_side: int = 1080,
    quality: int = 75,
) -> str:
    """Encode screenshot bytes to base64, optionally downscaling and compressing as JPEG."""
    if not compress:
        return base64.b64encode(img_bytes).decode("ascii")
    try:
        from PIL import Image

        with Image.open(io.BytesIO(img_bytes)) as img:
            orig_w, orig_h = img.size
            max_dim = max(orig_w, orig_h)
            need_resize = max_dim > max_side and max_dim > 0
            if need_resize:
                scale = max_side / float(max_dim)
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                if hasattr(img, "draft"):
                    try:
                        img.draft("RGB", (new_w, new_h))
                    except Exception:
                        pass
                resample = getattr(
                    getattr(Image, "Resampling", Image), "BILINEAR", Image.BILINEAR
                )
                work_img = (
                    img.resize((new_w, new_h), resample)
                    if img.size != (new_w, new_h)
                    else img
                )
            else:
                if hasattr(img, "draft") and img.mode != "RGB":
                    try:
                        img.draft("RGB", (orig_w, orig_h))
                    except Exception:
                        pass
                work_img = img

            rgb_img = work_img if work_img.mode == "RGB" else work_img.convert("RGB")
            out = io.BytesIO()
            rgb_img.save(out, format="JPEG", quality=quality)
            return base64.b64encode(out.getbuffer()).decode("ascii")
    except Exception:
        return base64.b64encode(img_bytes).decode("ascii")


def _build_post_action_page_state(
    driver: Any,
    plat: str,
    serial: str,
    include_invisible: bool = False,
) -> dict:
    """Collect post-action page state and refresh the 30s page_elements snapshot."""
    activity = None
    try:
        if hasattr(driver, "ui") and hasattr(driver.ui, "get_current_activity"):
            act = driver.ui.get_current_activity()
            if isinstance(act, dict) or act is None or not hasattr(driver, "screen"):
                activity = act
            else:
                scr_act = driver.screen.get_current_activity()
                activity = scr_act if isinstance(scr_act, dict) else act
        elif hasattr(driver, "screen") and hasattr(driver.screen, "get_current_activity"):
            activity = driver.screen.get_current_activity()
    except Exception:
        try:
            activity = driver.screen.get_current_activity()
        except Exception:
            activity = None

    elements, scrollable, all_texts = _collect_page_elements(
        driver, include_invisible=include_invisible
    )
    tid = _cache_page_elements(
        plat, serial, include_invisible, elements, scrollable, all_texts
    )
    return {
        "table_id": tid,
        "activity": activity,
        "elements": elements,
        "element_count": len(elements),
        "elements_count": len(elements),
        "scrollable_areas": scrollable,
        "all_texts": all_texts,
    }


# =============================================================================
# Page State Tool (LLM-Optimized)
# =============================================================================


_SKIP_CONTAINER_CLASSES: tuple[str, ...] = (
    "framelayout",
    "linearlayout",
    "relativelayout",
    "constraintlayout",
    "coordinatorlayout",
    "viewgroup",
)
_DIALOG_KEYWORDS: tuple[str, ...] = ("dialog", "alert", "sheet", "popup", "modal")


def _classify_element_lower(cn: str) -> str:
    """Classify an already-lowercased UI class name."""
    if not cn:
        return "view"
    if "edittext" in cn or "textfield" in cn:
        return "input"
    if "checkbox" in cn or "switch" in cn or "togglebutton" in cn:
        return "toggle"
    if "button" in cn or "imagebutton" in cn:
        return "button"
    if "radiobutton" in cn:
        return "radio"
    if "imageview" in cn:
        return "image"
    if "textview" in cn:
        return "text"
    if "recyclerview" in cn or "listview" in cn or "gridview" in cn:
        return "list"
    if "scrollview" in cn or "horizontalscrollview" in cn:
        return "scroll_container"
    if "viewpager" in cn:
        return "pager"
    if "webview" in cn:
        return "webview"
    if "tabwidget" in cn or "tablayout" in cn:
        return "tab"
    if "progressbar" in cn or "seekbar" in cn:
        return "progress"
    if "spinner" in cn:
        return "dropdown"
    return "view"


def _classify_element(class_name: str | None) -> str:
    """Classify a UI element into a human-readable type for LLM consumption."""
    return _classify_element_lower((class_name or "").lower())


def _build_element_label(node) -> str:
    """Build a concise display label for a UI node."""
    parts = []
    if node.text:
        parts.append(node.text)
    if node.content_desc and node.content_desc != node.text:
        parts.append(f"[{node.content_desc}]")
    if node.hint and node.hint != node.text:
        parts.append(f"(hint: {node.hint})")
    return " ".join(parts) if parts else ""


def _collect_page_elements(
    driver,
    *,
    include_invisible: bool = False,
) -> tuple[list[dict], list[dict], list[str]]:
    """从 UI 层级中收集交互元素、可滚动区域和全部可见文本。
    Collect interactive elements, scrollable areas and all visible texts from UI hierarchy.

    提取自 phone_get_page_state 的核心逻辑，供多个 MCP 工具复用
    （phone_get_page_state、phone_tap_element 等）。
    Core logic extracted from phone_get_page_state for reuse across MCP tools.

    Args:
        driver: DeviceDriver 实例 / DeviceDriver instance
        include_invisible: 包含不可见元素 / Include invisible elements

    Returns:
        (elements, scrollable_areas, all_texts)
        - elements: 已按视觉位置排序并重新编号的元素列表
        - scrollable_areas: 可滚动区域
        - all_texts: 页面全部可见文本
    """
    # Dump UI hierarchy
    nodes = driver.ui.dump_ui_nodes()

    # Collect all visible texts
    from phone_pilot.core.ui_node import collect_ui_texts

    all_texts = collect_ui_texts(nodes)

    # Build interactive elements list (with exact duplicate pruning for iOS/WDA wrapper trees)
    elements: list[dict] = []
    scrollable_areas: list[dict] = []
    seen_elem_keys: set[tuple] = set()

    for node in nodes:
        raw_cn = node.class_name or ""
        cn_low = raw_cn.lower()
        bounds: Optional[tuple[int, int, int, int]] = None
        bounds_resolved = False

        # Detect scrollable areas
        if node.scrollable:
            bounds = node.bounds_tuple()
            bounds_resolved = True
            if bounds:
                x1, y1, x2, y2 = bounds
                w_b = max(1, x2 - x1)
                h_b = max(1, y2 - y1)
                direction = "horizontal" if w_b > h_b * 1.2 else "vertical"
                scrollable_areas.append(
                    {
                        "bounds": [x1, y1, x2, y2],
                        "direction": direction,
                        "class": raw_cn,
                    }
                )

        # Filter elements: keep those with text/desc, or interactive
        has_text = bool(node.text or node.content_desc or node.hint)
        is_interactive = bool(
            node.clickable
            or node.long_clickable
            or node.checkable
            or node.focusable
            or node.scrollable
        )
        is_input = "edittext" in cn_low

        if (
            not include_invisible
            and not has_text
            and not is_interactive
            and not is_input
        ):
            continue

        # Skip pure container nodes with no useful info
        if not has_text and not is_interactive and not is_input:
            if any(skip in cn_low for skip in _SKIP_CONTAINER_CLASSES):
                continue

        if not bounds_resolved:
            bounds = node.bounds_tuple()
        cx_pre = getattr(node, "_center_x", 0)
        cy_pre = getattr(node, "_center_y", 0)
        if type(cx_pre) is int and type(cy_pre) is int and cx_pre and cy_pre:
            center: Optional[tuple[int, int]] = (cx_pre, cy_pre)
        elif type(cx_pre) is int and type(cy_pre) is int and bounds:
            center = ((bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2)
        else:
            center = node.center()
        if not center:
            continue  # Skip nodes without position

        # Simplify resource_id (remove package prefix)
        rid = node.resource_id or ""
        if ":id/" in rid:
            rid = rid.split(":id/", 1)[1]

        label = _build_element_label(node)
        elem_type = _classify_element_lower(cn_low)
        bounds_key = (
            bounds
            if isinstance(bounds, tuple) or bounds is None
            else tuple(bounds)
        )
        clickable_bool = bool(node.clickable)
        scrollable_bool = bool(node.scrollable)
        dedup_key = (
            elem_type,
            label,
            bounds_key,
            clickable_bool,
            scrollable_bool,
            rid,
        )
        if dedup_key in seen_elem_keys:
            continue
        seen_elem_keys.add(dedup_key)

        elem_dict: dict[str, Any] = {
            "index": len(elements),
            "type": elem_type,
            "label": label,
            "center": [center[0], center[1]],
            "bounds": list(bounds) if bounds else None,
            "clickable": clickable_bool,
            "scrollable": scrollable_bool,
            "resource_id": rid,
        }
        rid_low = rid.lower() if rid else ""
        if any(k in cn_low or (rid_low and k in rid_low) for k in _DIALOG_KEYWORDS):
            elem_dict["layer"] = "dialog"
        elements.append(elem_dict)

    # Sort elements by visual position (top-to-bottom, left-to-right)
    elements.sort(key=lambda e: (e["center"][1], e["center"][0]))
    # Re-index after sorting
    for i, elem in enumerate(elements):
        elem["index"] = i

    return elements, scrollable_areas, all_texts


@mcp.tool()
async def phone_get_page_state(
    device_serial: str = "",
    platform: str = "auto",
    include_invisible: bool = False,
    include_screenshot: bool = False,
    annotate_elements: bool = False,
    focus: str = "",
    compress_screenshot: bool = True,
) -> dict:
    """获取当前页面完整状态快照（LLM 最优交互工具）。
    Get complete page state snapshot in one call — optimized for LLM decision-making.

    Parameters / 参数:
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        platform: "android" | "harmony" | "auto" / Platform type
        include_invisible: 是否包含不可见元素，默认 False / Include invisible elements
        include_screenshot: 是否返回 base64 截图，默认 False / Include base64 screenshot
        annotate_elements: 是否返回元素标注截图，默认 False / Include annotated screenshot with element boxes and indices
        focus: 可选聚焦关键词或正则，非空时对返回元素做语义投影压缩 / Optional focus query or regex for semantic projection
        compress_screenshot: 是否对返回截图做缩放与 JPEG 压缩，默认 True / Compress screenshot as JPEG, default True

    Returns / 返回值:
        dict: {
            "ok": True,
            "activity": {"package": str, "activity": str},
            "screen": {"width": int, "height": int},
            "elements": [
                {
                    "index": int,           # 元素编号（用于 phone_tap_element）
                    "type": str,            # 元素类型 (button/input/text/toggle/image/...)
                    "label": str,           # 显示文本/描述
                    "center": [x, y],       # 中心坐标
                    "bounds": [x1,y1,x2,y2],# 边界坐标
                    "clickable": bool,
                    "scrollable": bool,
                    "resource_id": str,     # 资源 ID（精简，去包名前缀）
                }
            ],
            "scrollable_areas": [           # 可滚动区域
                {"bounds": [x1,y1,x2,y2], "direction": "vertical"/"horizontal"}
            ],
            "element_count": int,           # 交互元素总数
            "all_texts": [str],             # 页面所有可见文本
            "screenshot_base64": str | None,          # 仅 include_screenshot=True 时返回
            "screenshot_annotated_base64": str | None # 仅 annotate_elements=True 时返回
        }

    Notes / 特殊逻辑:
        - 一次调用返回页面全部关键信息，避免 LLM 多次往返
        - elements 按视觉位置排序（从上到下、从左到右）
        - 使用 index 引用元素：如 "点击元素 3" → phone_tap_element(index=3)
        - resource_id 自动去除包名前缀（如 com.example:id/btn → btn）
        - 默认只返回可交互或有文本的元素，设置 include_invisible=True 返回全部
        - annotate_elements=True 时自动截图并在图上标注每个元素的编号和边框（自动隐含 screenshot）
    """
    # Resolve device
    resolved_serial, resolved_platform, err = _resolve_device_serial(
        device_serial or None, platform
    )
    if err:
        return err

    serial = resolved_serial or ""
    plat = resolved_platform or "android"

    try:
        driver = get_driver(serial, plat)

        # 1. Screen size (cached per device for 300s to avoid redundant RPC)
        def _get_screen_size_cached() -> tuple[int, int]:
            cache_key = (plat, serial)
            now_m = time.monotonic()
            cached = _SCREEN_SIZE_CACHE.get(cache_key)
            if cached is not None and (now_m - cached[2]) < _SCREEN_SIZE_TTL_S:
                return cached[0], cached[1]
            try:
                w, h = driver.screen.get_screen_size()
                if w > 0 and h > 0:
                    _SCREEN_SIZE_CACHE[cache_key] = (int(w), int(h), now_m)
                return int(w), int(h)
            except Exception:
                return 0, 0

        def _fetch_ime() -> dict:
            default_ime = {
                "visible": False,
                "package": "",
                "service": "",
                "bounds": None,
                "height": 0,
                "source": "unavailable",
            }
            try:
                ime_fn = getattr(getattr(driver, "ui", None), "get_ime_state", None)
                if callable(ime_fn):
                    raw_ime = ime_fn()
                    if isinstance(raw_ime, dict):
                        return {
                            "visible": bool(raw_ime.get("visible", False)),
                            "package": str(raw_ime.get("package") or ""),
                            "service": str(raw_ime.get("service") or ""),
                            "bounds": raw_ime.get("bounds"),
                            "height": int(raw_ime.get("height") or 0),
                            "source": str(raw_ime.get("source") or "unknown"),
                        }
            except Exception:
                pass
            return default_ime

        def _fetch_windows() -> list[dict]:
            try:
                win_fn = getattr(getattr(driver, "ui", None), "get_window_stack", None)
                if callable(win_fn):
                    raw_wins = win_fn()
                    if isinstance(raw_wins, list):
                        return raw_wins
            except Exception:
                pass
            return []

        # 2. Fetch activity, screen size, IME, window stack, and UI nodes concurrently
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="pp-page-state") as pool:
            f_act = pool.submit(driver.ui.get_current_activity)
            f_size = pool.submit(_get_screen_size_cached)
            f_ime = pool.submit(_fetch_ime)
            f_wins = pool.submit(_fetch_windows)
            f_elems = pool.submit(
                _collect_page_elements, driver, include_invisible=include_invisible
            )

            activity_info = f_act.result()
            width, height = f_size.result()
            ime_state = f_ime.result()
            window_stack = f_wins.result()
            elements, scrollable_areas, all_texts = f_elems.result()

        table_id = _cache_page_elements(
            plat, serial, include_invisible, elements, scrollable_areas, all_texts
        )

        # 4. Screenshot (raw and/or annotated)
        screenshot_b64 = None
        annotated_b64 = None
        need_screenshot = include_screenshot or annotate_elements

        png_bytes: bytes | None = None
        if need_screenshot:
            try:
                png_bytes = driver.screen.screenshot()
                if include_screenshot and png_bytes is not None:
                    screenshot_b64 = _encode_screenshot_b64(
                        png_bytes, compress=compress_screenshot
                    )
            except Exception:
                pass

        if annotate_elements and png_bytes:
            try:
                from phone_pilot.extensions.vision.annotate import (
                    annotate_elements_on_screenshot,
                )

                annotated_png = annotate_elements_on_screenshot(png_bytes, elements)
                annotated_b64 = _encode_screenshot_b64(
                    annotated_png, compress=compress_screenshot
                )
            except Exception:
                if screenshot_b64 is None:
                    try:
                        screenshot_b64 = _encode_screenshot_b64(
                            png_bytes, compress=compress_screenshot
                        )
                    except Exception:
                        pass

        result = {
            "ok": True,
            "table_id": table_id,
            "device_serial": serial,
            "platform": plat,
            "activity": activity_info,
            "screen": {"width": width, "height": height},
            "ime": ime_state,
            "windows": window_stack,
            "elements": elements,
            "element_count": len(elements),
            "scrollable_areas": scrollable_areas,
            "all_texts": all_texts,
            "screenshot_base64": screenshot_b64,
            "screenshot_annotated_base64": annotated_b64,
        }
        if focus and focus.strip():
            from phone_pilot.core.ui.projection import project_page_state

            projected = project_page_state(result, focus=focus, compact=True)
            projected["table_id"] = table_id
            projected["device_serial"] = serial
            projected["platform"] = plat
            projected["ime"] = ime_state
            projected["windows"] = window_stack
            projected["screenshot_base64"] = screenshot_b64
            projected["screenshot_annotated_base64"] = annotated_b64
            return projected
        return result

    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": serial}


@mcp.tool()
async def phone_tap_element(
    index: int,
    device_serial: str = "",
    platform: str = "auto",
    wait_ms: int = 500,
    include_invisible: bool = False,
    return_page_state: bool = False,
    expected_table_id: str = "",
    expected_label: str = "",
    verify_freshness_after_ms: int = 1500,
) -> dict:
    """通过元素编号点击页面元素（配合 phone_get_page_state 使用，内置 stale_target 防漂移重验）。
    Tap a page element by its index from phone_get_page_state with stale_target verification.

    Parameters / 参数:
        index: 元素编号（来自 phone_get_page_state 返回的 elements[].index）/ Element index
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        platform: "android" | "harmony" | "auto" / Platform type
        wait_ms: 点击后等待毫秒数，默认 500 / Wait after tap in ms, default 500
        include_invisible: 是否包含不可见元素，默认 False / Include invisible elements
        return_page_state: 点击后是否直接采集并返回新页面状态，默认 False / Return post-tap page state
        expected_table_id: 可选，预期元素快照 table_id，不匹配则返回 stale_target / Optional expected table_id
        expected_label: 可选，预期元素文案，漂移则返回 stale_target / Optional expected element label
        verify_freshness_after_ms: 缓存年龄超该毫秒数时自动重读校验防漂移（默认 1500ms；<=0 跳过）
    """
    resolved_serial, resolved_platform, err = _resolve_device_serial(
        device_serial or None, platform
    )
    if err:
        return err

    serial = resolved_serial or ""
    plat = resolved_platform or "android"

    try:
        driver = get_driver(serial, plat)

        cached = _get_cached_page_elements(plat, serial, include_invisible)
        cached_meta = _get_cached_page_elements_meta(plat, serial, include_invisible)
        if expected_table_id and cached_meta and cached_meta.get("table_id") != expected_table_id:
            ui_snapshot_cache.invalidate_device_ui(serial, platform=plat)
            return {
                "ok": False,
                "error": "stale_target",
                "reason": "table_id_mismatch",
                "expected_table_id": expected_table_id,
                "actual_table_id": cached_meta.get("table_id", ""),
                "index": index,
                "device_serial": serial,
                "platform": plat,
            }

        if cached is not None and 0 <= index < len(cached[0]):
            elements = cached[0]
            snapshot_hit = True
        else:
            if expected_table_id:
                return {
                    "ok": False,
                    "error": "stale_target",
                    "reason": "snapshot_expired_or_missing",
                    "expected_table_id": expected_table_id,
                    "index": index,
                    "device_serial": serial,
                    "platform": plat,
                }
            elements, _scrollable, _texts = _collect_page_elements(
                driver, include_invisible=include_invisible
            )
            snapshot_hit = False

        if index < 0 or index >= len(elements):
            return {
                "ok": False,
                "error": "index_out_of_range",
                "index": index,
                "element_count": len(elements),
                "note": f"有效范围 0-{len(elements) - 1}"
                if elements
                else "页面无可交互元素",
            }

        elem = elements[index]
        if expected_label and expected_label.strip() != str(elem.get("label") or "").strip():
            ui_snapshot_cache.invalidate_device_ui(serial, platform=plat)
            return {
                "ok": False,
                "error": "stale_target",
                "reason": "expected_label_mismatch",
                "expected_label": expected_label,
                "actual_label": elem.get("label", ""),
                "index": index,
                "device_serial": serial,
                "platform": plat,
            }

        # Re-verify aged snapshot (> verify_freshness_after_ms) before blind tap
        if (
            snapshot_hit
            and verify_freshness_after_ms > 0
            and cached_meta is not None
            and (time.monotonic() - float(cached_meta.get("captured_mono") or 0.0)) * 1000.0
            >= verify_freshness_after_ms
        ):
            live_elements, live_scroll, live_texts = _collect_page_elements(
                driver, include_invisible=include_invisible
            )
            verified_elem = _detect_element_drift(elem, live_elements, index)
            if verified_elem is None:
                _cache_page_elements(
                    plat, serial, include_invisible, live_elements, live_scroll, live_texts
                )
                return {
                    "ok": False,
                    "error": "stale_target",
                    "reason": "element_drifted_or_covered",
                    "index": index,
                    "stale_label": elem.get("label", ""),
                    "device_serial": serial,
                    "platform": plat,
                }
            elem = verified_elem

        # Enforce headless_scoped destructive floor on resolved element label before tapping
        from phone_pilot.core.guard.safety_floor import assess_element_floor, get_safety_policy

        pol = get_safety_policy()
        if pol.mode == "headless_scoped":
            dlg_ctx = "dialog" if elem.get("layer") == "dialog" else ""
            verdict = assess_element_floor(
                str(elem.get("label") or ""),
                elem_type=str(elem.get("type") or ""),
                dialog_text=dlg_ctx,
                blacklist=pol.destructive_terms,
            )
            if not verdict["allowed"]:
                return {
                    "ok": False,
                    "error": "SAFETY_BLOCKED",
                    "policy": "headless_scoped",
                    "tool": "phone_tap_element",
                    "tier": verdict["tier"],
                    "reason": verdict["reason"],
                    "label": elem.get("label", ""),
                }

        cx, cy = elem["center"]

        # Tap and immediately invalidate pre-tap UI snapshot
        tap_result = driver.input.tap(cx, cy)
        ui_snapshot_cache.invalidate_device_ui(serial, platform=plat)

        await asyncio.sleep(max(wait_ms, 0) / 1000.0)

        res: dict[str, Any] = {
            "ok": True,
            "device_serial": serial,
            "platform": plat,
            "index": index,
            "center": [cx, cy],
            "label": elem.get("label", ""),
            "type": elem.get("type", "view"),
            "snapshot_hit": snapshot_hit,
        }

        tap_ok = tap_result.get("ok", True) if isinstance(tap_result, dict) else True
        if return_page_state and tap_ok:
            post_state = _build_post_action_page_state(
                driver, plat, serial, include_invisible=include_invisible
            )
            res["page_state"] = post_state
            res["page_state_updated"] = True

        return res

    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": serial}
