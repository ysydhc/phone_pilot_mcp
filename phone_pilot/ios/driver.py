"""
iOS Driver implementation — skeleton with stubs.

Implements the DeviceDriver protocol for iOS devices.
Primary engine: WebDriverAgent (XCUITest) + pymobiledevice3.

A1 skeleton: all 42 protocol entries present with correct signatures.
Method bodies return stub values; no method raises (except __init__ ValueError
for empty serial, and wda_bridge._ensure_wda_class ImportError).

Real implementations delivered in batches B1/B2/B3/C1.
"""

from __future__ import annotations

import base64
import logging
import pathlib
import subprocess
from typing import Optional

from phone_pilot.core import ui_snapshot_cache
from phone_pilot.core.protocols import (
    AppDriver,
    InputDriver,
    ScreenDriver,
    UIDriver,
)
from phone_pilot.ios import wda_bridge
from phone_pilot.ios.device import log_capture
from phone_pilot.ios.pmd import runner as pmd_runner
from phone_pilot.ios.pmd import utils as pmd_utils
from phone_pilot.ios.ui import automator
from phone_pilot.ios.ui import finder

logger = logging.getLogger(__name__)


class _EmptyWdaSourceError(RuntimeError):
    pass


def _wda_call(serial: str, fn):
    """Run a WDA operation through the bridge's keep-alive reconnect."""
    return wda_bridge.with_reconnect(serial, fn)


# Android-style keycode → WDA pressButton name (design §4.1).
_KEYCODE_TO_WDA_BUTTON = {
    "HOME": "home",
    "VOLUME_UP": "volumeUp",
    "VOLUME_DOWN": "volumeDown",
    "POWER": "power",
    "SNAPSHOT": "snapshot",
}


def _resolve_wda_button(keycode: str) -> Optional[str]:
    """Map an Android-style keycode string to a WDA hardware button name."""
    s = str(keycode).strip().upper()
    if s.startswith("KEYCODE_"):
        s = s[len("KEYCODE_") :]
    return _KEYCODE_TO_WDA_BUTTON.get(s)


def _err(error: str, **extra) -> dict:
    """Build a failure envelope."""
    return {"ok": False, "error": error, "platform": "ios", **extra}


def _parse_simctl_listapps(text: str, include_system: bool) -> list[str]:
    """
    Extract bundle IDs from `simctl listapps` output (an old-style plist dict
    whose top-level keys, indented by 4 spaces, are bundle IDs). We track each
    top-level block to honor the include_system filter via its ApplicationType.
    """
    import re

    # Top-level key line: exactly 4 leading spaces, then "bundle.id" =   {
    key_re = re.compile(r'^ {4}"?([A-Za-z0-9_.\-]+)"?\s*=\s*\{\s*$')
    type_re = re.compile(r"ApplicationType\s*=\s*([A-Za-z]+)")

    bundles: list[str] = []
    current: Optional[str] = None
    app_type: str = ""
    for line in text.splitlines():
        m = key_re.match(line)
        if m and "." in m.group(1):
            # flush previous block
            if current is not None and (include_system or app_type != "System"):
                bundles.append(current)
            current = m.group(1)
            app_type = ""
            continue
        if current is not None:
            tm = type_re.search(line)
            if tm:
                app_type = tm.group(1)
    # flush last
    if current is not None and (include_system or app_type != "System"):
        bundles.append(current)
    return bundles


def _to_pt(val: int | float, scale: float) -> int:
    """Convert physical pixels to WDA logical points."""
    if scale <= 0:
        scale = 1.0
    return int(round(val / scale))


# ---------------------------------------------------------------------------
# iOSInputDriver  (5 entries — InputDriver protocol)
# ---------------------------------------------------------------------------


class iOSInputDriver:
    """iOS InputDriver — primary engine WDA. A1: stubs only."""

    def __init__(self, device_serial: str) -> None:
        self._serial = device_serial

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        """Tap at screen coordinates (physical pixels) via WDA."""

        def _do(client):
            scale = float(getattr(client, "scale", 1.0) or 1.0)
            client.tap(_to_pt(x, scale), _to_pt(y, scale))
            return {"ok": True, "x": int(x), "y": int(y), "engine": "wda"}

        res = _wda_call(self._serial, _do)
        if isinstance(res, dict) and res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        """Swipe from (x1, y1) to (x2, y2) in physical pixels via WDA drag-for-duration."""

        def _do(client):
            scale = float(getattr(client, "scale", 1.0) or 1.0)
            client.swipe(
                _to_pt(x1, scale),
                _to_pt(y1, scale),
                _to_pt(x2, scale),
                _to_pt(y2, scale),
                duration_ms / 1000.0,
            )
            return {
                "ok": True,
                "x1": int(x1),
                "y1": int(y1),
                "x2": int(x2),
                "y2": int(y2),
                "duration_ms": duration_ms,
                "engine": "wda",
            }

        res = _wda_call(self._serial, _do)
        if isinstance(res, dict) and res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        """Long press at coordinates (physical pixels) via WDA tap_hold."""

        def _do(client):
            scale = float(getattr(client, "scale", 1.0) or 1.0)
            client.tap_hold(_to_pt(x, scale), _to_pt(y, scale), duration_ms / 1000.0)
            return {"ok": True, "x": int(x), "y": int(y), "engine": "wda"}

        res = _wda_call(self._serial, _do)
        if isinstance(res, dict) and res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def input_text(self, text: str, enter: bool = False) -> dict:
        """Input text into the focused field via WDA send_keys."""

        def _do(client):
            try:
                client.send_keys(text)
                if enter:
                    client.send_keys("\n")
            except Exception as exc:  # noqa: BLE001 — translate to error envelope
                return _err("no_active_input_field", detail=str(exc))
            return {"ok": True, "text": text, "engine": "wda"}

        res = _wda_call(self._serial, _do)
        if isinstance(res, dict) and res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def keyevent(self, keycode: str) -> dict:
        """Send a hardware-button key event mapped to WDA pressButton."""
        button = _resolve_wda_button(keycode)
        if button is None:
            return _err("not_supported", keycode=keycode)

        def _do(client):
            client.press(button)
            return {"ok": True, "keycode": keycode, "button": button, "engine": "wda"}

        res = _wda_call(self._serial, _do)
        if isinstance(res, dict) and res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res


# ---------------------------------------------------------------------------
# iOSScreenDriver  (4 entries — ScreenDriver protocol)
# ---------------------------------------------------------------------------


