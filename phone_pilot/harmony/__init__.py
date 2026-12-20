"""
HarmonyOS platform implementation.

Primary engine: hmdriver2 (uitest daemon + socket).
Fallback: raw HDC commands for basic operations.
"""

from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "HarmonyDriver": ("phone_pilot.harmony.driver", "HarmonyDriver"),
    "get_hmdriver": ("phone_pilot.harmony.hmdriver_bridge", "get_hmdriver"),
    "has_hmdriver": ("phone_pilot.harmony.hmdriver_bridge", "has_hmdriver"),
    "reset_hmdriver": ("phone_pilot.harmony.hmdriver_bridge", "reset_hmdriver"),
    "is_hmdriver_available": (
        "phone_pilot.harmony.hmdriver_bridge",
        "is_hmdriver_available",
    ),
}

__all__ = [
    "HarmonyDriver",
    "get_hmdriver",
    "has_hmdriver",
    "reset_hmdriver",
    "is_hmdriver_available",
]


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
