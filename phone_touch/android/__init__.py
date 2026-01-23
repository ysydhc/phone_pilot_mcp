"""
Android platform implementation.

Implements DeviceDriver protocol using ADB and UIAutomator.

Contains:
- driver.py: AndroidDriver implementation
- adb/: ADB command utilities
- uiautomator.py: UIAutomator operations
- device.py: Device management
- logcat.py: Logcat operations
"""

from phone_touch.android.driver import AndroidDriver

__all__ = ["AndroidDriver"]
