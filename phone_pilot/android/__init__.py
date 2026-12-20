"""
Android platform implementation.

Implements DeviceDriver protocol using ADB and UIAutomator.

Contains:
- driver.py: AndroidDriver implementation
- adb/: ADB command utilities
"""

from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "AndroidDriver": ("phone_pilot.android.driver", "AndroidDriver"),
    "AndroidInputDriver": ("phone_pilot.android.driver", "AndroidInputDriver"),
    "AndroidScreenDriver": ("phone_pilot.android.driver", "AndroidScreenDriver"),
    "AndroidUIDriver": ("phone_pilot.android.driver", "AndroidUIDriver"),
    "AndroidAppDriver": ("phone_pilot.android.driver", "AndroidAppDriver"),
}

__all__ = [
    "AndroidDriver",
    "AndroidInputDriver",
    "AndroidScreenDriver",
    "AndroidUIDriver",
    "AndroidAppDriver",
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