class iOSScreenDriver:
    """iOS ScreenDriver — primary engine WDA. A1: stubs only."""

    def __init__(self, device_serial: str) -> None:
        self._serial = device_serial
        self._screen_size_cache: Optional[tuple[int, int]] = None
        self._record_proc: Optional[subprocess.Popen] = None
        self._record_path: Optional[str] = None
        self._record_engine: Optional[str] = None
        self._record_guard: Optional[object] = None

    def screenshot(self) -> bytes:
        """Capture current screen as PNG bytes via WDA."""

        def _do(client):
            # facebook-wda returns a PIL Image by default; format="raw" yields
            # PNG bytes directly (verified against live WDA on the simulator).
            try:
                raw = client.screenshot(format="raw")
            except TypeError:
                raw = client.screenshot()
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw)
            if isinstance(raw, str):
                return base64.b64decode(raw)
            # PIL.Image fallback → encode to PNG bytes
            save = getattr(raw, "save", None)
            if callable(save):
                import io

                buf = io.BytesIO()
                save(buf, format="PNG")
                return buf.getvalue()
            return b""

        result = _wda_call(self._serial, _do)
        if isinstance(result, (bytes, bytearray)) and len(result) > 0:
            return bytes(result)
        logger.debug(
            "WDA screenshot failed (%s); falling back to CLI screenshot", result
        )
        return self._fallback_screenshot()

    def _fallback_screenshot(self) -> bytes:
        """Fallback screenshot via `simctl io screenshot` (simulator) or `pymobiledevice3 developer dvt screenshot` (real)."""
        import tempfile

        tmp_file = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp_path = pathlib.Path(tmp_file.name)
        tmp_file.close()
        try:
            form = pmd_utils.detect_form_factor(self._serial)
            if form == "simulator":
                cmd = pmd_utils.simctl_prefix() + [
                    "io",
                    self._serial,
                    "screenshot",
                    str(tmp_path),
                ]
            else:
                exe = pmd_utils.pmd_executable()
                cmd = [
                    exe,
                    "developer",
                    "dvt",
                    "screenshot",
                    str(tmp_path),
                    "--udid",
                    self._serial,
                ]
            proc = pmd_runner.run(cmd, timeout_s=15.0)
            if proc.returncode == 0 and tmp_path.exists():
                data = tmp_path.read_bytes()
                if data:
                    return data
        except Exception as exc:  # noqa: BLE001
            logger.debug("fallback screenshot failed for [%s]: %s", self._serial, exc)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return b""

    def get_screen_size(self) -> tuple[int, int]:
        """Get screen dimensions in PIXELS (WDA points × scale). Cached."""
        if self._screen_size_cache:
            return self._screen_size_cache

        def _do(client):
            w, h = client.window_size()
            scale = float(getattr(client, "scale", 1.0) or 1.0)
            return (int(w * scale), int(h * scale))

        result = _wda_call(self._serial, _do)
        if isinstance(result, tuple):
            self._screen_size_cache = result
            return result
        logger.debug("get_screen_size failed: %s", result)
        return (0, 0)

    @staticmethod
    def _probe_tcp_endpoint(url: str, timeout_s: float = 0.8) -> bool:
        """Return True if the TCP host:port of ``url`` accepts connections."""
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port
        if not port:
            return False
        try:
            with socket.create_connection((host, port), timeout=timeout_s):
                return True
        except OSError:
            return False

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        """Start screen recording with configurable max-duration fuse & orphan guard.

        - Simulator: ``xcrun simctl io <udid> recordVideo --force <path>``
        - Real device: WDA MJPEG stream + ``ffmpeg -f mjpeg -use_wallclock_as_timestamps 1``
          to H.264 MP4 (supports ``mjpeg_url=...`` and ``skip_probe=True`` kwargs).
        """
        import os
        from phone_pilot.core import runtime_config
        from phone_pilot.core.process_guard import RecorderGuardHandle

        max_duration_s = runtime_config.get_max_record_duration_s(
            kwargs.get("max_duration_s")
        )
        orphan_guard = runtime_config.is_record_orphan_guard_enabled(
            kwargs.get("orphan_guard")
        )
        cleanup_paths = list(kwargs.get("cleanup_paths") or [])

        if self._record_guard is not None:
            try:
                self._record_guard.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._record_guard = None

        popen_grp: dict = {"process_group": 0} if os.name == "posix" else {}
        form = pmd_utils.detect_form_factor(self._serial)
        if form != "simulator":
            import shutil

            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                return _err(
                    "ffmpeg_not_found",
                    reason="screenrecord_real_device_requires_ffmpeg",
                    hint="Install ffmpeg (e.g. `brew install ffmpeg`) to record physical iOS devices via WDA MJPEG.",
                )
            explicit_mjpeg = kwargs.get("mjpeg_url")
            mjpeg_url = str(
                explicit_mjpeg or wda_bridge.wda_mjpeg_url(self._serial)
            ).strip()
            if (
                not explicit_mjpeg
                and not kwargs.get("skip_probe", False)
                and not self._probe_tcp_endpoint(mjpeg_url)
            ):
                wda_bridge._try_bootstrap_real_device_wda(self._serial)
                mjpeg_url = str(wda_bridge.wda_mjpeg_url(self._serial)).strip()
            if not kwargs.get("skip_probe", False) and not self._probe_tcp_endpoint(
                mjpeg_url
            ):
                return _err(
                    "wda_mjpeg_unavailable",
                    mjpeg_url=mjpeg_url,
                    hint=(
                        f"WDA MJPEG stream is not reachable at {mjpeg_url}. "
                        "Forward device port 9100 (e.g. via wda_bridge.ensure_real_device_wda_forward) "
                        "or pass mjpeg_url=... / PHONE_PILOT_WDA_MJPEG_URL."
                    ),
                )
            try:
                pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
                cmd = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                ]
                if mjpeg_url.startswith(("http://", "https://")):
                    cmd += [
                        "-reconnect",
                        "1",
                        "-reconnect_streamed",
                        "1",
                        "-reconnect_delay_max",
                        "2",
                    ]
                cmd += [
                    "-f",
                    "mjpeg",
                    "-use_wallclock_as_timestamps",
                    "1",
                    "-i",
                    mjpeg_url,
                ]
                if max_duration_s > 0:
                    cmd += ["-t", str(round(max_duration_s, 2))]
                cmd += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    path,
                ]
                self._record_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **popen_grp,
                )
                self._record_path = path
                self._record_engine = "wda_mjpeg_ffmpeg"
                self._record_guard = RecorderGuardHandle(
                    self._record_proc,
                    expected_cmd="ffmpeg",
                    max_duration_s=max_duration_s,
                    orphan_guard=orphan_guard,
                    cleanup_paths=cleanup_paths,
                    stdin_quit_bytes=b"q\n",
                )
            except Exception as exc:  # noqa: BLE001
                return _err("screenrecord_start_failed", detail=str(exc))
            return {
                "ok": True,
                "path": path,
                "engine": "wda_mjpeg_ffmpeg",
                "mjpeg_url": mjpeg_url,
                "max_duration_s": max_duration_s,
            }

        try:
            pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
            cmd = pmd_utils.simctl_prefix() + [
                "io",
                self._serial,
                "recordVideo",
                "--force",
                path,
            ]
            self._record_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **popen_grp,
            )
            self._record_path = path
            self._record_engine = "simctl"
            self._record_guard = RecorderGuardHandle(
                self._record_proc,
                expected_cmd="recordVideo",
                max_duration_s=max_duration_s,
                orphan_guard=orphan_guard,
                cleanup_paths=cleanup_paths,
            )
        except Exception as exc:  # noqa: BLE001
            return _err("screenrecord_start_failed", detail=str(exc))
        return {
            "ok": True,
            "path": path,
            "engine": "simctl",
            "max_duration_s": max_duration_s,
        }

    def stop_screenrecord(self) -> dict:
        """Stop screen recording; tolerate an already-exited process.

        Both `simctl recordVideo` and `ffmpeg` finalize (write the moov atom)
        on graceful stop (SIGINT / 'q' for ffmpeg); SIGKILL leaves a corrupt MP4.
        """
        import signal

        if self._record_proc is None:
            return _err("no_active_recording")
        path = self._record_path
        proc = self._record_proc
        engine = self._record_engine or "simctl"
        guard = self._record_guard
        truncated = False
        if guard is not None:
            try:
                truncated = bool(guard.check_truncated())  # type: ignore[attr-defined]
            except Exception:
                truncated = False
        try:
            if (
                engine == "wda_mjpeg_ffmpeg"
                and not isinstance(proc.poll(), int)
                and getattr(proc, "stdin", None) is not None
            ):
                try:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if not isinstance(proc.poll(), int):
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except Exception:
                # last resort if it ignored SIGINT
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        except (ProcessLookupError, OSError) as exc:
            logger.debug("recording process already exited: %s", exc)
        finally:
            if guard is not None:
                try:
                    truncated = truncated or bool(guard.check_truncated())  # type: ignore[attr-defined]
                    guard.close()  # type: ignore[attr-defined]
                except Exception:
                    pass
            self._record_guard = None
            self._record_proc = None
            self._record_path = None
            self._record_engine = None
        res: dict = {"ok": True, "path": path, "engine": engine}
        if truncated:
            res["truncated_by_max_duration"] = True
        return res


