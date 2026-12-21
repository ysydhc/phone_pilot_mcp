"""
Bridge layer between phone_pilot and facebook-wda (WebDriverAgent).

Manages WDA client lifecycle with caching and failure tracking, mirroring
harmony/hmdriver_bridge.py. Implements the design's keep-alive reconnect
(ADR-4) crossed with the tunnel diagnostic (ADR-3):

  with_reconnect(serial, fn):
    1. run fn(client)
    2. on failure → reset, but FIRST probe the tunnel:
         - tunnel down  → return {"error": "ios_tunnel_unavailable"}  (ADR-3)
         - tunnel up     → rebuild session, retry fn once
    3. retry still fails → return {"error": "wda_connection_refused"},
       and flag the serial in _failed_serials.

Error codes (FROZEN, Plan §1.2):
  ios_tunnel_unavailable | wda_session_lost | wda_connection_refused
"""

from __future__ import annotations

import atexit
import glob
import hashlib
import json
import logging
import os
import pathlib
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from phone_pilot.ios.pmd import runner as pmd_runner
from phone_pilot.ios.pmd import utils as pmd_utils
from phone_pilot.ios.pmd.utils import probe_tunnel

logger = logging.getLogger(__name__)

# Cooldown window (seconds) after which a failed serial is automatically
# eligible for reconnection without manual reset_wda().
_FAILURE_COOLDOWN_S: float = 2.5


class _CooldownSet(set):
    """
    Set of failed device serials whose entries expire after ``_FAILURE_COOLDOWN_S``
    seconds so WDA can self-heal after transient disconnects.
    """

    def __init__(self) -> None:
        super().__init__()
        self._timestamps: dict[str, float] = {}

    def add(self, element: str) -> None:
        super().add(element)
        self._timestamps[element] = time.monotonic()

    def discard(self, element: str) -> None:
        super().discard(element)
        self._timestamps.pop(element, None)

    def remove(self, element: str) -> None:
        super().remove(element)
        self._timestamps.pop(element, None)

    def clear(self) -> None:
        super().clear()
        self._timestamps.clear()

    def is_expired(self, element: str, cooldown_s: Optional[float] = None) -> bool:
        if element not in self:
            return True
        ts = self._timestamps.get(element)
        if ts is None:
            return False
        limit = _FAILURE_COOLDOWN_S if cooldown_s is None else cooldown_s
        return (time.monotonic() - ts) >= limit


# Lazy-imported to avoid hard crash if facebook-wda is not installed
_WdaClient = None
_cache: dict[str, object] = {}
_failed_serials: _CooldownSet = _CooldownSet()
_serial_urls: dict[str, str] = {}
_serial_mjpeg_urls: dict[str, str] = {}
_forward_procs: dict[str, list[subprocess.Popen]] = {}
_last_heartbeat_touch: dict[str, float] = {}
_HEARTBEAT_THROTTLE_S: float = 5.0

# Negative cache for simulator WDA runner installation check (30s TTL)
_WDA_RUNNER_ABSENT_TTL_S: float = 30.0
_wda_runner_absent_until: dict[str, float] = {}


def clear_wda_runner_cache(serial: Optional[str] = None) -> None:
    """Clear negative cache for simulator WebDriverAgentRunner presence."""
    if serial:
        _wda_runner_absent_until.pop(serial, None)
    else:
        _wda_runner_absent_until.clear()


# ---------------------------------------------------------------------------
# Lazy import guard (mirrors hmdriver_bridge._ensure_hmdriver_class)
# ---------------------------------------------------------------------------


def _ensure_wda_class() -> None:
    """Lazy import facebook-wda Client class."""
    global _WdaClient
    if _WdaClient is not None:
        return
    try:
        import wda  # type: ignore[import-untyped]

        _WdaClient = wda.Client
    except ImportError as exc:
        raise ImportError(
            "facebook-wda is required for iOS support. "
            "Install it with: pip install phone-pilot[ios]"
        ) from exc


def _normalize_wda_endpoint(raw: str) -> str:
    """Normalize a port number or URL string into a full HTTP base URL."""
    val = raw.strip()
    if re.fullmatch(r"\d+", val):
        return f"http://127.0.0.1:{val}"
    if not val.startswith(("http://", "https://")):
        return f"http://{val}"
    return val


def set_wda_url(serial: str, url: str) -> None:
    """Register or clear a dedicated WDA URL/port for a specific device serial."""
    if not serial:
        return
    if not url or not url.strip():
        _serial_urls.pop(serial, None)
    else:
        _serial_urls[serial] = _normalize_wda_endpoint(url)


def set_wda_mjpeg_url(serial: str, url: str) -> None:
    """Register or clear a dedicated WDA MJPEG stream URL/port for a device serial."""
    if not serial:
        return
    if not url or not url.strip():
        _serial_mjpeg_urls.pop(serial, None)
    else:
        _serial_mjpeg_urls[serial] = _normalize_wda_endpoint(url)


def _lookup_env_serial_var(serial: str, prefix: str) -> Optional[str]:
    norm_key = f"{prefix}_{serial.upper().replace('-', '_')}"
    exact_key = f"{prefix}_{serial}"
    for key in (exact_key, norm_key):
        val = (os.environ.get(key) or "").strip()
        if val:
            return _normalize_wda_endpoint(val)
    return None


def _lookup_env_serial_url(serial: str) -> Optional[str]:
    """Resolve per-serial WDA URL from environment variables if configured."""
    direct = _lookup_env_serial_var(serial, "PHONE_PILOT_WDA_URL")
    if direct:
        return direct

    for map_var in ("PHONE_PILOT_WDA_URLS", "PHONE_PILOT_WDA_PORTS"):
        raw_map = (os.environ.get(map_var) or "").strip()
        if not raw_map:
            continue
        if raw_map.startswith("{"):
            try:
                parsed = json.loads(raw_map)
                if isinstance(parsed, dict) and serial in parsed:
                    return _normalize_wda_endpoint(str(parsed[serial]))
            except Exception:
                pass
        for item in raw_map.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                if k.strip() == serial and v.strip():
                    return _normalize_wda_endpoint(v.strip())
    return None


def wda_base_url(serial: Optional[str] = None) -> str:
    """
    WDA base URL the client connects to.

    Resolution order when ``serial`` is provided:
      1. Programmatic mapping via ``set_wda_url(serial, url)`` (``_serial_urls``)
      2. ``PHONE_PILOT_WDA_URL_<SERIAL>`` or ``PHONE_PILOT_WDA_URLS`` / ``PHONE_PILOT_WDA_PORTS``
      3. ``PHONE_PILOT_WDA_URL`` environment variable
      4. Default ``http://127.0.0.1:8100`` (ADR-9 — bound to loopback only)
    """
    if serial:
        if serial in _serial_urls:
            return _serial_urls[serial]
        env_url = _lookup_env_serial_url(serial)
        if env_url:
            return env_url

    return _normalize_wda_endpoint(
        os.environ.get("PHONE_PILOT_WDA_URL") or "http://127.0.0.1:8100"
    )


