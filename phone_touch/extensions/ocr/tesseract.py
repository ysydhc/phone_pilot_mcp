"""
Tesseract OCR integration.

Platform-agnostic: operates on bytes, no device dependencies.
"""

from __future__ import annotations


def ocr_image(
    image_bytes: bytes,
    *,
    lang: str = "eng",
    psm: int = 6,
) -> list[dict]:
    """
    Run OCR on image bytes.
    
    Args:
        image_bytes: Image PNG bytes
        lang: Tesseract language code
        psm: Page segmentation mode
        
    Returns:
        List of OCR boxes: [{"text", "x", "y", "w", "h", "conf", "center_x", "center_y"}]
    """
    # TODO: Migrate from android_tool.ocr in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")


def find_text(
    boxes: list[dict],
    query: str,
    *,
    exact: bool = False,
    case_sensitive: bool = False,
    limit: int = 10,
) -> list[dict]:
    """
    Find text in OCR results.
    
    Args:
        boxes: OCR boxes from ocr_image()
        query: Text to search for
        exact: Require exact match
        case_sensitive: Case-sensitive matching
        limit: Maximum results
        
    Returns:
        List of matching boxes sorted by confidence
    """
    # TODO: Migrate from android_tool.ocr in Phase 2
    raise NotImplementedError("Will be implemented in Phase 2")
