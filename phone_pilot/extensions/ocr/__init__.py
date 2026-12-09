"""
OCR extension - Text recognition capabilities.

Contains:
- tesseract.py: Tesseract OCR integration (CLI-based)

All functions operate on bytes, with no platform dependencies.
Requires tesseract CLI to be installed on host.
"""

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "ocr_image": ("phone_pilot.extensions.ocr.tesseract", "ocr_image"),
    "find_text": ("phone_pilot.extensions.ocr.tesseract", "find_text"),
    "ocr_and_find": ("phone_pilot.extensions.ocr.tesseract", "ocr_and_find"),
    "OCRBox": ("phone_pilot.extensions.ocr.tesseract", "OCRBox"),
}


def __getattr__(name: str):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod = importlib.import_module(target[0])
    val = getattr(mod, target[1])
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))

__all__ = [
    "ocr_image",
    "find_text",
    "ocr_and_find",
    "OCRBox",
]
