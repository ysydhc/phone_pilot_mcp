"""
Android Driver implementation.

Implements the DeviceDriver protocol for Android devices using ADB.
Wraps existing android_tool implementations for compatibility.
"""

from __future__ import annotations

from typing import Optional

from phone_touch.core.protocols import (
    InputDriver,
    ScreenDriver,
    UIDriver,
    AppDriver,
    DeviceDriver,
)

# Import implementations from phone_touch
from phone_touch.android.device.utils import (
    input_tap,
    input_swipe,
    input_long_press,
    input_text,
    input_keyevent,
    list_installed_packages,
    force_stop_package,
    restart_app,
    get_current_focus,
    get_screen_size as _get_screen_size,
)
from phone_touch.android.adb.screenshot import take_screenshot_png_bytes
from phone_touch.android.ui.automator import (
    dump_ui_xml,
    parse_uiautomator_nodes,
    find_nodes,
)


class AndroidInputDriver:
    """Android implementation of InputDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        """Tap at screen coordinates."""
        return input_tap(self._device_serial, x, y, wait_s=wait_s)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        """Swipe from (x1, y1) to (x2, y2)."""
        return input_swipe(
            self._device_serial, x1, y1, x2, y2, duration_ms=duration_ms
        )

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        """Long press at coordinates."""
        return input_long_press(
            self._device_serial, x, y, duration_ms=duration_ms
        )

    def input_text(self, text: str, enter: bool = False) -> dict:
        """Input text into focused field."""
        return input_text(self._device_serial, text, enter=enter)

    def keyevent(self, keycode: str) -> dict:
        """Send a key event."""
        return input_keyevent(self._device_serial, keycode)


class AndroidScreenDriver:
    """Android implementation of ScreenDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial
        self._recording_process = None
        self._recording_path = None

    def screenshot(self) -> bytes:
        """Capture current screen as PNG bytes."""
        return take_screenshot_png_bytes(self._device_serial)

    def get_screen_size(self) -> tuple[int, int]:
        """Get screen dimensions."""
        size = _get_screen_size(self._device_serial)
        if size is None:
            raise RuntimeError("Failed to get screen size")
        return size

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        """Start screen recording."""
        # Import here to avoid circular deps
        from phone_touch.android.adb.utils import adb_prefix
        from phone_touch.android.adb.runner import CommandRunner
        import subprocess
        import time
        
        time_limit = kwargs.get("time_limit_s", 180)
        bitrate = kwargs.get("bitrate", "4M")
        
        # Start recording in background
        cmd = adb_prefix(self._device_serial) + [
            "shell", "screenrecord",
            "--time-limit", str(time_limit),
            "--bit-rate", str(bitrate),
            f"/sdcard/{path}"
        ]
        
        self._recording_path = path
        # Use Popen for background process
        self._recording_process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        
        return {
            "ok": True,
            "path": path,
            "device_serial": self._device_serial,
            "time_limit_s": time_limit,
        }

    def stop_screenrecord(self) -> dict:
        """Stop current screen recording."""
        import time
        from phone_touch.android.adb.utils import adb_prefix
        from phone_touch.android.adb.runner import CommandRunner
        
        if self._recording_process is None:
            return {"ok": False, "error": "no_recording_in_progress"}
        
        # Send SIGINT to stop recording gracefully
        self._recording_process.terminate()
        try:
            self._recording_process.wait(timeout=5)
        except Exception:
            self._recording_process.kill()
        
        time.sleep(0.5)  # Let file finalize
        
        path = self._recording_path
        self._recording_process = None
        self._recording_path = None
        
        return {
            "ok": True,
            "path": path,
            "device_serial": self._device_serial,
        }


