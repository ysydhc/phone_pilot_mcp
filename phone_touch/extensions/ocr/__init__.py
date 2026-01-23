"""
OCR extension - Text recognition capabilities.

Contains:
- tesseract.py: Tesseract OCR integration
"""

from phone_touch.extensions.ocr.tesseract import ocr_image, find_text

__all__ = [
    "ocr_image",
    "find_text",
]
