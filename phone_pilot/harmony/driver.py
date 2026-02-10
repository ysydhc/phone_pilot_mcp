"""
HarmonyOS Driver implementation.

Implements the DeviceDriver protocol for HarmonyOS devices.
Primary engine: hmdriver2 (uitest daemon + socket).
Fallback: raw HDC commands for basic operations.
"""

from __future__ import annotations

import logging
import tempfile
import pathlib
from typing import Optional

from phone_pilot.core.protocols import (
    InputDriver,
    ScreenDriver,
    UIDriver,
    AppDriver,
    DeviceDriver,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_hm(serial: str):
    """Get hmdriver2 Driver instance (may raise on first connect)."""
    from phone_pilot.harmony.hmdriver_bridge import get_hmdriver
    return get_hmdriver(serial)


def _hm_available(serial: str) -> bool:
    """Check whether hmdriver2 is available for this serial."""
    from phone_pilot.harmony.hmdriver_bridge import is_hmdriver_available
    return is_hmdriver_available(serial)


# ---------------------------------------------------------------------------
# HarmonyInputDriver
# ---------------------------------------------------------------------------

class HarmonyInputDriver:
    """HarmonyOS InputDriver — prefers hmdriver2 uitest, falls back to HDC."""

    def __init__(self, device_serial: str):
        self._serial = device_serial

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        """Tap at screen coordinates."""
        try:
            hm = _get_hm(self._serial)
            hm.click(int(x), int(y))
            return {"ok": True, "x": int(x), "y": int(y), "engine": "hmdriver2"}
        except Exception as exc:
            logger.debug("hmdriver2 tap failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import input_tap
            return input_tap(self._serial, x, y, wait_s=wait_s)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        """Swipe from (x1, y1) to (x2, y2)."""
        try:
            hm = _get_hm(self._serial)
            # hmdriver2 speed is pixels/sec; convert duration_ms
            dist = max(abs(x2 - x1), abs(y2 - y1), 1)
            speed = max(200, min(40000, int(dist / max(duration_ms / 1000, 0.05))))
            hm.swipe(int(x1), int(y1), int(x2), int(y2), speed=speed)
            return {
                "ok": True,
                "x1": int(x1), "y1": int(y1),
                "x2": int(x2), "y2": int(y2),
                "duration_ms": duration_ms,
                "engine": "hmdriver2",
            }
        except Exception as exc:
            logger.debug("hmdriver2 swipe failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import input_swipe
            return input_swipe(self._serial, x1, y1, x2, y2, duration_ms=duration_ms)

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        """Long press at coordinates."""
        try:
            hm = _get_hm(self._serial)
            hm.long_click(int(x), int(y))
            return {"ok": True, "x": int(x), "y": int(y), "engine": "hmdriver2"}
        except Exception as exc:
            logger.debug("hmdriver2 long_press failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import input_long_press
            return input_long_press(self._serial, x, y, duration_ms=duration_ms)

    def input_text(self, text: str, enter: bool = False) -> dict:
        """Input text into focused field."""
        try:
            hm = _get_hm(self._serial)
            hm.input_text(text)
            if enter:
                from hmdriver2.proto import KeyCode
                hm.press_key(KeyCode.ENTER)
            return {"ok": True, "text": text, "engine": "hmdriver2"}
        except Exception as exc:
            logger.debug("hmdriver2 input_text failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import input_text as _hdc_input_text
            return _hdc_input_text(self._serial, text, enter=enter)

    def keyevent(self, keycode: str) -> dict:
        """Send a key event."""
        try:
            hm = _get_hm(self._serial)
            # Try to map string keycode to hmdriver2 KeyCode enum
            from hmdriver2.proto import KeyCode
            kc = _resolve_keycode(keycode, KeyCode)
            hm.press_key(kc)
            return {"ok": True, "keycode": keycode, "engine": "hmdriver2"}
        except Exception as exc:
            logger.debug("hmdriver2 keyevent failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import input_keyevent
            return input_keyevent(self._serial, keycode)

    # -- Extra methods (not in Protocol) --

    def double_click(self, x: int, y: int) -> dict:
        """Double click at coordinates (hmdriver2 only)."""
        hm = _get_hm(self._serial)
        hm.double_click(int(x), int(y))
        return {"ok": True, "x": int(x), "y": int(y), "engine": "hmdriver2"}


# ---------------------------------------------------------------------------
# HarmonyScreenDriver
# ---------------------------------------------------------------------------

class HarmonyScreenDriver:
    """HarmonyOS ScreenDriver — prefers hmdriver2, falls back to HDC."""

    def __init__(self, device_serial: str):
        self._serial = device_serial
        self._screen_size_cache: Optional[tuple[int, int]] = None

    def screenshot(self) -> bytes:
        """Capture current screen as PNG bytes."""
        try:
            hm = _get_hm(self._serial)
            # hmdriver2 screenshot saves to a file; we use a temp file
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_path = tmp.name
            hm.screenshot(tmp_path, method="screenCap")
            data = pathlib.Path(tmp_path).read_bytes()
            pathlib.Path(tmp_path).unlink(missing_ok=True)
            if data and data[:4] == b"\x89PNG":
                return data
            # If we got JPEG from snapshot_display, return it anyway
            if data and data[:2] == b"\xff\xd8":
                return data
            raise RuntimeError("Invalid screenshot data from hmdriver2")
        except Exception as exc:
            logger.debug("hmdriver2 screenshot failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.hdc.screenshot import take_screenshot_png_bytes
            return take_screenshot_png_bytes(self._serial)

    def screenshot_fast(self) -> bytes:
        """Fast screenshot (JPEG, lower quality but faster). hmdriver2 only."""
        hm = _get_hm(self._serial)
        with tempfile.NamedTemporaryFile(suffix=".jpeg", delete=False) as tmp:
            tmp_path = tmp.name
        hm.screenshot(tmp_path, method="snapshot_display")
        data = pathlib.Path(tmp_path).read_bytes()
        pathlib.Path(tmp_path).unlink(missing_ok=True)
        return data

    def get_screen_size(self) -> tuple[int, int]:
        """Get screen dimensions (width, height)."""
        if self._screen_size_cache:
            return self._screen_size_cache

        try:
            hm = _get_hm(self._serial)
            w, h = hm.display_size
            if w and h:
                self._screen_size_cache = (w, h)
                return (w, h)
        except Exception as exc:
            logger.debug("hmdriver2 display_size failed: %s", exc)

        # Fallback to HDC
        from phone_pilot.harmony.device.utils import get_screen_size
        size = get_screen_size(self._serial)
        if size is None:
            raise RuntimeError("Failed to get screen size via both hmdriver2 and HDC")
        self._screen_size_cache = size
        return size

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        """Start screen recording via hmdriver2."""
        try:
            hm = _get_hm(self._serial)
            hm.screenrecord.start(path)
            return {"ok": True, "path": path, "engine": "hmdriver2"}
        except Exception as exc:
            return {
                "ok": False,
                "error": f"screenrecord_failed: {exc}",
                "path": path,
            }

    def stop_screenrecord(self) -> dict:
        """Stop current screen recording."""
        try:
            hm = _get_hm(self._serial)
            hm.screenrecord.stop()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": f"screenrecord_stop_failed: {exc}"}


# ---------------------------------------------------------------------------
# HarmonyUIDriver
# ---------------------------------------------------------------------------

class HarmonyUIDriver:
    """HarmonyOS UIDriver — powered by hmdriver2 uitest."""

    def __init__(self, device_serial: str):
        self._serial = device_serial

    def dump_ui_hierarchy(self) -> str:
        """
        Dump current UI hierarchy.

        Returns the hierarchy as a JSON string (hmdriver2 native format).
        The caller can parse this with json.loads() to get a dict/list.
        """
        import json
        hm = _get_hm(self._serial)
        hierarchy = hm.dump_hierarchy()
        if isinstance(hierarchy, dict):
            return json.dumps(hierarchy, ensure_ascii=False)
        return str(hierarchy)

    def dump_ui_hierarchy_dict(self) -> dict:
        """Dump current UI hierarchy as a Python dict (hmdriver2 native format)."""
        hm = _get_hm(self._serial)
        return hm.dump_hierarchy()

    def dump_ui_nodes(self):
        """Dump UI hierarchy as universal UINode list."""
        from phone_pilot.core.ui_node import UINode as UnivNode
        from phone_pilot.harmony.ui.automator import (
            dump_hierarchy_dict,
            parse_hierarchy_nodes,
        )
        hierarchy = dump_hierarchy_dict(self._serial)
        hm_nodes = parse_hierarchy_nodes(hierarchy)
        return [_harmony_node_to_universal(n, UnivNode) for n in hm_nodes]

    def collect_all_texts(self) -> list[str]:
        """Collect all visible texts from UI tree."""
        from phone_pilot.harmony.ui.automator import (
            dump_hierarchy_dict,
            parse_hierarchy_nodes,
            collect_node_texts,
        )
        hierarchy = dump_hierarchy_dict(self._serial)
        nodes = parse_hierarchy_nodes(hierarchy)
        return collect_node_texts(nodes)

    def find_elements(self, selector: dict) -> list[dict]:
        """
        Find UI elements matching selector.

        Supported selector keys (aligned with hmdriver2):
            text, type, id, key, description,
            clickable, enabled, focused, selected, scrollable
        """
        hm = _get_hm(self._serial)

        # Map our selector to hmdriver2 kwargs
        hm_kwargs = {}
        _DIRECT_KEYS = {
            "text", "type", "id", "key", "description",
            "clickable", "enabled", "focused", "selected",
            "scrollable", "checked", "checkable",
            "longClickable", "isBefore", "isAfter",
        }
        for k, v in selector.items():
            if k in _DIRECT_KEYS:
                hm_kwargs[k] = v
            elif k == "text_contains":
                # hmdriver2 uses textContains for partial match
                hm_kwargs["text"] = v  # We'll need to filter manually
            elif k == "resource_id":
                hm_kwargs["id"] = v
            elif k == "class_name":
                hm_kwargs["type"] = v
            elif k == "desc" or k == "content_desc":
                hm_kwargs["description"] = v

        if not hm_kwargs:
            return []

        ui_obj = hm(**hm_kwargs)
        try:
            component = ui_obj.find_component()
            if component is None:
                return []
            # find_component returns a single ElementInfo or None
            info = component
            elem = _element_info_to_dict(info)
            return [elem]
        except Exception:
            pass

        return []

    def find_all_elements(self, selector: dict) -> list[dict]:
        """Find all UI elements matching selector."""
        hm = _get_hm(self._serial)
        hm_kwargs = {}
        for k, v in selector.items():
            if k == "resource_id":
                hm_kwargs["id"] = v
            elif k == "class_name":
                hm_kwargs["type"] = v
            elif k in ("desc", "content_desc"):
                hm_kwargs["description"] = v
            else:
                hm_kwargs[k] = v

        if not hm_kwargs:
            return []

        ui_obj = hm(**hm_kwargs)
        try:
            count = ui_obj.count()
            results = []
            for i in range(count):
                comp = hm(**hm_kwargs, index=i).find_component()
                if comp:
                    results.append(_element_info_to_dict(comp))
            return results
        except Exception:
            return []

    def get_current_activity(self) -> dict:
        """Get current foreground activity info."""
        try:
            hm = _get_hm(self._serial)
            pkg, page = hm.current_app()
            return {"package": pkg, "activity": page}
        except Exception:
            from phone_pilot.harmony.device.utils import get_current_focus
            return get_current_focus(self._serial)


# ---------------------------------------------------------------------------
# HarmonyAppDriver
# ---------------------------------------------------------------------------

class HarmonyAppDriver:
    """HarmonyOS AppDriver — prefers hmdriver2, falls back to HDC."""

    def __init__(self, device_serial: str):
        self._serial = device_serial

    def list_packages(self, include_system: bool = False) -> list[str]:
        """List installed packages."""
        try:
            hm = _get_hm(self._serial)
            return hm.list_apps(include_system_apps=include_system)
        except Exception:
            from phone_pilot.harmony.device.utils import list_installed_packages
            return list_installed_packages(self._serial, include_system=include_system)

    def launch_app(self, package: str, activity: Optional[str] = None) -> dict:
        """Launch an application."""
        try:
            hm = _get_hm(self._serial)
            if activity:
                hm.start_app(package, activity)
            else:
                hm.start_app(package)
            return {"ok": True, "package": package, "activity": activity, "engine": "hmdriver2"}
        except Exception as exc:
            logger.debug("hmdriver2 launch_app failed, fallback to HDC: %s", exc)
            from phone_pilot.harmony.device.utils import launch_app
            return launch_app(self._serial, package=package, activity=activity)

    def force_stop(self, package: str) -> dict:
        """Force stop an application."""
        try:
            hm = _get_hm(self._serial)
            hm.stop_app(package)
            return {"ok": True, "package": package, "engine": "hmdriver2"}
        except Exception:
            from phone_pilot.harmony.device.utils import force_stop_package
            return force_stop_package(self._serial, package)

    def clear_data(self, package: str) -> dict:
        """Clear application data."""
        try:
            hm = _get_hm(self._serial)
            hm.clear_app(package)
            return {"ok": True, "package": package, "engine": "hmdriver2"}
        except Exception:
            from phone_pilot.harmony.device.utils import clear_app_data
            return clear_app_data(self._serial, package)

    # -- Extra methods (not in Protocol) --

    def install_app(self, hap_path: str) -> dict:
        """Install a HAP file (hmdriver2 only)."""
        hm = _get_hm(self._serial)
        hm.install_app(hap_path)
        return {"ok": True, "path": hap_path, "engine": "hmdriver2"}

    def uninstall_app(self, package: str) -> dict:
        """Uninstall an application (hmdriver2 only)."""
        hm = _get_hm(self._serial)
        hm.uninstall_app(package)
        return {"ok": True, "package": package, "engine": "hmdriver2"}

    def get_app_info(self, package: str) -> dict:
        """Get application details."""
        hm = _get_hm(self._serial)
        return hm.get_app_info(package)

    def has_app(self, package: str) -> bool:
        """Check if an app is installed."""
        hm = _get_hm(self._serial)
        return hm.has_app(package)

    def get_app_main_ability(self, package: str) -> dict:
        """Get the main ability of an application."""
        hm = _get_hm(self._serial)
        return hm.get_app_main_ability(package)


# ---------------------------------------------------------------------------
# HarmonyDriver (composite)
# ---------------------------------------------------------------------------

class HarmonyDriver:
    """
    HarmonyOS DeviceDriver implementation.

    Combines all HarmonyOS sub-drivers and implements the DeviceDriver protocol.
    Uses hmdriver2 as primary engine with HDC fallback.
    """

    def __init__(self, device_serial: str):
        """Initialize HarmonyOS driver and sub-drivers."""
        if not device_serial:
            raise ValueError("device_serial is required")
        self._device_serial = device_serial
        self._input = HarmonyInputDriver(device_serial)
        self._screen = HarmonyScreenDriver(device_serial)
        self._ui = HarmonyUIDriver(device_serial)
        self._app = HarmonyAppDriver(device_serial)

    @property
    def input(self) -> InputDriver:
        """Return input driver."""
        return self._input

    @property
    def screen(self) -> ScreenDriver:
        """Return screen driver."""
        return self._screen

    @property
    def ui(self) -> UIDriver:
        """Return UI driver."""
        return self._ui

    @property
    def app(self) -> AppDriver:
        """Return app driver."""
        return self._app

    @property
    def device_serial(self) -> str:
        """Return bound device serial."""
        return self._device_serial

    @property
    def platform(self) -> str:
        """Return platform identifier."""
        return "harmony"

    # ---- device-level control (Protocol) ----

    def go_home(self) -> dict:
        """Navigate to home screen."""
        try:
            hm = _get_hm(self._device_serial)
            hm.go_home()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception:
            return self._input.keyevent("HOME")

    def go_back(self) -> dict:
        """Press back button."""
        try:
            hm = _get_hm(self._device_serial)
            hm.go_back()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception:
            return self._input.keyevent("BACK")

    def unlock(self, pin: Optional[str] = None) -> dict:
        """Wake + unlock device screen."""
        try:
            hm = _get_hm(self._device_serial)
            hm.screen_on()
            hm.unlock()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def lock_screen(self) -> dict:
        """Lock / turn off screen."""
        try:
            hm = _get_hm(self._device_serial)
            hm.screen_off()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def clear_background(self) -> dict:
        """Best-effort clear background apps."""
        from phone_pilot.harmony.device.utils import clear_background_processes
        return clear_background_processes(self._device_serial)

    # ---- high-level skills ----

    def launch_from_home(self, app_name: str, **kwargs) -> dict:
        """Launch an app from the home screen (HarmonyOS flow)."""
        from phone_pilot.harmony.ui.finder import launch_from_home as _h_launch
        return _h_launch(
            self._device_serial, app_name,
            reset_home=bool(kwargs.get("reset_home", True)),
            max_swipes=int(kwargs.get("max_swipes", 5)),
        )

    def dump_memory_profile(self, package: str, **kwargs) -> dict:
        """Not supported on HarmonyOS."""
        return {"ok": False, "error": "hprof_not_supported_on_harmony"}

    def device_info(self) -> dict:
        """Return device profile dict."""
        try:
            hm = _get_hm(self._device_serial)
            info = hm.device_info
            return {
                "ok": True,
                "productName": info.productName,
                "model": info.model,
                "sdkVersion": info.sdkVersion,
                "sysVersion": info.sysVersion,
                "cpuAbi": info.cpuAbi,
                "wlanIp": info.wlanIp,
                "displaySize": info.displaySize,
                "displayRotation": str(info.displayRotation),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---- log (Protocol) ----

    def read_log(self, lines: int = 200, **kwargs) -> str:
        """Read recent hilog output."""
        from phone_pilot.harmony.hdc.logcat import read_hilog
        return read_hilog(self._device_serial, lines=lines, **kwargs)

    def clear_log(self) -> dict:
        """Clear hilog buffer."""
        from phone_pilot.harmony.hdc.logcat import clear_hilog
        return clear_hilog(self._device_serial)

    def dump_log(self, path: str, **kwargs) -> dict:
        """Export hilog to a file on host."""
        from phone_pilot.harmony.hdc.logcat import dump_hilog
        return dump_hilog(
            self._device_serial, path,
            lines=kwargs.get("lines", 500),
        )

    # ---- extra convenience (not in Protocol) ----

    def screen_on(self) -> dict:
        """Wake up screen."""
        try:
            hm = _get_hm(self._device_serial)
            hm.screen_on()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def screen_off(self) -> dict:
        """Turn off screen."""
        try:
            hm = _get_hm(self._device_serial)
            hm.screen_off()
            return {"ok": True, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_url(self, url: str) -> dict:
        """Open a URL or deep link."""
        try:
            hm = _get_hm(self._device_serial)
            hm.open_url(url)
            return {"ok": True, "url": url, "engine": "hmdriver2"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def _resolve_keycode(keycode_str: str, keycode_enum):
    """
    Convert a string keycode to hmdriver2 KeyCode enum.

    Supports formats:
    - "HOME", "BACK", "POWER" (direct name)
    - "KEYCODE_HOME" (Android-style, strip prefix)
    - Integer values as string
    """
    s = str(keycode_str).strip().upper()

    # Strip Android-style prefix
    if s.startswith("KEYCODE_"):
        s = s[len("KEYCODE_"):]

    # Try direct enum name lookup
    try:
        return keycode_enum[s]
    except (KeyError, ValueError):
        pass

    # Try integer value
    try:
        val = int(keycode_str)
        return val  # hmdriver2 press_key accepts int directly
    except (ValueError, TypeError):
        pass

    # Common Android-to-Harmony mappings
    _ANDROID_TO_HARMONY = {
        "ENTER": "ENTER",
        "BACK": "BACK",
        "HOME": "HOME",
        "POWER": "POWER",
        "VOLUME_UP": "VOLUME_UP",
        "VOLUME_DOWN": "VOLUME_DOWN",
        "DEL": "DEL",
        "TAB": "TAB",
        "SPACE": "SPACE",
        "ESCAPE": "ESCAPE",
        "MENU": "MENU",
        "DPAD_UP": "DPAD_UP",
        "DPAD_DOWN": "DPAD_DOWN",
        "DPAD_LEFT": "DPAD_LEFT",
        "DPAD_RIGHT": "DPAD_RIGHT",
    }
    mapped = _ANDROID_TO_HARMONY.get(s)
    if mapped:
        try:
            return keycode_enum[mapped]
        except (KeyError, ValueError):
            pass

    raise ValueError(f"Unknown keycode: {keycode_str}")


def _element_info_to_dict(info) -> dict:
    """Convert hmdriver2 ElementInfo to a standard dict.

    Always includes ``center_x`` / ``center_y`` at the top level so callers
    can locate elements uniformly across platforms.
    """
    try:
        d = info.to_dict()
    except Exception:
        d = None

    if not isinstance(d, dict):
        d = {}
        for attr in ("id", "key", "type", "text", "description",
                      "isSelected", "isChecked", "isEnabled", "isFocused",
                      "isCheckable", "isClickable", "isLongClickable",
                      "isScrollable"):
            val = getattr(info, attr, None)
            if val is not None:
                d[attr] = val

    # Ensure bounds
    if "bounds" not in d:
        bounds = getattr(info, "bounds", None)
        if bounds:
            d["bounds"] = {
                "left": bounds.left, "top": bounds.top,
                "right": bounds.right, "bottom": bounds.bottom,
            }

    # Ensure boundsCenter and top-level center_x / center_y
    center = getattr(info, "boundsCenter", None)
    if center:
        d.setdefault("boundsCenter", {"x": center.x, "y": center.y})
        d.setdefault("center_x", center.x)
        d.setdefault("center_y", center.y)
    elif "bounds" in d:
        b = d["bounds"]
        cx = (b["left"] + b["right"]) // 2
        cy = (b["top"] + b["bottom"]) // 2
        d.setdefault("center_x", cx)
        d.setdefault("center_y", cy)

    return d


def _harmony_node_to_universal(node, UnivNode):
    """Convert HarmonyUINode to universal UINode."""
    center = node.center()
    bounds_str = node.bounds or ""
    if not bounds_str and node.bounds_raw:
        br = node.bounds_raw
        bounds_str = f"[{br.get('left',0)},{br.get('top',0)}][{br.get('right',0)},{br.get('bottom',0)}]"
    return UnivNode(
        text=node.text or "",
        content_desc=node.description or "",  # Harmony .description → .content_desc
        hint="",  # Harmony has no hint
        resource_id=node.id or "",  # Harmony .id → .resource_id
        class_name=node.type or "",  # Harmony .type → .class_name
        key=node.key or "",
        package="",
        bounds=bounds_str,
        clickable=bool(node.clickable),
        enabled=bool(node.enabled),
        focused=bool(node.focused),
        selected=bool(node.selected),
        checkable=bool(node.checkable),
        checked=bool(node.checked),
        long_clickable=bool(node.long_clickable),
        scrollable=bool(node.scrollable),
        _center_x=center[0] if center else 0,
        _center_y=center[1] if center else 0,
    )
