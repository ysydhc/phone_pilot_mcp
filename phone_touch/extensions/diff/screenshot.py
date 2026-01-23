"""
Screenshot diff and visual regression.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations

from typing import Optional

import cv2
import numpy as np

from phone_touch.extensions.vision.template import decode_png_to_bgr, encode_bgr_to_png_bytes


def _apply_mask(image: np.ndarray, mask_regions: list[dict]) -> np.ndarray:
    """
    Apply mask regions to image (set masked areas to black).
    
    Args:
        image: Input image (numpy array)
        mask_regions: List of mask region dicts [{"x", "y", "w", "h"}]
    
    Returns:
        Masked image
    """
    if not mask_regions:
        return image
    
    masked = image.copy()
    for region in mask_regions:
        x = int(region.get("x", 0))
        y = int(region.get("y", 0))
        w = int(region.get("w", 0))
        h = int(region.get("h", 0))
        if w > 0 and h > 0:
            masked[y:y+h, x:x+w] = 0
    
    return masked


def _compute_similarity(img1: np.ndarray, img2: np.ndarray) -> dict:
    """
    Compute similarity between two images using multiple methods.
    
    Returns dict with individual scores and combined score.
    """
    # Ensure same size
    if img1.shape != img2.shape:
        img2 = cv2.resize(img2, (img1.shape[1], img1.shape[0]))
    
    # Convert to grayscale
    gray1 = cv2.cvtColor(img1, cv2.COLOR_BGR2GRAY) if len(img1.shape) == 3 else img1
    gray2 = cv2.cvtColor(img2, cv2.COLOR_BGR2GRAY) if len(img2.shape) == 3 else img2
    
    # Method 1: Histogram comparison
    hist1 = cv2.calcHist([gray1], [0], None, [256], [0, 256])
    hist2 = cv2.calcHist([gray2], [0], None, [256], [0, 256])
    cv2.normalize(hist1, hist1)
    cv2.normalize(hist2, hist2)
    hist_similarity = cv2.compareHist(hist1, hist2, cv2.HISTCMP_CORREL)
    
    # Method 2: Pixel-wise comparison
    diff = cv2.absdiff(gray1, gray2)
    threshold = 30  # Allow some tolerance
    similar_pixels = np.sum(diff < threshold)
    total_pixels = diff.size
    pixel_similarity = similar_pixels / total_pixels
    
    # Method 3: Template matching score
    result = cv2.matchTemplate(gray1, gray2, cv2.TM_CCOEFF_NORMED)
    template_similarity = float(np.max(result))
    
    # Combined score (weighted average)
    combined = (
        0.3 * max(0, hist_similarity) +
        0.4 * pixel_similarity +
        0.3 * max(0, template_similarity)
    )
    
    return {
        "histogram_similarity": round(max(0, hist_similarity), 4),
        "pixel_similarity": round(pixel_similarity, 4),
        "template_similarity": round(max(0, template_similarity), 4),
        "combined": round(min(1.0, max(0.0, combined)), 4),
    }


def _compute_diff_image(img1: np.ndarray, img2: np.ndarray) -> np.ndarray:
    """
    Compute visual diff between two images.
    Returns an image highlighting differences in red.
    """
    if img1.shape != img2.shape:
        img2 = cv2.resize(img2, (img1.shape[1], img1.shape[0]))
    
    gray1 = cv2.cvtColor(img1, cv2.COLOR_BGR2GRAY) if len(img1.shape) == 3 else img1
    gray2 = cv2.cvtColor(img2, cv2.COLOR_BGR2GRAY) if len(img2.shape) == 3 else img2
    
    diff = cv2.absdiff(gray1, gray2)
    _, thresh = cv2.threshold(diff, 30, 255, cv2.THRESH_BINARY)
    
    output = img1.copy() if len(img1.shape) == 3 else cv2.cvtColor(img1, cv2.COLOR_GRAY2BGR)
    output[thresh > 0] = [0, 0, 255]  # BGR red
    
    return output


def compare_screenshots(
    baseline_bytes: bytes,
    current_bytes: bytes,
    *,
    mask_regions: Optional[list[dict]] = None,
    threshold: float = 0.95,
    return_diff_image: bool = False,
) -> dict:
    """
    Compare two screenshots for visual regression.
    
    Args:
        baseline_bytes: Baseline image PNG bytes
        current_bytes: Current image PNG bytes
        mask_regions: List of regions to ignore: [{"x", "y", "w", "h"}]
        threshold: Similarity threshold (0.0-1.0)
        return_diff_image: Include diff image bytes in result
        
    Returns:
        {
            "ok": bool,
            "match": bool,  # True if similarity >= threshold
            "similarity": float,  # Combined similarity score
            "histogram_similarity": float,
            "pixel_similarity": float,
            "template_similarity": float,
            "threshold": float,
            "diff_image": bytes (optional, if return_diff_image=True),
        }
    """
    try:
        baseline_img = decode_png_to_bgr(baseline_bytes)
        current_img = decode_png_to_bgr(current_bytes)
    except Exception as e:
        return {"ok": False, "error": "decode_failed", "detail": str(e), "match": False}
    
    # Apply masks
    mask_regions = mask_regions or []
    baseline_masked = _apply_mask(baseline_img, mask_regions)
    current_masked = _apply_mask(current_img, mask_regions)
    
    # Compute similarity
    similarity_result = _compute_similarity(baseline_masked, current_masked)
    
    combined = similarity_result["combined"]
    match = combined >= threshold
    
    result = {
        "ok": True,
        "match": match,
        "similarity": combined,
        "histogram_similarity": similarity_result["histogram_similarity"],
        "pixel_similarity": similarity_result["pixel_similarity"],
        "template_similarity": similarity_result["template_similarity"],
        "threshold": threshold,
        "mask_regions": mask_regions,
    }
    
    # Add diff image if requested
    if return_diff_image:
        diff_img = _compute_diff_image(baseline_masked, current_masked)
        result["diff_image"] = encode_bgr_to_png_bytes(diff_img)
    
    return result


def compute_diff_image(
    baseline_bytes: bytes,
    current_bytes: bytes,
    *,
    mask_regions: Optional[list[dict]] = None,
) -> bytes:
    """
    Generate visual diff image between two screenshots.
    
    Args:
        baseline_bytes: Baseline image PNG bytes
        current_bytes: Current image PNG bytes
        mask_regions: List of regions to ignore
        
    Returns:
        Diff image PNG bytes with differences highlighted in red
    """
    baseline_img = decode_png_to_bgr(baseline_bytes)
    current_img = decode_png_to_bgr(current_bytes)
    
    mask_regions = mask_regions or []
    baseline_masked = _apply_mask(baseline_img, mask_regions)
    current_masked = _apply_mask(current_img, mask_regions)
    
    diff_img = _compute_diff_image(baseline_masked, current_masked)
    return encode_bgr_to_png_bytes(diff_img)
