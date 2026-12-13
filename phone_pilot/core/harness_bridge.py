"""Cross-Platform In-App Test Harness HTTP Loopback Bridge (L1 Generic Kernel).

Provides a domain-agnostic client (`AppHarnessClient`) for communicating with a
debug-only HTTP loopback endpoint embedded inside a target mobile application across:
  - Android (`adb forward tcp:<local> tcp:<remote>`)
  - iOS Simulator (shared `127.0.0.1:<remote>`)
  - iOS Real Device (`iproxy` / `pymobiledevice3` local port forward)
  - HarmonyOS (`hdc fport tcp:<local> tcp:<remote>`)

Contains zero business-specific package names, routes, or domain vocabulary.
"""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class AppHarnessClient:
    """Platform-agnostic HTTP JSON RPC client for an in-app debug harness server."""

    platform: str
    device_serial: str = ""
    remote_port: int = 18999
    local_port: int = 0
    base_prefix: str = "/uacp/v1"
    timeout_s: float = 6.0
    _forwarded: bool = field(default=False, init=False, repr=False)
    _iproxy_proc: Optional[subprocess.Popen[bytes]] = field(default=None, init=False, repr=False)
    _tunnel_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def base_url(self) -> str:
        port = self.local_port or self.remote_port
        return f"http://127.0.0.1:{port}{self.base_prefix}"

    def ensure_tunnel(self) -> dict[str, Any]:
        """Establish host-to-device loopback forwarding if needed by the platform."""
        plat = self.platform.strip().lower()
        if plat in ("ios", "ios_sim", "ios-simulator"):
            # iOS Simulator shares loopback with macOS host; real device uses 24-40 hex/dash UDID without sim
            is_sim = self._is_ios_simulator()
            if is_sim:
                self.local_port = self.remote_port
                self._forwarded = True
                return {"ok": True, "mode": "shared_loopback", "local_port": self.local_port}
            return self._setup_ios_real_forward()

        if plat == "android":
            try:
                if self.local_port <= 0:
                    self.local_port = _pick_free_local_port()
                cmd = ["adb"]
                if self.device_serial:
                    cmd.extend(["-s", self.device_serial])
                cmd.extend(["forward", f"tcp:{self.local_port}", f"tcp:{self.remote_port}"])
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
                if proc.returncode != 0:
                    return {
                        "ok": False,
                        "error": "adb_forward_failed",
                        "detail": (proc.stderr or proc.stdout).strip(),
                    }
                self._forwarded = True
                return {"ok": True, "mode": "adb_forward", "local_port": self.local_port}
            except FileNotFoundError as e:
                return {"ok": False, "error": "adb_not_found", "detail": str(e)}
            except subprocess.TimeoutExpired as e:
                return {"ok": False, "error": "adb_forward_timeout", "detail": str(e)}
            except OSError as e:
                return {"ok": False, "error": "adb_forward_os_error", "detail": str(e)}

        if plat in ("harmony", "harmonyos", "ohos"):
            try:
                if self.local_port <= 0:
                    self.local_port = _pick_free_local_port()
                cmd = ["hdc"]
                if self.device_serial:
                    cmd.extend(["-t", self.device_serial])
                cmd.extend(["fport", f"tcp:{self.local_port}", f"tcp:{self.remote_port}"])
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
                if proc.returncode != 0:
                    return {
                        "ok": False,
                        "error": "hdc_fport_failed",
                        "detail": (proc.stderr or proc.stdout).strip(),
                    }
                self._forwarded = True
                return {"ok": True, "mode": "hdc_fport", "local_port": self.local_port}
            except FileNotFoundError as e:
                return {"ok": False, "error": "hdc_not_found", "detail": str(e)}
            except subprocess.TimeoutExpired as e:
                return {"ok": False, "error": "hdc_fport_timeout", "detail": str(e)}
            except OSError as e:
                return {"ok": False, "error": "hdc_fport_os_error", "detail": str(e)}

        return {"ok": False, "error": f"unsupported_platform:{self.platform}"}

    def close_tunnel(self) -> None:
        """Clean up host-to-device port forwarding."""
        plat = self.platform.strip().lower()
        if self._iproxy_proc is not None:
            try:
                self._iproxy_proc.terminate()
                self._iproxy_proc.wait(timeout=2)
            except Exception:
                try:
                    self._iproxy_proc.kill()
                except Exception:
                    pass
            self._iproxy_proc = None

        if not self._forwarded or self.local_port <= 0:
            return

        try:
            if plat == "android":
                cmd = ["adb"]
                if self.device_serial:
                    cmd.extend(["-s", self.device_serial])
                cmd.extend(["forward", "--remove", f"tcp:{self.local_port}"])
                subprocess.run(cmd, capture_output=True, timeout=4, check=False)
            elif plat in ("harmony", "harmonyos", "ohos"):
                cmd = ["hdc"]
                if self.device_serial:
                    cmd.extend(["-t", self.device_serial])
                cmd.extend(["fport", "rm", f"tcp:{self.local_port}", f"tcp:{self.remote_port}"])
                subprocess.run(cmd, capture_output=True, timeout=4, check=False)
        except Exception:
            pass
        self._forwarded = False

    def _is_ios_simulator(self) -> bool:
        plat = self.platform.strip().lower()
        if plat in ("ios_sim", "ios-simulator"):
            return True
        if not self.device_serial:
            try:
                proc = subprocess.run(
                    ["xcrun", "simctl", "list", "devices", "booted", "-j"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0 and '"Booted"' in (proc.stdout or ""):
                    return True
            except Exception:
                pass
            try:
                usb = subprocess.run(
                    ["idevice_id", "-l"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if usb.returncode == 0:
                    lines = [ln.strip() for ln in (usb.stdout or "").splitlines() if ln.strip()]
                    if lines:
                        self.device_serial = lines[0]
                        return False
            except Exception:
                pass
            return True
        # Standard CoreSimulator UUID format: 8-4-4-4-12 uppercase/lowercase hex with 4 hyphens (len 36)
        s = self.device_serial.strip()
        return len(s) == 36 and s.count("-") == 4

    def _setup_ios_real_forward(self) -> dict[str, Any]:
        if self._iproxy_proc is not None:
            if self._iproxy_proc.poll() is None:
                self._forwarded = True
                return {"ok": True, "mode": "iproxy_reused", "local_port": self.local_port}
            self._iproxy_proc = None
            self._forwarded = False

        try:
            if self.local_port <= 0:
                self.local_port = _pick_free_local_port()
            import shutil

            iproxy_bin = shutil.which("iproxy")
            cmd: Optional[list[str]] = None
            mode_name = "iproxy"
            if iproxy_bin:
                cmd = [iproxy_bin]
                if self.device_serial:
                    cmd.extend(["-u", self.device_serial])
                cmd.append(f"{self.local_port}:{self.remote_port}")
            else:
                try:
                    from phone_pilot.ios.pmd import utils as pmd_utils

                    pmd_exe = pmd_utils.pmd_executable()
                except Exception:
                    pmd_exe = shutil.which("pymobiledevice3")
                if pmd_exe:
                    mode_name = "pymobiledevice3"
                    cmd = [pmd_exe, "usbmux", "forward"]
                    if self.device_serial:
                        cmd.extend(["--udid", self.device_serial])
                    cmd.extend([str(self.local_port), str(self.remote_port)])

            if not cmd:
                return {"ok": False, "error": "iproxy_not_found"}

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.25)
            rc = proc.poll()
            if rc is not None:
                self._forwarded = False
                return {"ok": False, "error": "iproxy_exited_early", "returncode": rc}
            self._iproxy_proc = proc
            self._forwarded = True
            return {"ok": True, "mode": mode_name, "local_port": self.local_port}
        except FileNotFoundError as e:
            return {"ok": False, "error": "iproxy_not_found", "detail": str(e)}
        except OSError as e:
            return {"ok": False, "error": "iproxy_os_error", "detail": str(e)}

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Optional[dict[str, Any]] = None,
        query: Optional[dict[str, str]] = None,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        """Execute an HTTP JSON request against the in-app loopback harness."""
        with self._tunnel_lock:
            iproxy_dead = self._iproxy_proc is not None and self._iproxy_proc.poll() is not None
            if not self._forwarded or iproxy_dead:
                tun = self.ensure_tunnel()
                if not tun.get("ok"):
                    return tun

        path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        url = f"{self.base_url}{path}"
        if query:
            clean_q = {k: v for k, v in query.items() if v is not None and v != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        data_bytes: Optional[bytes] = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        eff_timeout = timeout_s if timeout_s is not None else self.timeout_s
        try:
            with _LOOPBACK_OPENER.open(req, timeout=eff_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return {"ok": True, "status": resp.status}
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    parsed.setdefault("ok", 200 <= resp.status < 300)
                    return parsed
                return {"ok": True, "data": parsed}
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            return {"ok": False, "error": f"http_{e.code}", "detail": err_body[:400]}
        except Exception as e:
            return {"ok": False, "error": "connection_failed", "detail": str(e)}

    def wait_ready(self, timeout_s: float = 10.0, interval_s: float = 0.35) -> dict[str, Any]:
        """Poll `/ping` until the app's loopback harness responds."""
        deadline = time.monotonic() + timeout_s
        last_res: dict[str, Any] = {"ok": False, "error": "timeout"}
        while time.monotonic() < deadline:
            res = self.ping()
            if res.get("ok"):
                return res
            last_res = res
            time.sleep(interval_s)
        return last_res

    def ping(self) -> dict[str, Any]:
        return self.request("GET", "/ping", timeout_s=2.0)

    def reset(
        self,
        *,
        dismiss_modals: bool = True,
        clear_cache: bool = False,
        env: Optional[str] = None,
        mock_host: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "dismiss_modals": dismiss_modals,
            "clear_cache": clear_cache,
        }
        if env is not None:
            payload["env"] = env
        if mock_host is not None:
            payload["mock_host"] = mock_host
        return self.request("POST", "/reset", payload=payload)

    def configure(
        self,
        *,
        env: Optional[str] = None,
        mock_host: Optional[str] = None,
        cloud_json: Any = None,
        entries: Optional[dict[str, dict[str, Any]]] = None,
        privacy: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if env is not None:
            payload["env"] = env
        if mock_host is not None:
            payload["mock_host"] = mock_host
        if cloud_json is not None:
            payload["cloud_json"] = cloud_json
        if entries is not None:
            payload["entries"] = entries
        if privacy is not None:
            payload["privacy"] = privacy
        return self.request("POST", "/configure", payload=payload)

    def navigate(
        self,
        slot: str,
        *,
        auto_action: str = "none",
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"slot": slot, "auto_action": auto_action}
        if extra:
            payload.update(extra)
        return self.request("POST", "/navigate", payload=payload)

    def action(self, name: str, **kwargs: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": name, **kwargs}
        return self.request("POST", "/action", payload=payload)

    def diagnostics(
        self,
        *,
        slot_id: Optional[str] = None,
        slot_type: Optional[str] = None,
    ) -> dict[str, Any]:
        q: dict[str, str] = {}
        if slot_id:
            q["slot_id"] = slot_id
        if slot_type:
            q["slot_type"] = slot_type
        return self.request("GET", "/diagnostics", query=q)

    def ui_anchors(self) -> dict[str, Any]:
        return self.request("GET", "/ui_anchors")

    def hud(
        self,
        *,
        title: str = "",
        subtitle: str = "",
        level: str = "info",
        visible: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "visible": visible,
            "title": title,
            "subtitle": subtitle,
            "level": level,
        }
        return self.request("POST", "/hud", payload=payload, timeout_s=1.5)
