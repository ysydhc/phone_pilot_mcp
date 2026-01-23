"""
Template matching using OpenCV.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

from typing import Optional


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
    # TODO: Migrate from android_tool.vision in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")
