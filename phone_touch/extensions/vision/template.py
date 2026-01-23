"""
Template matching using OpenCV.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

import cv2
import numpy as np


def _require_cv2():
    """Ensure OpenCV is available."""
    try:
        import cv2  # noqa: F811
        import numpy as np  # noqa: F811
    except Exception as e:
        raise RuntimeError(
            "OpenCV not available. Please install dependency: opencv-python-headless. "
            f"Import error: {e}"
        ) from e
    return cv2, np


@dataclass
class MatchBox:
    """Template match result box."""
    x: int
    y: int
    w: int
    h: int
    score: float
    scale: float

    @property
    def center(self) -> tuple[int, int]:
        return int(self.x + self.w / 2), int(self.y + self.h / 2)

    def to_dict(self) -> dict:
        d = asdict(self)
        cx, cy = self.center
        d["center_x"] = cx
        d["center_y"] = cy
        return d


def decode_png_to_bgr(png_bytes: bytes):
    """Decode PNG bytes to BGR numpy array."""
    cv2, np = _require_cv2()
    buf = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("failed to decode PNG via cv2.imdecode")
    return img


def encode_bgr_to_png_bytes(img_bgr) -> bytes:
    """Encode BGR numpy array to PNG bytes."""
    cv2, _ = _require_cv2()
    ok, buf = cv2.imencode(".png", img_bgr)
    if not ok:
        raise RuntimeError("failed to encode image via cv2.imencode(.png)")
    return bytes(buf)


def _crop_roi(img, roi: Optional[tuple[int, int, int, int]]):
    """Crop image to ROI. Returns (cropped_img, (offset_x, offset_y))."""
    if not roi:
        return img, (0, 0)
    x, y, w, h = roi
    x = max(0, int(x))
    y = max(0, int(y))
    w = max(1, int(w))
    h = max(1, int(h))
    return img[y : y + h, x : x + w], (x, y)


def _match_template_shape(
    *,
    screen_bgr,
    tmpl_bgr,
    threshold: float,
    roi: Optional[tuple[int, int, int, int]],
    scales: Optional[list[float]],
    max_results: int,
) -> tuple[list[MatchBox], dict]:
    """
    Shape-based template matching using adaptive thresholding.
    Completely insensitive to background color.
    """
    cv2, np = _require_cv2()
    
    screen_roi, (ox, oy) = _crop_roi(screen_bgr, roi)
    
    screen_gray = cv2.cvtColor(screen_roi, cv2.COLOR_BGR2GRAY)
    tmpl_gray = cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2GRAY)
    
    screen_bin = cv2.adaptiveThreshold(
        screen_gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 15, 5
    )
    tmpl_bin_orig = cv2.adaptiveThreshold(
        tmpl_gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 15, 5
    )
    
    tmpl_content_ratio = np.sum(tmpl_bin_orig > 0) / tmpl_bin_orig.size
    if tmpl_content_ratio < 0.01:
        return [], {"method": "shape", "error": "template_no_content"}
    
    scale_list = scales or [1.0]
    sh_, sw_ = screen_bin.shape[:2]
    candidates = []
    
    for sf in scale_list:
        th_orig, tw_orig = tmpl_bin_orig.shape[:2]
        th_ = max(1, int(th_orig * sf))
        tw_ = max(1, int(tw_orig * sf))
        
        if th_ > sh_ or tw_ > sw_:
            continue
        
        if sf != 1.0:
            tmpl_bin = cv2.resize(tmpl_bin_orig, (tw_, th_), interpolation=cv2.INTER_NEAREST)
        else:
            tmpl_bin = tmpl_bin_orig
        
        result = cv2.matchTemplate(screen_bin, tmpl_bin, cv2.TM_CCOEFF_NORMED)
        result_work = result.copy()
        
        for _ in range(max(1, int(max_results))):
            _, max_val, _, max_loc = cv2.minMaxLoc(result_work)
            
            if max_val < threshold:
                break
            
            x, y = int(max_loc[0]), int(max_loc[1])
            
            match_region = screen_bin[y:y+th_, x:x+tw_]
            content_ratio = np.sum(match_region > 0) / match_region.size
            
            if content_ratio >= tmpl_content_ratio * 0.3:
                candidates.append(MatchBox(
                    x=ox + x, y=oy + y, w=int(tw_), h=int(th_),
                    score=float(max_val), scale=float(sf)
                ))
            
            x0 = max(0, x - int(tw_ * 0.5))
            y0 = max(0, y - int(th_ * 0.5))
            x1 = min(result_work.shape[1], x + int(tw_ * 0.5))
            y1 = min(result_work.shape[0], y + int(th_ * 0.5))
            result_work[y0:y1, x0:x1] = -1.0
    
    candidates.sort(key=lambda b: float(b.score), reverse=True)
    candidates = candidates[:max(1, int(max_results))]
    
    return candidates, {"method": "shape", "threshold": threshold, "roi": roi, "scales": scale_list}


def _match_template_core(
    *,
    screen_bgr,
    tmpl_bgr,
    threshold: float,
    grayscale: bool,
    roi: Optional[tuple[int, int, int, int]],
    scales: Optional[list[float]],
    method: str,
    max_results: int,
) -> tuple[list[MatchBox], dict]:
    """
    Core template matching logic.
    
    Methods:
    - ccoeff_normed: Normalized cross-correlation coefficient (default)
    - ccorr_normed: Normalized cross-correlation
    - sqdiff_normed: Normalized squared difference
    - edge: Edge detection before matching
    - auto: Try multiple methods
    """
    cv2, _ = _require_cv2()

    screen_roi, (ox, oy) = _crop_roi(screen_bgr, roi)
    if grayscale:
        screen = cv2.cvtColor(screen_roi, cv2.COLOR_BGR2GRAY)
        tmpl0 = cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2GRAY)
    else:
        screen = screen_roi
        tmpl0 = tmpl_bgr

    m = (method or "ccoeff_normed").strip().lower()
    
    method_map = {
        "sqdiff_normed": (cv2.TM_SQDIFF_NORMED, True),
        "ccorr_normed": (cv2.TM_CCORR_NORMED, False),
        "ccoeff_normed": (cv2.TM_CCOEFF_NORMED, False),
    }
    
    if m == "edge":
        screen_edge = cv2.Canny(screen, 50, 150)
        tmpl_edge = cv2.Canny(tmpl0, 50, 150)
        cv_method = cv2.TM_CCOEFF_NORMED
        better_is_lower = False
        screen = screen_edge
        tmpl0 = tmpl_edge
        m = "edge"
    elif m == "auto":
        return _match_template_auto(
            screen_bgr=screen_bgr,
            tmpl_bgr=tmpl_bgr,
            threshold=threshold,
            grayscale=grayscale,
            roi=roi,
            scales=scales,
            max_results=max_results,
        )
    elif m in method_map:
        cv_method, better_is_lower = method_map[m]
    else:
        cv_method = cv2.TM_CCOEFF_NORMED
        better_is_lower = False
        m = "ccoeff_normed"

    scale_list = scales or [1.0]
    scale_list2: list[float] = []
    for s in scale_list:
        try:
            sf = float(s)
        except Exception:
            continue
        if sf <= 0:
            continue
        scale_list2.append(float(f"{sf:.4f}"))
    if not scale_list2:
        scale_list2 = [1.0]

    candidates: list[MatchBox] = []
    for sf in scale_list2:
        if sf == 1.0:
            tmpl = tmpl0
        else:
            tw = max(1, int(round(tmpl0.shape[1] * sf)))
            th = max(1, int(round(tmpl0.shape[0] * sf)))
            tmpl = cv2.resize(tmpl0, (tw, th), interpolation=cv2.INTER_AREA if sf < 1.0 else cv2.INTER_LINEAR)

        th_, tw_ = tmpl.shape[:2]
        sh_, sw_ = screen.shape[:2]
        if th_ > sh_ or tw_ > sw_:
            continue

        res = cv2.matchTemplate(screen, tmpl, cv_method)
        res_work = res.copy()
        for _ in range(max(1, int(max_results))):
            min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(res_work)
            if better_is_lower:
                score0 = float(min_val)
                loc = min_loc
                passed = score0 <= (1.0 - threshold)
                out_score = 1.0 - score0
            else:
                score0 = float(max_val)
                loc = max_loc
                passed = score0 >= threshold
                out_score = score0
            if not passed:
                break

            x, y = int(loc[0]), int(loc[1])
            candidates.append(MatchBox(x=ox + x, y=oy + y, w=int(tw_), h=int(th_), score=float(out_score), scale=float(sf)))

            x0 = max(0, x - int(tw_ * 0.5))
            y0 = max(0, y - int(th_ * 0.5))
            x1 = min(res_work.shape[1], x + int(tw_ * 0.5))
            y1 = min(res_work.shape[0], y + int(th_ * 0.5))
            res_work[y0:y1, x0:x1] = (1.0 if better_is_lower else -1.0)

    candidates.sort(key=lambda b: float(b.score), reverse=True)
    candidates = candidates[: max(1, int(max_results))]

    return candidates, {"method": m, "scales": scale_list2, "roi": roi, "grayscale": bool(grayscale), "threshold": float(threshold)}


def _match_template_auto(
    *,
    screen_bgr,
    tmpl_bgr,
    threshold: float,
    grayscale: bool,
    roi: Optional[tuple[int, int, int, int]],
    scales: Optional[list[float]],
    max_results: int,
) -> tuple[list[MatchBox], dict]:
    """
    Auto mode: try multiple methods and pick the best result.
    """
    cv2, _ = _require_cv2()
    
    # 1. Standard ccoeff_normed
    matches, meta = _match_template_core(
        screen_bgr=screen_bgr,
        tmpl_bgr=tmpl_bgr,
        threshold=threshold,
        grayscale=grayscale,
        roi=roi,
        scales=scales or [1.0],
        method="ccoeff_normed",
        max_results=max_results,
    )
    
    if matches and matches[0].score >= threshold:
        meta["auto_method_used"] = "ccoeff_normed"
        return matches, meta
    
    # 2. Multi-scale ccoeff_normed
    multi_scales = [0.9, 0.95, 1.0, 1.05, 1.1, 1.15, 1.2, 1.25]
    lower_threshold = threshold * 0.5
    
    matches, meta = _match_template_core(
        screen_bgr=screen_bgr,
        tmpl_bgr=tmpl_bgr,
        threshold=lower_threshold,
        grayscale=grayscale,
        roi=roi,
        scales=multi_scales,
        method="ccoeff_normed",
        max_results=max_results,
    )
    
    if matches and matches[0].score >= lower_threshold:
        meta["auto_method_used"] = "ccoeff_normed_multiscale"
        return matches, meta
    
    # 3. Edge detection + multi-scale
    edge_matches, edge_meta = _match_template_core(
        screen_bgr=screen_bgr,
        tmpl_bgr=tmpl_bgr,
        threshold=lower_threshold * 0.6,
        grayscale=grayscale,
        roi=roi,
        scales=multi_scales,
        method="edge",
        max_results=max_results,
    )
    
    if edge_matches:
        edge_meta["auto_method_used"] = "edge_multiscale"
        return edge_matches, edge_meta
    
    # 4. Shape matching
    shape_matches, shape_meta = _match_template_shape(
        screen_bgr=screen_bgr,
        tmpl_bgr=tmpl_bgr,
        threshold=lower_threshold * 0.8,
        roi=roi,
        scales=multi_scales,
        max_results=max_results,
    )
    
    if shape_matches:
        shape_meta["auto_method_used"] = "shape"
        return shape_matches, shape_meta
    
    return [], {"method": "auto", "auto_method_used": "none", "threshold": threshold, "roi": roi}


def match_template(
    screen_bytes: bytes,
    template_bytes: bytes,
    *,
    threshold: float = 0.85,
    grayscale: bool = True,
    roi: Optional[tuple[int, int, int, int]] = None,
    scales: Optional[list[float]] = None,
    method: str = "ccoeff_normed",
    max_results: int = 5,
) -> dict:
    """
    Template matching on image bytes.
    
    Args:
        screen_bytes: Screenshot PNG bytes
        template_bytes: Template image PNG bytes
        threshold: Match threshold (0.0-1.0)
        grayscale: Convert to grayscale before matching
        roi: Region of interest (x, y, w, h)
        scales: List of scales to try for multi-scale matching
        method: Matching method (ccoeff_normed, ccorr_normed, sqdiff_normed, edge, auto)
        max_results: Maximum number of matches to return
        
    Returns:
        {
            "ok": bool,
            "count": int,
            "matches": [{"x", "y", "w", "h", "score", "scale", "center_x", "center_y"}],
            "method": str,
            ...
        }
    """
    try:
        thr = float(threshold)
        thr = max(0.0, min(1.0, thr))
    except Exception:
        thr = 0.85

    try:
        screen_bgr = decode_png_to_bgr(screen_bytes)
        tmpl_bgr = decode_png_to_bgr(template_bytes)
    except Exception as e:
        return {"ok": False, "error": "decode_failed", "detail": str(e)}

    matches, meta = _match_template_core(
        screen_bgr=screen_bgr,
        tmpl_bgr=tmpl_bgr,
        threshold=thr,
        grayscale=bool(grayscale),
        roi=roi,
        scales=scales,
        method=method,
        max_results=int(max_results),
    )

    return {
        "ok": True,
        **meta,
        "count": len(matches),
        "matches": [m.to_dict() for m in matches],
    }
