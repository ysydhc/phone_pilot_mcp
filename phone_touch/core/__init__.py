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
from phone_touch.core.storage import (
    now_dirname,
    ensure_abs,
    iso_now,
    safe_name,
    index_path,
    write_json,
    read_json,
    append_jsonl,
    fold_index_records,
    load_recording_by_key,
    infer_start_context,
    now_ts,
)

__all__ = [
    # Protocols
    "InputDriver",
    "ScreenDriver",
    "UIDriver",
    "AppDriver",
    "DeviceDriver",
    # Skills
    "DeviceSkills",
    # Storage
    "now_dirname",
    "ensure_abs",
    "iso_now",
    "safe_name",
    "index_path",
    "write_json",
    "read_json",
    "append_jsonl",
    "fold_index_records",
    "load_recording_by_key",
    "infer_start_context",
    "now_ts",
]
