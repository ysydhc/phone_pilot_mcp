"""
Screenshot diff and visual regression.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

from typing import Optional


def compare_screenshots(
    baseline_bytes: bytes,
    current_bytes: bytes,
    *,
    mask_regions: Optional[list[dict]] = None,
    threshold: float = 0.95,
) -> dict:
    """
    Compare two screenshots for visual regression.
    
    Args:
        baseline_bytes: Baseline image PNG bytes
        current_bytes: Current image PNG bytes
        mask_regions: List of regions to ignore: [{"x", "y", "w", "h"}]
        threshold: Similarity threshold (0.0-1.0)
        
    Returns:
        {
            "ok": bool,
            "match": bool,
            "similarity": float,
            "histogram_similarity": float,
            "pixel_similarity": float,
            "diff_image": bytes (optional),
            ...
        }
    """
    # TODO: Migrate from android_tool.screenshot_diff in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")
