"""Change-Gated In-Memory FrameRing & Capture-Clock Aligned Delta Waiter.

Ported and adapted from Freefall's ``capture/gate.py`` & ``capture/ring.py`` and
HOScrcpy's ``AutoDiscardQueue(2)``:
- Downscales incoming frames to ``96x60`` grayscale thumbnails to compute mean
  pixel delta (default threshold ``>= 1.5``) pluschanged bounding box in <1ms,
  with a ``2.0s`` static heartbeat.
- Bounded ring buffer (default ``capacity=2``) drops stale backlog frames under
  decode/consumer pressure so callers always inspect the freshest physical state.
- ``wait_change_after(after_mono)`` strictly enforces ``captured_mono > after_mono``
  so frames captured BEFORE an action was dispatched (but delivered late over
  USB/WDA) never falsely satisfy post-action waits.
- Includes optional background ``MJPEGStreamPoller`` for iOS WDA MJPEG (`:9100`).
"""

from __future__ import annotations

import collections
import io
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

THUMB_WIDTH = 96
THUMB_HEIGHT = 60
DEFAULT_DELTA_THRESHOLD = 1.5
DEFAULT_HEARTBEAT_S = 2.0


@dataclass(frozen=True)
class FrameSample:
    """One accepted frame in the in-memory ring buffer."""

    seq: int
    image_bytes: bytes
    captured_mono: float
    width: int
    height: int
    delta_score: float
    changed_bbox: tuple[int, int, int, int] | None = None  # (x1, y1, x2, y2) in full-frame pixels
    is_heartbeat: bool = False


class ChangeGate:
    """96x60 grayscale thumbnail change detector with periodic static heartbeat."""

    def __init__(
        self,
        *,
        thumb_size: tuple[int, int] = (THUMB_WIDTH, THUMB_HEIGHT),
        threshold: float = DEFAULT_DELTA_THRESHOLD,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        pixel_diff_floor: int = 12,
    ) -> None:
        self.thumb_size = thumb_size
        self.threshold = float(threshold)
        self.heartbeat_s = float(heartbeat_s)
        self.pixel_diff_floor = int(pixel_diff_floor)
        self._prev_thumb: Any = None
        self._last_emit_mono: float = 0.0

    def reset(self) -> None:
        self._prev_thumb = None
        self._last_emit_mono = 0.0

    def evaluate(
        self,
        image_bytes: bytes,
        *,
        captured_mono: float | None = None,
        force: bool = False,
    ) -> tuple[bool, float, tuple[int, int, int, int] | None, bool, tuple[int, int]]:
        """Evaluate ``image_bytes``.

        Returns ``(accepted, delta_score, changed_bbox, is_heartbeat, (width, height))``.
        """
        from PIL import Image, ImageChops

        now = captured_mono if captured_mono is not None else time.monotonic()
        with Image.open(io.BytesIO(image_bytes)) as im:
            full_w, full_h = im.size
            resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", Image.BILINEAR)
            thumb = im.convert("L").resize(self.thumb_size, resample)

        if self._prev_thumb is None:
            self._prev_thumb = thumb
            self._last_emit_mono = now
            return True, 255.0, (0, 0, full_w, full_h), False, (full_w, full_h)

        diff = ImageChops.difference(thumb, self._prev_thumb)
        hist = diff.histogram()
        total_px = max(1, self.thumb_size[0] * self.thumb_size[1])
        mean_delta = sum(val * count for val, count in enumerate(hist)) / float(total_px)

        mask = diff.point(lambda v: 255 if v >= self.pixel_diff_floor else 0)
        tbbox = mask.getbbox()
        scaled_bbox: tuple[int, int, int, int] | None = None
        if tbbox is not None and full_w > 0 and full_h > 0:
            sx = full_w / float(self.thumb_size[0])
            sy = full_h / float(self.thumb_size[1])
            scaled_bbox = (
                int(tbbox[0] * sx),
                int(tbbox[1] * sy),
                min(full_w, int(round(tbbox[2] * sx))),
                min(full_h, int(round(tbbox[3] * sy))),
            )

        if force or mean_delta >= self.threshold:
            self._prev_thumb = thumb
            self._last_emit_mono = now
            return True, round(mean_delta, 3), scaled_bbox, False, (full_w, full_h)

        if self.heartbeat_s > 0 and (now - self._last_emit_mono) >= self.heartbeat_s:
            self._prev_thumb = thumb
            self._last_emit_mono = now
            return True, round(mean_delta, 3), scaled_bbox, True, (full_w, full_h)

        return False, round(mean_delta, 3), scaled_bbox, False, (full_w, full_h)


