"""
Vision extension - Image processing capabilities.

Contains:
- template.py: Template matching (OpenCV)
- features.py: Feature matching (SIFT)
- annotate.py: Image annotation utilities

All functions operate on bytes, with no platform dependencies.
"""

from phone_touch.extensions.vision.template import (
    match_template,
    decode_png_to_bgr,
    encode_bgr_to_png_bytes,
    MatchBox,
)
from phone_touch.extensions.vision.features import match_features_sift
from phone_touch.extensions.vision.annotate import annotate_boxes, is_mostly_black, Box

__all__ = [
    # Template matching
    "match_template",
    "decode_png_to_bgr",
    "encode_bgr_to_png_bytes",
    "MatchBox",
    # Feature matching
    "match_features_sift",
    # Annotation
    "annotate_boxes",
    "is_mostly_black",
    "Box",
]
