"""
WDA source → universal representation.

Parses WebDriverAgent's `/source?format=json` tree into a flat list of element
dicts (each carrying center_x/center_y, the cross-platform contract from
protocols.py:99) and maps them to the universal UINode.

WDA term → universal term:
  name        → resource_id   (accessibility id)
  label/value → text
  type        → class_name    (e.g. XCUIElementTypeButton)
"""

from __future__ import annotations

import json
from typing import Optional, Union

from phone_pilot.core.ui_node import UINode

_XCUI_TYPE_PREFIX = "XCUIElementType"


def _strip_xcui_prefix(type_name: str) -> str:
    """Strip leading 'XCUIElementType' prefix if present."""
    if (
        type_name.startswith(_XCUI_TYPE_PREFIX)
        and len(type_name) > len(_XCUI_TYPE_PREFIX)
    ):
        return type_name[len(_XCUI_TYPE_PREFIX) :]
    return type_name


def _ensure_xcui_prefix(type_name: str) -> str:
    """Ensure 'XCUIElementType' prefix is present on non-empty type names."""
    if not type_name or type_name.startswith(_XCUI_TYPE_PREFIX):
        return type_name
    return f"{_XCUI_TYPE_PREFIX}{type_name}"


def _class_name_matches(actual: str, expected: str) -> bool:
    """Compare WDA element type against selector class_name (prefix-agnostic)."""
    if actual == expected:
        return True
    if not actual or not expected:
        return False
    return _strip_xcui_prefix(actual) == _strip_xcui_prefix(expected)


def _as_dict(source: Union[str, dict]) -> dict:
    """Accept a JSON string or an already-parsed dict."""
    if isinstance(source, str):
        try:
            return json.loads(source)
        except (ValueError, TypeError):
            return {}
    return source if isinstance(source, dict) else {}


