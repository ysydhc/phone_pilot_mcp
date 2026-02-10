"""
Image annotation utilities.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, asdict
from typing import Optional

import cv2

from phone_pilot.extensions.vision.template import decode_png_to_bgr, encode_bgr_to_png_bytes


@dataclass
class Box:
    """Generic box with optional label for annotation."""
    x: int
    y: int
    w: int
    h: int
    label: Optional[str] = None

    @property
    def center(self) -> tuple[int, int]:
        return int(self.x + self.w / 2), int(self.y + self.h / 2)

    def to_dict(self) -> dict:
        d = asdict(self)
        cx, cy = self.center
        d["center_x"] = cx
        d["center_y"] = cy
        return d


def annotate_boxes(
    image_bytes: bytes,
    boxes: list[dict],
    *,
    color: tuple[int, int, int] = (0, 200, 255),
    thickness: int = 3,
) -> bytes:
    """
    Draw labeled boxes on an image.
    
    Args:
        image_bytes: Image PNG bytes
        boxes: List of box dicts with keys: x, y, w, h, label (optional)
        color: BGR color tuple
        thickness: Line thickness
        
    Returns:
        Annotated image PNG bytes
    """
    img_bgr = decode_png_to_bgr(image_bytes)
    
    out_boxes: list[Box] = []
    for i, b in enumerate(boxes or []):
        if not isinstance(b, dict):
            continue
        try:
            x = int(b.get("x", 0))
            y = int(b.get("y", 0))
            w = int(b.get("w", 0))
            h = int(b.get("h", 0))
        except Exception:
            continue
        if w <= 0 or h <= 0:
            continue
        label = b.get("label")
        if label is None:
            label = f"#{i}"
        out_boxes.append(Box(x=x, y=y, w=w, h=h, label=str(label)))
    
    annotated = _annotate_boxes_on_bgr(img_bgr, out_boxes, color=color, thickness=thickness)
    return encode_bgr_to_png_bytes(annotated)


def _annotate_boxes_on_bgr(
    img_bgr,
    boxes: list[Box],
    color: tuple[int, int, int] = (0, 200, 255),
    thickness: int = 3,
):
    """Draw labeled rectangles on an in-memory BGR image."""
    vis = img_bgr.copy()
    for i, b in enumerate(boxes):
        x1, y1 = int(b.x), int(b.y)
        x2, y2 = int(b.x + b.w), int(b.y + b.h)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, thickness)
        label = (b.label or f"#{i}").strip()
        ty = y1 - 10 if y1 - 10 > 20 else (y2 + 25)
        # Draw text with black outline
        cv2.putText(vis, label, (x1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(vis, label, (x1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2, cv2.LINE_AA)
    return vis


def annotate_boxes_on_image_file(
    *,
    image_path: str,
    boxes: list[dict],
) -> dict:
    """
    本地图片标注 box，返回标注 PNG bytes。
    Draw boxes on a local image and return annotated PNG bytes.

    用法/Usage:
    - annotate_boxes_on_image_file(image_path="x.png", boxes=[{"x":1,"y":2,"w":3,"h":4,"label":"#0"}])

    返回/Returns:
    - ok, image_path, boxes, annotated_png
    """
    p = pathlib.Path(str(image_path)).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "image_not_found", "image_path": str(p)}
    img = cv2.imread(str(p), cv2.IMREAD_COLOR)
    if img is None:
        return {"ok": False, "error": "failed_to_read_image", "image_path": str(p)}
    out_boxes: list[Box] = []
    for i, b in enumerate(boxes or []):
        if not isinstance(b, dict):
            continue
        try:
            x = int(b.get("x", 0))
            y = int(b.get("y", 0))
            w = int(b.get("w", 0))
            h = int(b.get("h", 0))
        except Exception:
            continue
        if w <= 0 or h <= 0:
            continue
        label = b.get("label")
        if label is None:
            # Provide a default label for convenience
            label = f"#{i}"
        out_boxes.append(Box(x=x, y=y, w=w, h=h, label=str(label)))
    annotated = _annotate_boxes_on_bgr(img, out_boxes)
    png = encode_bgr_to_png_bytes(annotated)
    return {"ok": True, "image_path": str(p), "count": len(out_boxes), "boxes": [b.to_dict() for b in out_boxes], "annotated_png": png}


def is_mostly_black(
    image_bytes: bytes,
    *,
    mean_thresh: float = 6.0,
    ratio_thresh: float = 0.985,
) -> dict:
    """
    Check if an image is mostly black (e.g., locked screen).
    
    Args:
        image_bytes: Image PNG bytes
        mean_thresh: Mean grayscale threshold
        ratio_thresh: Dark pixel ratio threshold
        
    Returns:
        {
            "is_black": bool,
            "mean_gray": float,
            "dark_ratio": float,
        }
    """
    img_bgr = decode_png_to_bgr(image_bytes)
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    
    import numpy as np
    mean = float(gray.mean())
    dark_ratio = float((gray < 10).mean())
    
    is_black = (mean <= float(mean_thresh) and dark_ratio >= float(ratio_thresh))
    
    return {
        "is_black": is_black,
        "mean_gray": mean,
        "dark_ratio": dark_ratio,
    }