class FrameRing:
    """Thread-safe bounded in-memory frame buffer (default capacity=2, drop-oldest)."""

    def __init__(
        self,
        *,
        capacity: int = 2,
        threshold: float = DEFAULT_DELTA_THRESHOLD,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
    ) -> None:
        self.capacity = max(1, int(capacity))
        self.gate = ChangeGate(threshold=threshold, heartbeat_s=heartbeat_s)
        self._buf: collections.deque[FrameSample] = collections.deque(maxlen=self.capacity)
        self._seq: int = 0
        self._cond = threading.Condition()
        self.dropped_unchanged: int = 0

    def clear(self) -> None:
        with self._cond:
            self._buf.clear()
            self.gate.reset()

    def latest(self) -> FrameSample | None:
        with self._cond:
            return self._buf[-1] if self._buf else None

    def push(
        self,
        image_bytes: bytes,
        *,
        captured_mono: float | None = None,
        force: bool = False,
    ) -> FrameSample | None:
        """Gate and push a frame; returns ``FrameSample`` if accepted or ``None`` if suppressed."""
        ts = captured_mono if captured_mono is not None else time.monotonic()
        with self._cond:
            accepted, delta, bbox, is_hb, (w, h) = self.gate.evaluate(
                image_bytes, captured_mono=ts, force=force
            )
            if not accepted:
                self.dropped_unchanged += 1
                return None
            self._seq += 1
            sample = FrameSample(
                seq=self._seq,
                image_bytes=image_bytes,
                captured_mono=ts,
                width=w,
                height=h,
                delta_score=delta,
                changed_bbox=bbox,
                is_heartbeat=is_hb,
            )
            self._buf.append(sample)
            self._cond.notify_all()
            return sample

    def wait_change_after(
        self,
        after_mono: float,
        *,
        timeout_s: float = 3.0,
        min_delta: float = DEFAULT_DELTA_THRESHOLD,
        poll_fn: Callable[[], bytes | None] | None = None,
        poll_interval_s: float = 0.05,
        clock_grace_s: float = 0.0,
    ) -> FrameSample | None:
        """Wait for a genuine post-action visual change with ``captured_mono > after_mono``.

        Rejects pre-action late frames and static heartbeats. When ``poll_fn`` is
        supplied (e.g. discrete driver screenshot fallback), actively samples at
        ``poll_interval_s`` until a frame delta arrives or ``timeout_s`` expires.
        """
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        cutoff = float(after_mono) - max(0.0, float(clock_grace_s))

        def _find_matching() -> FrameSample | None:
            for item in reversed(self._buf):
                if (
                    item.captured_mono > cutoff
                    and not item.is_heartbeat
                    and item.delta_score >= min_delta
                ):
                    return item
            return None

        with self._cond:
            hit = _find_matching()
            if hit is not None:
                return hit

        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return None

            if poll_fn is not None:
                capture_start = time.monotonic()
                try:
                    raw = poll_fn()
                except Exception:
                    raw = None
                if raw:
                    # Attribute capture timestamp to when the capture started so
                    # slow screenshot RPCs started BEFORE after_mono are rejected!
                    sample = self.push(raw, captured_mono=capture_start)
                    if (
                        sample is not None
                        and sample.captured_mono > cutoff
                        and not sample.is_heartbeat
                        and sample.delta_score >= min_delta
                    ):
                        return sample
                sleep_s = min(poll_interval_s, max(0.0, deadline - time.monotonic()))
                if sleep_s > 0:
                    with self._cond:
                        self._cond.wait(timeout=sleep_s)
                        hit = _find_matching()
                        if hit is not None:
                            return hit
            else:
                with self._cond:
                    self._cond.wait(timeout=remaining)
                    hit = _find_matching()
                    if hit is not None:
                        return hit


