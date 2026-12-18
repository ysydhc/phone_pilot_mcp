#!/usr/bin/env python3
"""
Android screenshot helpers (via adb).

We intentionally DO NOT use CommandRunner.run() here because screenshots are binary output.
CommandRunner.run() runs subprocess with text=True which would corrupt PNG bytes.
"""

from __future__ import annotations

import base64
import os
import pathlib
import struct
import subprocess
import tempfile
import time
import zlib
from typing import Optional

from phone_pilot.android.adb.utils import adb_prefix

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_PTY_CRLF_SIG = b"\x89PNG\r\r\n\x1a\r\n"


def _is_valid_png(data: bytes) -> bool:
    """Verify PNG signature, chunk framing, CRC32 of every chunk, and IEND trailer."""
    if not data or len(data) < 33 or not data.startswith(_PNG_SIG):
        return False
    pos = 8
    total = len(data)
    saw_iend = False
    while pos + 12 <= total:
        length = struct.unpack_from(">I", data, pos)[0]
        chunk_type = data[pos + 4 : pos + 8]
        end_data = pos + 8 + length
        if end_data + 4 > total:
            return False
        expected_crc = struct.unpack_from(">I", data, end_data)[0]
        actual_crc = zlib.crc32(data[pos + 4 : end_data]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            return False
        pos = end_data + 4
        if chunk_type == b"IEND":
            saw_iend = True
            break
    return saw_iend


def _normalize_png_stream(data: bytes) -> bytes:
    """Normalize PTY CRLF mangling ONLY when the PNG header itself was CRLF-mangled.

    Never mutate streams that already begin with a clean PNG signature (`\\x89PNG\\r\\n\\x1a\\n`),
    because `\\r\\r\\n` (`0x0d 0x0d 0x0a`) legitimately occurs ~2.2% of the time inside binary IDAT
    payloads of `adb exec-out screencap -p` and stripping `0x0d` corrupts the PNG IDAT CRC!
    """
    if not data:
        return data
    if data.startswith(_PNG_SIG):
        return data
    if data.startswith(_PNG_PTY_CRLF_SIG):
        return data.replace(b"\r\r\n", b"\r\n").replace(b"\x1a\r\n", b"\x1a\n", 1)
    return data


def _try_screencap_cmd(cmd: list[str], *, timeout_s: float = 6.0) -> bytes:
    """Run a screencap command and validate PNG signature + full chunk CRC32 integrity."""
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        timeout=timeout_s,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"screencap failed (rc={proc.returncode}): {err}")
    data = _normalize_png_stream(proc.stdout or b"")
    if _is_valid_png(data):
        return data
    raise RuntimeError(f"screencap failed: invalid_or_corrupt_png_stream(bytes={len(data)})")


def _fallback_screencap_file(device_serial: Optional[str]) -> bytes:
    """Fallback path: save screencap to file, pull, then read bytes."""
    remote_path = "/sdcard/phone_pilot_screen.png"
    local_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".png")
    local_tmp.close()
    try:
        cmd_capture = adb_prefix(device_serial) + [
            "shell",
            "screencap",
            "-p",
            remote_path,
        ]
        subprocess.run(
            cmd_capture,
            check=False,
            capture_output=True,
            timeout=8.0,
            stdin=subprocess.DEVNULL,
        )
        cmd_pull = adb_prefix(device_serial) + ["pull", remote_path, local_tmp.name]
        subprocess.run(
            cmd_pull,
            check=False,
            capture_output=True,
            timeout=8.0,
            stdin=subprocess.DEVNULL,
        )
        data = pathlib.Path(local_tmp.name).read_bytes()
        data = _normalize_png_stream(data)
        if _is_valid_png(data):
            return data
        raise RuntimeError(f"screencap failed: invalid_or_corrupt_png_stream(bytes={len(data)})")
    finally:
        try:
            subprocess.run(
                adb_prefix(device_serial) + ["shell", "rm", "-f", remote_path],
                check=False,
                capture_output=True,
                timeout=6.0,
                stdin=subprocess.DEVNULL,
            )
        except Exception:
            pass
        try:
            pathlib.Path(local_tmp.name).unlink(missing_ok=True)
        except Exception:
            pass


def _effective_screencap_timeout(default_s: float = 6.0) -> float:
    """Scale screencap timeout for non-loopback remote ADB sockets (e.g. VPN/LAN 4MB PNG transfer)."""
    env_val = os.environ.get("PHONE_PILOT_SCREENCAP_TIMEOUT_S", "").strip()
    if env_val:
        try:
            return max(1.0, float(env_val))
        except ValueError:
            pass
    sock = os.environ.get("ADB_SERVER_SOCKET", "").strip().lower()
    if sock.startswith("tcp:") and not any(h in sock for h in ("127.0.0.1", "localhost", "::1")):
        return max(default_s, 22.0)
    return default_s


def take_screenshot_png_bytes(device_serial: Optional[str]) -> bytes:
    """
    Capture a screenshot from the device and return PNG bytes.

    Uses:
      adb [-s SERIAL] exec-out screencap -p

    Note:
    - Some adb/device combinations may emit CRLF in the PNG stream; we normalize CRLF -> LF.
    """
    from phone_pilot.android.adb.runner import _log, _current_log_level

    cmd = adb_prefix(device_serial) + ["exec-out", "screencap", "-p"]
    last_err = ""
    eff_timeout = _effective_screencap_timeout(6.0)
    for attempt in range(1, 4):
        # Only log retries (attempt >= 2) or verbose mode
        if attempt > 1 or _current_log_level() >= 2:
            _log(f"[screenshot] capture (try={attempt})")
        try:
            return _try_screencap_cmd(cmd, timeout_s=eff_timeout)
        except subprocess.TimeoutExpired as e:
            last_err = f"timeout after {eff_timeout:g}s"
            if attempt < 3:
                time.sleep(0.15)
                continue
            raise RuntimeError(f"screencap failed: {last_err}") from e
        except Exception as e:
            last_err = str(e)
            if attempt < 3:
                time.sleep(0.15)
                continue
            break

    # Fallback 1: adb shell screencap -p
    cmd_shell = adb_prefix(device_serial) + ["shell", "screencap", "-p"]
    for attempt in range(1, 3):
        try:
            _log(f"[screenshot] fallback shell (try={attempt})")
            return _try_screencap_cmd(cmd_shell, timeout_s=8.0)
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                time.sleep(0.2)
                continue

    # Fallback 2: screencap to file + pull
    for attempt in range(1, 3):
        try:
            _log(f"[screenshot] fallback file (try={attempt})")
            return _fallback_screencap_file(device_serial)
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                time.sleep(0.2)
                continue

    raise RuntimeError(f"screencap failed: {last_err}")


def save_screenshot_png(device_serial: Optional[str], out_path: str) -> pathlib.Path:
    """
    Capture and save screenshot to out_path (PNG).
    Returns out_path.
    """
    data = take_screenshot_png_bytes(device_serial)
    data_path = pathlib.Path(out_path)
    try:
        data_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    data_path.write_bytes(data)
    return data_path


def png_bytes_to_base64(data: bytes) -> str:
    """Encode PNG bytes to base64 string (no data: prefix)."""
    return base64.b64encode(data).decode("ascii")


__all__ = [
    "take_screenshot_png_bytes",
    "save_screenshot_png",
    "png_bytes_to_base64",
]
