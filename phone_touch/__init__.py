"""
phone_touch - Multi-platform mobile automation framework.

Supports Android, iOS (planned), and HarmonyOS (planned) through unified interfaces.

Architecture:
- core/: Platform-agnostic coordination (protocols, skills, workflow)
- extensions/: Platform-agnostic capabilities (vision, ocr, diff)
- android/: Android platform implementation
- ios/: iOS platform (planned)
- harmony/: HarmonyOS platform (planned)
- mcp/: MCP Server with phone_* tools

Usage:
    # Driver-level API
    from phone_touch.android import AndroidDriver
    driver = AndroidDriver("device_serial")
    driver.input.tap(100, 200)
    
    # Skills-level API (recommended)
    from phone_touch.core import DeviceSkills
    skills = DeviceSkills(driver)
    skills.find_and_tap(query="Settings")
    
    # MCP Tools
    phone_tap(device_serial, x, y, platform="android")
    phone_find_and_tap(device_serial, query="OK")
"""

__version__ = "0.2.0"

# Convenience imports
from phone_touch.core import DeviceSkills, DeviceDriver
from phone_touch.android import AndroidDriver

__all__ = [
    "__version__",
    "DeviceSkills",
    "DeviceDriver",
    "AndroidDriver",
]
