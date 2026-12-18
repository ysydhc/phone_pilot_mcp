"""In-memory frame ring & change-gating primitives."""

from phone_pilot.core.capture.frame_ring import (
    ChangeGate,
    FrameRing,
    FrameSample,
    MJPEGStreamPoller,
    get_device_frame_ring,
    wait_for_frame_delta,
)

__all__ = [
    "ChangeGate",
    "FrameRing",
    "FrameSample",
    "MJPEGStreamPoller",
    "get_device_frame_ring",
    "wait_for_frame_delta",
]