def wda_mjpeg_url(serial: Optional[str] = None) -> str:
    """
    Resolve the WDA MJPEG streaming endpoint for ``serial``.

    Resolution order:
      1. Programmatic mapping via ``set_wda_mjpeg_url(serial, url)``
      2. ``PHONE_PILOT_WDA_MJPEG_URL_<SERIAL>``
      3. ``PHONE_PILOT_WDA_MJPEG_URL`` environment variable
      4. Derived from ``wda_base_url(serial)`` port + 1000 (e.g. 8100 → 9100, 8200 → 9200)
    """
    if serial:
        if serial in _serial_mjpeg_urls:
            return _serial_mjpeg_urls[serial]
        env_serial = _lookup_env_serial_var(serial, "PHONE_PILOT_WDA_MJPEG_URL")
        if env_serial:
            return env_serial
    env_global = (os.environ.get("PHONE_PILOT_WDA_MJPEG_URL") or "").strip()
    if env_global:
        return _normalize_wda_endpoint(env_global)

    base = wda_base_url(serial)
    parsed = urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    wda_port = parsed.port or 8100
    mjpeg_port = wda_port + 1000 if wda_port < 64535 else 9100
    return f"http://{host}:{mjpeg_port}"


def _is_loopback_port_free(port: int) -> bool:
    """Best-effort check whether ``127.0.0.1:<port>`` is available to bind."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


def allocate_wda_port(
    serial: str,
    *,
    base_port: int = 8200,
    span: int = 100,
    check_free: bool = True,
) -> int:
    """
    Allocate a deterministic, non-8100 loopback port for ``serial`` so physical
    devices or secondary simulators never collide with default port 8100.
    """
    digest = int(hashlib.sha256((serial or "default").encode("utf-8")).hexdigest()[:8], 16)
    start_offset = digest % max(1, span)
    for step in range(max(1, span)):
        port = base_port + ((start_offset + step) % max(1, span))
        if not check_free or _is_loopback_port_free(port):
            return port
    return base_port + start_offset


def stop_wda_forward(serial: str) -> None:
    """Terminate any managed USB port-forwarding subprocesses for ``serial``."""
    procs = _forward_procs.pop(serial, [])
    for proc in procs:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def ensure_real_device_wda_forward(
    serial: str,
    *,
    wda_port: Optional[int] = None,
    mjpeg_port: Optional[int] = None,
    device_wda_port: int = 8100,
    device_mjpeg_port: int = 9100,
) -> dict:
    """
    Ensure USB port forwarding for a physical iOS device (WDA + MJPEG) on
    isolated non-8100 host ports, and register them via ``set_wda_url`` /
    ``set_wda_mjpeg_url``.
    """
    if not serial:
        return {"ok": False, "error": "serial_required"}

    existing = _forward_procs.get(serial)
    if existing and all(p.poll() is None for p in existing):
        return {
            "ok": True,
            "reused": True,
            "wda_url": wda_base_url(serial),
            "mjpeg_url": wda_mjpeg_url(serial),
        }

    stop_wda_forward(serial)

    det_wda = wda_port or allocate_wda_port(serial, base_port=8200, span=100, check_free=False)
    det_mjpeg = mjpeg_port or (det_wda + 1000)
    if not _is_loopback_port_free(det_wda) and not _is_loopback_port_free(det_mjpeg):
        det_url = f"http://127.0.0.1:{det_wda}"
        ok_live, _ = is_wda_xctest_healthy(det_url, timeout_s=1.2)
        if ok_live:
            det_m_url = f"http://127.0.0.1:{det_mjpeg}"
            set_wda_url(serial, det_url)
            set_wda_mjpeg_url(serial, det_m_url)
            return {
                "ok": True,
                "reused": True,
                "external_forward": True,
                "wda_url": det_url,
                "mjpeg_url": det_m_url,
            }

    local_wda = wda_port or allocate_wda_port(serial, base_port=8200, span=100)
    local_mjpeg = mjpeg_port or (local_wda + 1000)

    iproxy = shutil.which("iproxy") or (
        "/opt/homebrew/bin/iproxy" if os.path.isfile("/opt/homebrew/bin/iproxy") else None
    )
    pmd_exe: Optional[str] = None
    try:
        pmd_exe = pmd_utils.pmd_executable()
    except Exception:
        for cand_pmd in (
            os.path.expanduser("~/.local/bin/pymobiledevice3"),
            os.path.expanduser("~/miniconda3/bin/pymobiledevice3"),
            "/opt/homebrew/bin/pymobiledevice3",
        ):
            if os.path.isfile(cand_pmd) and os.access(cand_pmd, os.X_OK):
                pmd_exe = cand_pmd
                break

    def _build_fwd_cmd(local_p: int, remote_p: int) -> Optional[list[str]]:
        if pmd_exe:
            return [pmd_exe, "usbmux", "forward", "--udid", serial, str(local_p), str(remote_p)]
        if iproxy:
            return [iproxy, "-u", serial, f"{local_p}:{remote_p}"]
        return None

    wda_cmd = _build_fwd_cmd(local_wda, device_wda_port)
    mjpeg_cmd = _build_fwd_cmd(local_mjpeg, device_mjpeg_port)
    if not wda_cmd or not mjpeg_cmd:
        return {
            "ok": False,
            "error": "forwarder_unavailable",
            "hint": "Neither pymobiledevice3 nor iproxy is installed on PATH.",
        }

    procs: list[subprocess.Popen] = []
    try:
        for cmd in (wda_cmd, mjpeg_cmd):
            procs.append(
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=(os.name == "posix"),
                )
            )
    except Exception as exc:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        return {"ok": False, "error": "forward_start_failed", "detail": str(exc)}

    _forward_procs[serial] = procs
    wda_url = f"http://127.0.0.1:{local_wda}"
    mjpeg_url = f"http://127.0.0.1:{local_mjpeg}"
    set_wda_url(serial, wda_url)
    set_wda_mjpeg_url(serial, mjpeg_url)
    return {
        "ok": True,
        "reused": False,
        "wda_url": wda_url,
        "mjpeg_url": mjpeg_url,
        "engine": "pymobiledevice3" if pmd_exe else "iproxy",
    }


_CORESIM_UDID_RE = re.compile(
    r"/CoreSimulator/Devices/([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})/"
)


def _detect_simulator_wda_owner_udid(base_url: str) -> Optional[str]:
    """
    Best-effort macOS inspection of which CoreSimulator UDID owns the process
    listening on loopback ``base_url``. Returns None if undetectable.
    """
    try:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if host not in ("127.0.0.1", "localhost") or not port:
            return None
        lsof_proc = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if lsof_proc.returncode != 0 or not (lsof_proc.stdout or "").strip():
            return None
        pids = [p.strip() for p in lsof_proc.stdout.splitlines() if p.strip().isdigit()]
        if not pids:
            return None
        ps_proc = subprocess.run(
            ["ps", "-p", ",".join(pids), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        match = _CORESIM_UDID_RE.search(ps_proc.stdout or "")
        if match:
            return match.group(1)
    except Exception:
        return None
    return None


def _verify_client_serial(
    client: object, serial: str, *, base_url: Optional[str] = None
) -> None:
    """
    Verify that the connected WDA instance belongs to ``serial`` across 3 layers:
      1. Explicit UDID in ``status()`` (``udid`` / ``ios.udid``).
      2. Form-factor cross-check: ``ios.simulatorVersion`` vs ``detect_form_factor(serial)``
         (catches real device serial accidentally hitting simulator WDA on 8100, or vice versa).
      3. Host-side simulator port owner check: when targeting a simulator, verifies the
         process listening on loopback ``base_url`` is not inside another simulator's
         ``/CoreSimulator/Devices/<OTHER_UDID>/`` container.
    """
    if not serial:
        return
    status_fn = getattr(client, "status", None)
    info = None
    if callable(status_fn):
        try:
            info = status_fn()
        except Exception:
            info = None

    if isinstance(info, dict):
        ios_info = info.get("ios")
        actual_udid = info.get("udid") or (
            ios_info.get("udid") if isinstance(ios_info, dict) else None
        )
        if (
            isinstance(actual_udid, str)
            and actual_udid.strip()
            and actual_udid.strip().lower() != serial.strip().lower()
        ):
            raise RuntimeError(
                f"WDA target mismatch: expected [{serial}], got [{actual_udid.strip()}]"
            )

        # Layer 2: form-factor cross-check (real vs simulator)
        if isinstance(ios_info, dict):
            sim_ver = ios_info.get("simulatorVersion")
            has_sim_ver = isinstance(sim_ver, str) and bool(sim_ver.strip())
            try:
                expected_form = pmd_utils.detect_form_factor(serial)
            except Exception:
                expected_form = "unknown"
            if expected_form == "real" and has_sim_ver:
                raise RuntimeError(
                    f"WDA target mismatch: expected real device [{serial}], "
                    f"but WDA endpoint ({base_url or wda_base_url(serial)}) is bound to a simulator "
                    f"(simulatorVersion={sim_ver}). Use set_wda_url() or ensure_real_device_wda_forward() "
                    "to isolate the real device on a dedicated port (e.g. 8200)."
                )
            os_info = info.get("os")
            has_os_ver = isinstance(os_info, dict) and bool(os_info.get("version"))
            if expected_form == "simulator" and not has_sim_ver and has_os_ver:
                raise RuntimeError(
                    f"WDA target mismatch: expected simulator [{serial}], "
                    f"but WDA endpoint ({base_url or wda_base_url(serial)}) is bound to a physical device."
                )

    # Layer 3: multi-simulator loopback port owner check
    url_to_check = base_url or wda_base_url(serial)
    try:
        expected_form_l3 = pmd_utils.detect_form_factor(serial)
    except Exception:
        expected_form_l3 = "unknown"
    if expected_form_l3 == "simulator" and url_to_check:
        owner_udid = _detect_simulator_wda_owner_udid(url_to_check)
        if owner_udid and owner_udid.strip().lower() != serial.strip().lower():
            raise RuntimeError(
                f"WDA target mismatch: endpoint ({url_to_check}) is owned by simulator "
                f"[{owner_udid}], expected [{serial}]. Set PHONE_PILOT_WDA_URL_{serial.upper().replace('-', '_')} "
                "or restart WDA on the target simulator."
            )


def _safe_wda_tag(serial: str, port: int) -> str:
    clean = re.sub(r"[^\w\-\.]", "_", (serial or "default").strip())
    return f"wda_{clean}_{int(port)}"


def touch_wda_heartbeat(serial: str, *, port: Optional[int] = None) -> None:
    """Throttled update of the WDA supervisor heartbeat file so active sessions aren't reaped."""
    if not serial:
        return
    now = time.monotonic()
    last = _last_heartbeat_touch.get(serial, 0.0)
    if (now - last) < _HEARTBEAT_THROTTLE_S:
        return
    _last_heartbeat_touch[serial] = now
    try:
        from phone_pilot.core import runtime_config

        if port is None:
            parsed = urlparse(wda_base_url(serial))
            port = parsed.port or 8100
        rt_dir = runtime_config.get_wda_runtime_dir()
        hb_path = rt_dir / f"{_safe_wda_tag(serial, port)}.heartbeat"
        if hb_path.exists():
            os.utime(hb_path, None)
    except Exception:
        pass


