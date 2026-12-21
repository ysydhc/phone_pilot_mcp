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

import atexit
import collections
import io
import os
import random
import re
import shutil
import socket
import struct
import subprocess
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
        self.frames_received: int = 0
        self.last_error: str = ""

    def is_alive(self) -> bool:
        return bool(
            self._thread is not None
            and self._thread.is_alive()
            and not self._stop_event.is_set()
        )

    def start(self, *, wait_first_frame_s: float = 0.0) -> bool:
        if self.is_alive():
            return True
        self._stop_event.clear()
        before_seq = self.ring.latest().seq if self.ring.latest() is not None else 0
        self._thread = threading.Thread(target=self._run, name="pp-mjpeg-ring", daemon=True)
        self._thread.start()
        if wait_first_frame_s > 0:
            deadline = time.monotonic() + float(wait_first_frame_s)
            while time.monotonic() < deadline:
                cur = self.ring.latest()
                if cur is not None and cur.seq > before_seq:
                    return True
                if not self.is_alive():
                    break
                time.sleep(0.02)
            self.last_error = self.last_error or "mjpeg_first_frame_timeout"
            self.stop()
            return False
        return True

    def stop(self, timeout_s: float = 1.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout_s)
        self._thread = None

    def _run(self) -> None:
        buf = bytearray()
        try:
            req = urllib.request.Request(self.url)
            with urllib.request.urlopen(req, timeout=self.connect_timeout_s) as resp:
                # Prefer read1() over read(16384) so static screens never stall waiting to fill 16KB
                read1_fn = getattr(resp, "read1", None) or getattr(getattr(resp, "fp", None), "read1", None)
                while not self._stop_event.is_set():
                    chunk = read1_fn(65536) if callable(read1_fn) else resp.read(16384)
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
                        self.frames_received += 1
                        self.ring.push(jpeg_bytes, captured_mono=time.monotonic())
        except Exception as exc:
            self.last_error = str(exc)
            return


_DEVICE_RINGS: dict[str, FrameRing] = {}
_SCRCPY_POLLERS: dict[str, "ScrcpyFramePoller"] = {}
_MJPEG_POLLERS: dict[str, MJPEGStreamPoller] = {}
_PUSHED_JAR_MTIME: dict[str, int] = {}
_RINGS_LOCK = threading.Lock()


def discover_scrcpy_server_jar() -> tuple[str, str] | None:
    """Locate local ``scrcpy-server`` binary/JAR and matching server version string.

    Returns ``(jar_path, version_str)`` or ``None`` if unavailable.
    """
    candidates: list[str] = []
    env_jar = os.environ.get("PHONE_PILOT_SCRCPY_SERVER", "").strip()
    if env_jar:
        candidates.append(env_jar)

    scrcpy_bin = shutil.which("scrcpy")
    if scrcpy_bin:
        real_bin = os.path.realpath(scrcpy_bin)
        prefix_dir = os.path.dirname(os.path.dirname(real_bin))
        candidates.append(os.path.join(prefix_dir, "share", "scrcpy", "scrcpy-server"))

    candidates.extend(
        [
            "/opt/homebrew/share/scrcpy/scrcpy-server",
            "/usr/local/share/scrcpy/scrcpy-server",
            "/usr/share/scrcpy/scrcpy-server",
        ]
    )

    jar_path = next((p for p in candidates if p and os.path.isfile(p)), "")
    if not jar_path:
        return None

    version_str = os.environ.get("PHONE_PILOT_SCRCPY_VERSION", "").strip()
    if not version_str and scrcpy_bin:
        try:
            proc = subprocess.run(
                [scrcpy_bin, "--version"],
                check=False,
                capture_output=True,
                text=True,
                timeout=2.0,
                stdin=subprocess.DEVNULL,
            )
            m = re.search(r"scrcpy\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", proc.stdout or "")
            if m:
                version_str = m.group(1)
        except Exception:
            pass
    return (jar_path, version_str or "3.1")


