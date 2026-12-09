"""
Diff extension - Screenshot comparison capabilities.

Contains:
- screenshot.py: Screenshot diff and visual regression

All functions operate on bytes, with no platform dependencies.
"""

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "compare_screenshots": ("phone_pilot.extensions.diff.screenshot", "compare_screenshots"),
    "compute_diff_image": ("phone_pilot.extensions.diff.screenshot", "compute_diff_image"),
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
    "compare_screenshots",
    "compute_diff_image",
]
