"""
HarmonyOS Driver implementation (planned).

Will implement the DeviceDriver protocol for HarmonyOS devices.
"""

from __future__ import annotations


class HarmonyDriver:
    """
    HarmonyOS DeviceDriver implementation (planned).
    
    Will use HDC (HarmonyOS Device Connector) for automation.
    """

    def __init__(self, device_serial: str):
        raise NotImplementedError(
            "HarmonyOS support is planned for a future release. "
            "Contributions welcome!"
        )

    @property
    def platform(self) -> str:
        return "harmony"
