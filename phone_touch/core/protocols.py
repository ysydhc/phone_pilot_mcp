"""
Driver Protocol definitions for multi-platform support.

These Protocol classes define the interface that each platform driver must implement.
Using Python's Protocol (structural subtyping) allows for duck-typing while maintaining
type safety and IDE support.

Platform implementations:
- Android: phone_touch/android/driver.py
- iOS: phone_touch/ios/driver.py (planned)
- HarmonyOS: phone_touch/harmony/driver.py (planned)
"""

from __future__ import annotations

from typing import Protocol, Optional, runtime_checkable


@runtime_checkable
class InputDriver(Protocol):
    """Input operations driver - handles touch, swipe, text input, and key events."""

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        """
        Tap at screen coordinates.
        
        Args:
            x: X coordinate
            y: Y coordinate
            wait_s: Wait time after tap (seconds)
            
        Returns:
            {"ok": True} on success
        """
        ...

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        """
        Swipe from (x1, y1) to (x2, y2).
        
        Args:
            x1, y1: Start coordinates
            x2, y2: End coordinates
            duration_ms: Swipe duration in milliseconds
            
        Returns:
            {"ok": True} on success
        """
        ...

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        """
        Long press at coordinates.
        
        Args:
            x: X coordinate
            y: Y coordinate
            duration_ms: Press duration in milliseconds
            
        Returns:
            {"ok": True} on success
        """
        ...

    def input_text(self, text: str, enter: bool = False) -> dict:
        """
        Input text (requires focused text field).
        
        Args:
            text: Text to input
            enter: Whether to press Enter after input
            
        Returns:
            {"ok": True} on success
        """
        ...

    def keyevent(self, keycode: str) -> dict:
        """
        Send a key event.
        
        Args:
            keycode: Key code (e.g., "KEYCODE_HOME", "KEYCODE_BACK")
            
        Returns:
            {"ok": True} on success
        """
        ...


@runtime_checkable
class ScreenDriver(Protocol):
    """Screen operations driver - handles screenshots and screen recording."""

    def screenshot(self) -> bytes:
        """
        Capture current screen as PNG bytes.
        
        Returns:
            PNG image bytes
        """
        ...

    def get_screen_size(self) -> tuple[int, int]:
        """
        Get screen dimensions.
        
        Returns:
            (width, height) tuple
        """
        ...

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        """
        Start screen recording.
        
        Args:
            path: Output file path
            **kwargs: Platform-specific options (e.g., time_limit_s, bitrate)
            
        Returns:
            {"ok": True, "path": str} on success
        """
        ...

    def stop_screenrecord(self) -> dict:
        """
        Stop current screen recording.
        
        Returns:
            {"ok": True, "path": str} with recorded file path
        """
        ...


@runtime_checkable
class UIDriver(Protocol):
    """UI tree operations driver - handles UI hierarchy inspection."""

    def dump_ui_hierarchy(self) -> str:
        """
        Dump current UI hierarchy as XML.
        
        Returns:
            XML string of UI hierarchy
        """
        ...

    def find_elements(self, selector: dict) -> list[dict]:
        """
        Find UI elements matching selector.
        
        Args:
            selector: Dict with query criteria:
                - text: Exact text match
                - text_contains: Partial text match
                - desc: Content description match
                - desc_contains: Partial content description match
                - resource_id: Resource ID match
                - class_name: Class name match
                - clickable: Boolean, is clickable
                - enabled: Boolean, is enabled
                
        Returns:
            List of element dicts with bounds, text, etc.
        """
        ...

    def get_current_activity(self) -> dict:
        """
        Get current foreground activity info.
        
        Returns:
            {"package": str, "activity": str}
        """
        ...


@runtime_checkable
class AppDriver(Protocol):
    """Application management driver - handles app lifecycle."""

    def list_packages(self, include_system: bool = False) -> list[str]:
        """
        List installed packages.
        
        Args:
            include_system: Include system packages
            
        Returns:
            List of package names
        """
        ...

    def launch_app(self, package: str, activity: Optional[str] = None) -> dict:
        """
        Launch an application.
        
        Args:
            package: Package name
            activity: Optional activity name (uses launcher activity if not specified)
            
        Returns:
            {"ok": True} on success
        """
        ...

    def force_stop(self, package: str) -> dict:
        """
        Force stop an application.
        
        Args:
            package: Package name
            
        Returns:
            {"ok": True} on success
        """
        ...

    def clear_data(self, package: str) -> dict:
        """
        Clear application data.
        
        Args:
            package: Package name
            
        Returns:
            {"ok": True} on success
        """
        ...


@runtime_checkable
class DeviceDriver(Protocol):
    """
    Top-level device driver that combines all sub-drivers.
    
    This is the main interface for platform implementations.
    Each platform (Android, iOS, HarmonyOS) implements this protocol.
    """

    @property
    def input(self) -> InputDriver:
        """Get input operations driver."""
        ...

    @property
    def screen(self) -> ScreenDriver:
        """Get screen operations driver."""
        ...

    @property
    def ui(self) -> UIDriver:
        """Get UI tree operations driver."""
        ...

    @property
    def app(self) -> AppDriver:
        """Get application management driver."""
        ...

    @property
    def device_serial(self) -> str:
        """Get device serial/identifier."""
        ...

    @property
    def platform(self) -> str:
        """
        Get platform identifier.
        
        Returns:
            One of: "android", "ios", "harmony"
        """
        ...
