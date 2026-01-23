"""
Storage utilities for recordings and artifacts.
录制和产物的存储工具。

Provides utilities for managing workflow recordings,
screenshots, and other automation artifacts.
"""

from __future__ import annotations

# Re-export from existing implementation
from android_tool.recordings_store import (
    ensure_abs,
    now_dirname,
    now_ts,
    safe_name,
    iso_now,
    read_json,
    write_json,
    append_jsonl,
    index_path,
    fold_index_records,
    load_recording_by_key,
    infer_start_context,
)

__all__ = [
    "ensure_abs",
    "now_dirname",
    "now_ts",
    "safe_name",
    "iso_now",
    "read_json",
    "write_json",
    "append_jsonl",
    "index_path",
    "fold_index_records",
    "load_recording_by_key",
    "infer_start_context",
]
