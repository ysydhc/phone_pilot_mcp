"""Persistent Visual Anchor Cache with local pixel similarity verification.

Accelerates repeated VLM visual grounding calls from ~10-15s down to <10ms by caching
relative bounding boxes together with a tiny 24x24 grayscale patch fingerprint.
Before returning a cached coordinate, the current screenshot at that exact location is
verified against the stored patch via normalized cross-correlation (NCC) — if a theme
changed, the page navigated, or the layout shifted, the entry automatically invalidates
and falls back to fresh VLM grounding.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import pathlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import cv2
import numpy as np

logger = logging.getLogger("phone_pilot.vision.cache")

_PATCH_SIZE = 24
_DEFAULT_MIN_SIMILARITY = 0.78
_DEFAULT_MAX_ENTRIES = 512
_DEFAULT_TTL_S = 7 * 24 * 3600  # 7 days


@dataclass
class CachedAnchorHit:
    """Verified hit from VisionAnchorCache."""

    bounds: tuple[int, int, int, int]
    center: tuple[int, int]
    similarity: float
    label: str
    roi: tuple[int, int, int, int] | None = None


def _default_cache_path() -> pathlib.Path:
    env_path = os.environ.get("PHONE_PILOT_VISION_CACHE_PATH", "").strip()
    if env_path:
        return pathlib.Path(env_path).expanduser()
    return pathlib.Path.cwd() / ".recordings" / "vision_cache.json"


def _decode_gray(image_bytes: bytes) -> Optional[np.ndarray]:
    if not image_bytes or len(image_bytes) < 16:
        return None
    try:
        arr = np.frombuffer(image_bytes, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        return img
    except Exception:
        return None


def _extract_patch(gray: np.ndarray, bounds: tuple[int, int, int, int]) -> Optional[np.ndarray]:
    h, w = gray.shape[:2]
    x1, y1, x2, y2 = bounds
    x1 = max(0, min(w - 1, int(x1)))
    y1 = max(0, min(h - 1, int(y1)))
    x2 = max(x1 + 1, min(w, int(x2)))
    y2 = max(y1 + 1, min(h, int(y2)))
    crop = gray[y1:y2, x1:x2]
    if crop.size == 0:
        return None
    return cv2.resize(crop, (_PATCH_SIZE, _PATCH_SIZE), interpolation=cv2.INTER_AREA)


def _encode_patch(patch: np.ndarray) -> str:
    return base64.b64encode(patch.astype(np.uint8).tobytes()).decode("ascii")


def _decode_patch(b64: str) -> Optional[np.ndarray]:
    try:
        raw = base64.b64decode(b64)
        if len(raw) != _PATCH_SIZE * _PATCH_SIZE:
            return None
        return np.frombuffer(raw, dtype=np.uint8).reshape((_PATCH_SIZE, _PATCH_SIZE))
    except Exception:
        return None


def _patch_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute similarity in [0.0, 1.0] combining NCC and mean absolute intensity diff."""
    af = a.astype(np.float32)
    bf = b.astype(np.float32)
    mae_sim = max(0.0, 1.0 - float(np.mean(np.abs(af - bf))) / 255.0)
    std_a = float(np.std(af))
    std_b = float(np.std(bf))
    if std_a < 2.0 and std_b < 2.0:
        # Both flat / solid color patches — rely on intensity closeness
        return mae_sim
    if std_a < 2.0 or std_b < 2.0:
        # One flat, one textured — clear mismatch
        return min(mae_sim, 0.3)
    res = cv2.matchTemplate(af, bf, cv2.TM_CCOEFF_NORMED)
    ncc = float(res[0, 0])
    # Combine structural correlation (NCC) with intensity closeness to catch theme inversion
    return max(0.0, min(1.0, 0.7 * max(0.0, ncc) + 0.3 * mae_sim))


