"""Monotonic SessionClock & Six Per-Action Clocks for Mobile Automation.

Ported and adapted from Freefall's ``clock.py``:
Replaces heuristic latency ratio guesses (e.g. ``0.15 / 0.70 / 0.15``) with
exact monotonic timestamps across the six lifecycle stages of a mobile action:
1. ``observation``  : UI hierarchy / frame capture & projection duration (or frame age)
2. ``safety``       : Pre-execution safety policy & 4-way Unicode floor check
3. ``transport``    : Device RPC / HTTP / ADB bridge round-trip setup
4. ``inference``    : Fast-decider / vision model TTFT (when applicable)
5. ``dispatch``     : Core OS/device command execution (tap, swipe, launch, etc.)
6. ``app_response`` : Device visual/UI settle & post-action verification
7. ``feedback``     : Snapshot refresh / telemetry serialization overhead
"""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass, field
from typing import Any

CLOCK_NAMES = (
    "observation",
    "safety",
    "transport",
    "inference",
    "dispatch",
    "app_response",
    "feedback",
)


def _ms(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return round(max(0.0, (end - start) * 1000.0), 2)


class SessionClock:
    """Seconds since session start on the monotonic clock."""

    def __init__(self) -> None:
        self.t0_mono = time.monotonic()
        self.t0_wall = time.time()

    def now(self) -> float:
        return time.monotonic() - self.t0_mono

    def from_mono(self, mono_ts: float) -> float:
        return mono_ts - self.t0_mono


SESSION_CLOCK = SessionClock()


@dataclass
class ActionClocks:
    """Monotonic stage marks (in ``time.monotonic()`` seconds) for one tool/step."""

    tool_name: str
    call_start_t: float = field(default_factory=time.monotonic)
    safety_start_t: float | None = None
    safety_done_t: float | None = None
    obs_start_t: float | None = None
    obs_done_t: float | None = None
    transport_start_t: float | None = None
    transport_done_t: float | None = None
    inference_start_t: float | None = None
    inference_done_t: float | None = None
    dispatch_start_t: float | None = None
    dispatch_done_t: float | None = None
    app_response_done_t: float | None = None
    call_done_t: float | None = None
    extra_marks_ms: dict[str, float] = field(default_factory=dict)

    def mark_safety(self, start_t: float, done_t: float | None = None) -> None:
        self.safety_start_t = start_t
        self.safety_done_t = done_t if done_t is not None else time.monotonic()

    def mark_observation(self, start_t: float, done_t: float | None = None) -> None:
        self.obs_start_t = start_t
        self.obs_done_t = done_t if done_t is not None else time.monotonic()

    def mark_dispatch(self, start_t: float, done_t: float | None = None) -> None:
        self.dispatch_start_t = start_t
        self.dispatch_done_t = done_t if done_t is not None else time.monotonic()

    def mark_app_response(self, done_t: float | None = None) -> None:
        self.app_response_done_t = done_t if done_t is not None else time.monotonic()

    def finalize(self, done_t: float | None = None) -> dict[str, float | None]:
        end_t = done_t if done_t is not None else time.monotonic()
        self.call_done_t = end_t

        safety_ms = _ms(self.safety_start_t, self.safety_done_t)
        obs_ms = _ms(self.obs_start_t, self.obs_done_t)
        net_ms = _ms(self.transport_start_t, self.transport_done_t)
        inf_ms = _ms(self.inference_start_t, self.inference_done_t)

        # If inner tool didn't explicitly bracket dispatch, derive it from post-safety -> end/app_response
        disp_start = self.dispatch_start_t or self.obs_done_t or self.safety_done_t or self.call_start_t
        disp_end = self.dispatch_done_t or self.app_response_done_t or end_t
        disp_ms = _ms(disp_start, disp_end)

        app_ms = _ms(self.dispatch_done_t, self.app_response_done_t)
        fb_start = self.app_response_done_t or self.dispatch_done_t
        fb_ms = _ms(fb_start, end_t) if fb_start is not None else 0.0
        total_ms = _ms(self.call_start_t, end_t)

        out: dict[str, float | None] = {
            "observation": obs_ms,
            "safety": safety_ms,
            "transport": net_ms,
            "inference": inf_ms,
            "dispatch": disp_ms,
            "app_response": app_ms,
            "feedback": fb_ms,
            "total": total_ms,
        }
        for k, v in self.extra_marks_ms.items():
            out[k] = round(float(v), 2)
        return out

    def to_sub_steps(
        self,
        *,
        platform: str,
        serial: str,
        underlying_action: str,
        ok: bool,
        err: str,
    ) -> list[dict[str, Any]]:
        """Build measured telemetry ``sub_steps`` from real monotonic marks (zero fake multipliers)."""
        clocks = self.finalize(self.call_done_t)
        steps: list[dict[str, Any]] = []
        idx = 1

        if clocks.get("safety") is not None:
            s_ms = float(clocks["safety"] or 0.0)
            steps.append(
                {
                    "step_index": idx,
                    "name": "Safety Gate & Scope Verification",
                    "step": "Safety Gate & Scope Verification",
                    "latency_ms": s_ms,
                    "duration_ms": s_ms,
                    "status": "failed" if (not ok and "SAFETY_BLOCKED" in err) else "ok",
                    "detail": f"Monotonic safety check on {platform.upper()} ({serial or 'default'})",
                }
            )
            idx += 1

        if clocks.get("observation") is not None:
            o_ms = float(clocks["observation"] or 0.0)
            steps.append(
                {
                    "step_index": idx,
                    "name": f"UI Observation & Snapshot ({platform})",
                    "step": f"UI Observation & Snapshot ({platform})",
                    "latency_ms": o_ms,
                    "duration_ms": o_ms,
                    "status": "ok",
                    "detail": "Collected / verified UI state",
                }
            )
            idx += 1

        d_ms = float(clocks.get("dispatch") or 0.0)
        steps.append(
            {
                "step_index": idx,
                "name": f"Dispatch Core Command: {self.tool_name}",
                "step": f"Dispatch Core Command: {self.tool_name}",
                "latency_ms": d_ms,
                "duration_ms": d_ms,
                "status": "ok" if ok else "failed",
                "detail": f"Underlying action: {underlying_action}" if ok else f"Failure: {err}",
            }
        )
        idx += 1

        if clocks.get("app_response") is not None:
            a_ms = float(clocks["app_response"] or 0.0)
            steps.append(
                {
                    "step_index": idx,
                    "name": "App Response & Frame Delta Settle",
                    "step": "App Response & Frame Delta Settle",
                    "latency_ms": a_ms,
                    "duration_ms": a_ms,
                    "status": "ok" if ok else "failed",
                    "detail": "Measured post-dispatch device reaction",
                }
            )

        return steps


_ACTIVE_CLOCKS: contextvars.ContextVar[ActionClocks | None] = contextvars.ContextVar(
    "pp_active_action_clocks", default=None
)


def current_action_clocks() -> ActionClocks | None:
    """Return the active ``ActionClocks`` for the current async/sync tool call, if any."""
    return _ACTIVE_CLOCKS.get()


def bind_action_clocks(clocks: ActionClocks) -> contextvars.Token[ActionClocks | None]:
    return _ACTIVE_CLOCKS.set(clocks)


def reset_action_clocks(token: contextvars.Token[ActionClocks | None]) -> None:
    _ACTIVE_CLOCKS.reset(token)
