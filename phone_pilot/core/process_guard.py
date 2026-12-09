#!/usr/bin/env python3
"""Standalone stdlib-only companion watchdog & WDA supervisor (`python3 -S`).

IMPORTANT:
This file can be executed directly via ``sys.executable -S /path/to/process_guard.py``
with `site` disabled for ~5 MB RSS and <10ms cold start. Therefore, its CLI entry
path MUST NOT import any `phone_pilot.*` or third-party packages at module top-level.

Modes:
1. ``recorder-guard``:
   Watches an `owner_pid` and a recording `child_pid` (with optional `pgid`,
   `expected_cmd`, `max_duration_s`, `cleanup_paths`, `cleanup_cmds`, `state_file`).
   - Normal exit (`child` gone while `owner` alive): exits 0 WITHOUT deleting
     `cleanup_paths` so `owner` can safely archive `capture.mp4`.
   - Backup timeout fuse (`elapsed >= max_duration_s`): sends `SIGINT` (graceful MP4
     `moov` atom finalization) -> `SIGTERM` -> `SIGKILL`, writes `"max_duration_exceeded"`
     to `state_file`, leaves `cleanup_paths` to live `owner`.
   - Parent death (`owner_pid` dead, e.g. `SIGKILL` / `kill -9`): sends `SIGINT` ->
     `SIGTERM` -> `SIGKILL` to `child`, runs `cleanup_cmds`, and removes `cleanup_paths`
     so `/var/folders/.../pp-record-*` and device temp files never leak.

2. ``wda-supervisor``:
   Owns a detached `xcodebuild test-without-building` process in its own process group,
   streams stdout/stderr to a size-capped log file (`log_max_bytes`), tracks heartbeat
   touches (`heartbeat_file`) + `device_lease` lock files (`lease_meta_file`), and
   automatically reaps `xcodebuild` + simulator `WebDriverAgentRunner` when `idle_ttl_s`
   or `max_age_s` expires.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional

_REAL_POPEN_TYPE = subprocess.Popen


# ---------------------------------------------------------------------------
# Low-level POSIX process helpers (pure stdlib)
# ---------------------------------------------------------------------------


def is_pid_alive(pid: int, *, expected_cmd: str = "") -> bool:
    """Return True if `pid` is alive, non-zombie, and matches `expected_cmd` (when inspectable)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno != errno.EPERM:
            return False

    if os.name != "posix":
        return True

    # Best-effort ps inspection to detect zombie ('Z') state and PID reuse.
    # Falls back gracefully to True if sandbox restricts /bin/ps.
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "stat=,command="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            line = (proc.stdout or "").strip()
            if not line:
                return False
            parts = line.split(None, 1)
            stat_str = parts[0] if parts else ""
            cmd_str = parts[1] if len(parts) > 1 else ""
            if stat_str.upper().startswith("Z") or "<defunct>" in cmd_str.lower():
                return False
            if expected_cmd and cmd_str and expected_cmd.lower() not in cmd_str.lower():
                return False
    except Exception:
        pass
    return True


def _send_sig_safe(pid: int, pgid: int, sig: int, *, expected_cmd: str = "") -> None:
    if not is_pid_alive(pid, expected_cmd=expected_cmd):
        return
    if os.name == "posix" and pgid > 1 and pgid != os.getpgrp():
        try:
            os.killpg(pgid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def terminate_gracefully(
    pid: int,
    *,
    pgid: int = 0,
    expected_cmd: str = "",
    first_sig: int = signal.SIGINT,
    grace_s: float = 8.0,
    term_grace_s: float = 2.5,
) -> bool:
    """Send `first_sig` (default SIGINT for MP4 moov finalization), wait, then escalate TERM -> KILL."""
    if not is_pid_alive(pid, expected_cmd=expected_cmd):
        return True

    _send_sig_safe(pid, pgid, first_sig, expected_cmd=expected_cmd)
    deadline = time.monotonic() + max(0.2, grace_s)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid, expected_cmd=expected_cmd):
            return True
        time.sleep(0.15)

    _send_sig_safe(pid, pgid, signal.SIGTERM, expected_cmd=expected_cmd)
    deadline2 = time.monotonic() + max(0.2, term_grace_s)
    while time.monotonic() < deadline2:
        if not is_pid_alive(pid, expected_cmd=expected_cmd):
            return True
        time.sleep(0.15)

    _send_sig_safe(pid, pgid, signal.SIGKILL, expected_cmd=expected_cmd)
    time.sleep(0.15)
    return not is_pid_alive(pid, expected_cmd=expected_cmd)