def is_wda_xctest_healthy(base_url: str, *, timeout_s: float = 2.5) -> tuple[bool, str]:
    """Probe `/status` + fast `/wda/activeAppInfo` (fallback `/source`) to reject zombie WDA without stalling on huge UI trees."""
    base = base_url.rstrip("/")
    try:
        req_st = urllib.request.Request(f"{base}/status", method="GET")
        with urllib.request.urlopen(req_st, timeout=timeout_s) as resp:
            if resp.status != 200:
                return False, f"status_http_{resp.status}"
    except Exception as exc:
        return False, f"unreachable:{exc}"

    try:
        req_app = urllib.request.Request(f"{base}/wda/activeAppInfo", method="GET")
        with urllib.request.urlopen(req_app, timeout=min(2.5, timeout_s)) as resp_app:
            if resp_app.status == 200:
                raw_app = resp_app.read()
                if raw_app:
                    pl_app = json.loads(raw_app.decode("utf-8", errors="replace"))
                    val_app = pl_app.get("value") if isinstance(pl_app, dict) else None
                    if isinstance(val_app, dict) and "error" not in val_app and "traceback" not in val_app:
                        if val_app.get("bundleId") or val_app.get("bundleID") or val_app.get("pid"):
                            return True, "healthy"
    except Exception:
        pass

    try:
        req_src = urllib.request.Request(f"{base}/source?format=json", method="GET")
        with urllib.request.urlopen(req_src, timeout=timeout_s) as resp_src:
            if resp_src.status != 200:
                return False, f"orphan_unattached_source_http_{resp_src.status}"
            raw = resp_src.read()
            if not raw:
                return False, "orphan_unattached_empty_source"
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                return True, "healthy"
            val = payload.get("value") if isinstance(payload, dict) else None
            if isinstance(val, dict):
                if "error" in val or "traceback" in val:
                    return False, f"orphan_unattached_w3c_error:{val.get('error', 'unknown')}"
                if not any(k in val for k in ("type", "children", "frame", "rect", "bundleId", "tree")):
                    return False, "orphan_unattached_empty_tree"
            elif isinstance(val, str):
                if "<XCUIElementType" not in val and '"type"' not in val:
                    return False, "orphan_unattached_invalid_source_str"
            else:
                return False, "orphan_unattached_missing_value"
            return True, "healthy"
    except urllib.error.HTTPError as hexc:
        return False, f"orphan_unattached_source_http_{hexc.code}"
    except Exception as exc:
        return False, f"orphan_unattached_source_err:{exc}"


def locate_simulator_wda_runner_app(
    serial: str = "",
    *,
    strict_udid: bool = False,
) -> Optional[str]:
    """Locate prebuilt `WebDriverAgentRunner-Runner.app` in CoreSimulator or DerivedData."""
    if serial:
        try:
            if pmd_utils.detect_form_factor(serial) == "real":
                return None
        except Exception:
            pass
    env_override = (os.environ.get("PHONE_PILOT_WDA_RUNNER_APP") or "").strip()
    if env_override:
        cand_env = pathlib.Path(env_override).expanduser()
        if (cand_env / "PlugIns" / "WebDriverAgentRunner.xctest").is_dir():
            return str(cand_env.resolve())

    patterns: list[str] = []
    if serial:
        patterns.append(
            f"~/Library/Developer/CoreSimulator/Devices/{serial}/data/Containers/Bundle/Application/*/WebDriverAgentRunner-Runner.app"
        )
    if not strict_udid:
        patterns.extend(
            [
                "~/Library/Developer/CoreSimulator/Devices/*/data/Containers/Bundle/Application/*/WebDriverAgentRunner-Runner.app",
                "~/Library/Developer/Xcode/DerivedData/*/Build/Products/*-iphonesimulator/WebDriverAgentRunner-Runner.app",
            ]
        )
    for pat in patterns:
        matches = glob.glob(os.path.expanduser(pat))
        matches.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0, reverse=True)
        for cand in matches:
            if os.path.isdir(os.path.join(cand, "PlugIns", "WebDriverAgentRunner.xctest")):
                return str(pathlib.Path(cand).resolve())
    return None