class MJPEGStreamPoller:
    """Background reader for iOS WDA MJPEG server (default ``127.0.0.1:9100``) feeding a ``FrameRing``."""

    def __init__(self, url: str, ring: FrameRing, *, connect_timeout_s: float = 2.0) -> None:
        self.url = url
        self.ring = ring
        self.connect_timeout_s = connect_timeout_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="pp-mjpeg-ring", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 1.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

    def _run(self) -> None:
        buf = bytearray()
        try:
            req = urllib.request.Request(self.url)
            with urllib.request.urlopen(req, timeout=self.connect_timeout_s) as resp:
                while not self._stop_event.is_set():
                    chunk = resp.read(16384)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            if len(buf) > 2:
                                del buf[:-2]
                            break
                        eoi = buf.find(b"\xff\xd9", soi + 2)
                        if eoi < 0:
                            if soi > 0:
                                del buf[:soi]
                            break
                        jpeg_bytes = bytes(buf[soi : eoi + 2])
                        del buf[: eoi + 2]
                        self.ring.push(jpeg_bytes, captured_mono=time.monotonic())
        except Exception:
            return


_DEVICE_RINGS: dict[str, FrameRing] = {}
_RINGS_LOCK = threading.Lock()


def get_device_frame_ring(device_key: str, *, capacity: int = 2) -> FrameRing:
    """Return or create the shared ``FrameRing`` for ``device_key``."""
    key = device_key or "default"
    with _RINGS_LOCK:
        ring = _DEVICE_RINGS.get(key)
        if ring is None:
            ring = FrameRing(capacity=capacity)
            _DEVICE_RINGS[key] = ring
        return ring


def wait_for_frame_delta(
    ctx_or_driver: Any,
    *,
    after_mono: float | None = None,
    timeout_s: float = 3.0,
    min_delta: float = DEFAULT_DELTA_THRESHOLD,
    poll_interval_s: float = 0.06,
) -> dict[str, Any]:
    """Script-API helper: wait for a post-action visual frame delta instead of fixed ``sleep()``.

    Automatically seeds a baseline frame into the device's ``FrameRing`` if empty,
    then waits for a frame captured strictly after ``after_mono`` whose 96x60
    grayscale delta >= ``min_delta``.
    """
    driver = getattr(ctx_or_driver, "driver", ctx_or_driver)
    serial = str(
        getattr(ctx_or_driver, "device_serial", "")
        or getattr(driver, "device_serial", "")
        or "default"
    )
    ring = get_device_frame_ring(serial)

    def _grab() -> bytes | None:
        scr = getattr(driver, "screen", None)
        if scr is not None and hasattr(scr, "screenshot"):
            return scr.screenshot()
        if callable(ctx_or_driver):
            return ctx_or_driver()
        return None

    if ring.latest() is None:
        first = _grab()
        if first:
            ring.push(first, captured_mono=time.monotonic() - 0.001, force=True)

    ref_t = after_mono if after_mono is not None else time.monotonic()
    t0 = time.monotonic()
    sample = ring.wait_change_after(
        ref_t,
        timeout_s=timeout_s,
        min_delta=min_delta,
        poll_fn=_grab,
        poll_interval_s=poll_interval_s,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    if sample is None:
        return {
            "ok": False,
            "changed": False,
            "elapsed_ms": elapsed_ms,
            "reason": "timeout_no_frame_delta",
        }
    return {
        "ok": True,
        "changed": True,
        "seq": sample.seq,
        "delta_score": sample.delta_score,
        "changed_bbox": list(sample.changed_bbox) if sample.changed_bbox else None,
        "captured_mono": sample.captured_mono,
        "elapsed_ms": elapsed_ms,
    }
