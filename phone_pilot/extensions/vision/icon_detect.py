"""0-LLM Pure Graphic Icon Candidate Detector (``icon_detect``).

Bridges the pure-graphic fast-path gap on ``<canvas>``, WebView, game HUDs, and
rewarded-video ad overlays where controls have ``text=""`` and ``content-desc=""``
(invisible to both UIAutomator/WDA text matchers and Tesseract OCR).

Pipeline (<20ms on 1080p screenshots, zero VLM tokens):
1. Decode screenshot via OpenCV (or PIL fallback) and downscale to <=1080px max side.
2. Compute Canny edges + small morphological close so multi-stroke glyphs
   (``×``, ``☰``, ``⋮``, ``⚙``, ``<``) coalesce into compact connected components.
3. Filter by physical mobile icon proportions, edge density, and local contrast,
   excluding status-bar clock/battery noise and existing UIA/OCR bounding boxes.
4. Classify common geometric icon archetypes (``close_x``, ``menu``, ``more``,
   ``back``) or tag by screen region (``[icon:top-right]``, etc.).
"""

from __future__ import annotations

import io
from typing import Any, Sequence

BBox = tuple[int, int, int, int]


def _iou(a: BBox, b: BBox) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(area_a + area_b - inter)


def _point_in_box(cx: int, cy: int, b: BBox, pad: int = 4) -> bool:
    return (b[0] - pad) <= cx <= (b[2] + pad) and (b[1] - pad) <= cy <= (b[3] + pad)


def _region_tag(cx: int, cy: int, w: int, h: int) -> str:
    v_part = "top" if cy < h * 0.22 else ("bottom" if cy > h * 0.78 else "mid")
    h_part = "left" if cx < w * 0.28 else ("right" if cx > w * 0.72 else "center")
    return f"{v_part}-{h_part}"