def _rect_center(rect: dict) -> tuple[int, int]:
    """Compute (center_x, center_y) from a WDA rect dict."""
    x = int(rect.get("x", 0))
    y = int(rect.get("y", 0))
    w = int(rect.get("width", 0))
    h = int(rect.get("height", 0))
    return (x + w // 2, y + h // 2)


def _scale_rect(rect: dict, scale: float) -> dict:
    """Scale a WDA rect dict (in points) to physical pixels."""
    if scale == 1.0 or not rect:
        return rect
    return {
        "x": int(round(rect.get("x", 0) * scale)),
        "y": int(round(rect.get("y", 0) * scale)),
        "width": int(round(rect.get("width", 0) * scale)),
        "height": int(round(rect.get("height", 0) * scale)),
    }


def _bounds_str(rect: dict) -> str:
    """Build an Android-style "[x1,y1][x2,y2]" bounds string from a WDA rect."""
    x = int(rect.get("x", 0))
    y = int(rect.get("y", 0))
    w = int(rect.get("width", 0))
    h = int(rect.get("height", 0))
    return f"[{x},{y}][{x + w},{y + h}]"


_SCROLLABLE_IOS_TYPES = frozenset(
    {"ScrollView", "Table", "CollectionView", "WebView", "Outline"}
)
_PAYWALL_ANCHOR_TOKENS = (
    "restore",
    "restore purchase",
    "auto-renew",
    "cancel anytime",
    "terms of use",
    "恢复购买",
    "自动续费",
    "随时取消",
    "復元",
)
_PAYWALL_OFFER_TOKENS = (
    "vip",
    "pro",
    "premium",
    "subscribe",
    "free trial",
    "start trial",
    "unlock",
    "/week",
    "/month",
    "/year",
    "会员",
    "订阅",
    "免费试用",
)


def _subtree_info(node: dict) -> tuple[bool, bool, bool]:
    """Return ``(has_scrollable, has_modal_or_paywall, has_restore)`` for ``node`` subtree."""
    has_scroll = False
    has_modal = False
    has_restore = False
    has_offer = False

    def _scan(cur: dict) -> None:
        nonlocal has_scroll, has_modal, has_restore, has_offer
        if not isinstance(cur, dict):
            return
        st = _strip_xcui_prefix(str(cur.get("type") or ""))
        if st in _SCROLLABLE_IOS_TYPES:
            has_scroll = True
        if st in ("Alert", "Sheet"):
            has_modal = True
        blob = f"{cur.get('label') or ''} {cur.get('name') or ''} {cur.get('value') or ''}".lower()
        if blob.strip():
            if any(k in blob for k in _PAYWALL_ANCHOR_TOKENS):
                has_restore = True
            if any(k in blob for k in _PAYWALL_OFFER_TOKENS):
                has_offer = True
        for ch in cur.get("children", []) or []:
            _scan(ch)

    _scan(node)
    return has_scroll, (has_modal or (has_restore and has_offer)), has_restore


def _is_fullscreen_node(node: dict, root_w: float, root_h: float) -> bool:
    if root_w <= 0 or root_h <= 0 or not isinstance(node, dict):
        return False
    r = node.get("rect", {}) or {}
    w = float(r.get("width", 0) or 0)
    h = float(r.get("height", 0) or 0)
    return w >= root_w * 0.80 and h >= root_h * 0.75


def detect_ios_paywall_overlay(nodes_or_Texts: Union[list, tuple]) -> bool:
    """Return True when UI texts/nodes exhibit commercial iOS VIP/Subscription paywall markers."""
    joined_parts: list[str] = []
    for item in nodes_or_Texts or []:
        if isinstance(item, str):
            joined_parts.append(item.lower())
        elif isinstance(item, dict):
            joined_parts.append(
                f"{item.get('label') or ''} {item.get('text') or ''} {item.get('name') or ''}".lower()
            )
        else:
            joined_parts.append(
                f"{getattr(item, 'text', '') or ''} {getattr(item, 'content_desc', '') or ''} {getattr(item, 'resource_id', '') or ''}".lower()
            )
    blob = " | ".join(joined_parts)
    return any(a in blob for a in _PAYWALL_ANCHOR_TOKENS) and any(
        o in blob for o in _PAYWALL_OFFER_TOKENS
    )


def parse_wda_source(
    source: Union[str, dict],
    scale: float = 1.0,
    *,
    prune_occluded_modals: bool = False,
) -> list[dict]:
    """
    Flatten a WDA source tree into a list of element dicts.

    Each dict carries the raw WDA fields plus top-level center_x / center_y,
    scrollable, isVisible, and a bounds string (cross-platform contract).
    When ``prune_occluded_modals=True``, full-screen modal/VIP-paywall sibling
    subtrees automatically suppress occluded earlier background scroll feeds.
    """
    root = _as_dict(source)
    if not root:
        return []
    root_rect = root.get("rect", {}) or {}
    root_w = float(root_rect.get("width", 0) or 0)
    root_h = float(root_rect.get("height", 0) or 0)
    out: list[dict] = []

    def _filtered_children(parent: dict) -> list[dict]:
        children = [c for c in (parent.get("children", []) or []) if isinstance(c, dict)]
        if not prune_occluded_modals or len(children) < 2 or root_w <= 0 or root_h <= 0:
            return children
        overlay_idx = -1
        for idx in range(len(children) - 1, 0, -1):
            ch = children[idx]
            if _is_fullscreen_node(ch, root_w, root_h):
                _, is_modal_like, _ = _subtree_info(ch)
                if is_modal_like:
                    overlay_idx = idx
                    break
        if overlay_idx <= 0:
            return children
        kept: list[dict] = []
        for idx, ch in enumerate(children):
            if idx < overlay_idx:
                has_scroll, _, _ = _subtree_info(ch)
                if has_scroll or _is_fullscreen_node(ch, root_w, root_h):
                    continue
            kept.append(ch)
        return kept

    def _walk(node: dict) -> None:
        if not isinstance(node, dict):
            return
        raw_rect = node.get("rect", {}) or {}
        rect = _scale_rect(raw_rect, scale) if scale != 1.0 else raw_rect
        cx, cy = _rect_center(rect)
        node_type = node.get("type", "") or ""
        short_type = _strip_xcui_prefix(node_type)
        is_clickable = bool(
            "button" in node_type.lower()
            or "cell" in node_type.lower()
            or "link" in node_type.lower()
            or "switch" in node_type.lower()
            or "key" in node_type.lower()
        )
        has_pos_size = not raw_rect or (
            int(raw_rect.get("width", 0) or 0) > 0 and int(raw_rect.get("height", 0) or 0) > 0
        )
        is_scrollable = bool(
            node.get("scrollable", False)
            or (short_type in _SCROLLABLE_IOS_TYPES and has_pos_size)
        )
        raw_vis = node.get("isVisible")
        is_vis = not (raw_vis is False or str(raw_vis).strip().lower() in ("false", "0"))
        elem = {
            "type": node_type,
            "name": node.get("name") or "",
            "label": node.get("label") or "",
            "value": node.get("value") or "",
            "isEnabled": bool(node.get("isEnabled", True)),
            "isVisible": is_vis,
            "clickable": is_clickable,
            "scrollable": is_scrollable,
            "rect": rect,
            "bounds": _bounds_str(rect),
            "center_x": cx,
            "center_y": cy,
        }
        out.append(elem)
        for child in _filtered_children(node):
            _walk(child)

    # Skip the synthetic Application root from the flattened element list,
    # but still descend into its children.
    if _strip_xcui_prefix(root.get("type", "") or "") == "Application":
        for child in _filtered_children(root):
            _walk(child)
    else:
        _walk(root)
    return out


def wda_node_to_universal(elem: dict) -> UINode:
    """Map a parsed WDA element dict to the universal UINode."""
    text = elem.get("label") or elem.get("value") or ""
    return UINode(
        text=text,
        content_desc=elem.get("label", "") or "",
        resource_id=elem.get("name", "") or "",
        class_name=elem.get("type", "") or "",
        bounds=elem.get("bounds", "") or "",
        enabled=bool(elem.get("isEnabled", True)),
        clickable=bool(elem.get("clickable", False)),
        scrollable=bool(elem.get("scrollable", False)),
        _center_x=int(elem.get("center_x", 0)),
        _center_y=int(elem.get("center_y", 0)),
    )


def wda_source_to_ui_nodes(
    source: Union[str, dict],
    scale: float = 1.0,
    *,
    prune_occluded_modals: bool = False,
) -> list[UINode]:
    """Convert a full WDA source tree to a universal UINode list."""
    return [
        wda_node_to_universal(e)
        for e in parse_wda_source(
            source, scale=scale, prune_occluded_modals=prune_occluded_modals
        )
    ]


def collect_texts(source: Union[str, dict], scale: float = 1.0) -> list[str]:
    """Collect visible text (label / value / name) from a WDA source tree."""
    texts: list[str] = []
    for elem in parse_wda_source(source, scale=scale):
        for key in ("label", "value", "name"):
            v = elem.get(key)
            if v and v not in texts:
                texts.append(v)
    return texts


def match_selector(elem: dict, selector: dict) -> bool:
    """
    Test whether a parsed WDA element matches a platform-agnostic selector.

    Supported keys: text, text_contains, desc, desc_contains, resource_id,
    class_name, enabled.
    """
    label = elem.get("label", "") or ""
    value = elem.get("value", "") or ""
    name = elem.get("name", "") or ""
    cls = elem.get("type", "") or ""
    text_blob = label or value

    for key, want in selector.items():
        if key == "text":
            if text_blob != want and label != want and value != want:
                return False
        elif key == "text_contains":
            if want not in label and want not in value:
                return False
        elif key in ("desc", "content_desc"):
            if label != want:
                return False
        elif key in ("desc_contains", "content_desc_contains"):
            if want not in label:
                return False
        elif key == "resource_id":
            if name != want:
                return False
        elif key == "class_name":
            if not _class_name_matches(cls, str(want or "")):
                return False
        elif key == "enabled":
            if bool(elem.get("isEnabled", True)) != bool(want):
                return False
        # unknown selector keys are ignored (best-effort)
    return True


def find_in_source(
    source: Union[str, dict], selector: dict, scale: float = 1.0
) -> list[dict]:
    """Return all parsed elements matching the selector (each has center_x/y)."""
    if not selector:
        return []
    return [
        e for e in parse_wda_source(source, scale=scale) if match_selector(e, selector)
    ]


def selector_to_wda_predicate(selector: dict) -> str:
    """
    Translate a platform-agnostic selector to a WDA NSPredicate string.

    Best-effort; host-side filtering via match_selector remains the source of
    truth. Provided for callers that want server-side WDA querying.
    """
    clauses: list[str] = []
    for key, want in selector.items():
        if key == "text":
            clauses.append(f'label == "{want}"')
        elif key == "text_contains":
            clauses.append(f'label CONTAINS "{want}"')
        elif key in ("desc", "content_desc"):
            clauses.append(f'label == "{want}"')
        elif key in ("desc_contains", "content_desc_contains"):
            clauses.append(f'label CONTAINS "{want}"')
        elif key == "resource_id":
            clauses.append(f'name == "{want}"')
        elif key == "class_name":
            want_str = str(want or "")
            short_cls = _strip_xcui_prefix(want_str)
            full_cls = _ensure_xcui_prefix(want_str)
            if short_cls and short_cls != full_cls:
                clauses.append(f'(type == "{full_cls}" OR type == "{short_cls}")')
            else:
                clauses.append(f'type == "{want_str}"')
    return " AND ".join(clauses)


def build_server_wda_predicate(selector: dict, *, visible_only: bool = False) -> str:
    """Build a fast WDA server-side NSPredicate for `/session/<sid>/elements`.

    Note: ``visible == 1`` is intentionally omitted by default because XCUITest
    hit-test visibility evaluation across giant UITableViews (e.g. iOS Settings)
    stalls >5s; viewport geometry filtering is performed in Python on matched rects.
    """
    if not selector:
        return ""

    def _q(val: object) -> str:
        s = str(val or "").replace("\\", "\\\\").replace('"', '\\"')
        return f'"{s}"'

    clauses: list[str] = []
    if visible_only:
        clauses.append("visible == 1")
    for key, want in selector.items():
        if want is None or want == "":
            continue
        q = _q(want)
        if key == "text":
            clauses.append(f"(label == {q} OR value == {q} OR name == {q})")
        elif key == "text_contains":
            clauses.append(f"(label CONTAINS {q} OR value CONTAINS {q} OR name CONTAINS {q})")
        elif key in ("desc", "content_desc"):
            clauses.append(f"label == {q}")
        elif key in ("desc_contains", "content_desc_contains"):
            clauses.append(f"label CONTAINS {q}")
        elif key == "resource_id":
            clauses.append(f"name == {q}")
        elif key == "class_name":
            want_str = str(want or "")
            short_cls = _strip_xcui_prefix(want_str)
            full_cls = _ensure_xcui_prefix(want_str)
            if short_cls and short_cls != full_cls:
                clauses.append(f"(type == {_q(full_cls)} OR type == {_q(short_cls)})")
            else:
                clauses.append(f"type == {_q(want_str)}")
        elif key == "enabled":
            clauses.append("enabled == 1" if bool(want) else "enabled == 0")
    if len(clauses) <= (1 if visible_only else 0):
        return ""
    return " AND ".join(clauses)


def find_elements_fast_predicate(
    client: object, selector: dict, scale: float = 1.0
) -> Optional[list[dict]]:
    """Execute server-side WDA predicate lookup when supported by ``client`` (~200ms vs 25s `/source`)."""
    fn = getattr(client, "find_elements_by_predicate", None)
    if not callable(fn):
        return None
    pred = build_server_wda_predicate(selector, visible_only=False)
    if not pred:
        return None
    raw_hits = fn(pred)
    if not isinstance(raw_hits, list):
        return None
    out: list[dict] = []
    for node in raw_hits:
        if not isinstance(node, dict):
            continue
        raw_rect = node.get("rect", {}) or {}
        rect = _scale_rect(raw_rect, scale) if scale != 1.0 else raw_rect
        cx, cy = _rect_center(rect)
        node_type = str(node.get("type") or "")
        short_type = _strip_xcui_prefix(node_type)
        elem = {
            "type": node_type,
            "name": str(node.get("name") or ""),
            "label": str(node.get("label") or ""),
            "value": str(node.get("value") or ""),
            "isEnabled": bool(node.get("isEnabled", True)),
            "isVisible": True,
            "clickable": bool(
                any(k in node_type.lower() for k in ("button", "cell", "link", "switch", "key"))
            ),
            "scrollable": short_type in _SCROLLABLE_IOS_TYPES,
            "rect": rect,
            "bounds": _bounds_str(rect),
            "center_x": cx,
            "center_y": cy,
        }
        if match_selector(elem, selector):
            out.append(elem)
    return out


_IOS_GLOBE_LABELS = frozenset({"next keyboard", "下一个键盘", "次のキーボード"})


def extract_keyboard_state(
    source: Union[str, dict],
    scale: float = 1.0,
    screen_size: Optional[tuple[int, int]] = None,
) -> dict:
    """Extract iOS soft keyboard (including third-party Keyboard Extensions) bounds from WDA source.

    Supports both:
    1. Classic `XCUIElementTypeKeyboard` / `Keyboard` nodes (iOS 15-18).
    2. Modern iOS third-party Keyboard Extensions where WDA omits `type="Keyboard"` but
       exposes `traits` containing `KeyboardKey` (e.g. globe/dictation buttons) inside a
       bottom-anchored container `Other` node.

    Returns a unified IME state dict:
        {"ok": True, "visible": bool, "package": str, "service": str,
         "bounds": [x1, y1, x2, y2] | None, "height": int, "source": str}
    """
    root = _as_dict(source)
    root_rect = root.get("rect", {}) or {}
    root_w_pt = float(root_rect.get("width", 0) or 0)
    root_h_pt = float(root_rect.get("height", 0) or 0)

    found_keyboard = False
    best_bounds: Optional[list[int]] = None
    best_area = 0
    fallback_container_bounds: Optional[list[int]] = None
    fallback_container_area = 0
    found_keyboard_key = False

    def _walk(node: dict, ancestors: list[dict]) -> None:
        nonlocal found_keyboard, best_bounds, best_area
        nonlocal fallback_container_bounds, fallback_container_area, found_keyboard_key
        if not isinstance(node, dict):
            return
        node_type = _strip_xcui_prefix(str(node.get("type") or ""))
        if node_type == "Keyboard":
            # Respect explicit isVisible=False when present
            if node.get("isVisible") is False or str(node.get("isVisible")).lower() == "false":
                return
            found_keyboard = True
            raw_rect = node.get("rect", {}) or {}
            rect = _scale_rect(raw_rect, scale) if scale != 1.0 else raw_rect
            x = int(rect.get("x", 0))
            y = int(rect.get("y", 0))
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
            if w > 0 and h > 0:
                area = w * h
                if area > best_area:
                    best_area = area
                    best_bounds = [x, y, x + w, y + h]
        else:
            traits = str(node.get("traits") or "")
            label_l = str(node.get("label") or "").strip().lower()
            is_key_node = ("KeyboardKey" in traits) or (label_l in _IOS_GLOBE_LABELS)
            if is_key_node and node.get("isVisible") is not False and str(node.get("isVisible")).lower() != "false":
                found_keyboard_key = True
                # Walk ancestors from nearest to farthest to find the enclosing keyboard container
                for anc in reversed(ancestors):
                    ar = anc.get("rect", {}) or {}
                    ay = float(ar.get("y", 0) or 0)
                    aw = float(ar.get("width", 0) or 0)
                    ah = float(ar.get("height", 0) or 0)
                    if aw <= 0 or ah <= 0 or ay <= 0:
                        continue
                    # Container should span at least half the width and not be the full-screen window
                    if root_w_pt > 0 and aw < root_w_pt * 0.5:
                        continue
                    if root_h_pt > 0 and (ah >= root_h_pt * 0.85 or ah < root_h_pt * 0.15):
                        continue
                    scaled = _scale_rect(ar, scale) if scale != 1.0 else ar
                    sx, sy = int(scaled.get("x", 0)), int(scaled.get("y", 0))
                    sw, sh = int(scaled.get("width", 0)), int(scaled.get("height", 0))
                    area = sw * sh
                    if area > fallback_container_area:
                        fallback_container_area = area
                        fallback_container_bounds = [sx, sy, sx + sw, sy + sh]
                    break

        next_ancestors = ancestors + [node]
        for child in node.get("children", []) or []:
            _walk(child, next_ancestors)

    _walk(root, [])

    if not found_keyboard and not found_keyboard_key:
        return {
            "ok": True,
            "visible": False,
            "package": "",
            "service": "",
            "bounds": None,
            "height": 0,
            "source": "wda",
        }

    src_tag = "wda"
    if best_bounds is None and fallback_container_bounds is not None:
        best_bounds = fallback_container_bounds
        src_tag = "wda_container"
    elif best_bounds is None and screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        sw, sh = int(screen_size[0]), int(screen_size[1])
        best_bounds = [0, int(round(sh * 0.58)), sw, sh]
        src_tag = "wda_heuristic"

    height = int(best_bounds[3] - best_bounds[1]) if best_bounds else 0
    return {
        "ok": True,
        "visible": True,
        "package": "",
        "service": "",
        "bounds": best_bounds,
        "height": height,
        "source": src_tag,
    }


def extract_window_stack(
    source: Union[str, dict],
    scale: float = 1.0,
    screen_size: Optional[tuple[int, int]] = None,
) -> list[dict]:
    """Extract visible interactive iOS windows (ime / dialog / application) in Z-order."""
    root = _as_dict(source)
    windows: list[dict] = []

    ime = extract_keyboard_state(root, scale=scale, screen_size=screen_size)
    if ime.get("visible") and ime.get("bounds"):
        windows.append(
            {
                "type": "ime",
                "name": "Keyboard",
                "package": str(ime.get("package") or ""),
                "bounds": list(ime["bounds"]),
                "visible": True,
                "touchable": True,
                "z_order": len(windows),
            }
        )

    dialogs: list[dict] = []

    def _find_dialogs(node: dict) -> None:
        if not isinstance(node, dict):
            return
        nt = _strip_xcui_prefix(str(node.get("type") or ""))
        if nt in ("Alert", "Sheet"):
            if node.get("isVisible") is not False and str(node.get("isVisible")).lower() != "false":
                raw_rect = node.get("rect", {}) or {}
                rect = _scale_rect(raw_rect, scale) if scale != 1.0 else raw_rect
                x, y = int(rect.get("x", 0)), int(rect.get("y", 0))
                w, h = int(rect.get("width", 0)), int(rect.get("height", 0))
                if w > 0 and h > 0:
                    dialogs.append(
                        {
                            "type": "dialog",
                            "name": str(node.get("label") or node.get("name") or nt),
                            "package": "",
                            "bounds": [x, y, x + w, y + h],
                            "visible": True,
                            "touchable": True,
                        }
                    )
        for child in node.get("children", []) or []:
            _find_dialogs(child)

    _find_dialogs(root)
    for dlg in dialogs:
        dlg["z_order"] = len(windows)
        windows.append(dlg)

    raw_app_rect = root.get("rect", {}) or {}
    app_rect = _scale_rect(raw_app_rect, scale) if scale != 1.0 else raw_app_rect
    aw, ah = int(app_rect.get("width", 0)), int(app_rect.get("height", 0))
    if aw <= 0 or ah <= 0:
        if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
            app_bounds = [0, 0, int(screen_size[0]), int(screen_size[1])]
        else:
            app_bounds = None
    else:
        ax, ay = int(app_rect.get("x", 0)), int(app_rect.get("y", 0))
        app_bounds = [ax, ay, ax + aw, ay + ah]

    if app_bounds:
        windows.append(
            {
                "type": "application",
                "name": str(root.get("label") or root.get("name") or "Application"),
                "package": "",
                "bounds": app_bounds,
                "visible": True,
                "touchable": True,
                "z_order": len(windows),
            }
        )
    return windows


_WDA_SOURCE_TRUNCATION_BYTES = 500
_TEXT_CONTAINER_TYPES = frozenset(
    {
        "TextView",
        "XCUIElementTypeTextView",
        "TextField",
        "XCUIElementTypeTextField",
        "StaticText",
        "XCUIElementTypeStaticText",
    }
)


def is_possibly_truncated_text(
    elem: dict, *, threshold_bytes: int = _WDA_SOURCE_TRUNCATION_BYTES
) -> bool:
    """Return True if a WDA `/source` element value/label is likely truncated (~512B cap)."""
    node_type = str(elem.get("type") or "")
    if node_type and node_type not in _TEXT_CONTAINER_TYPES:
        return False
    val = str(elem.get("value") or "")
    lbl = str(elem.get("label") or "")
    longest = val if len(val.encode("utf-8")) >= len(lbl.encode("utf-8")) else lbl
    return len(longest.encode("utf-8")) >= threshold_bytes


def fetch_element_full_text(
    client: object,
    *,
    resource_id: str = "",
    class_name: str = "",
    timeout_s: float = 2.0,
) -> Optional[str]:
    """Read full untruncated text from a WDA element via `/element/<id>/text` or `/attribute/value`.

    Bypasses WebDriverAgent's ~512-byte `/source` truncation on ``XCUIElementTypeTextView``
    (e.g. long JSON payloads in debug editors).
    """
    if client is None or (not resource_id and not class_name):
        return None

    # Strategy 1: direct WDA HTTP session element query (most reliable across facebook-wda versions)
    http_client = getattr(client, "http", None)
    session_id = getattr(client, "session_id", None)
    if http_client is not None and callable(getattr(http_client, "post", None)) and callable(
        getattr(http_client, "get", None)
    ):
        try:
            if not session_id and callable(getattr(client, "session", None)):
                sess = client.session()
                session_id = getattr(sess, "session_id", None) or getattr(sess, "id", None)
            if session_id:
                using = "accessibility id" if resource_id else "class name"
                value = resource_id if resource_id else _ensure_xcui_prefix(class_name)
                resp = http_client.post(
                    f"/session/{session_id}/element",
                    data={"using": using, "value": value},
                )
                elem_info = resp.get("value") if isinstance(resp, dict) else None
                elem_id = None
                if isinstance(elem_info, dict):
                    elem_id = elem_info.get("ELEMENT") or elem_info.get(
                        "element-6066-11e4-a52e-4f735466cecf"
                    )
                if elem_id:
                    for suffix in ("text", "attribute/value"):
                        t_resp = http_client.get(
                            f"/session/{session_id}/element/{elem_id}/{suffix}"
                        )
                        t_val = t_resp.get("value") if isinstance(t_resp, dict) else t_resp
                        if isinstance(t_val, str) and t_val:
                            return t_val
        except Exception:
            pass

    # Strategy 2: facebook-wda callable selector API: client(name=...) / client(className=...)
    if callable(client):
        try:
            selector_kwargs: dict[str, str] = {}
            if resource_id:
                selector_kwargs["name"] = resource_id
            if class_name:
                selector_kwargs["className"] = _ensure_xcui_prefix(class_name)
            sel = client(**selector_kwargs)
            get_fn = getattr(sel, "get", None)
            el = get_fn(timeout=timeout_s) if callable(get_fn) else sel
            if el is not None:
                for attr in ("text", "value"):
                    raw = getattr(el, attr, None)
                    if callable(raw):
                        raw = raw()
                    if isinstance(raw, str) and raw:
                        return raw
        except Exception:
            pass

    return None


def hydrate_truncated_elements(
    elements: list[dict],
    client: object,
    *,
    threshold_bytes: int = _WDA_SOURCE_TRUNCATION_BYTES,
) -> list[dict]:
    """Hydrate elements whose `/source` text appears truncated using `/element/<id>/text`."""
    if not elements or client is None:
        return elements
    for elem in elements:
        if not is_possibly_truncated_text(elem, threshold_bytes=threshold_bytes):
            continue
        rid = str(elem.get("name") or "").strip()
        cls = str(elem.get("type") or "").strip()
        if not rid and cls not in ("XCUIElementTypeTextView", "TextView"):
            continue
        full_text = fetch_element_full_text(
            client, resource_id=rid, class_name=cls if not rid else ""
        )
        if full_text and len(full_text) > len(str(elem.get("value") or "")):
            elem["value"] = full_text
            if not elem.get("label"):
                elem["text_hydrated"] = True
            else:
                elem["text_hydrated"] = True
    return elements


__all__ = [
    "parse_wda_source",
    "wda_node_to_universal",
    "wda_source_to_ui_nodes",
    "collect_texts",
    "match_selector",
    "find_in_source",
    "selector_to_wda_predicate",
    "extract_keyboard_state",
    "extract_window_stack",
    "is_possibly_truncated_text",
    "fetch_element_full_text",
    "hydrate_truncated_elements",
]