# ---------------------------------------------------------------------------
# iOSUIDriver  (5 entries — UIDriver protocol)
# ---------------------------------------------------------------------------


class iOSUIDriver:
    """iOS UIDriver — primary engine WDA source/automator."""

    def __init__(self, device_serial: str) -> None:
        self._serial = device_serial
        self._scale_cache: Optional[float] = None
        self._screen_size_cache: Optional[tuple[int, int]] = None
        self._last_dump_error: str = ""

    def _get_scale(self) -> float:
        """Get scale factor (physical pixels / logical points). Cached."""
        if self._scale_cache is not None:
            return self._scale_cache

        def _do(client):
            raw_s = getattr(client, "scale", 1.0)
            return float(raw_s) if isinstance(raw_s, (int, float)) and raw_s > 0 else 1.0

        res = _wda_call(self._serial, _do)
        if isinstance(res, (int, float)) and res > 0:
            self._scale_cache = float(res)
            return self._scale_cache
        return 1.0

    def _source(self) -> str:
        """Fetch WDA source as a JSON string (empty string on failure)."""

        def _do(client):
            if self._scale_cache is None:
                try:
                    s = getattr(client, "scale", 1.0)
                    if isinstance(s, (int, float)) and s > 0:
                        self._scale_cache = float(s)
                except Exception:
                    pass
            try:
                return client.source(format="json")
            except Exception as src_exc:
                msg_low = str(src_exc).lower()
                if any(
                    k in msg_low
                    for k in (
                        "snapshot",
                        "quiescen",
                        "idle",
                        "timed out",
                        "timeout",
                        "http 500",
                    )
                ):
                    self._last_dump_error = "ui_not_idle"
                raise

        def _compute() -> str:
            self._last_dump_error = ""
            try:
                result = _wda_call(self._serial, _do)
            except Exception as call_exc:
                if not self._last_dump_error:
                    msg_l = str(call_exc).lower()
                    if any(k in msg_l for k in ("snapshot", "quiescen", "idle", "timed out", "timeout")):
                        self._last_dump_error = "ui_not_idle"
                raise _EmptyWdaSourceError(str(call_exc)) from call_exc
            if isinstance(result, dict) and result.get("ok") is False:
                det = str(result.get("detail") or result.get("error") or "").lower()
                if any(k in det for k in ("snapshot", "quiescen", "idle", "timed out", "timeout")):
                    self._last_dump_error = "ui_not_idle"
                else:
                    self._last_dump_error = str(result.get("error") or "wda_source_failed")
                raise _EmptyWdaSourceError(self._last_dump_error)
            if isinstance(result, dict) and "type" in result:
                import json as _json

                result = _json.dumps(result)
            if not isinstance(result, str) or not result:
                logger.debug("dump source failed: %s", result)
                raise _EmptyWdaSourceError("empty wda source")
            return result

        try:
            return ui_snapshot_cache.get_or_compute(
                ("ios", self._serial, "wda_source"), _compute
            )
        except _EmptyWdaSourceError:
            return ""

    def get_screen_size(self) -> tuple[int, int]:
        """Get screen dimensions (width, height) in physical pixels."""
        if self._screen_size_cache:
            return self._screen_size_cache
        from phone_pilot.ios.driver import iOSScreenDriver

        size = iOSScreenDriver(self._serial).get_screen_size()
        if size and size != (0, 0):
            self._screen_size_cache = size
        return size

    def _enrich_with_visibility(self, results: list[dict]) -> list[dict]:
        """Enrich results with bounds_rect, visible, visible_ratio."""
        if not results:
            return results
        from phone_pilot.core.geometry import compute_visibility

        try:
            screen_size = self.get_screen_size()
        except Exception:
            screen_size = None

        for r in results:
            rect = r.get("rect")
            if rect and "bounds_rect" not in r:
                x = int(rect.get("x", 0))
                y = int(rect.get("y", 0))
                w = int(rect.get("width", 0))
                h = int(rect.get("height", 0))
                r["bounds_rect"] = [x, y, x + w, y + h]

            bounds_rect = r.get("bounds_rect")
            bounds_tuple = tuple(bounds_rect) if bounds_rect else None
            visible, ratio = compute_visibility(bounds_tuple, screen_size)
            r["visible"] = visible
            r["visible_ratio"] = ratio
        return results

    def dump_ui_hierarchy(self) -> str:
        """Dump current UI hierarchy as a WDA JSON source string."""
        return self._source()

    def dump_ui_nodes(self) -> list:
        """Dump UI hierarchy as universal UINode list (in physical pixels, pruning occluded modal feeds)."""
        return automator.wda_source_to_ui_nodes(
            self._source(), scale=self._get_scale(), prune_occluded_modals=True
        )

    def get_element_full_text(
        self,
        resource_id: str = "",
        class_name: str = "XCUIElementTypeTextView",
    ) -> str:
        """Read full untruncated text from a WDA element via `/element/<id>/text`.

        Bypasses WDA's ~512-byte `/source` truncation on long ``UITextView`` fields.
        """

        def _do(client):
            return (
                automator.fetch_element_full_text(
                    client, resource_id=resource_id, class_name=class_name
                )
                or ""
            )

        res = _wda_call(self._serial, _do)
        return res if isinstance(res, str) else ""

    def _hydrate_if_truncated(self, elements: list[dict]) -> list[dict]:
        """Hydrate any matched elements that look truncated by WDA `/source` (~512B)."""
        if not any(automator.is_possibly_truncated_text(e) for e in elements):
            return elements

        def _do(client):
            return automator.hydrate_truncated_elements(elements, client)

        res = _wda_call(self._serial, _do)
        return res if isinstance(res, list) else elements

    def collect_all_texts(self) -> list[str]:
        """Collect all visible text/label/value from UI tree (hydrates truncated TextViews)."""
        elements = automator.parse_wda_source(self._source(), scale=self._get_scale())
        elements = self._hydrate_if_truncated(elements)
        texts: list[str] = []
        for elem in elements:
            for key in ("label", "value", "name"):
                v = elem.get(key)
                if v and v not in texts:
                    texts.append(v)
        return texts

    def find_elements(self, selector: dict) -> list[dict]:
        """Find UI elements matching selector (uses WDA server-side predicate fast-path on cold cache)."""
        if not selector:
            return []
        scale = self._get_scale()
        cached_src = ui_snapshot_cache.get_snapshot(("ios", self._serial, "wda_source"))
        if isinstance(cached_src, str) and cached_src:
            raw_results = automator.find_in_source(cached_src, selector, scale=scale)
            raw_results = self._hydrate_if_truncated(raw_results)
            return self._enrich_with_visibility(raw_results)

        def _fast_lookup(client):
            return automator.find_elements_fast_predicate(client, selector, scale=scale)

        try:
            fast_hits = _wda_call(self._serial, _fast_lookup)
        except Exception:
            fast_hits = None
        if isinstance(fast_hits, list) and fast_hits:
            fast_hits = self._hydrate_if_truncated(fast_hits)
            return self._enrich_with_visibility(fast_hits)

        raw_results = automator.find_in_source(self._source(), selector, scale=scale)
        raw_results = self._hydrate_if_truncated(raw_results)
        return self._enrich_with_visibility(raw_results)

    def get_current_activity(self) -> dict:
        """Get current foreground app → {"package": bundleId, "activity": ""}."""

        def _do(client):
            info = client.app_current()
            bundle = ""
            pid = None
            if isinstance(info, dict):
                bundle = info.get("bundleId") or info.get("bundleID") or ""
                pid = info.get("pid")
            res = {"ok": True, "package": bundle, "activity": ""}
            if pid is not None:
                res["pid"] = pid
            return res

        result = _wda_call(self._serial, _do)
        if isinstance(result, dict) and result.get("ok"):
            return result
        return _err("get_current_activity_failed", detail=str(result))

    def get_ime_state(self) -> dict:
        """Get iOS soft keyboard visibility and physical pixel bounds from WDA source."""
        try:
            screen_size = self.get_screen_size()
        except Exception:
            screen_size = None
        return automator.extract_keyboard_state(
            self._source(),
            scale=self._get_scale(),
            screen_size=screen_size,
        )

    def get_window_stack(self) -> list[dict]:
        """Get visible interactive iOS windows (ime / dialog / application) in Z-order."""
        try:
            screen_size = self.get_screen_size()
        except Exception:
            screen_size = None
        return automator.extract_window_stack(
            self._source(),
            scale=self._get_scale(),
            screen_size=screen_size,
        )


