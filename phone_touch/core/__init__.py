"""
Core module - Platform-agnostic coordination layer.

Contains:
- Protocol definitions (Driver interfaces)
- Skills API (combines Driver + Extension)
- Workflow engine
- Storage utilities
"""

from phone_touch.core.protocols import (
    InputDriver,
    ScreenDriver,
    UIDriver,
    AppDriver,
    DeviceDriver,
)
from phone_touch.core.skills import DeviceSkills

__all__ = [
    # Protocols
    "InputDriver",
    "ScreenDriver",
    "UIDriver",
    "AppDriver",
    "DeviceDriver",
    # Skills
    "DeviceSkills",
]
