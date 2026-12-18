"""StreamGuard & Speculative Early-Done Coordinator for Exploration Loops.

Ported from Freefall's ``brain/stream_guard.py`` and ``brain/loop.py:_early_done``:
1. ``StreamGuard``: Buffers streaming Planner action lines, deduplicates retried
   prefix chunks, and immediately marks ``diverged = True`` if a retry alters
   any line already dispatched to the device (preventing half-old / half-new
   corrupted plans).
2. ``run_speculative_step_done``: Runs ``step_done`` fast check concurrently
   with the next Planner turn (holding action dispatch behind an ``asyncio.Event``).
   If ``step_done`` returns ``p >= done_threshold`` (default ``0.8``), the
   speculative Planner task is cancelled immediately; otherwise queued lines
   release with zero extra TTFT wait.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


class StreamDivergedError(RuntimeError):
    """Raised when a retried stream rewrites lines already emitted to the executor."""


class StreamGuard:
    """Line-buffered deduplicating and divergence-detecting stream guard."""

    def __init__(self) -> None:
        self._emitted_lines: list[str] = []
        self._attempt_lines: list[str] = []
        self._partial: str = ""
        self.diverged: bool = False
        self.divergence_detail: str = ""

    @property
    def emitted_lines(self) -> list[str]:
        return list(self._emitted_lines)

    def start_retry(self) -> None:
        """Begin a new stream retry attempt while preserving already-emitted lines."""
        self._attempt_lines = []
        self._partial = ""

    def feed(self, chunk: str) -> list[str]:
        """Feed a text chunk and return newly completed, safe-to-dispatch lines."""
        if self.diverged or not chunk:
            return []
        self._partial += chunk
        ready: list[str] = []
        while "\n" in self._partial:
            raw_line, self._partial = self._partial.split("\n", 1)
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            idx = len(self._attempt_lines)
            self._attempt_lines.append(line)
            if idx < len(self._emitted_lines):
                if self._emitted_lines[idx] != line:
                    self.diverged = True
                    self.divergence_detail = (
                        f"line {idx} diverged on retry: emitted={self._emitted_lines[idx]!r} vs retry={line!r}"
                    )
                    raise StreamDivergedError(self.divergence_detail)
                # Identical prefix line from retry: deduplicate silently
                continue
            self._emitted_lines.append(line)
            ready.append(line)
        return ready

    def flush(self) -> list[str]:
        """Flush trailing non-newline-terminated line at end-of-stream."""
        if self.diverged or not self._partial.strip():
            self._partial = ""
            return []
        return self.feed("\n")


@dataclass(frozen=True)
class SpeculativeOutcome:
    """Outcome of concurrent ``step_done`` + speculative next-turn planner."""

    already_done: bool
    done_probability: float
    planner_result: Any = None
    planner_cancelled: bool = False


async def run_speculative_step_done(
    decide_done_fn: Callable[[], Awaitable[dict[str, Any]]],
    next_planner_fn: Callable[[asyncio.Event], Awaitable[Any]],
    *,
    done_threshold: float = 0.8,
) -> SpeculativeOutcome:
    """Overlap ``step_done`` check with the next Planner turn (Freefall ``_early_done``).

    ``next_planner_fn(release_gate)`` may stream tokens immediately, waiting on
    ``await release_gate.wait()`` right before dispatching mutating actions.
    """
    release_gate = asyncio.Event()
    planner_task = asyncio.create_task(next_planner_fn(release_gate))
    try:
        verdict = await decide_done_fn()
        prob = float(verdict.get("p") or (1.0 if verdict.get("done") else 0.0))
        is_done = bool(verdict.get("done")) and prob >= done_threshold
        if is_done:
            planner_task.cancel()
            try:
                await planner_task
            except asyncio.CancelledError:
                pass
            return SpeculativeOutcome(
                already_done=True,
                done_probability=prob,
                planner_result=None,
                planner_cancelled=True,
            )
        release_gate.set()
        result = await planner_task
        return SpeculativeOutcome(
            already_done=False,
            done_probability=prob,
            planner_result=result,
            planner_cancelled=False,
        )
    except Exception:
        if not planner_task.done():
            planner_task.cancel()
            try:
                await planner_task
            except asyncio.CancelledError:
                pass
        raise
