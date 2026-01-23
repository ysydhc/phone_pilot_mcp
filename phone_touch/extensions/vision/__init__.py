"""
Vision extension - Image processing capabilities.

Contains:
- template.py: Template matching (OpenCV)
- features.py: Feature matching (SIFT)
- annotate.py: Image annotation utilities
"""

from phone_touch.extensions.vision.template import match_template
from phone_touch.extensions.vision.features import match_features_sift
from phone_touch.extensions.vision.annotate import annotate_boxes

__all__ = [
    "match_template",
    "match_features_sift",
    "annotate_boxes",
]