# ---------------------------------------------------------------------------
# iOSAppDriver  (5 entries — AppDriver protocol)
# ---------------------------------------------------------------------------


class iOSAppDriver:
    """iOS AppDriver — primary engine pymobiledevice3. A1: stubs only."""

    def __init__(self, device_serial: str) -> None:
        self._serial = device_serial

    def _is_sim(self) -> bool:
        """True if this serial is a (booted) simulator (design ADR-6 split)."""
        return pmd_utils.detect_form_factor(self._serial) == "simulator"

    def _simctl(self, args: list[str], *, timeout_s: float = 30.0):
        """Run a `simctl <args> <udid>` command (simulator path)."""
        return pmd_runner.run(pmd_utils.simctl_prefix() + args, timeout_s=timeout_s)

    def _pmd(self, args: list[str], *, timeout_s: float = 30.0):
        """Run a `pymobiledevice3 ... --udid <serial>` command (real-device path)."""
        exe = pmd_utils.pmd_executable()
        return pmd_runner.run([exe, *args, "--udid", self._serial], timeout_s=timeout_s)

    @staticmethod
    def _is_pmd_tunnel_or_cli_error(proc) -> bool:
        blob = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}".lower()
        return any(
            marker in blob
            for marker in (
                "unable to connect to tunneld",
                "tunneld is not running",
                "no such option",
                "error: invalid value",
                "remotexpc",
            )
        )

    def _list_packages_via_devicectl(self, include_system: bool = False) -> list[str]:
        import json as _json
        import tempfile

        tmp_f = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp_p = pathlib.Path(tmp_f.name)
        tmp_f.close()
        try:
            cmd = [
                *pmd_utils.devicectl_prefix(),
                "device",
                "info",
                "apps",
                "--device",
                self._serial,
                "--json-output",
                str(tmp_p),
            ]
            if include_system:
                cmd.append("--include-all-apps")
            proc = pmd_runner.run(cmd, timeout_s=12.0)
            if proc.returncode == 0 and tmp_p.is_file():
                payload = _json.loads(tmp_p.read_text(encoding="utf-8", errors="replace") or "{}")
                apps = ((payload.get("result") or {}).get("apps")) or []
                out = [
                    str(a.get("bundleIdentifier")).strip()
                    for a in apps
                    if isinstance(a, dict) and a.get("bundleIdentifier")
                ]
                if out:
                    return out
        except Exception:
            pass
        finally:
            try:
                tmp_p.unlink(missing_ok=True)
            except Exception:
                pass
        return []

    def list_packages(self, include_system: bool = False) -> list[str]:
        """List installed bundle IDs. simctl on simulators, pymobiledevice3 / devicectl on real devices."""
        import json as _json

        if self._is_sim():
            try:
                proc = self._simctl(["listapps", self._serial])
                return _parse_simctl_listapps(proc.stdout or "", include_system)
            except Exception as exc:  # noqa: BLE001
                logger.debug("simctl list_packages failed: %s", exc)
                return []

        try:
            args = ["apps", "list"]
            if not include_system:
                args.extend(["--type", "User"])
            proc = self._pmd(args)
            if proc.returncode == 0 and not self._is_pmd_tunnel_or_cli_error(proc):
                data = _json.loads(proc.stdout or "")
                if isinstance(data, dict) and data:
                    return list(data.keys())
                if isinstance(data, list) and data:
                    return [str(x) for x in data]
        except Exception as exc:  # noqa: BLE001
            logger.debug("pmd list_packages failed, trying devicectl: %s", exc)

        return self._list_packages_via_devicectl(include_system=include_system)

    def _refresh_wda_after_app_change(
        self, package: Optional[str] = None, *, activate: bool = False
    ) -> None:
        """
        Synchronize WDA client state and invalidate UI cache after ``simctl`` /
        ``pymobiledevice3`` launches or terminates an app process outside WDA.
        """
        if activate and package and self._serial in wda_bridge._cache:
            cached = wda_bridge._cache.get(self._serial)
            activate_fn = getattr(cached, "app_activate", None)
            if callable(activate_fn):
                try:
                    activate_fn(package)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "WDA app_activate(%s) failed for [%s]: %s",
                        package,
                        self._serial,
                        exc,
                    )
        wda_bridge.reset_wda(self._serial)
        ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")

    def launch_app(
        self,
        package: str,
        activity: Optional[str] = None,
        args: Optional[list[str]] = None,
    ) -> dict:
        """Launch an app by bundle ID (simctl / pymobiledevice3 / CoreDevice devicectl)."""
        extra_args = [str(a) for a in args] if args else []
        if self._is_sim():
            try:
                proc = self._simctl(["launch", self._serial, package, *extra_args])
            except Exception as exc:  # noqa: BLE001
                return _err("launch_failed", package=package, detail=str(exc))
            if proc.returncode != 0:
                return _err("launch_failed", package=package, detail=proc.stderr or "")
            res_sim: dict = {"ok": True, "package": package, "engine": "simctl"}
            if extra_args:
                res_sim["args"] = extra_args
            self._refresh_wda_after_app_change(package, activate=True)
            return res_sim

        pmd_err_detail = ""
        need_devicectl = False
        try:
            proc = self._pmd(["developer", "dvt", "launch", package, *extra_args])
            if proc.returncode == 0 and not self._is_pmd_tunnel_or_cli_error(proc):
                res_pmd: dict = {"ok": True, "package": package, "engine": "pymobiledevice3"}
                if extra_args:
                    res_pmd["args"] = extra_args
                self._refresh_wda_after_app_change(package, activate=True)
                return res_pmd
            pmd_err_detail = (proc.stderr or proc.stdout or "").strip()
            need_devicectl = self._is_pmd_tunnel_or_cli_error(proc)
        except Exception as exc:  # noqa: BLE001
            pmd_err_detail = str(exc)
            need_devicectl = "pymobiledevice3 not found" in pmd_err_detail.lower()

        if need_devicectl:
            try:
                d_cmd = [*pmd_utils.devicectl_prefix(), "device", "process", "launch", "--device", self._serial, package]
                if extra_args:
                    d_cmd.extend(["--", *extra_args])
                d_proc = pmd_runner.run(d_cmd, timeout_s=15.0)
                if d_proc.returncode == 0:
                    res_dc: dict = {"ok": True, "package": package, "engine": "devicectl"}
                    if extra_args:
                        res_dc["args"] = extra_args
                    self._refresh_wda_after_app_change(package, activate=True)
                    return res_dc
                pmd_err_detail = (d_proc.stderr or d_proc.stdout or pmd_err_detail).strip()
            except Exception as exc2:  # noqa: BLE001
                pmd_err_detail = str(exc2)

        return _err("launch_failed", package=package, detail=pmd_err_detail)

    def force_stop(self, package: str) -> dict:
        """Force stop an app (simctl terminate / pmd kill / WDA or devicectl fallback)."""
        if self._is_sim():
            try:
                proc = self._simctl(["terminate", self._serial, package])
            except Exception as exc:  # noqa: BLE001
                return _err("force_stop_failed", package=package, detail=str(exc))
            if proc.returncode != 0:
                return _err("force_stop_failed", package=package, detail=proc.stderr or "")
            self._refresh_wda_after_app_change(package, activate=False)
            return {"ok": True, "package": package, "engine": "simctl"}

        pmd_err_detail = ""
        need_fallback = False
        try:
            proc = self._pmd(["developer", "dvt", "kill", package])
            if proc.returncode == 0 and not self._is_pmd_tunnel_or_cli_error(proc):
                self._refresh_wda_after_app_change(package, activate=False)
                return {"ok": True, "package": package, "engine": "pymobiledevice3"}
            pmd_err_detail = (proc.stderr or proc.stdout or "").strip()
            need_fallback = self._is_pmd_tunnel_or_cli_error(proc)
        except Exception as exc:  # noqa: BLE001
            pmd_err_detail = str(exc)
            need_fallback = "pymobiledevice3 not found" in pmd_err_detail.lower()

        if need_fallback:
            # Prefer live WDA app_terminate when connected (zero pid-lookup overhead)
            if self._serial in wda_bridge._cache:
                cached = wda_bridge._cache.get(self._serial)
                term_fn = getattr(cached, "app_terminate", None)
                if callable(term_fn):
                    try:
                        term_fn(package)
                        self._refresh_wda_after_app_change(package, activate=False)
                        return {"ok": True, "package": package, "engine": "wda"}
                    except Exception:
                        pass
        return _err("force_stop_failed", package=package, detail=pmd_err_detail)

    def clear_data(self, package: str) -> dict:
        """Clear application data. iOS v1: not_supported (no direct API; see design §4.4)."""
        res = _err("not_supported", package=package)
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def install_app(self, app_path: str) -> dict:
        """Install .app (simulator) or .ipa (real device). Form-factor split."""
        from phone_pilot.ios import system

        return system.install_app(self._serial, app_path)

    def uninstall(self, package: str, keep_data: bool = False) -> dict:
        """Uninstall an app. keep_data ignored on iOS. Form-factor split."""
        try:
            if self._is_sim():
                proc = self._simctl(["uninstall", self._serial, package])
                engine = "simctl"
            else:
                proc = self._pmd(["apps", "uninstall", package])
                engine = "pymobiledevice3"
        except Exception as exc:  # noqa: BLE001
            return _err("uninstall_failed", package=package, detail=str(exc))
        if proc.returncode != 0:
            return _err("uninstall_failed", package=package, detail=proc.stderr or "")
        res = {"ok": True, "package": package, "engine": engine}
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def uninstall_app(self, package: str) -> dict:
        """Uninstall app by bundle ID (alias for uninstall)."""
        return self.uninstall(package)