def _read_runner_bundle_id(runner_p: pathlib.Path) -> str:
    """Read CFBundleIdentifier from Runner Info.plist (fallback to standard WDA identifier)."""
    info_plist = runner_p / "Info.plist"
    if info_plist.is_file():
        try:
            with info_plist.open("rb") as fh:
                pl = plistlib.load(fh)
            bid = str(pl.get("CFBundleIdentifier") or "").strip()
            if bid:
                return bid
        except Exception:
            pass
    return "com.facebook.WebDriverAgentRunner.xctrunner"


def build_wda_xctestrun(
    runner_app: str | pathlib.Path,
    *,
    port: int = 8100,
    mjpeg_port: int = 9100,
    is_real_device: bool = False,
    target_app_path: str = "",
    out_path: Optional[pathlib.Path] = None,
) -> pathlib.Path:
    """Generate an Xcode 26+ compatible `.xctestrun` plist for simulator or physical iPhone."""
    from phone_pilot.core import runtime_config

    runner_p = pathlib.Path(runner_app).expanduser().resolve()
    xctest_bundle = runner_p / "PlugIns" / "WebDriverAgentRunner.xctest"
    host_bundle_id = _read_runner_bundle_id(runner_p)
    platform_dir = "iPhoneOS.platform" if is_real_device else "iPhoneSimulator.platform"

    ui_target_p: Optional[pathlib.Path] = None
    if target_app_path and str(target_app_path).strip():
        cand = pathlib.Path(str(target_app_path).strip()).expanduser()
        if cand.is_dir():
            ui_target_p = cand.resolve()
    elif not is_real_device:
        ui_target_p = runner_p

    dep_paths = [str(runner_p), str(xctest_bundle)]
    if ui_target_p is not None and str(ui_target_p) not in dep_paths:
        dep_paths.append(str(ui_target_p))

    dt_mode = "YES" if (os.environ.get("PHONE_PILOT_WDA_DEBUG_LOG") or "").strip() in ("1", "true", "yes") else "NO"
    dest = (
        pathlib.Path(out_path)
        if out_path is not None
        else (runtime_config.get_wda_runtime_dir() / f"wda_port_{int(port)}.xctestrun")
    )
    env_vars = {
        "OS_ACTIVITY_DT_MODE": dt_mode,
        "SQLITE_ENABLE_THREAD_ASSERTIONS": "1",
        "USE_IP": "127.0.0.1",
        "USE_PORT": str(int(port)),
        "MJPEG_SERVER_PORT": str(int(mjpeg_port)),
    }
    test_cfg: dict[str, Any] = {
        "BlueprintName": "WebDriverAgentRunner",
        "BundleIdentifiersForCrashReportEmphasis": [
            "com.facebook.WebDriverAgentLib",
            "com.facebook.WebDriverAgentRunner",
            host_bundle_id,
        ],
        "DependentProductPaths": dep_paths,
        "EnvironmentVariables": dict(env_vars),
        "IsUITestBundle": True,
        "IsXCTRunnerHostedTestBundle": True,
        "ProductModuleName": "WebDriverAgentRunner",
        "SystemAttachmentLifetime": "keepNever",
        "UserAttachmentLifetime": "keepNever",
        "TestBundlePath": "__TESTHOST__/PlugIns/WebDriverAgentRunner.xctest",
        "TestHostBundleIdentifier": host_bundle_id,
        "TestHostPath": str(runner_p),
        "TestingEnvironmentVariables": {
            "DYLD_FRAMEWORK_PATH": (
                f"__TESTHOST__/Frameworks:"
                f"__PLATFORMS__/{platform_dir}/Developer/Library/Frameworks"
            ),
            "DYLD_LIBRARY_PATH": (
                f"__TESTHOST__/Frameworks:"
                f"__PLATFORMS__/{platform_dir}/Developer/usr/lib"
            ),
            "USE_IP": "127.0.0.1",
            "USE_PORT": str(int(port)),
            "MJPEG_SERVER_PORT": str(int(mjpeg_port)),
        },
    }
    if ui_target_p is not None:
        test_cfg["UITargetAppPath"] = str(ui_target_p)
    else:
        test_cfg["UseUITargetAppProvidedByTests"] = True

    payload = {"WebDriverAgentRunner": test_cfg}
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as fh:
        plistlib.dump(payload, fh)
    return dest


