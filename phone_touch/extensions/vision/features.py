"""
Feature matching using SIFT.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations


def match_features_sift(
    screen_bytes: bytes,
    template_bytes: bytes,
    *,
    ratio_thresh: float = 0.7,
    min_inliers: int = 4,
) -> dict:
    """
    SIFT feature matching on image bytes.
    
    Args:
        screen_bytes: Screenshot PNG bytes
        template_bytes: Template image PNG bytes
        ratio_thresh: Lowe's ratio test threshold
        min_inliers: Minimum inliers for valid match
        
    Returns:
        {
            "ok": bool,
            "found": bool,
            "match": {"x", "y", "w", "h", "center_x", "center_y"} or None,
            "inliers": int,
            ...
        }
    """
    # TODO: Migrate from android_tool.vision in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")
