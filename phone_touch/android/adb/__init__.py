"""
ADB (Android Debug Bridge) utilities.

Provides command execution, output parsing, and device communication.
"""

from phone_touch.android.adb.runner import CommandRunner
from phone_touch.android.adb.parsers import parse_adb_devices

__all__ = [
    "CommandRunner",
    "parse_adb_devices",
]
