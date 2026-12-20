"""Phone Pilot Telemetry & Scoring Dashboard subsystem."""

from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "DashboardGenerator": ("phone_pilot.core.telemetry.dashboard", "DashboardGenerator"),
    "TelemetryScoreEngine": ("phone_pilot.core.telemetry.score_engine", "TelemetryScoreEngine"),
    "ToolExecutionRecord": ("phone_pilot.core.telemetry.score_engine", "ToolExecutionRecord"),
    "record_tool_telemetry": ("phone_pilot.core.telemetry.score_engine", "record_tool_telemetry"),
}

__all__ = [
    "DashboardGenerator",
    "TelemetryScoreEngine",
    "ToolExecutionRecord",
    "record_tool_telemetry",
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
