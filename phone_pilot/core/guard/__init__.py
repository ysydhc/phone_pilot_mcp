"""Pre-E2E guard utilities (binary freshness, process watchdog, etc.)."""

from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "FreshnessChecker": ("phone_pilot.core.guard.freshness_checker", "FreshnessChecker"),
    "FreshnessReport": ("phone_pilot.core.guard.freshness_checker", "FreshnessReport"),
    "check_freshness": ("phone_pilot.core.guard.freshness_checker", "check_freshness"),
    "check_process_freshness": (
        "phone_pilot.core.guard.freshness_checker",
        "check_process_freshness",
    ),
    "check_symbol_present": (
        "phone_pilot.core.guard.freshness_checker",
        "check_symbol_present",
    ),
    "get_binary_mtime": ("phone_pilot.core.guard.freshness_checker", "get_binary_mtime"),
    "scan_latest_source_mtime": (
        "phone_pilot.core.guard.freshness_checker",
        "scan_latest_source_mtime",
    ),
}

__all__ = [
    "FreshnessChecker",
    "FreshnessReport",
    "check_freshness",
    "check_process_freshness",
    "check_symbol_present",
    "get_binary_mtime",
    "scan_latest_source_mtime",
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