# ---------------------------------------------------------------------------
# iOSDriver (composite — DeviceDriver protocol, 42 entries total)
# ---------------------------------------------------------------------------


class iOSDriver:
    """
    iOS DeviceDriver implementation — skeleton with stubs.

    Combines iOSInputDriver / iOSScreenDriver / iOSUIDriver / iOSAppDriver.
    Satisfies all 42 DeviceDriver protocol entries.

    NO eager imports of pymobiledevice3 or facebook-wda in __init__.
    Those are deferred to bridge/runner layers (A2/A3).
    """

    def __init__(self, device_serial: str) -> None:
        """
        Initialize iOS driver.

        Args:
            device_serial: Device UDID (40-hex or UUID style for iOS).

        Raises:
            ValueError: If device_serial is empty.
        """
        if not device_serial:
            raise ValueError("device_serial is required")
        self._device_serial = device_serial
        self._serial = device_serial
        self._input = iOSInputDriver(device_serial)
        self._screen = iOSScreenDriver(device_serial)
        self._ui = iOSUIDriver(device_serial)
        self._app = iOSAppDriver(device_serial)

    # ---- sub-driver accessors (DeviceDriver protocol) ----

    @property
    def input(self) -> InputDriver:
        """Return input driver."""
        return self._input  # type: ignore[return-value]

    @property
    def screen(self) -> ScreenDriver:
        """Return screen driver."""
        return self._screen  # type: ignore[return-value]

    @property
    def ui(self) -> UIDriver:
        """Return UI driver."""
        return self._ui  # type: ignore[return-value]

    @property
    def app(self) -> AppDriver:
        """Return app driver."""
        return self._app  # type: ignore[return-value]

    # ---- identity (DeviceDriver protocol) ----

    @property
    def device_serial(self) -> str:
        """Return bound device UDID."""
        return self._device_serial

    @property
    def platform(self) -> str:
        """Return platform identifier."""
        return "ios"

    # ---- device-level control (DeviceDriver protocol, 17 entries) ----

    def _pmd(self, args: list[str], *, timeout_s: float = 30.0):
        """Run a `pymobiledevice3 ... --udid <serial>` command."""
        exe = pmd_utils.pmd_executable()
        return pmd_runner.run(
            [exe, *args, "--udid", self._device_serial], timeout_s=timeout_s
        )

    def go_home(self) -> dict:
        """Navigate to home screen via WDA."""

        def _do(client):
            client.home()
            return {"ok": True, "engine": "wda"}

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("go_home_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def go_back(self) -> dict:
        """
        Navigate back on iOS via fluid W3C left-edge swipe, verifying UI state delta
        via lightweight NavigationBar/Button predicate snapshot and auto-falling back
        to top-left Back or modal Close controls when edge-swipe is disabled.
        """
        import time

        def _probe_top_controls(client, pt_w: int, pt_h: int) -> tuple[str, Optional[tuple[int, int]]]:
            pred_fn = getattr(client, "find_elements_by_predicate", None)
            if not callable(pred_fn):
                return "", None
            hits: list = []
            # Avoid compound `visible == 1 AND (A OR B)` predicates which stall WDA on iOS 27 (~4-30s).
            # Prefer a single fast query for native `BackButton` (~200ms) first.
            for pred in ('name == "BackButton"', 'type == "XCUIElementTypeNavigationBar"'):
                try:
                    found = pred_fn(pred, max_items=2)
                except Exception:
                    found = []
                if isinstance(found, list) and found:
                    hits = found
                    break
            if not hits:
                return "", None
            sig_parts: list[str] = []
            best_back: Optional[tuple[int, int, int]] = None
            back_tokens = ("back", "backbutton", "返回", "戻る", "<", "‹")
            close_tokens = ("close", "dismiss", "cancel", "关闭", "取消", "閉じる", "×", "✕")
            for h in hits:
                if not isinstance(h, dict):
                    continue
                r = h.get("rect") or {}
                rx, ry = int(r.get("x", 0) or 0), int(r.get("y", 0) or 0)
                rw, rh = int(r.get("width", 0) or 0), int(r.get("height", 0) or 0)
                lbl = str(h.get("label") or "").strip()
                nm = str(h.get("name") or "").strip()
                tp = str(h.get("type") or "")
                sig_parts.append(f"{tp}:{nm}:{lbl}:{rx},{ry},{rw},{rh}")
                if rw <= 0 or rh <= 0 or "NavigationBar" in tp:
                    continue
                cx_pt, cy_pt = rx + rw // 2, ry + rh // 2
                comb = f"{lbl} {nm}".lower()
                if cy_pt <= int(pt_h * 0.18):
                    if any(bt == lbl.lower() or bt in comb for bt in back_tokens) and cx_pt <= int(pt_w * 0.35):
                        cand = (0, cx_pt, cy_pt)
                        if best_back is None or cand < best_back:
                            best_back = cand
                    elif any(ct == lbl.lower() or ct in comb for ct in close_tokens) and (
                        cx_pt <= int(pt_w * 0.22) or cx_pt >= int(pt_w * 0.78)
                    ):
                        cand = (1, cx_pt, cy_pt)
                        if best_back is None or cand < best_back:
                            best_back = cand
                    elif "Button" in tp and cx_pt <= int(pt_w * 0.22) and rw <= int(pt_w * 0.30):
                        cand = (2, cx_pt, cy_pt)
                        if best_back is None or cand < best_back:
                            best_back = cand
            back_pt = (best_back[1], best_back[2]) if best_back is not None else None
            return "|".join(sig_parts), back_pt

        def _do(client):
            cached_pt = getattr(self, "_pt_size_cache", None)
            if isinstance(cached_pt, tuple) and len(cached_pt) == 2 and cached_pt[0] > 0:
                pt_w, pt_h = cached_pt
            else:
                pt_w, pt_h = 390, 844
                try:
                    ws = client.window_size()
                    if (
                        isinstance(ws, (tuple, list))
                        and len(ws) == 2
                        and isinstance(ws[0], (int, float))
                        and int(ws[0]) > 0
                    ):
                        pt_w, pt_h = int(ws[0]), int(ws[1])
                        self._pt_size_cache = (pt_w, pt_h)
                except Exception:
                    pass

            before_sig, fallback_back_pt = _probe_top_controls(client, pt_w, pt_h)
            before = ""
            if not before_sig:
                try:
                    info = client.app_current()
                    before = info.get("bundleId", "") if isinstance(info, dict) else ""
                except Exception:
                    before = ""

            # Fast-path: on iOS 17-27 apps exposing a native top-left `BackButton`, tap it directly
            # instead of burning 1-15s on an edge-swipe that may stall WDA or be ignored.
            if before_sig and ":BackButton:" in before_sig and fallback_back_pt is not None:
                try:
                    client.tap(int(fallback_back_pt[0]), int(fallback_back_pt[1]))
                    time.sleep(0.25)
                    after_fast, _ = _probe_top_controls(client, pt_w, pt_h)
                    if after_fast != before_sig:
                        return {
                            "ok": True,
                            "engine": "wda",
                            "method": "navbar_or_modal_back",
                            "tapped_pt": [int(fallback_back_pt[0]), int(fallback_back_pt[1])],
                        }
                except Exception:
                    pass

            # 1) Primary: fluid W3C left-edge swipe back
            mid_y = max(200, int(pt_h * 0.46))
            end_x = max(240, int(pt_w * 0.64))
            client.swipe(6, mid_y, end_x, mid_y, 0.16)
            time.sleep(0.15)

            after_sig, after_back_pt = _probe_top_controls(client, pt_w, pt_h)
            if before_sig and after_sig and before_sig != after_sig:
                return {"ok": True, "engine": "wda", "method": "edge_swipe"}

            after = ""
            if not before_sig or not after_sig:
                try:
                    info2 = client.app_current()
                    after = info2.get("bundleId", "") if isinstance(info2, dict) else ""
                except Exception:
                    after = ""

                if before and after and before != after:
                    return {"ok": True, "engine": "wda", "method": "edge_swipe"}

            # 2) Fallback: tap top-left NavigationBar Back or modal corner Close button if edge-swipe was ignored
            tap_target = fallback_back_pt or after_back_pt
            if before_sig and before_sig == after_sig and tap_target is not None:
                try:
                    client.tap(int(tap_target[0]), int(tap_target[1]))
                    time.sleep(0.15)
                    after_sig2, _ = _probe_top_controls(client, pt_w, pt_h)
                    if after_sig2 != before_sig:
                        return {
                            "ok": True,
                            "engine": "wda",
                            "method": "navbar_or_modal_back",
                            "tapped_pt": [int(tap_target[0]), int(tap_target[1])],
                        }
                except Exception:
                    pass

            res: dict = {"ok": True, "engine": "wda"}
            if (before and after and before == after) and (not before_sig or before_sig == after_sig):
                res["warning"] = "go_back_may_not_have_worked"
            elif before_sig and before_sig == after_sig and not before:
                try:
                    info_b = client.app_current()
                    b_id = info_b.get("bundleId", "") if isinstance(info_b, dict) else ""
                except Exception:
                    b_id = ""
                if b_id:
                    res["warning"] = "go_back_may_not_have_worked"
            return res

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("go_back_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def go_recents(self) -> dict:
        """Navigate to App Switcher / recent apps screen (in WDA logical points)."""

        def _do(client):
            w, h = self._screen.get_screen_size()
            raw_s = getattr(client, "scale", 1.0)
            scale = float(raw_s) if isinstance(raw_s, (int, float)) and raw_s > 0 else 1.0
            pt_w = _to_pt(w, scale)
            pt_h = _to_pt(h, scale)
            client.swipe(pt_w // 2, max(1, pt_h - 8), pt_w // 2, int(pt_h * 0.6), 0.5)
            return {"ok": True, "engine": "wda_gesture"}

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("go_recents_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def unlock(self, pin: Optional[str] = None) -> dict:
        """Wake + unlock device screen via WDA (pin entry not supported in v1)."""

        def _do(client):
            client.unlock()
            return {"ok": True, "engine": "wda"}

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("unlock_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def lock_screen(self) -> dict:
        """Lock screen via WDA."""

        def _do(client):
            client.lock()
            return {"ok": True, "engine": "wda"}

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("lock_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def clear_background(self) -> dict:
        """Best-effort clear background apps. v1: not_supported."""
        return _err("not_supported")

    def shell(self, cmd: str) -> dict:
        """iOS 无宿主可执行的设备端 shell（非越狱）。v1: not_supported.
        iOS has no device-side shell without jailbreak. v1: not_supported."""
        return _err("not_supported", cmd=cmd)

    def device_info(self) -> dict:
        """Return device profile dict. Form-factor split (simctl / pmd lockdown)."""
        import json as _json

        if pmd_utils.detect_form_factor(self._device_serial) == "simulator":
            try:
                proc = pmd_runner.run(
                    pmd_utils.simctl_prefix() + ["list", "devices", "-j"],
                    timeout_s=15.0,
                )
                data = _json.loads(proc.stdout or "{}")
            except Exception as exc:  # noqa: BLE001
                return _err("device_info_failed", detail=str(exc))
            for runtime, items in (data.get("devices", {}) or {}).items():
                for it in items if isinstance(items, list) else []:
                    if it.get("udid") == self._device_serial:
                        return {
                            "ok": True,
                            "model": it.get("name", ""),
                            "os_version": runtime.split(".")[-1].replace("-", "."),
                            "device_name": it.get("name", ""),
                            "form_factor": "simulator",
                            "raw": it,
                        }
            return _err("device_info_failed", detail="simulator not found in list")

        try:
            proc = self._pmd(["lockdown", "info"])
            data = _json.loads(proc.stdout or "")
        except Exception as exc:  # noqa: BLE001
            return _err("device_info_failed", detail=str(exc))
        if not isinstance(data, dict):
            return _err("device_info_failed", detail="unparseable lockdown output")
        return {
            "ok": True,
            "model": data.get("ProductType", ""),
            "os_version": data.get("ProductVersion", ""),
            "device_name": data.get("DeviceName", ""),
            "form_factor": "real",
            "raw": data,
        }

    def open_deeplink(self, uri: str, package: Optional[str] = None, **kwargs) -> dict:
        """Open a page via deeplink/scheme URI through WDA."""

        def _do(client):
            client.open_url(uri)
            return {"ok": True, "uri": uri, "engine": "wda"}

        result = _wda_call(self._device_serial, _do)
        res = result if isinstance(result, dict) else _err("open_deeplink_failed")
        if res.get("ok"):
            ui_snapshot_cache.invalidate_device_ui(self._serial, platform="ios")
        return res

    def launch_from_home(self, app_name: str, **kwargs) -> dict:
        """Launch app from home screen (delegates to finder)."""
        return finder.launch_from_home(self._device_serial, app_name, **kwargs)

    def dump_memory_profile(self, package: str, **kwargs) -> dict:
        """hprof is Android-only. iOS: not_supported."""
        return _err("not_supported", package=package)

    def push_file(self, local_path: str, remote_path: str) -> dict:
        """Push a local file to the device's AFC media sandbox (real device only)."""
        try:
            proc = self._pmd(["afc", "push", local_path, remote_path])
        except Exception as exc:  # noqa: BLE001
            return _err("push_failed", detail=str(exc))
        if proc.returncode != 0 or "Usage:" in (proc.stderr or ""):
            return _err("push_failed", detail=(proc.stderr or "").strip()[:200])
        return {"ok": True, "local_path": local_path, "remote_path": remote_path}

    def pull_file(self, remote_path: str, local_path: str) -> dict:
        """Pull a file from the device's AFC sandbox to host (real device only)."""
        try:
            pathlib.Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            # `-i/--ignore-errors` is required by pymobiledevice3 afc pull.
            proc = self._pmd(["afc", "pull", "-i", remote_path, local_path])
        except Exception as exc:  # noqa: BLE001
            return _err("pull_failed", detail=str(exc))
        if proc.returncode != 0 or "Usage:" in (proc.stderr or ""):
            return _err("pull_failed", detail=(proc.stderr or "").strip()[:200])
        return {"ok": True, "remote_path": remote_path, "local_path": local_path}

    def remove_remote_file(self, remote_path: str) -> dict:
        """Remove a file from the device's AFC sandbox (real device only)."""
        try:
            proc = self._pmd(["afc", "rm", remote_path])
        except Exception as exc:  # noqa: BLE001
            return _err("remove_failed", detail=str(exc))
        if proc.returncode != 0 or "Usage:" in (proc.stderr or ""):
            return _err("remove_failed", detail=(proc.stderr or "").strip()[:200])
        return {"ok": True, "remote": remote_path}

    def read_log(self, lines: int = 200, **kwargs) -> str:
        """Read recent syslog output (best-effort). Form-factor split.

        Supports the same kwargs as the Android driver so the script_api log
        helpers (logcat_since / logcat_assert_sequence) work uniformly:
          - ``since``: iOS timestamp "YYYY-MM-DD HH:MM:SS[.ffffff]" → log show --start
          - ``tag_filter``: substring filter applied host-side per line
        """
        since = kwargs.get("since")
        tag_filter = kwargs.get("tag_filter")
        try:
            if pmd_utils.detect_form_factor(self._device_serial) == "simulator":
                cmd = pmd_utils.simctl_prefix() + [
                    "spawn",
                    self._device_serial,
                    "log",
                    "show",
                    "--style",
                    "syslog",
                ]
                if since:
                    cmd += ["--start", str(since)]
                else:
                    cmd += ["--last", "30s"]
                proc = pmd_runner.run(cmd, timeout_s=25.0)
            else:
                # pymobiledevice3 streams syslog; bound it with a short timeout.
                proc = self._pmd(["syslog"], timeout_s=6.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("read_log failed: %s", exc)
            return ""
        out = proc.stdout or ""
        if not out:
            return ""
        result_lines = out.splitlines()
        # Drop the "Timestamp ... (process)[PID]" header simctl prints.
        if result_lines and result_lines[0].lstrip().startswith("Timestamp"):
            result_lines = result_lines[1:]
        if tag_filter:
            result_lines = [ln for ln in result_lines if str(tag_filter) in ln]
        # `since` already bounds the window server-side; only tail when no `since`.
        if not since and lines:
            result_lines = result_lines[-int(lines) :]
        return "\n".join(result_lines)

    def logcat_time(self) -> Optional[str]:
        """Return the current host time as an iOS log marker for ``read_log(since=)``.

        iOS `log show --start` accepts local wall-clock "YYYY-MM-DD HH:MM:SS";
        the simulator shares the host clock, so host time is the correct marker.
        """
        import datetime

        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def clear_log(self) -> dict:
        """iOS syslog has no clear API. Returns not_supported."""
        return _err("not_supported")

    def dump_log(self, path: str, **kwargs) -> dict:
        """Export a slice of syslog to a host file."""
        try:
            lines = kwargs.pop("lines", 500)
            log_content = self.read_log(lines=lines, **kwargs)
            out_file = pathlib.Path(path)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(log_content, encoding="utf-8", errors="replace")
            return {
                "ok": True,
                "path": str(out_file.resolve()),
                "lines": len(log_content.splitlines()),
            }
        except Exception as exc:  # noqa: BLE001
            return _err("dump_log_failed", detail=str(exc))

    def install_app(self, app_path: str) -> dict:
        """Install app from host path."""
        return self._app.install_app(app_path)

    def uninstall_app(self, package: str) -> dict:
        """Uninstall app by bundle ID."""
        return self._app.uninstall(package)

    def start_log_capture(
        self,
        output_path: str,
        *,
        tags: str = "",
        exclude_tags: str = "",
        level: str = "",
        process: str = "",
    ) -> dict:
        """Start background syslog capture to a file (delegates to log_capture)."""
        return log_capture.start_log_capture(
            self._device_serial,
            output_path,
            tags=tags,
            exclude_tags=exclude_tags,
            level=level,
            process=process,
        )

    def start_console_log_capture(
        self,
        output_path: str,
        *,
        bundle_id: str,
        tags: str = "",
        exclude_tags: str = "",
        launch_args: Optional[list[str]] = None,
        terminate_existing: bool = True,
    ) -> dict:
        """Start unredacted real-device NSLog/stdout capture via ``xcrun devicectl --console``."""
        return log_capture.start_log_capture(
            self._device_serial,
            output_path,
            tags=tags,
            exclude_tags=exclude_tags,
            engine="devicectl",
            bundle_id=bundle_id,
            launch_args=launch_args,
            terminate_existing=terminate_existing,
        )

    def stop_log_capture(self, output_path: str) -> dict:
        """Stop background syslog capture for the given output_path."""
        return log_capture.stop_log_capture(self._device_serial, output_path)