def _classify_icon_patch(gray_patch: Any, cx: int, cy: int, full_w: int, full_h: int) -> tuple[str, float]:
    """Classify a grayscale icon patch using border-relative foreground binarization."""
    import numpy as np

    ph, pw = gray_patch.shape[:2]
    if ph < 8 or pw < 8:
        return ("icon", 0.50)

    patch_f = gray_patch.astype(np.float32)
    border_pixels = np.concatenate(
        [patch_f[0, :], patch_f[-1, :], patch_f[:, 0], patch_f[:, -1]]
    )
    bg_val = float(np.median(border_pixels))
    diff = np.abs(patch_f - bg_val)
    thresh = max(22.0, float(diff.max()) * 0.35)
    binary = (diff >= thresh).astype(np.float32)

    # Trim empty margin rows/cols inside candidate box for crisp geometry analysis
    ys_nz, xs_nz = np.where(binary > 0)
    if len(ys_nz) >= 6:
        binary = binary[ys_nz.min() : ys_nz.max() + 1, xs_nz.min() : xs_nz.max() + 1]
        ph, pw = binary.shape[:2]
    if ph < 6 or pw < 6:
        return (_region_tag(cx, cy, full_w, full_h), 0.55)

    fill = float(binary.mean())
    aspect = pw / float(max(1, ph))

    # 1. Diagonal X ("×") close icon: high foreground energy on both diagonals, sparse cardinal midpoints
    if 0.68 <= aspect <= 1.45 and ph >= 10 and pw >= 10:
        n_pts = min(max(ph, pw), 28)
        ys = np.linspace(0, ph - 1, num=n_pts).astype(int)
        xs_main = np.linspace(0, pw - 1, num=n_pts).astype(int)
        xs_anti = (pw - 1) - xs_main
        band = max(1, min(ph, pw) // 10)
        d1_hits = 0.0
        d2_hits = 0.0
        for y_i, x1_i, x2_i in zip(ys, xs_main, xs_anti):
            y0, y1 = max(0, y_i - band), min(ph, y_i + band + 1)
            d1_hits += float(binary[y0:y1, max(0, x1_i - band) : min(pw, x1_i + band + 1)].max())
            d2_hits += float(binary[y0:y1, max(0, x2_i - band) : min(pw, x2_i + band + 1)].max())
        d1_ratio = d1_hits / float(n_pts)
        d2_ratio = d2_hits / float(n_pts)
        c_y0, c_y1 = max(0, ph // 2 - band - 1), min(ph, ph // 2 + band + 2)
        c_x0, c_x1 = max(0, pw // 2 - band - 1), min(pw, pw // 2 + band + 2)
        center_active = bool(binary[c_y0:c_y1, c_x0:c_x1].max() > 0)
        mid_top = float(binary[: max(2, ph // 4), pw // 3 : max(pw // 3 + 1, 2 * pw // 3)].mean())
        mid_bot = float(binary[min(ph - 2, 3 * ph // 4) :, pw // 3 : max(pw // 3 + 1, 2 * pw // 3)].mean())
        mid_left = float(binary[ph // 3 : max(ph // 3 + 1, 2 * ph // 3), : max(2, pw // 4)].mean())
        mid_right = float(binary[ph // 3 : max(ph // 3 + 1, 2 * ph // 3), min(pw - 2, 3 * pw // 4) :].mean())
        if (
            d1_ratio >= 0.70
            and d2_ratio >= 0.70
            and center_active
            and (mid_top + mid_bot + mid_left + mid_right) < 0.80
        ):
            in_corner = cy < full_h * 0.30 and (cx > full_w * 0.68 or cx < full_w * 0.32)
            return ("close_x", 0.92 if in_corner else 0.80)

    # 2. Hamburger menu ("☰"): 3 horizontal solid foreground bands separated by clean gaps
    row_proj = binary.mean(axis=1)
    active_rows = row_proj > 0.55
    bands = 0
    in_band = False
    for val in active_rows:
        if val and not in_band:
            bands += 1
            in_band = True
        elif not val:
            in_band = False
    if bands == 3 and 0.65 <= aspect <= 2.10 and fill < 0.72:
        return ("menu", 0.86)

    # 3. Overflow 3-dots ("⋮" or "⋯")
    if (0.15 <= aspect <= 0.62 or 1.60 <= aspect <= 5.0) and fill < 0.60:
        proj = binary.mean(axis=1) if ph >= pw else binary.mean(axis=0)
        peaks = 0
        active = False
        for v in proj > 0.25:
            if v and not active:
                peaks += 1
                active = True
            elif not v:
                active = False
        if peaks == 3:
            return ("more", 0.82)

    # 4. Left-header back chevron ("<")
    if cx < full_w * 0.20 and cy < full_h * 0.18 and 0.35 <= aspect <= 1.25:
        left_half = float(binary[ph // 4 : 3 * ph // 4, : max(1, pw // 2)].mean())
        if left_half > 0.12:
            return ("back", 0.76)

    return (_region_tag(cx, cy, full_w, full_h), 0.62)


def detect_pure_graphic_icons(
    image_bytes: bytes,
    *,
    existing_elements: Sequence[dict[str, Any]] | None = None,
    roi: BBox | None = None,
    max_icons: int = 12,
    include_status_bar: bool = False,
) -> list[dict[str, Any]]:
    """Detect unlabelled pure-graphic icon buttons from raw PNG/JPEG bytes in <20ms."""
    if not image_bytes or len(image_bytes) < 64:
        return []
    try:
        import cv2
        import numpy as np
    except ImportError:
        return []

    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    gray_full = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray_full is None or gray_full.size == 0:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as im:
            gray_full = np.asarray(im.convert("L"), dtype=np.uint8)

    full_h, full_w = gray_full.shape[:2]
    if full_w < 64 or full_h < 64:
        return []

    ox, oy = 0, 0
    work = gray_full
    if roi is not None:
        rx1 = max(0, min(full_w - 1, int(roi[0])))
        ry1 = max(0, min(full_h - 1, int(roi[1])))
        rx2 = max(rx1 + 1, min(full_w, int(roi[2])))
        ry2 = max(ry1 + 1, min(full_h, int(roi[3])))
        ox, oy = rx1, ry1
        work = gray_full[ry1:ry2, rx1:rx2]

    wh, ww = work.shape[:2]
    scale = 1.0
    max_side = max(wh, ww)
    if max_side > 1080:
        scale = 1080.0 / float(max_side)
        work_small = cv2.resize(
            work,
            (max(1, int(round(ww * scale))), max(1, int(round(wh * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        work_small = work

    edges = cv2.Canny(work_small, 55, 150)
    # Coalesce multi-stroke glyphs (3-bar hamburger, 3-dot overflow, X strokes) into one icon box
    k_size = max(9, int(round(min(work_small.shape[:2]) * 0.032))) | 1
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k_size, k_size))
    merged_edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(merged_edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_dim = min(full_w, full_h)
    min_side_px = max(16, int(round(min_dim * 0.020)))
    max_side_px = max(48, int(round(min_dim * 0.16)))

    existing_boxes: list[tuple[BBox, bool]] = []
    for el in existing_elements or ():
        if not isinstance(el, dict):
            continue
        b = el.get("bounds")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            el_lbl = str(el.get("label") or el.get("text") or "").strip()
            is_tiny_ocr_glyph = (
                el.get("source") == "ocr_fallback" and len(el_lbl) <= 2
            )
            existing_boxes.append(((int(b[0]), int(b[1]), int(b[2]), int(b[3])), is_tiny_ocr_glyph))

    raw_candidates: list[tuple[float, BBox, str, str]] = []
    inv_scale = 1.0 / scale
    for cnt in contours:
        sx, sy, sw, sh = cv2.boundingRect(cnt)
        px1 = ox + int(round(sx * inv_scale))
        py1 = oy + int(round(sy * inv_scale))
        px2 = min(full_w, ox + int(round((sx + sw) * inv_scale)))
        py2 = min(full_h, oy + int(round((sy + sh) * inv_scale)))
        bw, bh = px2 - px1, py2 - py1
        if bw < min_side_px or bh < min_side_px or bw > max_side_px or bh > max_side_px:
            continue
        aspect = bw / float(max(1, bh))
        if not (0.22 <= aspect <= 3.8):
            continue

        cx, cy = (px1 + px2) // 2, (py1 + py2) // 2
        if not include_status_bar and roi is None and cy < full_h * 0.036:
            continue
        if roi is None and cy > full_h * 0.975:
            continue

        patch_gray = gray_full[py1:py2, px1:px2]
        if patch_gray.size == 0 or float(patch_gray.std()) < 16.0:
            continue

        edge_crop = edges[sy : sy + sh, sx : sx + sw]
        edge_density = float((edge_crop > 0).mean()) if edge_crop.size > 0 else 0.0
        if not (0.04 <= edge_density <= 0.88):
            continue

        cand_box: BBox = (px1, py1, px2, py2)
        # Expand patch slightly by 2px so border pixels sample true surrounding background
        pad_b = 2
        patch_with_bg = gray_full[
            max(0, py1 - pad_b) : min(full_h, py2 + pad_b),
            max(0, px1 - pad_b) : min(full_w, px2 + pad_b),
        ]
        kind, conf = _classify_icon_patch(patch_with_bg, cx, cy, full_w, full_h)
        is_named_archetype = kind in ("close_x", "menu", "more", "back")

        # Skip if already covered by an existing UIA/OCR element (ignore giant containers,
        # and never let 1-2 char OCR noise like 'X'/'=' suppress named icon archetypes!)
        overlapped = False
        for eb, is_tiny_ocr in existing_boxes:
            if is_tiny_ocr and is_named_archetype:
                continue
            eb_area = (eb[2] - eb[0]) * (eb[3] - eb[1])
            if eb_area > full_w * full_h * 0.35:
                continue
            if _iou(cand_box, eb) >= 0.20 or _point_in_box(cx, cy, eb, pad=2):
                overlapped = True
                break
        if overlapped:
            continue

        # Boost named semantic archetypes over generic region icons
        rank_score = conf + (0.20 if is_named_archetype else 0.0)
        raw_candidates.append((rank_score, cand_box, kind, f"[icon:{kind}]"))

    raw_candidates.sort(key=lambda item: item[0], reverse=True)
    kept: list[dict[str, Any]] = []
    kept_boxes: list[BBox] = []
    for score, box, kind, label in raw_candidates:
        if any(_iou(box, kb) >= 0.25 for kb in kept_boxes):
            continue
        kept_boxes.append(box)
        cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
        kept.append(
            {
                "index": len(kept),
                "type": "icon",
                "icon_kind": kind,
                "label": label,
                "center": [cx, cy],
                "bounds": [box[0], box[1], box[2], box[3]],
                "clickable": True,
                "scrollable": False,
                "resource_id": "",
                "ui_source": "icon_cv",
                "confidence": round(min(0.99, float(score)), 3),
            }
        )
        if len(kept) >= max(1, int(max_icons)):
            break

    kept.sort(key=lambda e: (e["center"][1], e["center"][0]))
    for idx, item in enumerate(kept):
        item["index"] = idx
    return kept