class ScrcpyFramePoller:
    """Zero-control read-only Android ``scrcpy-server`` -> ``ffmpeg`` -> ``FrameRing`` stream.

    Streams Display 0 via ``control=false audio=false`` (never triggers OEM input-security
    popups) at up to ``max_fps`` into the bounded in-memory ``FrameRing``, reducing frame
    delta observation latency from ~500ms USB ``screencap`` pulls to ~20-35ms.
    """

    REMOTE_JAR_PATH = "/data/local/tmp/pp-scrcpy-server.jar"

    def __init__(
        self,
        device_serial: str,
        ring: FrameRing,
        *,
        max_size: int = 1080,
        max_fps: int = 15,
        adb_bin: str = "",
        ffmpeg_bin: str = "",
        server_jar: str = "",
        server_version: str = "",
    ) -> None:
        self.device_serial = device_serial
        self.ring = ring
        self.max_size = max(360, int(max_size))
        self.max_fps = max(1, min(60, int(max_fps)))
        self._adb_bin = adb_bin or shutil.which("adb") or "adb"
        self._ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or ""
        if server_jar:
            self._server_jar = server_jar
            self._server_ver = server_version or "3.1"
        else:
            disc = discover_scrcpy_server_jar()
            self._server_jar = disc[0] if disc else ""
            self._server_ver = server_version or (disc[1] if disc else "3.1")

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._srv_proc: subprocess.Popen[bytes] | None = None
        self._ff_proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._local_port: int = 0
        self.frames_received: int = 0
        self.last_error: str = ""

    def _adb_cmd(self, *args: str) -> list[str]:
        base = [self._adb_bin]
        if self.device_serial:
            base.extend(["-s", self.device_serial])
        base.extend(args)
        return base

    def is_alive(self) -> bool:
        return bool(
            self._thread is not None
            and self._thread.is_alive()
            and not self._stop_event.is_set()
        )

    def start(self, *, wait_first_frame_s: float = 1.2) -> bool:
        """Push JAR if needed, launch read-only H.264 stream, and start reader daemon."""
        if self.is_alive():
            return True
        if not self._server_jar or not os.path.isfile(self._server_jar) or not self._ffmpeg_bin:
            self.last_error = "scrcpy_or_ffmpeg_missing"
            return False

        self._stop_event.clear()
        scid = f"{random.randint(1, 0x7FFFFFFF):08x}"
        try:
            jar_mtime = int(os.stat(self._server_jar).st_mtime_ns)
            if _PUSHED_JAR_MTIME.get(self.device_serial) != jar_mtime:
                push_res = subprocess.run(
                    self._adb_cmd("push", self._server_jar, self.REMOTE_JAR_PATH),
                    check=False,
                    capture_output=True,
                    timeout=5.0,
                    stdin=subprocess.DEVNULL,
                )
                if push_res.returncode != 0:
                    self.last_error = "adb_push_failed"
                    return False
                if self.device_serial:
                    _PUSHED_JAR_MTIME[self.device_serial] = jar_mtime

            fwd_res = subprocess.run(
                self._adb_cmd("forward", "tcp:0", f"localabstract:scrcpy_{scid}"),
                check=False,
                capture_output=True,
                text=True,
                timeout=3.0,
                stdin=subprocess.DEVNULL,
            )
            if fwd_res.returncode != 0 or not (fwd_res.stdout or "").strip().isdigit():
                self.last_error = "adb_forward_failed"
                return False
            self._local_port = int(fwd_res.stdout.strip())

            server_cmd = (
                f"CLASSPATH={self.REMOTE_JAR_PATH} app_process / com.genymobile.scrcpy.Server "
                f"{self._server_ver} scid={scid} log_level=error tunnel_forward=true "
                f"video=true audio=false control=false cleanup=false "
                f"max_size={self.max_size} max_fps={self.max_fps} "
                f"send_dummy_byte=true send_device_meta=false send_stream_meta=false send_frame_meta=true "
                f"video_codec_options=profile:int=1,i-frame-interval:int=0,repeat-previous-frame-after:long=50000"
            )
            self._srv_proc = subprocess.Popen(
                self._adb_cmd("shell", server_cmd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )

            connected_sock: socket.socket | None = None
            for _ in range(30):
                if self._srv_proc.poll() is not None:
                    break
                time.sleep(0.04)
                cand = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                cand.settimeout(0.8)
                try:
                    cand.connect(("127.0.0.1", self._local_port))
                    dummy = cand.recv(1)
                    if dummy:
                        cand.settimeout(None)
                        connected_sock = cand
                        break
                except Exception:
                    pass
                try:
                    cand.close()
                except Exception:
                    pass

            if connected_sock is None:
                self.last_error = "scrcpy_socket_connect_failed"
                self.stop()
                return False

            self._sock = connected_sock
            self._ff_proc = subprocess.Popen(
                [
                    self._ffmpeg_bin,
                    "-loglevel",
                    "error",
                    "-probesize",
                    "32",
                    "-analyzeduration",
                    "0",
                    "-fpsprobesize",
                    "0",
                    "-fflags",
                    "nobuffer",
                    "-flags",
                    "low_delay",
                    "-threads",
                    "1",
                    "-f",
                    "h264",
                    "-i",
                    "pipe:0",
                    "-fps_mode",
                    "passthrough",
                    "-f",
                    "image2pipe",
                    "-flush_packets",
                    "1",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "5",
                    "pipe:1",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            before_seq = self.ring.latest().seq if self.ring.latest() is not None else 0
            self._pump_thread = threading.Thread(
                target=self._socket_pump_loop,
                name=f"pp-scrcpy-pump-{self.device_serial or 'default'}",
                daemon=True,
            )
            self._pump_thread.start()
            self._thread = threading.Thread(
                target=self._reader_loop,
                name=f"pp-scrcpy-ring-{self.device_serial or 'default'}",
                daemon=True,
            )
            self._thread.start()

            if wait_first_frame_s > 0:
                deadline = time.monotonic() + float(wait_first_frame_s)
                while time.monotonic() < deadline:
                    cur = self.ring.latest()
                    if cur is not None and cur.seq > before_seq:
                        return True
                    if not self.is_alive():
                        break
                    time.sleep(0.015)
                self.last_error = "first_frame_timeout_or_display_off"
                self.stop()
                return False
            return self.is_alive()
        except Exception as exc:
            self.last_error = str(exc)
            self.stop()
            return False

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _socket_pump_loop(self) -> None:
        sock = self._sock
        ff = self._ff_proc
        ff_in = ff.stdin if ff is not None else None
        if sock is None or ff_in is None:
            return
        # H.264 Access Unit Delimiter NAL (type 9) flushes the just-completed AU immediately
        # inside libavcodec/h264_parser even when the phone display is 100% static!
        aud_nal = b"\x00\x00\x00\x01\x09\xf0"
        last_config = b""
        try:
            while not self._stop_event.is_set():
                hdr = self._recv_exact(sock, 12)
                if not hdr:
                    break
                pts_flags, pkt_size = struct.unpack(">QI", hdr)
                if pkt_size <= 0 or pkt_size > 16 * 1024 * 1024:
                    break
                payload = self._recv_exact(sock, pkt_size)
                if not payload:
                    break
                is_config = bool(pts_flags & ((1 << 63) | (1 << 62)))
                if is_config:
                    last_config = payload
                    ff_in.write(payload)
                else:
                    if last_config:
                        ff_in.write(last_config)
                    ff_in.write(payload)
                    ff_in.write(aud_nal)
                ff_in.flush()
        except Exception:
            pass
        finally:
            try:
                ff_in.close()
            except Exception:
                pass

    def _reader_loop(self) -> None:
        buf = bytearray()
        ff = self._ff_proc
        out = ff.stdout if ff is not None else None
        if out is None:
            return
        try:
            fileno_fn = getattr(out, "fileno", None)
            raw_fd: int | None = None
            if callable(fileno_fn):
                try:
                    raw_fd = int(fileno_fn())
                except Exception:
                    raw_fd = None

            while not self._stop_event.is_set():
                # Use raw POSIX os.read() when available so Python BufferedReader never blocks
                # waiting to fill 16KB after the final EOI (\xff\xd9) bytes of a static frame!
                chunk = os.read(raw_fd, 65536) if raw_fd is not None else out.read(16384)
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
                    self.frames_received += 1
                    self.ring.push(jpeg_bytes, captured_mono=time.monotonic())
        except Exception as exc:
            self.last_error = str(exc)

    def stop(self, timeout_s: float = 1.0) -> None:
        self._stop_event.set()
        for proc in (self._ff_proc, self._srv_proc):
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._ff_proc = None
        self._srv_proc = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._local_port > 0:
            try:
                subprocess.run(
                    self._adb_cmd("forward", "--remove", f"tcp:{self._local_port}"),
                    check=False,
                    capture_output=True,
                    timeout=2.0,
                    stdin=subprocess.DEVNULL,
                )
            except Exception:
                pass
            self._local_port = 0
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout_s)
        self._thread = None


def ensure_android_frame_stream(
    device_serial: str,
    *,
    max_fps: int = 15,
    max_size: int = 1080,
    wait_first_frame_s: float = 1.0,
) -> ScrcpyFramePoller | None:
    """Start or reuse a persistent read-only ``ScrcpyFramePoller`` for ``device_serial``."""
    if os.environ.get("PHONE_PILOT_ANDROID_FRAME_RING", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    key = (device_serial or "").strip()
    if not key:
        return None
    ring = get_device_frame_ring(key)
    with _RINGS_LOCK:
        existing = _SCRCPY_POLLERS.get(key)
        if existing is not None and existing.is_alive():
            return existing
        poller = ScrcpyFramePoller(key, ring, max_size=max_size, max_fps=max_fps)
        _SCRCPY_POLLERS[key] = poller
    if poller.start(wait_first_frame_s=wait_first_frame_s):
        return poller
    with _RINGS_LOCK:
        if _SCRCPY_POLLERS.get(key) is poller:
            _SCRCPY_POLLERS.pop(key, None)
    return None


def stop_android_frame_stream(device_serial: str | None = None) -> None:
    """Stop active ``ScrcpyFramePoller`` instance(s) and release forwarded ports."""
    with _RINGS_LOCK:
        if device_serial is None:
            pollers = list(_SCRCPY_POLLERS.values())
            _SCRCPY_POLLERS.clear()
        else:
            p = _SCRCPY_POLLERS.pop((device_serial or "").strip(), None)
            pollers = [p] if p is not None else []
    for p in pollers:
        p.stop()


def get_fresh_ring_frame_bytes(
    device_serial: str,
    *,
    max_age_s: float = 0.35,
    as_png: bool = False,
) -> bytes | None:
    """Return latest in-memory frame from ``FrameRing`` in <1ms if younger than ``max_age_s``."""
    key = (device_serial or "default").strip() or "default"
    ring = get_device_frame_ring(key)
    sample = ring.latest()
    if sample is None or (time.monotonic() - sample.captured_mono) > max_age_s:
        return None
    raw = sample.image_bytes
    if not as_png or raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as im:
        out = io.BytesIO()
        im.save(out, format="PNG")
        return out.getvalue()


def ensure_ios_frame_stream(
    device_serial: str,
    *,
    wait_first_frame_s: float = 1.8,
) -> MJPEGStreamPoller | None:
    """Start or reuse a persistent WDA MJPEG ``MJPEGStreamPoller`` for iOS ``device_serial``."""
    if os.environ.get("PHONE_PILOT_IOS_FRAME_RING", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    key = (device_serial or "").strip()
    if not key:
        return None
    ring = get_device_frame_ring(key)
    with _RINGS_LOCK:
        existing = _MJPEG_POLLERS.get(key)
        if existing is not None and existing.is_alive():
            return existing

    try:
        from phone_pilot.ios import wda_bridge
        from phone_pilot.ios.pmd import utils as pmd_utils

        if pmd_utils.detect_form_factor(key) == "real":
            wda_bridge.ensure_real_device_wda_forward(key)
        mjpeg_url = wda_bridge.wda_mjpeg_url(key)
    except Exception:
        return None

    poller = MJPEGStreamPoller(mjpeg_url, ring, connect_timeout_s=2.0)
    with _RINGS_LOCK:
        _MJPEG_POLLERS[key] = poller
    if poller.start(wait_first_frame_s=wait_first_frame_s):
        return poller
    with _RINGS_LOCK:
        if _MJPEG_POLLERS.get(key) is poller:
            _MJPEG_POLLERS.pop(key, None)
    return None


def stop_ios_frame_stream(device_serial: str | None = None) -> None:
    """Stop active iOS ``MJPEGStreamPoller`` instance(s)."""
    with _RINGS_LOCK:
        if device_serial is None:
            pollers = list(_MJPEG_POLLERS.values())
            _MJPEG_POLLERS.clear()
        else:
            p = _MJPEG_POLLERS.pop((device_serial or "").strip(), None)
            pollers = [p] if p is not None else []
    for p in pollers:
        p.stop()


atexit.register(stop_android_frame_stream)
atexit.register(stop_ios_frame_stream)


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
    prefer_stream: bool = False,
) -> dict[str, Any]:
    """Script-API helper: wait for a post-action visual frame delta instead of fixed ``sleep()``.

    Automatically uses an active ``ScrcpyFramePoller`` / ``MJPEGStreamPoller`` when running
    (sub-35ms wakeup via condition variable), falling back to discrete ``driver.screen.screenshot()``
    polling otherwise.
    """
    driver = getattr(ctx_or_driver, "driver", ctx_or_driver)
    serial = str(
        getattr(ctx_or_driver, "device_serial", "")
        or getattr(driver, "device_serial", "")
        or getattr(driver, "_device_serial", "")
        or "default"
    )
    plat = str(getattr(driver, "platform", "") or "").lower()
    ring = get_device_frame_ring(serial)

    stream_via = ""
    with _RINGS_LOCK:
        poller = _SCRCPY_POLLERS.get(serial)
        if poller is not None and poller.is_alive():
            stream_via = "scrcpy_ring"
        m_poller = _MJPEG_POLLERS.get(serial)
        if not stream_via and m_poller is not None and m_poller.is_alive():
            stream_via = "wda_mjpeg_ring"
    if not stream_via and prefer_stream and serial != "default" and not callable(ctx_or_driver):
        if plat == "ios":
            started_m = ensure_ios_frame_stream(serial, wait_first_frame_s=1.5)
            if started_m is not None and started_m.is_alive():
                stream_via = "wda_mjpeg_ring"
        elif plat in ("", "android"):
            started = ensure_android_frame_stream(serial, wait_first_frame_s=0.8)
            if started is not None and started.is_alive():
                stream_via = "scrcpy_ring"
    stream_live = bool(stream_via)

    def _grab() -> bytes | None:
        scr = getattr(driver, "screen", None)
        if scr is not None and hasattr(scr, "screenshot"):
            return scr.screenshot()
        if callable(ctx_or_driver):
            return ctx_or_driver()
        return None

    if ring.latest() is None and not stream_live:
        first = _grab()
        if first:
            ring.push(first, captured_mono=time.monotonic() - 0.001, force=True)

    ref_t = after_mono if after_mono is not None else time.monotonic()
    t0 = time.monotonic()
    sample = ring.wait_change_after(
        ref_t,
        timeout_s=timeout_s,
        min_delta=min_delta,
        poll_fn=None if stream_live else _grab,
        poll_interval_s=poll_interval_s,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    if sample is None:
        return {
            "ok": False,
            "changed": False,
            "via": stream_via if stream_live else "discrete_poll",
            "elapsed_ms": elapsed_ms,
            "reason": "timeout_no_frame_delta",
        }
    return {
        "ok": True,
        "changed": True,
        "via": stream_via if stream_live else "discrete_poll",
        "seq": sample.seq,
        "delta_score": sample.delta_score,
        "changed_bbox": list(sample.changed_bbox) if sample.changed_bbox else None,
        "captured_mono": sample.captured_mono,
        "elapsed_ms": elapsed_ms,
    }
