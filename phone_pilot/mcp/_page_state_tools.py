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
    if expected.get("layer") != "dialog" and any(
        isinstance(e, dict) and e.get("layer") == "dialog" for e in live_elements
    ):
        return None

    exp_type = str(expected.get("type") or "")
    exp_label = str(expected.get("label") or "").strip()
    exp_rid = str(expected.get("resource_id") or "").strip()
    exp_center = expected.get("center") or [0, 0]
    exp_bounds = expected.get("bounds")
    exp_clickable = bool(expected.get("clickable"))
    tol_px = 48.0
    if isinstance(exp_bounds, (list, tuple)) and len(exp_bounds) == 4:
        tol_px = max(48.0, abs(float(exp_bounds[2]) - float(exp_bounds[0])) * 0.5)

    def _bounds_stationary(cand: dict[str, Any], max_edge_px: float = 12.0) -> bool:
        cb = cand.get("bounds")
        if not (
            isinstance(exp_bounds, (list, tuple))
            and len(exp_bounds) == 4
            and isinstance(cb, (list, tuple))
            and len(cb) == 4
        ):
            return False
        return max(abs(float(a) - float(b)) for a, b in zip(exp_bounds, cb)) <= max_edge_px

    def _matches(cand: dict[str, Any]) -> bool:
        cand_label = str(cand.get("label") or "").strip()
        cand_rid = str(cand.get("resource_id") or "").strip()
        if exp_rid and cand_rid and cand_rid != exp_rid:
            return False
        # Never allow a non-empty label to silently mutate into a DIFFERENT non-empty label
        # (e.g. "Skip Ad" -> "Install Now" at the same coordinates), EXCEPT when multi-line
        # Compose card descriptions keep the exact same first-line title at stationary bounds.
        if exp_label and cand_label and cand_label != exp_label:
            exp_head = exp_label.strip("[]").splitlines()[0].strip() if "\n" in exp_label else ""
            cand_head = cand_label.strip("[]").splitlines()[0].strip() if "\n" in cand_label else ""
            if not (exp_head and exp_head == cand_head and _bounds_stationary(cand, 24.0)):
                return False
        # Stationary unnamed container/icon (or newly aggregated child text on the exact same bounds)
        if (not exp_label or not cand_label) and _bounds_stationary(cand):
            if bool(cand.get("clickable")) == exp_clickable:
                return True
        if str(cand.get("type") or "") != exp_type:
            return False
        if exp_rid and cand_rid != exp_rid:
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
    pkg_name = activity.get("package") if isinstance(activity, dict) else None
    return {
        "table_id": tid,
        "package": pkg_name,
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


def _inspect_black_frame(png_bytes: bytes | None) -> bool:
    """Return True if screenshot bytes represent a solid black frame (e.g. FLAG_SECURE or screen off)."""
    if not isinstance(png_bytes, (bytes, bytearray)) or len(png_bytes) < 64:
        return False
    try:
        import math
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            gray = img.convert("L")
            gray.thumbnail((64, 64))
            vals = list(gray.tobytes())
            if not vals:
                return False
            mean = sum(vals) / len(vals)
            std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
            return mean <= 8.0 and std < 2.0
    except Exception:
        return False


def _ocr_fallback_elements_and_texts(
    png_bytes: bytes,
    *,
    lang: str | None = None,
    roi: tuple[int, int, int, int] | None = None,
) -> tuple[list[dict], list[str]]:
    """Build synthetic elements and visible texts from screenshot OCR (supports optional ROI crop)."""
    from phone_pilot.extensions.ocr.tesseract import ocr_image

    ox, oy = 0, 0
    scale_inv = 1.0
    work_bytes = png_bytes
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            iw, ih = img.size
            if roi is not None and len(roi) == 4:
                rx1 = max(0, min(int(roi[0]), iw - 1))
                ry1 = max(0, min(int(roi[1]), ih - 1))
                rx2 = max(rx1 + 1, min(int(roi[2]), iw))
                ry2 = max(ry1 + 1, min(int(roi[3]), ih))
                work_img = img.crop((rx1, ry1, rx2, ry2))
                ox, oy = rx1, ry1
            else:
                work_img = img
            ww, wh = work_img.size
            if ww > 1080:
                new_w = 1080
                new_h = max(1, int(round(wh * (1080.0 / ww))))
                scale_inv = ww / float(new_w)
                resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
                work_img = work_img.resize((new_w, new_h), resample)
            if work_img is not img or scale_inv != 1.0:
                buf = io.BytesIO()
                work_img.save(buf, format="PNG", compress_level=1)
                work_bytes = buf.getvalue()
    except Exception:
        ox, oy = 0, 0
        scale_inv = 1.0

    try:
        ocr_boxes = ocr_image(work_bytes, lang=lang, psm=6)
    except Exception:
        try:
            ocr_boxes = ocr_image(work_bytes, lang="eng", psm=6) if lang != "eng" else []
        except Exception:
            ocr_boxes = []

    raw_boxes: list[dict[str, Any]] = []
    for b in ocr_boxes:
        if not (str(b.get("text") or "").strip() and float(b.get("conf", 0.0)) >= 20.0):
            continue
        nb = dict(b)
        bx = int(round(int(nb.get("x", 0)) * scale_inv)) + ox
        by = int(round(int(nb.get("y", 0)) * scale_inv)) + oy
        bw = max(1, int(round(int(nb.get("w", 0)) * scale_inv)))
        bh = max(1, int(round(int(nb.get("h", 0)) * scale_inv)))
        nb["x"] = bx
        nb["y"] = by
        nb["w"] = bw
        nb["h"] = bh
        nb["center_x"] = bx + bw // 2
        nb["center_y"] = by + bh // 2
        raw_boxes.append(nb)
    if not raw_boxes:
        try:
            from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons

            only_icons = detect_pure_graphic_icons(png_bytes, roi=roi, max_icons=10)
            return only_icons, []
        except Exception:
            return [], []

    # Cluster words into horizontal visual rows first (avoiding per-word height division skew),
    # then sort each row left-to-right and merge adjacent words in the same phrase.
    raw_boxes.sort(key=lambda b: (int(b["center_y"]), int(b["x"])))
    rows: list[list[dict[str, Any]]] = []
    for b in raw_boxes:
        bcy = int(b["center_y"])
        bh = max(1, int(b["h"]))
        placed = False
        for r in rows:
            rcy = sum(int(x["center_y"]) for x in r) / len(r)
            rh = max(max(1, int(x["h"])) for x in r)
            if abs(bcy - rcy) <= max(14.0, max(rh, bh) * 0.55):
                r.append(b)
                placed = True
                break
        if not placed:
            rows.append([b])

    def _join_ocr_tokens(left: str, right: str) -> str:
        if left and right and ("\u2e80" <= left[-1] <= "\u9fff") and ("\u2e80" <= right[0] <= "\u9fff"):
            return f"{left}{right}"
        return f"{left} {right}"

    rows.sort(key=lambda r: sum(int(x["center_y"]) for x in r) / len(r))
    merged: list[dict[str, Any]] = []
    for r in rows:
        r.sort(key=lambda b: int(b["x"]))
        row_merged: list[dict[str, Any]] = []
        for b in r:
            bx, by, bw, bh = int(b["x"]), int(b["y"]), max(1, int(b["w"])), max(1, int(b["h"]))
            txt = str(b["text"]).strip()
            if row_merged:
                prev = row_merged[-1]
                p_h = max(1, prev["y2"] - prev["y1"])
                gap = bx - prev["x2"]
                if -6 <= gap <= max(p_h, bh) * 0.85:
                    prev["text"] = _join_ocr_tokens(prev["text"], txt)
                    prev["x1"] = min(prev["x1"], bx)
                    prev["y1"] = min(prev["y1"], by)
                    prev["x2"] = max(prev["x2"], bx + bw)
                    prev["y2"] = max(prev["y2"], by + bh)
                    continue
            row_merged.append({"text": txt, "x1": bx, "y1": by, "x2": bx + bw, "y2": by + bh})
        merged.extend(row_merged)

    elements: list[dict] = []
    all_texts: list[str] = []
    for i, m in enumerate(merged):
        cx = (m["x1"] + m["x2"]) // 2
        cy = (m["y1"] + m["y2"]) // 2
        lbl = m["text"]
        all_texts.append(lbl)
        elements.append(
            {
                "index": i,
                "type": "ocr_text",
                "label": lbl,
                "center": [cx, cy],
                "bounds": [m["x1"], m["y1"], m["x2"], m["y2"]],
                "clickable": True,
                "scrollable": False,
                "resource_id": "",
                "source": "ocr_fallback",
            }
        )

    # Augment OCR text with 0-LLM pure-graphic icon candidates (e.g. textless [icon:close_x] / [icon:menu])
    try:
        from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons

        icon_elems = detect_pure_graphic_icons(
            png_bytes,
            existing_elements=elements,
            roi=roi,
            max_icons=10,
        )
        if icon_elems:
            elements.extend(icon_elems)
            elements.sort(key=lambda e: (e["center"][1], e["center"][0]))
            for idx_re, el_re in enumerate(elements):
                el_re["index"] = idx_re
    except Exception:
        pass

    return elements, all_texts


def _collect_page_elements(
    driver,
    *,
    include_invisible: bool = False,
    allow_ocr_fallback: bool = True,
    fallback_meta: Optional[dict[str, Any]] = None,
) -> tuple[list[dict], list[dict], list[str]]:
    """从 UI 层级中收集交互元素、可滚动区域和全部可见文本（遇到 ui_not_idle 自动降级 OCR 快路）。
    Collect interactive elements, scrollable areas and all visible texts from UI hierarchy.
    """
    try:
        nodes = driver.ui.dump_ui_nodes()
        if (
            not nodes
            and allow_ocr_fallback
            and str(getattr(getattr(driver, "ui", None), "_last_dump_error", "") or "").lower()
            == "ui_not_idle"
        ):
            raise RuntimeError("ui_not_idle")
    except Exception as dump_exc:
        err_msg = str(dump_exc).lower()
        last_err = str(getattr(getattr(driver, "ui", None), "_last_dump_error", "") or "").lower()
        is_not_idle = (
            "ui_not_idle" in err_msg
            or "could not get idle state" in err_msg
            or last_err == "ui_not_idle"
        )
        if not (allow_ocr_fallback and is_not_idle):
            raise
        if fallback_meta is not None:
            fallback_meta["ui_not_idle"] = True
            fallback_meta["ui_source"] = "ocr_fallback"
        try:
            scr_bytes = driver.screen.screenshot()
            if isinstance(scr_bytes, (bytes, bytearray)) and len(scr_bytes) >= 64:
                if fallback_meta is not None:
                    fallback_meta["png_bytes"] = bytes(scr_bytes)
                ocr_elems, ocr_texts = _ocr_fallback_elements_and_texts(bytes(scr_bytes))
                return ocr_elems, [], ocr_texts
        except Exception:
            pass
        return [], [], []

    # Collect all visible texts
    from phone_pilot.core.ui_node import collect_ui_texts

    all_texts = collect_ui_texts(nodes)

    # Pre-index descendant text nodes & clickable container bounds so unnamed Compose/Material
    # clickable cards inherit their direct child TextView labels without stealing sub-buttons' labels.
    text_bearing_nodes: list[tuple[tuple[int, int], str]] = []
    clickable_bounds_list: list[tuple[tuple[int, int, int, int], int]] = []
    webview_bounds_list: list[tuple[int, int, int, int]] = []
    for n_pre in nodes:
        b_pre = n_pre.bounds_tuple()
        cn_pre = (n_pre.class_name or "").lower()
        if b_pre and "webview" in cn_pre:
            webview_bounds_list.append(b_pre)
        if b_pre and n_pre.clickable and not n_pre.scrollable:
            area_pre = max(1, (b_pre[2] - b_pre[0]) * (b_pre[3] - b_pre[1]))
            clickable_bounds_list.append((b_pre, area_pre))
        lbl_pre = _build_element_label(n_pre)
        if lbl_pre:
            c_pre = n_pre.center()
            if c_pre:
                text_bearing_nodes.append((c_pre, lbl_pre))

    # Best-effort screen viewport for pruning scrolled-offscreen WDA nodes (e.g. y = -854)
    vp_w, vp_h = 0, 0
    if not include_invisible:
        try:
            scr_obj = getattr(driver, "screen", None)
            sz_fn = getattr(scr_obj, "get_screen_size", None)
            if callable(sz_fn):
                raw_sz = sz_fn()
                if (
                    isinstance(raw_sz, (tuple, list))
                    and len(raw_sz) == 2
                    and type(raw_sz[0]) is int
                    and type(raw_sz[1]) is int
                    and raw_sz[0] > 0
                    and raw_sz[1] > 0
                ):
                    vp_w, vp_h = raw_sz[0], raw_sz[1]
        except Exception:
            vp_w, vp_h = 0, 0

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
        if not include_invisible and bounds is not None:
            if bounds[2] <= 0 or bounds[3] <= 0:
                continue
            if vp_w > 0 and vp_h > 0 and (bounds[0] >= vp_w or bounds[1] >= vp_h):
                continue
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
        if clickable_bool and not label and not scrollable_bool and bounds is not None:
            px1, py1, px2, py2 = bounds
            p_area = max(1, (px2 - px1) * (py2 - py1))
            agg_parts: list[str] = []
            for (tcx, tcy), t_lbl in text_bearing_nodes:
                if not (px1 <= tcx <= px2 and py1 <= tcy <= py2):
                    continue
                if any(
                    cb != bounds
                    and c_area < p_area
                    and cb[0] <= tcx <= cb[2]
                    and cb[1] <= tcy <= cb[3]
                    for cb, c_area in clickable_bounds_list
                ):
                    continue
                norm_t = t_lbl[1:-1].strip() if (t_lbl.startswith("[") and t_lbl.endswith("]")) else t_lbl.strip()
                if norm_t and all(
                    norm_t != (p[1:-1].strip() if (p.startswith("[") and p.endswith("]")) else p.strip())
                    for p in agg_parts
                ):
                    agg_parts.append(norm_t)
                if len(agg_parts) >= 4:
                    break
            if agg_parts:
                label = " ".join(agg_parts)[:120]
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
        if rid_low in ("url_bar", "location_bar", "search_box_text", "mozac_browser_toolbar_url_view"):
            elem_dict["role"] = "address_bar"
        elif webview_bounds_list and elem_type != "webview" and any(
            wb[0] <= center[0] <= wb[2] and wb[1] <= center[1] <= wb[3]
            for wb in webview_bounds_list
        ):
            elem_dict["in_webview"] = True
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
    note: str = "",
    clear_notes: bool = False,
    include_icons: bool = False,
) -> dict:
    """获取当前页面完整状态快照（LLM 最优交互工具，支持跨页工作记忆 note）。
    Get complete page state snapshot in one call — optimized for LLM decision-making.

    Parameters / 参数:
        device_serial: 设备序列号，空则自动检测 / Device serial, auto-detect if empty
        platform: "android" | "harmony" | "auto" / Platform type
        include_invisible: 是否包含不可见元素，默认 False / Include invisible elements
        include_screenshot: 是否返回 base64 截图，默认 False / Include base64 screenshot
        annotate_elements: 是否返回元素标注截图，默认 False / Include annotated screenshot with element boxes and indices
        focus: 可选聚焦关键词或正则，非空时对返回元素做语义投影压缩 / Optional focus query or regex for semantic projection
        compress_screenshot: 是否对返回截图做缩放与 JPEG 压缩，默认 True / Compress screenshot as JPEG, default True
        note: 可选跨步骤/跨 Tab 工作记忆备注（自动持久化并在后续调用返回 working_notes） / Optional working-memory note
        clear_notes: 是否先清空该设备已保存的工作记忆备注，默认 False / Clear working-memory notes first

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

        def _fetch_lock_state() -> tuple[bool, bool]:
            try:
                lock_fn = getattr(driver, "get_lock_state", None)
                if callable(lock_fn):
                    st = lock_fn()
                    if isinstance(st, dict) and st.get("ok"):
                        scr_on = bool(st.get("screen_on", True))
                        kg_locked = bool(st.get("locked", False)) or st.get("screen_state") == "locked"
                        return scr_on, kg_locked
            except Exception:
                pass
            return True, False

        fallback_meta: dict[str, Any] = {}

        # 2. Fetch activity, screen size, IME, window stack, lock state, and UI nodes concurrently
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="pp-page-state") as pool:
            f_act = pool.submit(driver.ui.get_current_activity)
            f_size = pool.submit(_get_screen_size_cached)
            f_ime = pool.submit(_fetch_ime)
            f_wins = pool.submit(_fetch_windows)
            f_lock = pool.submit(_fetch_lock_state)
            f_elems = pool.submit(
                _collect_page_elements,
                driver,
                include_invisible=include_invisible,
                allow_ocr_fallback=True,
                fallback_meta=fallback_meta,
            )

            activity_info = f_act.result()
            width, height = f_size.result()
            ime_state = f_ime.result()
            window_stack = f_wins.result()
            awake, keyguard_locked = f_lock.result()
            elements, scrollable_areas, all_texts = f_elems.result()

        ui_not_idle = bool(fallback_meta.get("ui_not_idle", False))
        ui_source = str(fallback_meta.get("ui_source") or "uia")

        # Auto hybrid vision enrichment (single-pass 1.0x OCR + 0-LLM icon detect) when UIA exposes
        # only a sparse outer shell on hybrid/WebView/Canvas pages (e.g. Facemoji AI Chat = 6 outer nodes),
        # or when include_icons=True is explicitly requested.
        non_scroll_cnt = sum(1 for e in elements if not e.get("scrollable"))
        has_webview_node = any(e.get("type") == "webview" for e in elements)
        need_sparse_hybrid = (
            not ui_not_idle
            and awake
            and not keyguard_locked
            and width >= 300
            and height >= 500
            and (
                (0 < non_scroll_cnt <= 10)
                or (has_webview_node and non_scroll_cnt <= 14)
            )
        )

        if (include_icons or need_sparse_hybrid) and not ui_not_idle:
            try:
                from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons

                raw_for_icons = fallback_meta.get("png_bytes")
                if raw_for_icons is None:
                    shot_i = driver.screen.screenshot()
                    if isinstance(shot_i, (bytes, bytearray)) and len(shot_i) > 64:
                        raw_for_icons = bytes(shot_i)
                        fallback_meta["png_bytes"] = raw_for_icons
                if raw_for_icons:
                    added_hybrid = False
                    if need_sparse_hybrid:
                        ocr_hyb_elems, ocr_hyb_texts = _ocr_fallback_elements_and_texts(raw_for_icons)
                        existing_centers = [
                            (int(e["center"][0]), int(e["center"][1]))
                            for e in elements
                            if isinstance(e.get("center"), (list, tuple)) and len(e["center"]) == 2
                        ]
                        existing_labels_low = {
                            str(e.get("label") or "").strip().lower()
                            for e in elements
                            if str(e.get("label") or "").strip()
                        }
                        for oe in ocr_hyb_elems:
                            oc = oe.get("center") or [0, 0]
                            ocx, ocy = int(oc[0]), int(oc[1])
                            olbl = str(oe.get("label") or "").strip()
                            if not olbl or olbl.lower() in existing_labels_low:
                                continue
                            # Skip status-bar clock/battery band at very top
                            if ocy < int(height * 0.055):
                                continue
                            if any(
                                abs(ocx - ecx) <= 36 and abs(ocy - ecy) <= 28
                                for ecx, ecy in existing_centers
                            ):
                                continue
                            oe["ui_source"] = "ocr_hybrid"
                            elements.append(oe)
                            existing_centers.append((ocx, ocy))
                            existing_labels_low.add(olbl.lower())
                            if olbl not in all_texts:
                                all_texts.append(olbl)
                            added_hybrid = True
                        for ot in ocr_hyb_texts:
                            if ot and ot not in all_texts:
                                all_texts.append(ot)

                    extra_icons = detect_pure_graphic_icons(
                        raw_for_icons, existing_elements=elements, max_icons=10
                    )
                    if extra_icons:
                        elements.extend(extra_icons)
                        added_hybrid = True
                    if added_hybrid:
                        if need_sparse_hybrid and ui_source == "uia":
                            ui_source = "uia+vision_hybrid"
                        elements.sort(key=lambda e: (e["center"][1], e["center"][0]))
                        for idx_i, el_i in enumerate(elements):
                            el_i["index"] = idx_i
            except Exception:
                pass

        table_id = _cache_page_elements(
            plat, serial, include_invisible, elements, scrollable_areas, all_texts
        )

        # 4. Screenshot (raw and/or annotated; reuse fallback_meta png_bytes when already captured)
        screenshot_b64 = None
        annotated_b64 = None
        need_screenshot = include_screenshot or annotate_elements

        png_bytes: bytes | None = fallback_meta.get("png_bytes")
        if need_screenshot:
            try:
                if png_bytes is None:
                    raw_shot = driver.screen.screenshot()
                    if isinstance(raw_shot, (bytes, bytearray)):
                        png_bytes = bytes(raw_shot)
                if include_screenshot and png_bytes is not None:
                    screenshot_b64 = _encode_screenshot_b64(
                        png_bytes, compress=compress_screenshot
                    )
            except Exception:
                pass

        is_black_frame = _inspect_black_frame(png_bytes)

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

        act_cls = (
            str((activity_info or {}).get("activity") or "").lower()
            if isinstance(activity_info, dict)
            else ""
        )
        is_ad_interstitial = any(
            k in act_cls for k in ("adactivity", "interstitial", "appopenad", "fullscreenvideo")
        ) or any(
            "aclk?sa=" in str(t) or "app-interstitial-slot" in str(t)
            for t in (all_texts or [])
        )

        from phone_pilot.ios.ui.automator import detect_ios_paywall_overlay

        is_vip_paywall = detect_ios_paywall_overlay(all_texts or [])

        diag_notes: list[str] = []
        if not awake:
            diag_notes.append("Display is asleep (awake=False); call phone_unlock before UI actions.")
        if keyguard_locked:
            diag_notes.append("Keyguard lockscreen is active (keyguard_locked=True); call phone_unlock first.")
        if is_black_frame:
            diag_notes.append("Screenshot is solid black (likely FLAG_SECURE protected window or display off).")
        if is_ad_interstitial:
            diag_notes.append("Full-screen ad interstitial active (is_ad_interstitial=True); call phone_dismiss_popup or phone_go_back.")
        if is_vip_paywall:
            diag_notes.append("Commercial VIP/subscription paywall active (is_vip_paywall=True); dismiss corner close icon without tapping subscribe/trial.")
        if ui_not_idle:
            diag_notes.append("UIAutomator reported ui_not_idle on dynamic UI; degraded automatically to screenshot OCR fast-path.")

        from phone_pilot.mcp._state import (
            append_working_note,
            clear_working_notes,
            get_working_notes,
        )

        if clear_notes:
            clear_working_notes(serial)
        working_notes = (
            append_working_note(serial, note)
            if (note and note.strip())
            else get_working_notes(serial)
        )

        pkg_name = activity_info.get("package") if isinstance(activity_info, dict) else None
        result: dict[str, Any] = {
            "ok": True,
            "table_id": table_id,
            "device_serial": serial,
            "platform": plat,
            "package": pkg_name,
            "awake": awake,
            "keyguard_locked": keyguard_locked,
            "is_black_frame": is_black_frame,
            "is_ad_interstitial": is_ad_interstitial,
            "is_vip_paywall": is_vip_paywall,
            "ui_source": ui_source,
            "working_notes": working_notes,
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
        if ui_not_idle:
            result["ui_not_idle"] = True
        if diag_notes:
            result["diagnostic_hint"] = " ".join(diag_notes)

        if focus and focus.strip():
            from phone_pilot.core.ui.projection import project_page_state

            projected = project_page_state(result, focus=focus, compact=True)
            projected["table_id"] = table_id
            projected["device_serial"] = serial
            projected["platform"] = plat
            projected["package"] = pkg_name
            projected["awake"] = awake
            projected["keyguard_locked"] = keyguard_locked
            projected["is_black_frame"] = is_black_frame
            projected["is_ad_interstitial"] = is_ad_interstitial
            projected["ui_source"] = ui_source
            projected["working_notes"] = working_notes
            if ui_not_idle:
                projected["ui_not_idle"] = True
            if diag_notes:
                projected["diagnostic_hint"] = result["diagnostic_hint"]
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

        # Enforce safety floor on resolved element + full dialog context before tapping
        from phone_pilot.core.guard.safety_floor import check_point_tap_safety

        cx, cy = elem["center"]
        safety_block = check_point_tap_safety(
            plat=plat,
            serial=serial,
            x=int(cx),
            y=int(cy),
            tool_name="phone_tap_element",
            driver=driver,
            explicit_elem=elem,
            live_elements=elements,
        )
        if safety_block is not None:
            return safety_block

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
