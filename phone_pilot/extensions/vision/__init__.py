"""
Vision extension - Image processing capabilities.

Contains:
- template.py: Template matching (OpenCV)
- features.py: Feature matching (SIFT)
- annotate.py: Image annotation utilities
- crop.py: Image cropping utilities

All functions operate on bytes, with no platform dependencies.
"""

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "match_template": ("phone_pilot.extensions.vision.template", "match_template"),
    "decode_png_to_bgr": ("phone_pilot.extensions.vision.template", "decode_png_to_bgr"),
    "encode_bgr_to_png_bytes": ("phone_pilot.extensions.vision.template", "encode_bgr_to_png_bytes"),
    "MatchBox": ("phone_pilot.extensions.vision.template", "MatchBox"),
    "match_features_sift": ("phone_pilot.extensions.vision.features", "match_features_sift"),
    "annotate_boxes": ("phone_pilot.extensions.vision.annotate", "annotate_boxes"),
    "is_mostly_black": ("phone_pilot.extensions.vision.annotate", "is_mostly_black"),
    "Box": ("phone_pilot.extensions.vision.annotate", "Box"),
    "crop_image_file": ("phone_pilot.extensions.vision.crop", "crop_image_file"),
    "crop_image_bytes": ("phone_pilot.extensions.vision.crop", "crop_image_bytes"),
    "extract_red_box_crop": ("phone_pilot.extensions.vision.markup", "extract_red_box_crop"),
    "VisionGroundingClient": ("phone_pilot.extensions.vision.grounding", "VisionGroundingClient"),
    "VisionGroundingConfig": ("phone_pilot.extensions.vision.grounding", "VisionGroundingConfig"),
    "GroundingResult": ("phone_pilot.extensions.vision.grounding", "GroundingResult"),
    "denormalize_box": ("phone_pilot.extensions.vision.grounding", "denormalize_box"),
    "parse_vlm_grounding_response": (
        "phone_pilot.extensions.vision.grounding",
        "parse_vlm_grounding_response",
    ),
    "VisionAnchorCache": ("phone_pilot.extensions.vision.cache", "VisionAnchorCache"),
    "CachedAnchorHit": ("phone_pilot.extensions.vision.cache", "CachedAnchorHit"),
    "get_vision_anchor_cache": ("phone_pilot.extensions.vision.cache", "get_vision_anchor_cache"),
    "make_cache_key": ("phone_pilot.extensions.vision.cache", "make_cache_key"),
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
    # Crop
    "crop_image_file",
    "crop_image_bytes",
    # Markup
    "extract_red_box_crop",
    # Vision Grounding
    "VisionGroundingClient",
    "VisionGroundingConfig",
    "GroundingResult",
    "denormalize_box",
    "parse_vlm_grounding_response",
    # Vision Anchor Cache
    "VisionAnchorCache",
    "CachedAnchorHit",
    "get_vision_anchor_cache",
    "make_cache_key",
]