def reap_orphan_simulator_wda(
    serial: str = "",
    *,
    port: int = 8100,
    run_cmd: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Terminate unattached or orphaned simulator WDA processes scoped to `serial` / `port`."""
    from phone_pilot.core import runtime_config
    from phone_pilot.core.process_guard import terminate_gracefully

    reaped_pids: list[int] = []
    try:
        rt_dir = runtime_config.get_wda_runtime_dir()
        if rt_dir.is_dir():
            tag_prefix = _safe_wda_tag(serial, port) if serial else ""
            for meta_file in rt_dir.glob("wda_*.meta.json"):
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                m_port = int(meta.get("port") or 0)
                m_ser = str(meta.get("serial") or "")
                m_state = str(meta.get("state") or "")
                if m_state == "running" and (
                    (port > 0 and m_port == port)
                    or (tag_prefix and meta_file.name.startswith(tag_prefix))
                    or (serial and m_ser == serial)
                ):
                    for key, exp_cmd in (
                        ("supervisor_pid", "process_guard"),
                        ("xcodebuild_pid", "xcodebuild"),
                    ):
                        pid = int(meta.get(key) or 0)
                        if pid > 1:
                            if terminate_gracefully(
                                pid,
                                pgid=0,
                                expected_cmd=exp_cmd,
                                first_sig=15,
                                grace_s=2.0,
                                term_grace_s=1.0,
                            ):
                                reaped_pids.append(pid)
    except Exception:
        pass

    if port > 0:
        for pat in (f"wda_sim_{port}", f"_{port}.xctestrun"):
            try:
                run_cmd(
                    ["pkill", "-f", pat],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except Exception:
                pass

    if serial:
        try:
            run_cmd(
                [*pmd_utils.simctl_prefix(), "terminate", serial, "com.facebook.WebDriverAgentRunner.xctrunner"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except Exception:
            pass

    return {"ok": True, "serial": serial, "port": port, "reaped_pids": reaped_pids}


def _resolve_xcodebuild_toolchain() -> tuple[str, dict[str, str]]:
    env: dict[str, str] = {}
    dev_dir = (os.environ.get("DEVELOPER_DIR") or "").strip()
    if not dev_dir:
        try:
            xs = subprocess.run(
                ["xcode-select", "-p"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            cand = (xs.stdout or "").strip()
            if xs.returncode == 0 and cand and "CommandLineTools" not in cand and os.path.isdir(cand):
                dev_dir = cand
        except Exception:
            pass
    if not dev_dir and os.path.isdir("/Applications/Xcode.app/Contents/Developer"):
        dev_dir = "/Applications/Xcode.app/Contents/Developer"
    if dev_dir:
        env["DEVELOPER_DIR"] = dev_dir
        cand_xb = os.path.join(dev_dir, "usr", "bin", "xcodebuild")
        if os.path.isfile(cand_xb):
            return cand_xb, env
    return shutil.which("xcodebuild") or "xcodebuild", env


def ensure_simulator_wda_running(
    serial: str,
    *,
    port: Optional[int] = None,
    timeout_s: float = 25.0,
    runner_app_override: str = "",
    target_app_path: str = "",
    idle_ttl_s: Optional[float] = None,
    max_age_s: Optional[float] = None,
    log_max_mb: Optional[float] = None,
    xcodebuild_cmd_override: Optional[list[str]] = None,
    health_fn: Optional[Callable[[], tuple[bool, str]]] = None,
    exec_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Ensure simulator WDA is running under `wda-supervisor` with fixed `-derivedDataPath`, log cap & Idle TTL."""
    from phone_pilot.core import runtime_config
    from phone_pilot.core import process_guard
    from phone_pilot.core.device_lease import _DEFAULT_LOCK_DIR, _sanitize_serial

    if not serial:
        return {"ok": False, "error": "serial_required"}

    if port is None:
        parsed = urlparse(wda_base_url(serial))
        port = parsed.port or 8100

    base_url = f"http://127.0.0.1:{port}"
    check_health = health_fn or (lambda: is_wda_xctest_healthy(base_url, timeout_s=2.5))
    ok_init, det_init = check_health()
    if ok_init:
        set_wda_url(serial, base_url)
        touch_wda_heartbeat(serial, port=port)
        clear_wda_runner_cache(serial)
        reset_wda(serial)
        return {
            "ok": True,
            "already_running": True,
            "port": port,
            "serial": serial,
            "detail": det_init,
        }

    reaped_orphan = False
    port_busy = not _is_loopback_port_free(port)
    if "orphan" in det_init.lower() or (health_fn is None and port_busy):
        reap_orphan_simulator_wda(serial, port=port, run_cmd=exec_fn or subprocess.run)
        reaped_orphan = True
        if exec_fn is None:
            time.sleep(0.5)

    derived_data_dir = runtime_config.get_wda_derived_data_dir() / f"port_{port}"
    runtime_dir = runtime_config.get_wda_runtime_dir()
    derived_data_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    tag = _safe_wda_tag(serial, port)
    xctestrun_path = runtime_dir / f"{tag}.xctestrun"
    log_path = runtime_dir / f"{tag}.log"
    meta_path = runtime_dir / f"{tag}.meta.json"
    heartbeat_path = runtime_dir / f"{tag}.heartbeat"
    sup_cfg_path = runtime_dir / f"{tag}.supervisor.json"

    if xcodebuild_cmd_override is not None:
        cmd = list(xcodebuild_cmd_override)
        xb_env: dict[str, str] = {}
    else:
        runner_app = runner_app_override or locate_simulator_wda_runner_app(serial)
        if not runner_app:
            return {
                "ok": False,
                "error": "wda_runner_app_not_found",
                "serial": serial,
                "port": port,
                "reaped_orphan": reaped_orphan,
            }
        build_wda_xctestrun(
            runner_app,
            port=port,
            target_app_path=target_app_path,
            out_path=xctestrun_path,
        )
        xcodebuild_bin, xb_env = _resolve_xcodebuild_toolchain()
        cmd = [
            xcodebuild_bin,
            "test-without-building",
            "-xctestrun",
            str(xctestrun_path),
            "-destination",
            f"id={serial}",
            "-derivedDataPath",
            str(derived_data_dir),
            "-quiet",
        ]

    eff_idle_s = runtime_config.get_wda_idle_ttl_s(idle_ttl_s)
    eff_max_age_s = runtime_config.get_wda_max_age_s(max_age_s)
    eff_log_max_b = runtime_config.get_wda_log_max_bytes(log_max_mb)
    lease_meta_file = pathlib.Path(_DEFAULT_LOCK_DIR) / f"{_sanitize_serial(serial)}.json"

    sup_payload = {
        "mode": "wda-supervisor",
        "serial": serial,
        "port": port,
        "cmd": cmd,
        "env": xb_env,
        "derived_data_dir": str(derived_data_dir),
        "log_path": str(log_path),
        "meta_path": str(meta_path),
        "heartbeat_path": str(heartbeat_path),
        "lease_meta_path": str(lease_meta_file),
        "simctl_prefix": pmd_utils.simctl_prefix(),
        "idle_ttl_s": eff_idle_s,
        "max_age_s": eff_max_age_s,
        "log_max_bytes": eff_log_max_b,
    }
    sup_cfg_path.write_text(json.dumps(sup_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "posix":
        popen_kw["start_new_session"] = True

    sup_proc = subprocess.Popen(
        [
            sys.executable,
            "-S",
            str(pathlib.Path(process_guard.__file__).resolve()),
            "--config-file",
            str(sup_cfg_path),
        ],
        **popen_kw,
    )

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        if sup_proc.poll() is not None:
            break
        ok_now, det_now = check_health()
        if ok_now:
            set_wda_url(serial, base_url)
            touch_wda_heartbeat(serial, port=port)
            clear_wda_runner_cache(serial)
            reset_wda(serial)
            return {
                "ok": True,
                "bootstrapped": True,
                "reaped_orphan": reaped_orphan,
                "serial": serial,
                "port": port,
                "supervisor_pid": sup_proc.pid,
                "derived_data_dir": str(derived_data_dir),
                "log_path": str(log_path),
                "meta_path": str(meta_path),
                "heartbeat_path": str(heartbeat_path),
                "cmd": cmd,
                "detail": det_now,
            }
        time.sleep(0.25 if xcodebuild_cmd_override is not None else 0.5)

    return {
        "ok": False,
        "error": "wda_start_timeout",
        "serial": serial,
        "port": port,
        "reaped_orphan": reaped_orphan,
        "derived_data_dir": str(derived_data_dir),
        "log_path": str(log_path),
        "meta_path": str(meta_path),
        "cmd": cmd,
    }


def _try_launch_simulator_wda(serial: str) -> bool:
    """
    Best-effort auto-launch of an installed WebDriverAgentRunner on a booted simulator.

    Prefers controlled `ensure_simulator_wda_running` (with XCTest attachment, fixed
    `-derivedDataPath`, capped logs, and Idle TTL) when a prebuilt Runner `.app` exists
    inside `<serial>`'s simulator container; falls back to `simctl launch` otherwise.
    """
    if not serial:
        return False
    now = time.monotonic()
    absent_until = _wda_runner_absent_until.get(serial, 0.0)
    if absent_until > now:
        return False
    try:
        if pmd_utils.detect_form_factor(serial) != "simulator":
            return False
        strict_runner = locate_simulator_wda_runner_app(serial, strict_udid=True)
        if strict_runner:
            boot = ensure_simulator_wda_running(
                serial,
                runner_app_override=strict_runner,
                timeout_s=20.0,
            )
            if boot.get("ok"):
                return True
        prefix = pmd_utils.simctl_prefix()
        proc = pmd_runner.run(prefix + ["listapps", serial], timeout_s=10.0)
        out = proc.stdout or ""
        candidates: list[str] = []
        for match in re.finditer(
            r'"?([A-Za-z0-9_.\-]*WebDriverAgentRunner[A-Za-z0-9_.\-]*)"?\s*=',
            out,
        ):
            bundle_id = match.group(1)
            if bundle_id not in candidates:
                candidates.append(bundle_id)
        if not candidates and "WebDriverAgentRunner" in out:
            candidates.append("com.facebook.WebDriverAgentRunner.xctrunner")
        if not candidates:
            if proc.returncode == 0:
                _wda_runner_absent_until[serial] = (
                    time.monotonic() + _WDA_RUNNER_ABSENT_TTL_S
                )
            return False
        _wda_runner_absent_until.pop(serial, None)
        for bundle_id in candidates:
            launch_proc = pmd_runner.run(
                prefix + ["launch", serial, bundle_id], timeout_s=10.0
            )
            if launch_proc.returncode == 0:
                logger.info(
                    "Auto-launched simulator WDA runner [%s] on [%s]",
                    bundle_id,
                    serial,
                )
                return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("Auto-launch simulator WDA failed for [%s]: %s", serial, exc)
    return False


def discover_real_device_wda_signing(serial: str) -> dict[str, str]:
    """Dynamically discover installed WDA Runner bundle ID & matching Apple Team ID for ``serial``."""
    env_team = (os.environ.get("PHONE_PILOT_WDA_TEAM_ID") or "").strip()
    env_bid = (os.environ.get("PHONE_PILOT_WDA_BUNDLE_ID") or "").strip()
    installed_xctrunner = ""

    if serial and not env_bid:
        try:
            proc = pmd_runner.run(
                [*pmd_utils.devicectl_prefix(), "device", "info", "apps", "--device", serial],
                timeout_s=8.0,
            )
            for line in (proc.stdout or "").splitlines():
                if "WebDriverAgentRunner" in line or "WDARunner" in line:
                    m = re.search(r"\b([A-Za-z0-9_.\-]+\.xctrunner)\b", line)
                    if m:
                        installed_xctrunner = m.group(1)
                        break
        except Exception:
            pass

    if env_bid:
        installed_xctrunner = env_bid if env_bid.endswith(".xctrunner") else f"{env_bid}.xctrunner"

    team_id = env_team
    if not team_id:
        profile_dirs = (
            "~/Library/MobileDevice/Provisioning Profiles",
            "~/Library/Developer/Xcode/UserData/Provisioning Profiles",
        )
        best_team = ""
        fallback_team = ""
        for pdir in profile_dirs:
            for prof in glob.glob(os.path.expanduser(pdir) + "/*.mobileprovision*"):
                try:
                    cms = subprocess.run(
                        ["security", "cms", "-D", "-i", prof],
                        capture_output=True,
                        timeout=2.5,
                        check=False,
                        stdin=subprocess.DEVNULL,
                    )
                    if cms.returncode != 0 or not cms.stdout:
                        continue
                    pl = plistlib.loads(cms.stdout)
                    teams = pl.get("TeamIdentifier") or []
                    t_cand = str(teams[0]).strip() if teams else ""
                    if not t_cand:
                        continue
                    devs = [str(d).lower() for d in (pl.get("ProvisionedDevices") or [])]
                    app_id = str((pl.get("Entitlements") or {}).get("application-identifier") or "")
                    has_dev = (not serial) or (serial.strip().lower() in devs)
                    if has_dev and installed_xctrunner and app_id.endswith(installed_xctrunner):
                        best_team = t_cand
                        break
                    if has_dev and ("WDARunner" in app_id or "WebDriverAgent" in app_id):
                        fallback_team = fallback_team or t_cand
                        if not installed_xctrunner and "." in app_id:
                            cand_bid = app_id.split(".", 1)[1]
                            if cand_bid.endswith(".xctrunner"):
                                installed_xctrunner = cand_bid
                except Exception:
                    continue
            if best_team:
                break
        team_id = best_team or fallback_team

    base_bid = (
        installed_xctrunner[: -len(".xctrunner")]
        if installed_xctrunner.endswith(".xctrunner")
        else installed_xctrunner
    )
    return {
        "team_id": team_id,
        "xctrunner_bundle_id": installed_xctrunner,
        "product_bundle_id": base_bid,
    }


def locate_wda_xcodeproj() -> Optional[str]:
    """Locate a local WebDriverAgent.xcodeproj checkout if available on host."""
    cands = [
        (os.environ.get("PHONE_PILOT_WDA_PROJECT") or "").strip(),
        "~/Work/WebDriverAgent/WebDriverAgent.xcodeproj",
        "~/WebDriverAgent/WebDriverAgent.xcodeproj",
        "~/.cache/phone_pilot/WebDriverAgent/WebDriverAgent.xcodeproj",
    ]
    for raw in cands:
        if not raw:
            continue
        p = pathlib.Path(raw).expanduser()
        if p.is_dir() and (p / "project.pbxproj").is_file():
            return str(p.resolve())
    return None


def _is_runner_profile_expired(runner_app: Optional[str]) -> bool:
    """Return True if ``<runner_app>/embedded.mobileprovision`` is missing or past ``ExpirationDate``."""
    if not runner_app:
        return True
    mp = pathlib.Path(runner_app) / "embedded.mobileprovision"
    if not mp.is_file():
        return False
    try:
        import datetime as _dt

        raw = mp.read_bytes()
        s_idx = raw.find(b"<?xml")
        e_idx = raw.find(b"</plist>")
        if s_idx >= 0 and e_idx > s_idx:
            pl = plistlib.loads(raw[s_idx : e_idx + 8])
            exp = pl.get("ExpirationDate")
            if isinstance(exp, _dt.datetime):
                now_utc = _dt.datetime.now(_dt.timezone.utc)
                exp_utc = exp if exp.tzinfo is not None else exp.replace(tzinfo=_dt.timezone.utc)
                return exp_utc <= now_utc
    except Exception:
        pass
    return False


def locate_real_device_wda_runner_app(serial: str, *, expected_xctrunner_id: str = "") -> Optional[str]:
    """Locate a prebuilt `-iphoneos/WebDriverAgentRunner-Runner.app` matching ``expected_xctrunner_id``."""
    from phone_pilot.core import runtime_config
    from phone_pilot.core.device_lease import _sanitize_serial

    env_override = (os.environ.get("PHONE_PILOT_REAL_WDA_RUNNER_APP") or "").strip()
    if env_override:
        cand_env = pathlib.Path(env_override).expanduser()
        if (cand_env / "PlugIns" / "WebDriverAgentRunner.xctest").is_dir():
            return str(cand_env.resolve())

    dd_base = runtime_config.get_wda_derived_data_dir()
    patterns = []
    if serial:
        patterns.append(str(dd_base / f"real_{_sanitize_serial(serial)}" / "Build" / "Products" / "*-iphoneos" / "WebDriverAgentRunner-Runner.app"))
    patterns.extend(
        [
            str(dd_base / "real_*" / "Build" / "Products" / "*-iphoneos" / "WebDriverAgentRunner-Runner.app"),
            os.path.expanduser("~/Library/Developer/Xcode/DerivedData/*/Build/Products/*-iphoneos/WebDriverAgentRunner-Runner.app"),
        ]
    )
    for pat in patterns:
        matches = glob.glob(pat)
        matches.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0, reverse=True)
        for cand in matches:
            cand_p = pathlib.Path(cand)
            if not (cand_p / "PlugIns" / "WebDriverAgentRunner.xctest").is_dir():
                continue
            if expected_xctrunner_id and _read_runner_bundle_id(cand_p) != expected_xctrunner_id:
                continue
            return str(cand_p.resolve())
    return None


def ensure_real_device_wda_running(
    serial: str,
    *,
    device_wda_port: int = 8100,
    device_mjpeg_port: int = 9100,
    timeout_s: float = 40.0,
    build_if_missing: bool = True,
) -> dict[str, Any]:
    """Ensure USB port forwarding and signed `iphoneos` WDA Runner are live on physical iPhone ``serial``."""
    from phone_pilot.core import process_guard, runtime_config
    from phone_pilot.core.device_lease import _DEFAULT_LOCK_DIR, _sanitize_serial

    if not serial:
        return {"ok": False, "error": "serial_required"}

    fwd = ensure_real_device_wda_forward(
        serial,
        device_wda_port=device_wda_port,
        device_mjpeg_port=device_mjpeg_port,
    )
    if not fwd.get("ok"):
        return fwd

    wda_url = str(fwd["wda_url"])
    mjpeg_url = str(fwd["mjpeg_url"])
    ok_init, det_init = is_wda_xctest_healthy(wda_url, timeout_s=2.0)
    if ok_init:
        touch_wda_heartbeat(serial)
        clear_wda_runner_cache(serial)
        reset_wda(serial)
        return {
            "ok": True,
            "already_running": True,
            "serial": serial,
            "wda_url": wda_url,
            "mjpeg_url": mjpeg_url,
            "detail": det_init,
        }

    signing = discover_real_device_wda_signing(serial)
    exp_xct_id = signing.get("xctrunner_bundle_id") or ""
    runner_app = locate_real_device_wda_runner_app(serial, expected_xctrunner_id=exp_xct_id)
    xcodebuild_bin, xb_env = _resolve_xcodebuild_toolchain()
    derived_data_dir = runtime_config.get_wda_derived_data_dir() / f"real_{_sanitize_serial(serial)}"
    derived_data_dir.mkdir(parents=True, exist_ok=True)

    if (not runner_app or _is_runner_profile_expired(runner_app)) and build_if_missing:
        proj = locate_wda_xcodeproj()
        team_id = signing.get("team_id") or ""
        prod_bid = signing.get("product_bundle_id") or "com.facebook.WebDriverAgentRunner"
        if proj and team_id:
            build_cmd = [
                xcodebuild_bin,
                "build-for-testing",
                "-project",
                proj,
                "-scheme",
                "WebDriverAgentRunner",
                "-destination",
                f"id={serial}",
                "-derivedDataPath",
                str(derived_data_dir),
                "-allowProvisioningUpdates",
                "CODE_SIGN_STYLE=Automatic",
                f"DEVELOPMENT_TEAM={team_id}",
                f"PRODUCT_BUNDLE_IDENTIFIER={prod_bid}",
                "PROVISIONING_PROFILE_SPECIFIER=",
                "PROVISIONING_PROFILE=",
                "CODE_SIGN_ENTITLEMENTS=",
                "IPHONEOS_DEPLOYMENT_TARGET=15.0",
                "-quiet",
            ]
            merged_env = dict(os.environ)
            merged_env.update(xb_env)
            b_proc = subprocess.run(
                build_cmd,
                env=merged_env,
                capture_output=True,
                text=True,
                timeout=180.0,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if b_proc.returncode == 0:
                runner_app = locate_real_device_wda_runner_app(serial, expected_xctrunner_id=exp_xct_id)
            else:
                return {
                    "ok": False,
                    "error": "real_wda_build_failed",
                    "serial": serial,
                    "detail": (b_proc.stderr or b_proc.stdout or "")[-400:],
                }

    if not runner_app:
        return {
            "ok": False,
            "error": "real_wda_runner_not_found",
            "serial": serial,
            "signing": signing,
        }

    runtime_dir = runtime_config.get_wda_runtime_dir()
    runtime_dir.mkdir(parents=True, exist_ok=True)
    local_port = urlparse(wda_url).port or 8200
    tag = _safe_wda_tag(serial, local_port)
    xctestrun_path = runtime_dir / f"{tag}.xctestrun"
    log_path = runtime_dir / f"{tag}.log"
    meta_path = runtime_dir / f"{tag}.meta.json"
    heartbeat_path = runtime_dir / f"{tag}.heartbeat"
    sup_cfg_path = runtime_dir / f"{tag}.supervisor.json"

    build_wda_xctestrun(
        runner_app,
        port=device_wda_port,
        mjpeg_port=device_mjpeg_port,
        is_real_device=True,
        out_path=xctestrun_path,
    )

    cmd = [
        xcodebuild_bin,
        "test-without-building",
        "-xctestrun",
        str(xctestrun_path),
        "-destination",
        f"id={serial}",
        "-derivedDataPath",
        str(derived_data_dir),
        "-allowProvisioningUpdates",
        "-quiet",
    ]
    lease_meta_file = pathlib.Path(_DEFAULT_LOCK_DIR) / f"{_sanitize_serial(serial)}.json"
    sup_payload = {
        "mode": "wda-supervisor",
        "serial": serial,
        "port": local_port,
        "cmd": cmd,
        "env": xb_env,
        "derived_data_dir": str(derived_data_dir),
        "log_path": str(log_path),
        "meta_path": str(meta_path),
        "heartbeat_path": str(heartbeat_path),
        "lease_meta_path": str(lease_meta_file),
        "simctl_prefix": [],
        "idle_ttl_s": runtime_config.get_wda_idle_ttl_s(None),
        "max_age_s": runtime_config.get_wda_max_age_s(None),
        "log_max_bytes": runtime_config.get_wda_log_max_bytes(None),
    }
    sup_cfg_path.write_text(json.dumps(sup_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "posix":
        popen_kw["start_new_session"] = True

    sup_proc = subprocess.Popen(
        [
            sys.executable,
            "-S",
            str(pathlib.Path(process_guard.__file__).resolve()),
            "--config-file",
            str(sup_cfg_path),
        ],
        **popen_kw,
    )

    deadline = time.monotonic() + max(2.0, float(timeout_s))
    while time.monotonic() < deadline:
        if sup_proc.poll() is not None:
            break
        ok_now, det_now = is_wda_xctest_healthy(wda_url, timeout_s=2.0)
        if ok_now:
            touch_wda_heartbeat(serial, port=local_port)
            clear_wda_runner_cache(serial)
            reset_wda(serial)
            return {
                "ok": True,
                "bootstrapped": True,
                "serial": serial,
                "wda_url": wda_url,
                "mjpeg_url": mjpeg_url,
                "supervisor_pid": sup_proc.pid,
                "log_path": str(log_path),
                "detail": det_now,
            }
        time.sleep(0.5)

    return {
        "ok": False,
        "error": "real_wda_start_timeout",
        "serial": serial,
        "wda_url": wda_url,
        "log_path": str(log_path),
    }


def _try_bootstrap_real_device_wda(serial: str) -> bool:
    """Best-effort port-forward + signed WDA Runner bootstrap for physical iPhones."""
    if not serial:
        return False
    now = time.monotonic()
    if _wda_runner_absent_until.get(serial, 0.0) > now:
        return False
    try:
        res = ensure_real_device_wda_running(serial, timeout_s=38.0, build_if_missing=True)
        if res.get("ok"):
            _wda_runner_absent_until.pop(serial, None)
            return True
        if res.get("error") in ("real_wda_runner_not_found", "forwarder_unavailable"):
            _wda_runner_absent_until[serial] = time.monotonic() + _WDA_RUNNER_ABSENT_TTL_S
    except Exception as exc:
        logger.debug("Auto-bootstrap real-device WDA failed for [%s]: %s", serial, exc)
    return False


def _connect_client(serial: str):
    """
    Build a live WDA client for a serial. Override-seam for tests.

    Uses ``facebook-wda`` when installed, falling back seamlessly to the built-in
    zero-dependency ``StdlibWdaClient`` inside minimal virtualenvs.
    """
    try:
        _ensure_wda_class()
        cls = _WdaClient
    except ImportError:
        from phone_pilot.ios.wda_http_client import StdlibWdaClient

        cls = StdlibWdaClient
    base_url = wda_base_url(serial)
    client = cls(base_url)  # type: ignore[misc]
    _verify_client_serial(client, serial, base_url=base_url)
    return client


# ---------------------------------------------------------------------------
# Cache lifecycle
# ---------------------------------------------------------------------------


def get_wda(serial: str):
    """
    Get or create a cached WDA client for a device.

    Raises:
        ImportError: facebook-wda not installed.
        RuntimeError: serial failed within cooldown window (call reset_wda to
            retry immediately), or connection attempt failed.
    """
    if serial in _cache:
        touch_wda_heartbeat(serial)
        return _cache[serial]

    if serial in _failed_serials:
        if isinstance(_failed_serials, _CooldownSet) and _failed_serials.is_expired(
            serial
        ):
            _failed_serials.discard(serial)
        else:
            raise RuntimeError(
                f"WDA previously failed to connect to device [{serial}]. "
                "Call reset_wda(serial) to retry."
            )

    try:
        client = _connect_client(serial)
        _cache[serial] = client
        _failed_serials.discard(serial)
        touch_wda_heartbeat(serial)
        logger.info("WDA connected to device [%s]", serial)
        return client
    except ImportError:
        raise
    except Exception as exc:
        _failed_serials.add(serial)
        err_text = str(exc)
        if pmd_runner.is_sandbox_blocked(err_text) and "[SANDBOX_BLOCKED]" not in err_text:
            err_text = f"{err_text}\n{pmd_runner.SANDBOX_HINT}"
        raise RuntimeError(
            f"Failed to initialize WDA for device [{serial}]: {err_text}"
        ) from exc


def reset_wda(serial: str) -> None:
    """Release the cached WDA client and clear the failure flag for a serial."""
    _failed_serials.discard(serial)
    if _cache.pop(serial, None) is not None:
        logger.info("WDA instance released for device [%s]", serial)


def is_wda_available(serial: str) -> bool:
    """Non-destructive probe: True if WDA can connect, False otherwise."""
    try:
        get_wda(serial)
        return True
    except Exception:
        return False


def release_all() -> None:
    """Release all cached WDA client instances and stop managed port forwarders."""
    for serial in list(_cache):
        reset_wda(serial)
    for serial in list(_forward_procs):
        stop_wda_forward(serial)
    _failed_serials.clear()
    _wda_runner_absent_until.clear()


# ---------------------------------------------------------------------------
# Error classification + keep-alive reconnect (ADR-4 ↔ ADR-3)
# ---------------------------------------------------------------------------


def _classify_error(exc: Exception) -> str:
    """
    Classify a WDA call failure into a frozen error code.

    Heuristic on the exception type/text:
      - session expiry / XCUITest errors → wda_session_lost
      - connection refused / reset / tunnel → wda_connection_refused
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    session_markers = (
        "session",
        "sessionnotcreated",
        "invalid session",
        "xcuitest",
        "unknown command",
    )
    if any(m in text for m in session_markers):
        return "wda_session_lost"
    return "wda_connection_refused"


def with_reconnect(serial: str, fn):
    """
    Execute ``fn(client)``; on failure, probe the tunnel and retry once.

    When ``serial`` is in ``_failed_serials`` and the cooldown window has not
    expired, immediately short-circuits with ``cooldown=True`` to prevent
    cascading reconnect storms. Once cooldown expires (or ``reset_wda`` is
    called), reconnect proceeds normally.

    Returns the result of ``fn`` on success, or a structured error dict:
      {"ok": False, "error": "ios_tunnel_unavailable" | "wda_connection_refused", ...}
    Never raises.
    """
    if serial in _failed_serials:
        if isinstance(_failed_serials, _CooldownSet) and _failed_serials.is_expired(
            serial
        ):
            _failed_serials.discard(serial)
        else:
            return {
                "ok": False,
                "error": "wda_connection_refused",
                "cooldown": True,
                "device_serial": serial,
            }

    # First attempt
    try:
        client = get_wda(serial)
        return fn(client)
    except Exception as exc:
        if pmd_runner.is_sandbox_blocked(f"{type(exc).__name__}: {exc}"):
            _failed_serials.add(serial)
            return {
                "ok": False,
                "error": "wda_connection_refused",
                "sandbox_blocked": True,
                "hint": pmd_runner.SANDBOX_HINT,
                "detail": str(exc),
                "device_serial": serial,
            }
        first_code = _classify_error(exc)
        logger.debug(
            "WDA call failed for [%s] (%s); probing tunnel before reconnect",
            serial,
            first_code,
        )

    # Probe-before-reconnect (ADR-3 takes precedence over session retry)
    tunnel = probe_tunnel(serial)
    if not tunnel.get("ok"):
        # Tunnel itself is down — do not blindly retry HTTP.
        return {
            "ok": False,
            "error": "ios_tunnel_unavailable",
            "hint": tunnel.get("hint", ""),
            "device_serial": serial,
        }

    if tunnel.get("form_factor") == "simulator":
        _try_launch_simulator_wda(serial)
    elif tunnel.get("form_factor") == "real":
        _try_bootstrap_real_device_wda(serial)

    # Tunnel is up → rebuild session and retry exactly once.
    try:
        reset_wda(serial)
        client = get_wda(serial)
        return fn(client)
    except Exception as exc2:
        code = _classify_error(exc2)
        _failed_serials.add(serial)
        res = {
            "ok": False,
            "error": code,
            "detail": str(exc2),
            "device_serial": serial,
        }
        if pmd_runner.is_sandbox_blocked(f"{type(exc2).__name__}: {exc2}"):
            res["sandbox_blocked"] = True
            res["hint"] = pmd_runner.SANDBOX_HINT
        return res


atexit.register(release_all)


__all__ = [
    "get_wda",
    "reset_wda",
    "is_wda_available",
    "with_reconnect",
    "release_all",
    "probe_tunnel",
    "wda_base_url",
    "set_wda_url",
    "wda_mjpeg_url",
    "set_wda_mjpeg_url",
    "allocate_wda_port",
    "ensure_real_device_wda_forward",
    "stop_wda_forward",
    "clear_wda_runner_cache",
    "touch_wda_heartbeat",
    "is_wda_xctest_healthy",
    "locate_simulator_wda_runner_app",
    "build_wda_xctestrun",
    "reap_orphan_simulator_wda",
    "ensure_simulator_wda_running",
    "_ensure_wda_class",
    "_connect_client",
    "_classify_error",
    "_try_launch_simulator_wda",
    "_detect_simulator_wda_owner_udid",
]