class AndroidUIDriver:
    """Android implementation of UIDriver using UIAutomator."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def dump_ui_hierarchy(self) -> str:
        """Dump current UI hierarchy as XML."""
        result = dump_ui_xml(self._device_serial)
        if not result.get("ok"):
            raise RuntimeError(f"Failed to dump UI: {result.get('error')}")
        return result.get("xml", "")

    def find_elements(self, selector: dict) -> list[dict]:
        """
        Find UI elements matching selector.
        
        Selector keys:
        - text: Exact text match
        - text_contains: Partial text match
        - desc: Content description match
        - desc_contains: Partial content description match
        - resource_id: Resource ID match
        - class_name: Class name match
        - clickable: Boolean
        - enabled: Boolean
        """
        # Dump and parse UI
        xml = self.dump_ui_hierarchy()
        nodes = parse_uiautomator_nodes(xml)
        
        # Apply filters
        results = []
        for node in nodes:
            match = True
            
            # Text matching
            if "text" in selector:
                if node.text != selector["text"]:
                    match = False
            if "text_contains" in selector and match:
                if not node.text or selector["text_contains"] not in node.text:
                    match = False
            
            # Description matching
            if "desc" in selector and match:
                if node.content_desc != selector["desc"]:
                    match = False
            if "desc_contains" in selector and match:
                if not node.content_desc or selector["desc_contains"] not in node.content_desc:
                    match = False
            
            # Resource ID matching
            if "resource_id" in selector and match:
                if not node.resource_id or selector["resource_id"] not in node.resource_id:
                    match = False
            
            # Class name matching
            if "class_name" in selector and match:
                if node.class_name != selector["class_name"]:
                    match = False
            
            # Boolean attributes
            if "clickable" in selector and match:
                if node.clickable != selector["clickable"]:
                    match = False
            if "enabled" in selector and match:
                if node.enabled != selector["enabled"]:
                    match = False
            
            if match:
                results.append(node.to_dict())
        
        return results

    def get_current_activity(self) -> dict:
        """Get current foreground activity info."""
        return get_current_focus(self._device_serial)


class AndroidAppDriver:
    """Android implementation of AppDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def list_packages(self, include_system: bool = False) -> list[str]:
        """List installed packages."""
        return list_installed_packages(
            self._device_serial, include_system=include_system
        )

    def launch_app(self, package: str, activity: Optional[str] = None) -> dict:
        """Launch an application."""
        component = f"{package}/{activity}" if activity else None
        restart_app(
            self._device_serial,
            package=package,
            component=component,
            force_stop=False,
        )
        return {"ok": True, "package": package, "activity": activity}

    def force_stop(self, package: str) -> dict:
        """Force stop an application."""
        return force_stop_package(self._device_serial, package)

    def clear_data(self, package: str) -> dict:
        """Clear application data."""
        from phone_touch.android.adb.utils import adb_prefix
        from phone_touch.android.adb.runner import CommandRunner
        
        proc = CommandRunner.run(
            adb_prefix(self._device_serial) + ["shell", "pm", "clear", package],
            check=False,
            delay_s=0.0,
            log_output=False,
        )
        return {
            "ok": proc.returncode == 0,
            "package": package,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "").strip(),
        }


class AndroidDriver:
    """
    Android DeviceDriver implementation.
    
    Combines all Android sub-drivers and implements the DeviceDriver protocol.
    
    Usage:
        driver = AndroidDriver("device_serial")
        driver.input.tap(100, 200)
        screenshot = driver.screen.screenshot()
    """

    def __init__(self, device_serial: str):
        if not device_serial:
            raise ValueError("device_serial is required")
        self._device_serial = device_serial
        self._input = AndroidInputDriver(device_serial)
        self._screen = AndroidScreenDriver(device_serial)
        self._ui = AndroidUIDriver(device_serial)
        self._app = AndroidAppDriver(device_serial)

    @property
    def input(self) -> InputDriver:
        return self._input

    @property
    def screen(self) -> ScreenDriver:
        return self._screen

    @property
    def ui(self) -> UIDriver:
        return self._ui

    @property
    def app(self) -> AppDriver:
        return self._app

    @property
    def device_serial(self) -> str:
        return self._device_serial

    @property
    def platform(self) -> str:
        return "android"