def make_cache_key(
    *,
    prompt: str,
    screen_size: tuple[int, int],
    roi: Optional[Sequence[int]] = None,
    scope: str = "",
) -> str:
    """Build deterministic cache key from normalized prompt, screen dimensions, ROI, and scope."""
    norm_prompt = " ".join((prompt or "").strip().lower().split())
    sw, sh = int(screen_size[0]), int(screen_size[1])
    if roi and len(roi) == 4:
        roi_part = ",".join(str(int(v)) for v in roi)
    else:
        roi_part = "full"
    raw = f"{scope.strip().lower()}|{sw}x{sh}|{roi_part}|{norm_prompt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class VisionAnchorCache:
    """Thread-safe in-memory + disk-persisted visual anchor cache."""

    def __init__(
        self,
        cache_path: Optional[pathlib.Path | str] = None,
        *,
        min_similarity: float = _DEFAULT_MIN_SIMILARITY,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        ttl_s: float = _DEFAULT_TTL_S,
        persist: bool = True,
    ) -> None:
        self._path = pathlib.Path(cache_path) if cache_path else _default_cache_path()
        self._min_similarity = float(min_similarity)
        self._max_entries = max(16, int(max_entries))
        self._ttl_s = max(60.0, float(ttl_s))
        self._persist = bool(persist)
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._persist or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                self._entries = raw["entries"]
        except Exception as exc:
            logger.debug("Failed to load vision cache %s: %s", self._path, exc)
            self._entries = {}

    def _save_locked(self) -> None:
        if not self._persist:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "entries": self._entries}
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as exc:
            logger.debug("Failed to persist vision cache %s: %s", self._path, exc)

    def _evict_locked(self, now: float) -> None:
        expired = [
            k for k, v in self._entries.items()
            if (now - float(v.get("ts", 0))) > self._ttl_s
        ]
        for k in expired:
            self._entries.pop(k, None)
        if len(self._entries) > self._max_entries:
            ordered = sorted(
                self._entries.items(),
                key=lambda kv: float(kv[1].get("last_hit", kv[1].get("ts", 0))),
            )
            for k, _ in ordered[: len(self._entries) - self._max_entries]:
                self._entries.pop(k, None)

    def lookup(
        self,
        image_bytes: bytes,
        *,
        prompt: str,
        screen_size: tuple[int, int],
        roi: Optional[Sequence[int]] = None,
        scope: str = "",
        min_similarity: Optional[float] = None,
    ) -> Optional[CachedAnchorHit]:
        """Lookup and visually verify a cached anchor against the current screenshot."""
        sw, sh = int(screen_size[0]), int(screen_size[1])
        if sw <= 0 or sh <= 0:
            return None
        key = make_cache_key(prompt=prompt, screen_size=(sw, sh), roi=roi, scope=scope)
        now = time.time()

        with self._lock:
            self._ensure_loaded()
            entry = self._entries.get(key)
            if not entry:
                return None
            if (now - float(entry.get("ts", 0))) > self._ttl_s:
                self._entries.pop(key, None)
                self._save_locked()
                return None
            entry_copy = dict(entry)

        rel = entry_copy.get("rel_box")
        stored_patch = _decode_patch(str(entry_copy.get("patch_b64") or ""))
        if not rel or len(rel) != 4 or stored_patch is None:
            return None

        gray = _decode_gray(image_bytes)
        if gray is None:
            return None

        img_h, img_w = gray.shape[:2]
        x1 = max(0, min(sw - 1, int(round(float(rel[0]) * sw))))
        y1 = max(0, min(sh - 1, int(round(float(rel[1]) * sh))))
        x2 = max(x1 + 1, min(sw, int(round(float(rel[2]) * sw))))
        y2 = max(y1 + 1, min(sh, int(round(float(rel[3]) * sh))))

        # Map screen coordinates to decoded screenshot coordinates if sizes differ
        sx1 = int(round(x1 * img_w / sw))
        sy1 = int(round(y1 * img_h / sh))
        sx2 = int(round(x2 * img_w / sw))
        sy2 = int(round(y2 * img_h / sh))

        cur_patch = _extract_patch(gray, (sx1, sy1, sx2, sy2))
        if cur_patch is None:
            return None

        sim = _patch_similarity(stored_patch, cur_patch)
        threshold = self._min_similarity if min_similarity is None else float(min_similarity)
        if sim < threshold:
            logger.debug(
                "Vision cache invalidated for '%s' (sim=%.3f < %.3f)",
                prompt,
                sim,
                threshold,
            )
            with self._lock:
                self._entries.pop(key, None)
                self._save_locked()
            return None

        with self._lock:
            if key in self._entries:
                self._entries[key]["last_hit"] = now
                self._entries[key]["hits"] = int(self._entries[key].get("hits", 0)) + 1

        roi_tuple = (
            tuple(int(v) for v in roi)
            if roi and len(roi) == 4
            else None
        )
        return CachedAnchorHit(
            bounds=(x1, y1, x2, y2),
            center=((x1 + x2) // 2, (y1 + y2) // 2),
            similarity=round(sim, 4),
            label=str(entry_copy.get("label") or prompt),
            roi=roi_tuple,
        )

    def store(
        self,
        image_bytes: bytes,
        *,
        prompt: str,
        screen_size: tuple[int, int],
        bounds: tuple[int, int, int, int],
        label: str = "",
        roi: Optional[Sequence[int]] = None,
        scope: str = "",
    ) -> bool:
        """Store a verified VLM grounding hit with its 24x24 grayscale patch."""
        sw, sh = int(screen_size[0]), int(screen_size[1])
        if sw <= 0 or sh <= 0:
            return False
        gray = _decode_gray(image_bytes)
        if gray is None:
            return False

        img_h, img_w = gray.shape[:2]
        x1, y1, x2, y2 = (int(v) for v in bounds)
        sx1 = int(round(x1 * img_w / sw))
        sy1 = int(round(y1 * img_h / sh))
        sx2 = int(round(x2 * img_w / sw))
        sy2 = int(round(y2 * img_h / sh))

        patch = _extract_patch(gray, (sx1, sy1, sx2, sy2))
        if patch is None:
            return False

        key = make_cache_key(prompt=prompt, screen_size=(sw, sh), roi=roi, scope=scope)
        now = time.time()
        entry = {
            "prompt": prompt,
            "label": label or prompt,
            "rel_box": [
                round(x1 / sw, 6),
                round(y1 / sh, 6),
                round(x2 / sw, 6),
                round(y2 / sh, 6),
            ],
            "patch_b64": _encode_patch(patch),
            "ts": now,
            "last_hit": now,
            "hits": 0,
        }
        with self._lock:
            self._ensure_loaded()
            self._entries[key] = entry
            self._evict_locked(now)
            self._save_locked()
        return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._loaded = True
            self._save_locked()


_GLOBAL_CACHE_LOCK = threading.Lock()
_GLOBAL_CACHE: Optional[VisionAnchorCache] = None


def get_vision_anchor_cache() -> VisionAnchorCache:
    """Get process-wide singleton VisionAnchorCache (respecting PHONE_PILOT_VISION_CACHE_PATH)."""
    global _GLOBAL_CACHE
    with _GLOBAL_CACHE_LOCK:
        if _GLOBAL_CACHE is None:
            _GLOBAL_CACHE = VisionAnchorCache()
        return _GLOBAL_CACHE


__all__ = [
    "CachedAnchorHit",
    "VisionAnchorCache",
    "get_vision_anchor_cache",
    "make_cache_key",
]
