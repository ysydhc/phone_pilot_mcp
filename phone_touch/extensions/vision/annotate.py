"""
Image annotation utilities.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

from typing import Optional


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
    # TODO: Migrate from android_tool.vision in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")
