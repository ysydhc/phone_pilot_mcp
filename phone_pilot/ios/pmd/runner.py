"""
iOS pmd runner — pymobiledevice3 / xcrun simctl / idevicesyslog subprocess wrapper.

Mirrors harmony/hdc/runner.py: a thin, well-behaved subprocess wrapper that
never raises on non-zero exit (callers inspect returncode), captures text
output, and maps timeouts to returncode 124.
"""

from __future__ import annotations

import subprocess
from typing import List, Optional

_SANDBOX_MARKERS = (
    "operation not permitted",
    "eperm",
    "permissionerror",
    "coresimulatorservice",
    "sandbox",
    "deny(",
    "mach_port",
)

SANDBOX_HINT = (
    "[SANDBOX_BLOCKED] 访问本地 WDA (127.0.0.1) 或 CoreSimulator/USB XPC 被沙盒拦截，"
    "请在运行命令时开启 BypassSandbox 或放行本地回环网络与 CoreSimulator 访问。"
)


def is_sandbox_blocked(text: str) -> bool:
    """Return True if an error message / stderr indicates OS sandbox restriction."""
    low = (text or "").lower()
    if not low:
        return False
    if "operation not permitted" in low or "permissionerror" in low:
        return True
    if "errno 1]" in low or "[errno 1]" in low or "eperm" in low:
        return True
    if "coresimulatorservice" in low and (
        "denied" in low
        or "not permitted" in low
        or "invalid" in low
        or "interrupted" in low
        or "failed" in low
    ):
        return True
    if "xpc" in low and ("denied" in low or "not permitted" in low or "sandbox" in low):
        return True
    return any(m in low for m in ("sandbox_blocked", "deny(1)"))


def run(
    cmd: List[str],
    *,
    timeout_s: Optional[float] = None,
    check: bool = False,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """
    Run a pmd / simctl / idevice* command and return the CompletedProcess.

    Args:
        cmd: Command and arguments as a list.
        timeout_s: Optional command timeout in seconds (maps to returncode 124).
        check: If True, raise CalledProcessError on non-zero exit (default False).
        input_text: Optional stdin text (e.g. for `simctl pbcopy`).

    Returns:
        subprocess.CompletedProcess with text stdout/stderr captured.
        On timeout, returncode is 124.
    """
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            input=input_text if input_text is not None else None,
            stdin=None if input_text is not None else subprocess.DEVNULL,
        )
    except PermissionError as e:
        proc = subprocess.CompletedProcess(
            cmd,
            126,
            stdout="",
            stderr=f"{e}\n{SANDBOX_HINT}",
        )
    except subprocess.TimeoutExpired as e:
        proc = subprocess.CompletedProcess(
            cmd,
            124,
            stdout=(e.stdout or "") if isinstance(e.stdout, str) else "",
            stderr=((e.stderr or "") if isinstance(e.stderr, str) else "")
            + f"\n[ios] timeout after {timeout_s}s",
        )

    if (
        proc.returncode != 0
        and is_sandbox_blocked(proc.stderr or "")
        and "[SANDBOX_BLOCKED]" not in (proc.stderr or "")
    ):
        proc = subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            stdout=proc.stdout,
            stderr=((proc.stderr or "").rstrip() + f"\n{SANDBOX_HINT}"),
        )

    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
        )
    return proc


__all__ = ["run", "is_sandbox_blocked", "SANDBOX_HINT"]
