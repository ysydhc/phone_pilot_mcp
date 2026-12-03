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

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from typing import Optional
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

    local_wda = wda_port or allocate_wda_port(serial, base_port=8200, span=100)
    local_mjpeg = mjpeg_port or (local_wda + 1000)

    iproxy = shutil.which("iproxy")
    pmd_exe: Optional[str] = None
    try:
        pmd_exe = pmd_utils.pmd_executable()
    except Exception:
        pmd_exe = None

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
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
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


def _try_launch_simulator_wda(serial: str) -> bool:
    """
    Best-effort auto-launch of an installed WebDriverAgentRunner on a booted simulator.

    Uses a 30s negative cache when ``WebDriverAgentRunner`` is not installed on the
    simulator to avoid redundant ``simctl listapps`` calls; cleared by ``install_app``.
    Returns True if a launch command succeeded, False otherwise.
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


def _connect_client(serial: str):
    """
    Build a live WDA client for a serial. Override-seam for tests.

    Connects to the loopback-forwarded WDA HTTP server (ADR-9).
    """
    _ensure_wda_class()
    base_url = wda_base_url(serial)
    client = _WdaClient(base_url)  # type: ignore[misc]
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
    "_ensure_wda_class",
    "_connect_client",
    "_classify_error",
    "_try_launch_simulator_wda",
    "_detect_simulator_wda_owner_udid",
]
