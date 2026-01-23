"""
ADB utility functions for Android automation.

This module provides the core ADB command utilities,
re-exported from the original android_tool implementation for compatibility.
"""

from __future__ import annotations

# Re-export from existing implementation for backward compatibility
from android_tool.adb_utils import (
    adb_executable,
    adb_prefix,
    wait_for_device,
    push_script,
)

__all__ = [
    "adb_executable",
    "adb_prefix",
    "wait_for_device",
    "push_script",
]
