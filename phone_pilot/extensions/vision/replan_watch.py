"""Dynamic Video/Animation Region Exemption Monitor (``ReplanWatch``).

Ported from Freefall's ``brain/loop.py:_replan_watch`` + ``_changing_areas``:
Solves the classic Rewarded Video / Banner / Mini-Game false-replan loop where
continuous video playback triggers naive frame-diff listeners every 50ms.

Three-stage 0-LLM noise filter:
1. Cooldown after own action (``cooldown_s = 1.0``): screen changes right after
   our own tap/swipe are expected reactions, not external surprises.
2. Tiny area filter (``min_area_ratio = 0.02``): ignores <2% status-bar clock,
   cursor blink, or compression noise.
3. Learned dynamic rectangles (``changing_areas``, capped at ``max_areas = 16``):
   When a region repeatedly changes while the UI accessibility element signature
   stays identical (e.g., an active video surface), it is added to
   ``changing_areas`` and subsequent frame deltas inside it are skipped in 0ms!
   The instant a pixel delta appears OUTSIDE ``changing_areas`` (e.g., countdown
   turns into a pure-pixel ``X`` close icon, a popup/toast overlays the screen,
   or an error dialog appears) or the UI element tree changes, ``ReplanWatch``
   immediately fires ``ReplanSignal(should_replan=True, ...)``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Sequence

BBox = tuple[int, int, int, int]  # (x1, y1, x2, y2)


@dataclass(frozen=True)
class ReplanSignal:
    """Result of evaluating one frame/tree delta in ``ReplanWatch``."""

    should_replan: bool
    reason: str  # "cooldown" | "tiny_change" | "known_video_area" | "novel_pixel_region" | "ui_elements_changed"
    changed_bbox: BBox | None = None
    known_areas_count: int = 0
    skipped_total: int = 0


def _bbox_area(box: BBox) -> int:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def _bbox_contains(outer: BBox, inner: BBox, pad: int = 12) -> bool:
    return (
        inner[0] >= outer[0] - pad
        and inner[1] >= outer[1] - pad
        and inner[2] <= outer[2] + pad
        and inner[3] <= outer[3] + pad
    )


def _bbox_iou_or_overlap(a: BBox, b: BBox) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / float(max(1, union))


def _bbox_union(a: BBox, b: BBox) -> BBox:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def compute_elements_signature(elements: Sequence[dict[str, Any]] | None) -> tuple[tuple[str, str, str, bool], ...]:
    """Build a compact order-insensitive structural signature of interactive UI elements."""
    if not elements:
        return ()
    items = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        etype = str(el.get("type") or "")
        rid = str(el.get("resource_id") or el.get("id") or "")
        label = str(el.get("label") or el.get("text") or "")[:40]
        # Exclude pure volatile countdown numbers like "14s" -> "<num>s" only if explicitly desired;
        # here we keep semantic buttons/labels intact so a new "跳过" / "Close" node triggers replan!
        enabled = bool(el.get("enabled", True))
        items.append((etype, rid, label, enabled))
    return tuple(sorted(set(items)))


class ReplanWatch:
    """Stateful video/animation region denoiser for mobile exploration and ad testing."""

    def __init__(
        self,
        *,
        cooldown_s: float = 1.0,
        min_area_ratio: float = 0.02,
        max_areas: int = 16,
        pad_px: int = 14,
    ) -> None:
        self.cooldown_s = float(cooldown_s)
        self.min_area_ratio = float(min_area_ratio)
        self.max_areas = max(1, int(max_areas))
        self.pad_px = int(pad_px)
        self._last_own_action_mono: float = -1e9
        self._changing_areas: list[BBox] = []
        self._candidate_area: BBox | None = None
        self._last_elem_sig: tuple[tuple[str, str, str, bool], ...] | None = None
        self.replans_triggered: int = 0
        self.replans_skipped: int = 0

    @property
    def changing_areas(self) -> list[BBox]:
        return list(self._changing_areas)

    def reset(self) -> None:
        self._changing_areas.clear()
        self._candidate_area = None
        self._last_elem_sig = None

    def mark_own_action(self, mono_t: float | None = None) -> None:
        """Record when our own tap/swipe/input was dispatched and clear stale learned areas on navigation."""
        self._last_own_action_mono = mono_t if mono_t is not None else time.monotonic()

    def register_known_dynamic_area(self, bbox: BBox) -> None:
        """Explicitly register a known video player or banner bounding box ``(x1, y1, x2, y2)``."""
        if _bbox_area(bbox) <= 0:
            return
        if len(self._changing_areas) >= self.max_areas:
            self._changing_areas.pop(0)
        self._changing_areas.append(bbox)

    def observe(
        self,
        *,
        frame_size: tuple[int, int],
        changed_bbox: BBox | None,
        elements: Sequence[dict[str, Any]] | None = None,
        now_mono: float | None = None,
    ) -> ReplanSignal:
        """Decide whether a observed frame delta warrants waking up the Planner / Decider."""
        now = now_mono if now_mono is not None else time.monotonic()
        curr_sig = compute_elements_signature(elements) if elements is not None else self._last_elem_sig

        # 1. Own-action reaction window
        if (now - self._last_own_action_mono) < self.cooldown_s:
            if elements is not None:
                self._last_elem_sig = curr_sig
            self.replans_skipped += 1
            return ReplanSignal(
                should_replan=False,
                reason="cooldown",
                changed_bbox=changed_bbox,
                known_areas_count=len(self._changing_areas),
                skipped_total=self.replans_skipped,
            )

        # If accessibility elements structurally changed (e.g. close button or alert node appeared)
        if elements is not None and self._last_elem_sig is not None and curr_sig != self._last_elem_sig:
            self._last_elem_sig = curr_sig
            self.replans_triggered += 1
            return ReplanSignal(
                should_replan=True,
                reason="ui_elements_changed",
                changed_bbox=changed_bbox,
                known_areas_count=len(self._changing_areas),
                skipped_total=self.replans_skipped,
            )
        if elements is not None:
            self._last_elem_sig = curr_sig

        if changed_bbox is None:
            self.replans_skipped += 1
            return ReplanSignal(
                should_replan=False,
                reason="tiny_change",
                changed_bbox=None,
                known_areas_count=len(self._changing_areas),
                skipped_total=self.replans_skipped,
            )

        # 2. Sub-2% micro-area noise filter
        total_area = max(1, int(frame_size[0]) * int(frame_size[1]))
        if (_bbox_area(changed_bbox) / float(total_area)) < self.min_area_ratio:
            self.replans_skipped += 1
            return ReplanSignal(
                should_replan=False,
                reason="tiny_change",
                changed_bbox=changed_bbox,
                known_areas_count=len(self._changing_areas),
                skipped_total=self.replans_skipped,
            )

        # 3. Check if change falls inside an already-learned dynamic video/marquee area
        for area in self._changing_areas:
            if _bbox_contains(area, changed_bbox, pad=self.pad_px):
                self.replans_skipped += 1
                return ReplanSignal(
                    should_replan=False,
                    reason="known_video_area",
                    changed_bbox=changed_bbox,
                    known_areas_count=len(self._changing_areas),
                    skipped_total=self.replans_skipped,
                )

        # Learn continuously changing area when consecutive frames mutate the same region with static UI nodes
        if self._candidate_area is not None and _bbox_iou_or_overlap(self._candidate_area, changed_bbox) >= 0.45:
            merged = _bbox_union(self._candidate_area, changed_bbox)
            # Cap learned area at 85% of screen so full-screen page navigation is never muted
            if (_bbox_area(merged) / float(total_area)) <= 0.85:
                self.register_known_dynamic_area(merged)
                self._candidate_area = None
                self.replans_skipped += 1
                return ReplanSignal(
                    should_replan=False,
                    reason="known_video_area",
                    changed_bbox=changed_bbox,
                    known_areas_count=len(self._changing_areas),
                    skipped_total=self.replans_skipped,
                )

        self._candidate_area = changed_bbox
        self.replans_triggered += 1
        return ReplanSignal(
            should_replan=True,
            reason="novel_pixel_region",
            changed_bbox=changed_bbox,
            known_areas_count=len(self._changing_areas),
            skipped_total=self.replans_skipped,
        )
