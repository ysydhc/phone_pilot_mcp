"""
Android Driver implementation.

Implements the DeviceDriver protocol for Android devices using ADB.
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


class AndroidInputDriver:
    """Android implementation of InputDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        # TODO: Migrate from android_tool.adb_utils
        raise NotImplementedError("Will be implemented in Phase 3")

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def input_text(self, text: str, enter: bool = False) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def keyevent(self, keycode: str) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")


class AndroidScreenDriver:
    """Android implementation of ScreenDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def screenshot(self) -> bytes:
        raise NotImplementedError("Will be implemented in Phase 3")

    def get_screen_size(self) -> tuple[int, int]:
        raise NotImplementedError("Will be implemented in Phase 3")

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def stop_screenrecord(self) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")


class AndroidUIDriver:
    """Android implementation of UIDriver using UIAutomator."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def dump_ui_hierarchy(self) -> str:
        raise NotImplementedError("Will be implemented in Phase 3")

    def find_elements(self, selector: dict) -> list[dict]:
        raise NotImplementedError("Will be implemented in Phase 3")

    def get_current_activity(self) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")


class AndroidAppDriver:
    """Android implementation of AppDriver using ADB."""

    def __init__(self, device_serial: str):
        self._device_serial = device_serial

    def list_packages(self, include_system: bool = False) -> list[str]:
        raise NotImplementedError("Will be implemented in Phase 3")

    def launch_app(self, package: str, activity: Optional[str] = None) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def force_stop(self, package: str) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")

    def clear_data(self, package: str) -> dict:
        raise NotImplementedError("Will be implemented in Phase 3")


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