def _write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _remove_path_safe(raw_path: str) -> None:
    if not raw_path:
        return
    try:
        p = pathlib.Path(raw_path)
        if not p.exists() and not p.is_symlink():
            return
        # Safety fence: never recursively delete home, root, or top-level temp root itself.
        resolved = p.resolve() if not p.is_symlink() else p
        if str(resolved) in ("/", "/tmp", "/private/tmp", "/var", "/private/var", str(pathlib.Path.home())):
            return
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# In-process + Out-of-process Recorder Guard Handle (imported by drivers)
# ---------------------------------------------------------------------------


class RecorderGuardHandle:
    """Dual-layer guard for a screen-recording `subprocess.Popen` instance.

    Layer 1 (In-process daemon thread):
      Monitors `max_duration_s` while the host Python process is alive, sending
      `SIGINT` (and optional `on_stop_cmd`) directly to `proc` and reaping it via
      `proc.wait()` so no zombie stays around and MP4 `moov` atoms finalize cleanly.

    Layer 2 (Detached `python -S process_guard.py` companion process):
      Monitors `owner_pid`; if the host Python process receives `SIGKILL` (`kill -9`),
      immediately sends `SIGINT` to finalize/stop the recording child, runs optional
      `cleanup_cmds`, and deletes ephemeral `cleanup_paths` (`pp-record-local-*`).
    """

    def __init__(
        self,
        proc: subprocess.Popen,
        *,
        expected_cmd: str = "",
        max_duration_s: float = 0.0,
        orphan_guard: bool = True,
        cleanup_paths: Optional[list[str]] = None,
        stop_cmds: Optional[list[list[str]]] = None,
        cleanup_cmds: Optional[list[list[str]]] = None,
        on_timeout_cb: Optional[Callable[[], None]] = None,
        stdin_quit_bytes: Optional[bytes] = None,
    ) -> None:
        self.proc = proc
        self.expected_cmd = expected_cmd
        self.max_duration_s = max(0.0, float(max_duration_s))
        self.cleanup_paths: list[str] = list(cleanup_paths or [])
        self.stop_cmds: list[list[str]] = list(stop_cmds or [])
        self.cleanup_cmds: list[list[str]] = list(cleanup_cmds or [])
        self.on_timeout_cb = on_timeout_cb
        self.stdin_quit_bytes = stdin_quit_bytes

        self.started_at = time.monotonic()
        self.truncated_by_max_duration: bool = False
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._state_file: Optional[pathlib.Path] = None
        self._cfg_file: Optional[pathlib.Path] = None
        self._guard_proc: Optional[subprocess.Popen] = None
        self._timer_thread: Optional[threading.Thread] = None

        if self.max_duration_s > 0:
            self._timer_thread = threading.Thread(
                target=self._inproc_timeout_loop,
                name=f"pp-rec-fuse-{getattr(proc, 'pid', 0)}",
                daemon=True,
            )
            self._timer_thread.start()

        if (
            orphan_guard
            and isinstance(_REAL_POPEN_TYPE, type)
            and isinstance(proc, _REAL_POPEN_TYPE)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ):
            self._spawn_companion_guard()

    def register_cleanup_path(self, path: str | pathlib.Path) -> None:
        """Add an ephemeral directory/file to be removed if `owner_pid` is SIGKILLed."""
        s = str(path)
        with self._lock:
            if s and s not in self.cleanup_paths:
                self.cleanup_paths.append(s)
                self._refresh_companion_config_locked()

    def _refresh_companion_config_locked(self) -> None:
        if self._cfg_file is None:
            return
        pgid = 0
        if os.name == "posix":
            try:
                pgid = os.getpgid(self.proc.pid)
            except Exception:
                pgid = 0
        # Give in-process fuse 2.5s head start before out-of-process backup fuse fires.
        backup_max_s = (self.max_duration_s + 2.5) if self.max_duration_s > 0 else 0.0
        payload = {
            "mode": "recorder-guard",
            "owner_pid": os.getpid(),
            "child_pid": int(self.proc.pid),
            "pgid": int(pgid),
            "expected_cmd": self.expected_cmd,
            "max_duration_s": backup_max_s,
            "cleanup_paths": list(self.cleanup_paths),
            "stop_cmds": list(self.stop_cmds),
            "cleanup_cmds": list(self.cleanup_cmds),
            "state_file": str(self._state_file) if self._state_file else "",
        }
        _write_json_atomic(self._cfg_file, payload)

    def _spawn_companion_guard(self) -> None:
        import tempfile

        try:
            guard_dir = pathlib.Path(tempfile.gettempdir()) / "phone_pilot" / "guards"
            guard_dir.mkdir(parents=True, exist_ok=True)
            tag = f"{os.getpid()}_{self.proc.pid}_{int(time.time() * 1000)}"
            self._cfg_file = guard_dir / f"rec_{tag}.cfg.json"
            self._state_file = guard_dir / f"rec_{tag}.state.json"
            with self._lock:
                self._refresh_companion_config_locked()

            popen_kw: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "posix":
                popen_kw["start_new_session"] = True
            popen_cls = _REAL_POPEN_TYPE if isinstance(_REAL_POPEN_TYPE, type) else subprocess.Popen
            self._guard_proc = popen_cls(
                [
                    sys.executable,
                    "-S",
                    str(pathlib.Path(__file__).resolve()),
                    "--config-file",
                    str(self._cfg_file),
                ],
                **popen_kw,
            )
        except Exception:
            self._guard_proc = None

    def _graceful_stop_inproc(self) -> None:
        proc = self.proc
        poll_fn = getattr(proc, "poll", None)
        if not callable(poll_fn) or poll_fn() is not None:
            return
        if self.stdin_quit_bytes and getattr(proc, "stdin", None) is not None:
            try:
                proc.stdin.write(self.stdin_quit_bytes)
                proc.stdin.flush()
            except Exception:
                pass
        for cmd in self.stop_cmds:
            try:
                subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except Exception:
                pass
        try:
            if os.name == "posix":
                try:
                    pgid = os.getpgid(proc.pid)
                    if pgid > 1 and pgid != os.getpgrp():
                        os.killpg(pgid, signal.SIGINT)
                    else:
                        proc.send_signal(signal.SIGINT)
                except Exception:
                    proc.send_signal(signal.SIGINT)
            else:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=8.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    def _inproc_timeout_loop(self) -> None:
        deadline = self.started_at + self.max_duration_s
        poll_fn = getattr(self.proc, "poll", None)
        if not callable(poll_fn):
            return
        while not self._closed.is_set():
            if poll_fn() is not None:
                return
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.truncated_by_max_duration = True
                if self.on_timeout_cb is not None:
                    try:
                        self.on_timeout_cb()
                    except Exception:
                        pass
                self._graceful_stop_inproc()
                return
            self._closed.wait(min(0.25, rem))

    def check_truncated(self) -> bool:
        """Return True if either in-process or companion guard triggered max-duration truncation."""
        if self.truncated_by_max_duration:
            return True
        if self._state_file and self._state_file.is_file():
            try:
                st = json.loads(self._state_file.read_text(encoding="utf-8"))
                if st.get("reason") == "max_duration_exceeded":
                    self.truncated_by_max_duration = True
                    return True
            except Exception:
                pass
        return False

    def close(self) -> None:
        """Disarm guard after recording has been stopped by the owner."""
        self._closed.set()
        self.check_truncated()
        gproc = self._guard_proc
        self._guard_proc = None
        if gproc is not None and gproc.poll() is None:
            try:
                gproc.terminate()
                gproc.wait(timeout=1.0)
            except Exception:
                try:
                    gproc.kill()
                except Exception:
                    pass
        for f in (self._cfg_file, self._state_file):
            if f is not None:
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Standalone CLI Mode 1: recorder-guard
# ---------------------------------------------------------------------------


