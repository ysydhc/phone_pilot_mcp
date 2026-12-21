"""Global mutable state shared across MCP tool modules.

All access to these dicts MUST be protected by ``_state_lock``.
"""

from __future__ import annotations

import threading
from typing import Any

_state_lock = threading.Lock()

# Per-device recording paths for pull and cleanup on stop
_recording_state: dict[str, dict] = {}
# Cache driver used during recording so stop uses the same instance
_recording_driver_cache: dict[str, Any] = {}
# Async recording status for polling: device_serial -> {"status": ..., ...}
_recording_status: dict[str, dict] = {}

# Per-device logcat output path
_logcat_state: dict[str, str] = {}
# Cache driver used during logcat capture so stop/teardown uses the same instance
_logcat_driver_cache: dict[str, Any] = {}

# ---------------------------------------------------------------------------
# Mock server state — single global instance
# 单实例 mock server 句柄:存储运行中的 MockServer + MockControlClient + ReverseManager
# ---------------------------------------------------------------------------

# 结构: {"server": MockServer, "client": MockControlClient,
#        "reverse": ReverseManager, "serial": str, "data_port": int}
_mock_handle: dict = {}


def get_mock_handle() -> dict:
    """Return a shallow copy of the current mock handle (thread-safe)."""
    with _state_lock:
        return dict(_mock_handle)


def set_mock_handle(handle: dict) -> None:
    """Replace the mock handle dict (thread-safe)."""
    with _state_lock:
        _mock_handle.clear()
        _mock_handle.update(handle)


def clear_mock_handle() -> None:
    """Clear the mock handle (thread-safe)."""
    with _state_lock:
        _mock_handle.clear()


# Per-device working-memory scratchpad across multi-tab / multi-app exploration turns
_working_notes: dict[str, list[str]] = {}


def append_working_note(serial: str, note: str, *, max_notes: int = 24) -> list[str]:
    """Append a non-empty working-memory note for ``serial`` and return current notes."""
    key = (serial or "_default").strip() or "_default"
    cleaned = (note or "").strip()
    with _state_lock:
        notes = list(_working_notes.get(key) or [])
        if cleaned and (not notes or notes[-1] != cleaned):
            notes.append(cleaned)
            if len(notes) > max_notes:
                notes = notes[-max_notes:]
            _working_notes[key] = notes
        return list(notes)


def get_working_notes(serial: str) -> list[str]:
    """Return persisted working-memory notes for ``serial`` (thread-safe)."""
    key = (serial or "_default").strip() or "_default"
    with _state_lock:
        return list(_working_notes.get(key) or [])


def clear_working_notes(serial: str) -> None:
    """Clear persisted working-memory notes for ``serial`` (thread-safe)."""
    key = (serial or "_default").strip() or "_default"
    with _state_lock:
        _working_notes.pop(key, None)
