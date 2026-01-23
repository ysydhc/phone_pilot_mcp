"""
Android platform implementation.

Implements DeviceDriver protocol using ADB and UIAutomator.

Contains:
- driver.py: AndroidDriver implementation
- adb/: ADB command utilities
"""

from phone_touch.android.driver import (
    AndroidDriver,
    AndroidInputDriver,
    AndroidScreenDriver,
    AndroidUIDriver,
    AndroidAppDriver,
)

__all__ = [
    "AndroidDriver",
    "AndroidInputDriver",
    "AndroidScreenDriver",
    "AndroidUIDriver",
    "AndroidAppDriver",
]