def _run_recorder_guard(cfg_path: pathlib.Path) -> int:
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return 1

    owner_pid = int(cfg.get("owner_pid") or 0)
    child_pid = int(cfg.get("child_pid") or 0)
    pgid = int(cfg.get("pgid") or 0)
    expected_cmd = str(cfg.get("expected_cmd") or "")
    max_duration_s = float(cfg.get("max_duration_s") or 0.0)
    state_file_raw = str(cfg.get("state_file") or "")
    state_file = pathlib.Path(state_file_raw) if state_file_raw else None

    t0 = time.monotonic()

    def _reload_dynamic_lists() -> tuple[list[str], list[list[str]], list[list[str]]]:
        try:
            fresh = json.loads(cfg_path.read_text(encoding="utf-8"))
            return (
                list(fresh.get("cleanup_paths") or []),
                list(fresh.get("stop_cmds") or []),
                list(fresh.get("cleanup_cmds") or []),
            )
        except Exception:
            return (
                list(cfg.get("cleanup_paths") or []),
                list(cfg.get("stop_cmds") or []),
                list(cfg.get("cleanup_cmds") or []),
            )

    def _run_cmds(cmds: list[list[str]]) -> None:
        for cmd in cmds:
            if not isinstance(cmd, list) or not cmd:
                continue
            try:
                subprocess.run(
                    [str(x) for x in cmd],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except Exception:
                pass

    try:
        while True:
            # If owner explicitly disarmed and removed cfg_path, exit immediately.
            if not cfg_path.exists():
                return 0

            child_alive = is_pid_alive(child_pid, expected_cmd=expected_cmd)
            owner_alive = is_pid_alive(owner_pid)

            if not child_alive:
                # Child already exited. If owner also died before cleaning up, purge staging paths.
                if not owner_alive:
                    c_paths, _s_cmds, c_cmds = _reload_dynamic_lists()
                    _run_cmds(c_cmds)
                    for p in c_paths:
                        _remove_path_safe(p)
                return 0

            if not owner_alive:
                # Owner died (e.g. SIGKILL / kill -9)! Gracefully finalize child MP4 then purge staging dirs.
                c_paths, s_cmds, c_cmds = _reload_dynamic_lists()
                _run_cmds(s_cmds)
                terminate_gracefully(
                    child_pid,
                    pgid=pgid,
                    expected_cmd=expected_cmd,
                    first_sig=signal.SIGINT,
                    grace_s=8.0,
                )
                _run_cmds(c_cmds)
                for p in c_paths:
                    _remove_path_safe(p)
                if state_file is not None:
                    _write_json_atomic(
                        state_file,
                        {"reason": "owner_dead_reaped", "ts": time.time()},
                    )
                return 0

            if max_duration_s > 0 and (time.monotonic() - t0) >= max_duration_s:
                # Backup hard timeout fuse (owner alive, so keep cleanup_paths for owner archival).
                _c_paths, s_cmds, _c_cmds = _reload_dynamic_lists()
                if state_file is not None:
                    _write_json_atomic(
                        state_file,
                        {
                            "reason": "max_duration_exceeded",
                            "max_duration_s": max_duration_s,
                            "ts": time.time(),
                        },
                    )
                _run_cmds(s_cmds)
                terminate_gracefully(
                    child_pid,
                    pgid=pgid,
                    expected_cmd=expected_cmd,
                    first_sig=signal.SIGINT,
                    grace_s=8.0,
                )
                return 0

            time.sleep(0.35)
    finally:
        if not is_pid_alive(owner_pid):
            try:
                cfg_path.unlink(missing_ok=True)
            except Exception:
                pass
            if state_file is not None:
                try:
                    state_file.unlink(missing_ok=True)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Standalone CLI Mode 2: wda-supervisor (Capped Log + Idle TTL + DerivedData cleanup)
# ---------------------------------------------------------------------------


class _CappedLogWriter:
    """Thread-safe log writer that bounds file size to `max_bytes` via tail-retaining truncation."""

    def __init__(self, log_path: pathlib.Path, max_bytes: int) -> None:
        self.log_path = log_path
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.log_path, "wb")
        self._written = 0
        self.truncated_count = 0

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._fh.closed:
                return
            if self.max_bytes > 0 and len(data) >= self.max_bytes:
                data = data[-(self.max_bytes // 2) :]
            if self.max_bytes > 0 and (self._written + len(data)) > self.max_bytes:
                self._compact_locked(incoming_len=len(data))
            self._fh.write(data)
            self._fh.flush()
            self._written += len(data)

    def _compact_locked(self, incoming_len: int) -> None:
        self.truncated_count += 1
        keep_budget = max(0, (self.max_bytes // 2) - incoming_len)
        tail = b""
        try:
            self._fh.flush()
            self._fh.close()
            if keep_budget > 0 and self.log_path.is_file():
                size = self.log_path.stat().st_size
                with open(self.log_path, "rb") as rf:
                    if size > keep_budget:
                        rf.seek(size - keep_budget)
                    tail = rf.read()
        except Exception:
            tail = b""
        marker = b"\n...[phone_pilot wda log truncated at size cap]...\n"
        if self.max_bytes > 0 and len(tail) + len(marker) + incoming_len > self.max_bytes:
            allowed_tail = max(0, self.max_bytes - len(marker) - incoming_len)
            tail = tail[-allowed_tail:] if allowed_tail > 0 else b""
        self._fh = open(self.log_path, "wb")
        if tail:
            self._fh.write(marker + tail)
            self._written = len(marker) + len(tail)
        else:
            self._written = 0

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.flush()
                self._fh.close()
            except Exception:
                pass


def _is_lease_active(lease_meta_path: Optional[pathlib.Path]) -> bool:
    """Return True if a valid, non-expired DeviceLease lock with a live PID exists."""
    if lease_meta_path is None or not lease_meta_path.is_file():
        return False
    try:
        data = json.loads(lease_meta_path.read_text(encoding="utf-8"))
        expires_at = float(data.get("expires_at") or 0.0)
        holder_pid = int(data.get("holder_pid") or 0)
        if time.time() >= expires_at:
            return False
        return is_pid_alive(holder_pid)
    except Exception:
        return False


def _run_wda_supervisor(cfg_path: pathlib.Path) -> int:
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return 1

    cmd = [str(x) for x in (cfg.get("cmd") or [])]
    if not cmd:
        return 1

    serial = str(cfg.get("serial") or "")
    port = int(cfg.get("port") or 8100)
    env_overrides = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
    log_path = pathlib.Path(str(cfg.get("log_path") or f"/tmp/wda_sim_{port}.log"))
    meta_path = pathlib.Path(str(cfg.get("meta_path") or f"/tmp/wda_sim_{port}.meta.json"))
    heartbeat_path = pathlib.Path(
        str(cfg.get("heartbeat_path") or f"/tmp/wda_sim_{port}.heartbeat")
    )
    derived_data_dir = str(cfg.get("derived_data_dir") or "")
    lease_meta_raw = str(cfg.get("lease_meta_path") or "")
    lease_meta_path = pathlib.Path(lease_meta_raw) if lease_meta_raw else None
    simctl_cmd_prefix = [str(x) for x in (cfg.get("simctl_prefix") or ["xcrun", "simctl"])]
    runner_bundle_id = str(
        cfg.get("runner_bundle_id") or "com.facebook.WebDriverAgentRunner.xctrunner"
    )

    idle_ttl_s = max(0.0, float(cfg.get("idle_ttl_s") or 0.0))
    max_age_s = max(0.0, float(cfg.get("max_age_s") or 0.0))
    log_max_bytes = max(0, int(cfg.get("log_max_bytes") or 0))

    # Touch initial heartbeat
    heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    heartbeat_path.write_text(str(time.time()), encoding="utf-8")

    # Prune previous Test logs in controlled DerivedData before starting
    if derived_data_dir:
        test_logs_dir = pathlib.Path(derived_data_dir) / "Logs" / "Test"
        if test_logs_dir.is_dir():
            shutil.rmtree(test_logs_dir, ignore_errors=True)

    env = os.environ.copy()
    for k, v in env_overrides.items():
        env[str(k)] = str(v)

    writer = _CappedLogWriter(log_path, log_max_bytes)
    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "env": env,
    }
    if os.name == "posix":
        popen_kw["process_group"] = 0

    try:
        proc = subprocess.Popen(cmd, **popen_kw)
    except Exception as exc:
        writer.write(f"[wda-supervisor] spawn failed: {exc}\n".encode("utf-8"))
        writer.close()
        _write_json_atomic(
            meta_path,
            {
                "state": "spawn_failed",
                "error": str(exc),
                "serial": serial,
                "port": port,
                "updated_at": time.time(),
            },
        )
        return 1

    stop_requested: list[str] = []

    def _sig_handler(signum: int, _frame: Any) -> None:
        stop_requested.append(f"signal_{signum}")

    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", signal.SIGTERM)):
        try:
            signal.signal(sig, _sig_handler)
        except Exception:
            pass

    def _pump() -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                writer.write(chunk)
        except Exception:
            pass

    pump_thread = threading.Thread(target=_pump, daemon=True)
    pump_thread.start()

    started_wall = time.time()
    started_mono = time.monotonic()
    last_active_mono = started_mono
    last_hb_mtime = (
        heartbeat_path.stat().st_mtime if heartbeat_path.exists() else started_wall
    )

    _write_json_atomic(
        meta_path,
        {
            "state": "running",
            "supervisor_pid": os.getpid(),
            "xcodebuild_pid": proc.pid,
            "pgid": proc.pid,
            "serial": serial,
            "port": port,
            "log_path": str(log_path),
            "heartbeat_path": str(heartbeat_path),
            "derived_data_dir": derived_data_dir,
            "idle_ttl_s": idle_ttl_s,
            "max_age_s": max_age_s,
            "log_max_bytes": log_max_bytes,
            "started_at": started_wall,
            "last_active_at": started_wall,
        },
    )

    reap_reason: Optional[str] = None
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                reap_reason = "exited"
                break

            if stop_requested:
                reap_reason = "stopped_by_signal"
                break

            now_mono = time.monotonic()
            # Check heartbeat file mtime updates from wda_bridge
            try:
                if heartbeat_path.exists():
                    hb_m = heartbeat_path.stat().st_mtime
                    if hb_m > last_hb_mtime:
                        last_hb_mtime = hb_m
                        last_active_mono = now_mono
            except Exception:
                pass

            # Respect active DeviceLease lock: never reap WDA while device is leased!
            if _is_lease_active(lease_meta_path):
                last_active_mono = now_mono

            if idle_ttl_s > 0 and (now_mono - last_active_mono) >= idle_ttl_s:
                reap_reason = "reaped_idle"
                break

            if max_age_s > 0 and (now_mono - started_mono) >= max_age_s:
                reap_reason = "reaped_max_age"
                break

            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    pass

        if reap_reason in ("reaped_idle", "reaped_max_age", "stopped_by_signal") and serial:
            try:
                subprocess.run(
                    [*simctl_cmd_prefix, "terminate", serial, runner_bundle_id],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except Exception:
                pass

        if derived_data_dir and reap_reason in ("reaped_idle", "reaped_max_age", "stopped_by_signal"):
            test_logs_dir = pathlib.Path(derived_data_dir) / "Logs" / "Test"
            if test_logs_dir.is_dir():
                shutil.rmtree(test_logs_dir, ignore_errors=True)

        pump_thread.join(timeout=1.5)
        writer.close()

        _write_json_atomic(
            meta_path,
            {
                "state": reap_reason or "stopped",
                "supervisor_pid": os.getpid(),
                "xcodebuild_pid": proc.pid,
                "returncode": proc.returncode,
                "serial": serial,
                "port": port,
                "log_path": str(log_path),
                "truncated_count": writer.truncated_count,
                "derived_data_dir": derived_data_dir,
                "started_at": started_wall,
                "stopped_at": time.time(),
            },
        )
        try:
            cfg_path.unlink(missing_ok=True)
        except Exception:
            pass

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="phone_pilot standalone process guard")
    parser.add_argument("--config-file", required=True, help="JSON config file path")
    args = parser.parse_args(argv)
    cfg_path = pathlib.Path(args.config_file)
    if not cfg_path.is_file():
        return 1
    try:
        mode = json.loads(cfg_path.read_text(encoding="utf-8")).get("mode", "recorder-guard")
    except Exception:
        return 1
    if mode == "wda-supervisor":
        return _run_wda_supervisor(cfg_path)
    return _run_recorder_guard(cfg_path)


if __name__ == "__main__":
    raise SystemExit(main())
