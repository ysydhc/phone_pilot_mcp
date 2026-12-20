"""phone_pilot.mock — 本地 HTTP mock server 包。

Local HTTP mock server package for mobile app network stubbing.
"""

from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "MockControlClient": ("phone_pilot.mock.client", "MockControlClient"),
    "RequestEntry": ("phone_pilot.mock.rules", "RequestEntry"),
    "RequestLog": ("phone_pilot.mock.rules", "RequestLog"),
    "Rule": ("phone_pilot.mock.rules", "Rule"),
    "RuleStore": ("phone_pilot.mock.rules", "RuleStore"),
    "MockServer": ("phone_pilot.mock.server", "MockServer"),
}

__all__ = [
    "Rule",
    "RuleStore",
    "RequestEntry",
    "RequestLog",
    "MockServer",
    "MockControlClient",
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
