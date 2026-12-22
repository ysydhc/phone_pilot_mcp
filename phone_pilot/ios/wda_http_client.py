"""Zero-dependency stdlib WebDriverAgent HTTP client (``StdlibWdaClient``).

Eliminates hard runtime dependency on third-party ``facebook-wda`` inside minimal
MCP virtualenvs while implementing persistent keep-alive JSON-W3C transport,
automatic ``waitForIdleTimeout`` anti-quiescence-hang tuning, Retina ``scale``
auto-calibration (cross-checking screenshot pixel width vs logical window width),
and ``client.http.{get,post}`` compatibility for 512-byte text hydration.
"""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.request
from typing import Any, Optional


class _WdaHttpAdapter:
    """Thin JSON HTTP helper compatible with ``automator.fetch_element_full_text``."""

    def __init__(self, base_url: str, *, timeout_s: float = 12.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def request(
        self,
        method: str,
        path: str,
        data: Optional[dict[str, Any]] = None,
        *,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        eff_timeout = float(timeout_s if timeout_s is not None else self.timeout_s)
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw = resp.read()
                if not raw:
                    return {"value": None}
                return json.loads(raw.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as hexc:
            err_raw = ""
            try:
                err_raw = hexc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise RuntimeError(f"WDA HTTP {hexc.code} on {method} {path}: {err_raw[:240]}") from hexc

    def get(self, path: str, *, timeout_s: Optional[float] = None) -> dict[str, Any]:
        return self.request("GET", path, timeout_s=timeout_s)

    def post(
        self,
        path: str,
        data: Optional[dict[str, Any]] = None,
        *,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.request("POST", path, data=data if data is not None else {}, timeout_s=timeout_s)

    def delete(self, path: str, *, timeout_s: Optional[float] = None) -> dict[str, Any]:
        return self.request("DELETE", path, timeout_s=timeout_s)


class StdlibWdaClient:
    """Drop-in stdlib WDA client matching the ``facebook-wda`` surface used by ``phone_pilot``."""

    def __init__(self, base_url: str, *, timeout_s: float = 12.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = _WdaHttpAdapter(self.base_url, timeout_s=timeout_s)
        self.session_id: Optional[str] = None
        self._scale_cache: Optional[float] = None
        self._win_pt_cache: Optional[tuple[int, int]] = None

    def status(self) -> dict[str, Any]:
        resp = self.http.get("/status", timeout_s=4.0)
        val = resp.get("value") if isinstance(resp, dict) else None
        if isinstance(val, dict):
            sid = resp.get("sessionId") or val.get("sessionId")
            if isinstance(sid, str) and sid.strip() and not self.session_id:
                self.session_id = sid.strip()
            return val
        return resp if isinstance(resp, dict) else {}

    def _ensure_session(self) -> str:
        if self.session_id:
            return self.session_id
        st = self.status()
        if self.session_id:
            self._apply_fast_idle_settings(self.session_id)
            return self.session_id
        # Create a session that does NOT block 60s on animations/video quiescence
        caps = {
            "capabilities": {
                "alwaysMatch": {
                    "shouldWaitForQuiescence": False,
                    "waitForQuiescence": False,
                }
            }
        }
        resp = self.http.post("/session", data=caps, timeout_s=15.0)
        val = resp.get("value") if isinstance(resp, dict) else {}
        sid = (
            resp.get("sessionId")
            or (val.get("sessionId") if isinstance(val, dict) else None)
            or st.get("sessionId")
        )
        if not isinstance(sid, str) or not sid.strip():
            raise RuntimeError(f"WDA session creation failed: {resp}")
        self.session_id = sid.strip()
        self._apply_fast_idle_settings(self.session_id)
        return self.session_id

    def _apply_fast_idle_settings(self, sid: str) -> None:
        try:
            self.http.post(
                f"/session/{sid}/appium/settings",
                data={"settings": {"waitForIdleTimeout": 1.5, "animationCoolOffTimeout": 0.5}},
                timeout_s=2.5,
            )
        except Exception:
            pass

    def _with_session(self, fn):
        sid = self._ensure_session()
        try:
            return fn(sid)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "invalid session" in msg or "session does not exist" in msg or "http 404" in msg:
                self.session_id = None
                sid2 = self._ensure_session()
                return fn(sid2)
            raise

    def window_size(self) -> tuple[int, int]:
        if self._win_pt_cache is not None:
            return self._win_pt_cache

        def _q(sid: str) -> tuple[int, int]:
            for path in (f"/session/{sid}/window/size", "/window/size"):
                try:
                    resp = self.http.get(path, timeout_s=5.0)
                    val = resp.get("value") if isinstance(resp, dict) else None
                    if isinstance(val, dict) and val.get("width") and val.get("height"):
                        pt = (int(val["width"]), int(val["height"]))
                        self._win_pt_cache = pt
                        return pt
                except Exception:
                    continue
            raise RuntimeError("Failed to query WDA window_size")

        return self._with_session(_q)

    @property
    def scale(self) -> float:
        if self._scale_cache is not None and self._scale_cache > 0:
            return self._scale_cache

        def _q(sid: str) -> float:
            for path in (f"/session/{sid}/wda/screen", "/wda/screen"):
                try:
                    resp = self.http.get(path, timeout_s=3.5)
                    val = resp.get("value") if isinstance(resp, dict) else None
                    if isinstance(val, dict) and float(val.get("scale") or 0) > 1.0:
                        return float(val["scale"])
                except Exception:
                    continue
            return 0.0

        try:
            s_val = self._with_session(_q)
        except Exception:
            s_val = 0.0

        # Auto-calibrate against actual PNG screenshot pixel width vs logical point width
        if s_val <= 1.0:
            try:
                pt_w, _ = self.window_size()
                png = self.screenshot()
                if pt_w > 0 and png:
                    from PIL import Image

                    with Image.open(io.BytesIO(png)) as im:
                        px_w, _ = im.size
                    ratio = round(px_w / float(pt_w), 2)
                    if ratio >= 1.5:
                        s_val = float(round(ratio)) if abs(ratio - round(ratio)) < 0.08 else ratio
            except Exception:
                pass

        self._scale_cache = s_val if s_val > 0 else 3.0
        return self._scale_cache

    def screenshot(self, format: str = "raw") -> bytes:
        resp = self.http.get("/screenshot", timeout_s=8.0)
        b64 = resp.get("value") if isinstance(resp, dict) else None
        if isinstance(b64, str) and b64:
            return base64.b64decode(b64)
        return b""

    def source(self, format: str = "json") -> str:
        fmt = "json" if format == "json" else "xml"
        resp = self.http.get(f"/source?format={fmt}", timeout_s=8.0)
        val = resp.get("value") if isinstance(resp, dict) else None
        if isinstance(val, dict):
            return json.dumps(val, ensure_ascii=False)
        if isinstance(val, str):
            return val
        return ""

    def tap(self, x_pt: int, y_pt: int) -> None:
        def _do(sid: str) -> None:
            actions = {
                "actions": [
                    {
                        "type": "pointer",
                        "id": "finger1",
                        "parameters": {"pointerType": "touch"},
                        "actions": [
                            {"type": "pointerMove", "duration": 0, "x": int(x_pt), "y": int(y_pt)},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pause", "duration": 50},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            }
            try:
                self.http.post(f"/session/{sid}/actions", data=actions, timeout_s=6.0)
            except Exception:
                self.http.post(f"/session/{sid}/wda/tap", data={"x": int(x_pt), "y": int(y_pt)}, timeout_s=6.0)

        self._with_session(_do)

    def swipe(self, x1_pt: int, y1_pt: int, x2_pt: int, y2_pt: int, duration_s: float = 0.3) -> None:
        def _do(sid: str) -> None:
            dur_ms = max(80, int(round(float(duration_s) * 1000.0)))
            actions = {
                "actions": [
                    {
                        "type": "pointer",
                        "id": "finger1",
                        "parameters": {"pointerType": "touch"},
                        "actions": [
                            {"type": "pointerMove", "duration": 0, "x": int(x1_pt), "y": int(y1_pt)},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pause", "duration": 20},
                            {"type": "pointerMove", "duration": dur_ms, "x": int(x2_pt), "y": int(y2_pt)},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            }
            try:
                self.http.post(f"/session/{sid}/actions", data=actions, timeout_s=10.0)
            except Exception:
                payload = {
                    "fromX": int(x1_pt),
                    "fromY": int(y1_pt),
                    "toX": int(x2_pt),
                    "toY": int(y2_pt),
                    "duration": 0.0,
                }
                self.http.post(f"/session/{sid}/wda/dragfromtoforduration", data=payload, timeout_s=10.0)

        self._with_session(_do)

    def tap_hold(self, x_pt: int, y_pt: int, duration_s: float = 0.5) -> None:
        def _do(sid: str) -> None:
            self.http.post(
                f"/session/{sid}/wda/touchAndHold",
                data={"x": int(x_pt), "y": int(y_pt), "duration": max(0.1, float(duration_s))},
                timeout_s=max(8.0, float(duration_s) + 4.0),
            )

        self._with_session(_do)

    def send_keys(self, text: str) -> None:
        def _do(sid: str) -> None:
            self.http.post(f"/session/{sid}/wda/keys", data={"value": list(str(text))}, timeout_s=8.0)

        self._with_session(_do)

    def home(self) -> None:
        self.http.post("/wda/homescreen", data={}, timeout_s=5.0)

    def press(self, name: str) -> None:
        if name == "home":
            self.home()
            return
        self._with_session(
            lambda sid: self.http.post(f"/session/{sid}/wda/pressButton", data={"name": name}, timeout_s=5.0)
        )

    def app_current(self) -> dict[str, Any]:
        for path in ("/wda/activeAppInfo",):
            try:
                resp = self.http.get(path, timeout_s=4.0)
                val = resp.get("value") if isinstance(resp, dict) else None
                if isinstance(val, dict):
                    return val
            except Exception:
                pass
        return self._with_session(
            lambda sid: (self.http.get(f"/session/{sid}/wda/activeAppInfo", timeout_s=4.0).get("value") or {})
        )

    def app_activate(self, bundle_id: str) -> None:
        self._with_session(
            lambda sid: self.http.post(
                f"/session/{sid}/wda/apps/activate", data={"bundleId": bundle_id}, timeout_s=8.0
            )
        )

    def app_terminate(self, bundle_id: str) -> bool:
        resp = self._with_session(
            lambda sid: self.http.post(
                f"/session/{sid}/wda/apps/terminate", data={"bundleId": bundle_id}, timeout_s=8.0
            )
        )
        return bool(resp.get("value", True)) if isinstance(resp, dict) else True

    def open_url(self, uri: str) -> None:
        self._with_session(lambda sid: self.http.post(f"/session/{sid}/url", data={"url": uri}, timeout_s=8.0))

    def unlock(self) -> None:
        self.http.post("/wda/unlock", data={}, timeout_s=5.0)

    def lock(self) -> None:
        self.http.post("/wda/lock", data={}, timeout_s=5.0)

    def locked(self) -> bool:
        resp = self.http.get("/wda/locked", timeout_s=4.0)
        return bool(resp.get("value")) if isinstance(resp, dict) else False

    def find_elements_by_predicate(
        self, predicate: str, *, max_items: int = 5
    ) -> list[dict[str, Any]]:
        """Query WDA server-side via NSPredicate without serializing full `/source` tree."""
        pred = (predicate or "").strip()
        if not pred:
            return []

        def _query(sid: str) -> list[dict[str, Any]]:
            resp = self.http.post(
                f"/session/{sid}/elements",
                data={"using": "predicate string", "value": pred},
                timeout_s=5.0,
            )
            raw_list = resp.get("value") if isinstance(resp, dict) else None
            if not isinstance(raw_list, list) or not raw_list:
                return []
            out: list[dict[str, Any]] = []
            for item in raw_list[: max(1, int(max_items))]:
                if not isinstance(item, dict):
                    continue
                eid = item.get("ELEMENT") or item.get("element-6066-11e4-a52e-4f735466cecf")
                if not eid:
                    continue
                try:
                    rect_r = self.http.get(f"/session/{sid}/element/{eid}/rect", timeout_s=2.0)
                    rect = (rect_r.get("value") if isinstance(rect_r, dict) else None) or {}
                    if not isinstance(rect, dict):
                        continue
                    rx = int(round(float(rect.get("x", 0) or 0)))
                    ry = int(round(float(rect.get("y", 0) or 0)))
                    rw = int(round(float(rect.get("width", 0) or 0)))
                    rh = int(round(float(rect.get("height", 0) or 0)))
                    if rw <= 0 or rh <= 0 or (ry + rh) <= 0:
                        continue
                    txt_r = self.http.get(f"/session/{sid}/element/{eid}/text", timeout_s=2.0)
                    lbl = str((txt_r.get("value") if isinstance(txt_r, dict) else None) or "")
                    el_name = lbl
                    if "name ==" in pred or "name CONTAINS" in pred or "name BEGINSWITH" in pred:
                        try:
                            nm_r = self.http.get(f"/session/{sid}/element/{eid}/attribute/name", timeout_s=2.0)
                            nm_v = nm_r.get("value") if isinstance(nm_r, dict) else None
                            if nm_v is not None and str(nm_v):
                                el_name = str(nm_v)
                        except Exception:
                            pass
                    tp_r = self.http.get(f"/session/{sid}/element/{eid}/name", timeout_s=2.0)
                    tp = str((tp_r.get("value") if isinstance(tp_r, dict) else None) or "XCUIElementTypeAny")
                    out.append(
                        {
                            "type": tp,
                            "name": el_name,
                            "label": lbl,
                            "value": "",
                            "isEnabled": True,
                            "isVisible": True,
                            "rect": {"x": rx, "y": ry, "width": rw, "height": rh},
                        }
                    )
                except Exception:
                    continue
            return out

        return self._with_session(_query)
