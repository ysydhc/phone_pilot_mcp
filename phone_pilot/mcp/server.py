#!/usr/bin/env python3
"""
Unified MCP Server for Multi-Platform Mobile Automation.
统一 MCP 服务器 - 多平台移动自动化。

This module creates the FastMCP instance and registers all phone_* tools
by importing the tool sub-modules. Each sub-module registers its tools
via ``@mcp.tool()`` decorators on import.

Tool Categories:
- Page State: phone_get_page_state (LLM-optimized, recommended first call)
- Device: phone_list_devices, phone_screenshot, etc.
- Input: phone_tap, phone_swipe, phone_input_text, etc.
- UI: phone_find_element, phone_get_current_activity, etc.
- Image: phone_find_image
- OCR: phone_ocr_find
- App: phone_launch_app, phone_force_stop, etc.
- Verification: phone_verify, phone_checkpoint_save/diff, phone_run_script

Response contract (响应约定):
- 所有 phone_* 工具返回 dict。成功时必含 "ok": True；失败时必含 "ok": False 与 "error": str。
- All phone_* tools return a dict. Success: "ok": True; Failure: "ok": False and "error": str.
"""

from __future__ import annotations

import pathlib
import sys

from contextlib import asynccontextmanager


def _import_fastmcp():
    """
    Import FastMCP from the external `mcp` package.
    Supports both MCP 1.x (FastMCP) and MCP 2.x (MCPServer).

    Note: This project has a local package `phone_pilot.mcp`, which can shadow
    the external `mcp` package on sys.path. We guard against that here.
    """
    def _lookup_cls():
        try:
            from mcp.server import FastMCP  # type: ignore
            return FastMCP
        except ImportError:
            pass
        try:
            from mcp.server.mcpserver import MCPServer  # type: ignore
            return MCPServer
        except ImportError:
            pass
        try:
            from mcp.server.fastmcp import FastMCP  # type: ignore
            return FastMCP
        except ImportError:
            pass
        return None

    try:
        import mcp.server as _mcp_server  # type: ignore

        mod_path = getattr(_mcp_server, "__file__", "") or ""
        # If it resolves to our local package, fall back to site-packages search.
        if "phone_pilot/mcp" not in mod_path.replace("\\", "/"):
            cls = _lookup_cls()
            if cls is not None:
                return cls
    except Exception:
        pass

    # Fallback: temporarily remove project paths to avoid shadowing.
    project_root = pathlib.Path(__file__).resolve().parents[1]
    original_sys_path = list(sys.path)
    try:
        cleaned = []
        for p in sys.path:
            try:
                rp = pathlib.Path(p).resolve()
            except Exception:
                cleaned.append(p)
                continue
            if rp == project_root or project_root in rp.parents:
                continue
            cleaned.append(p)
        sys.path = cleaned

        mod = sys.modules.get("mcp")
        if mod and "phone_pilot/mcp" in (getattr(mod, "__file__", "") or "").replace(
            "\\", "/"
        ):
            del sys.modules["mcp"]

        cls = _lookup_cls()
        if cls is not None:
            return cls

        raise ImportError("Could not import FastMCP or MCPServer from mcp package")
    finally:
        sys.path = original_sys_path


FastMCP = _import_fastmcp()

# ---------------------------------------------------------------------------
# MCP server instance — shared by all tool sub-modules
# ---------------------------------------------------------------------------

mcp = FastMCP("phone_pilot")

# ---------------------------------------------------------------------------
# Install the recording hook BEFORE tool modules are imported, so every
# @mcp.tool() registration is wrapped to report calls to the recorder.
# ---------------------------------------------------------------------------

from phone_pilot.mcp._recorder import install_recording_hook  # noqa: E402
from phone_pilot.mcp._cache_hook import install_cache_invalidation_hook  # noqa: E402
from phone_pilot.mcp._telemetry_hook import install_telemetry_hook  # noqa: E402
from phone_pilot.mcp._safety_hook import (  # noqa: E402
    install_safety_gate_hook,
    register_safety_policy_tools,
)

# Outermost -> innermost at runtime: telemetry -> safety_gate -> recording -> cache_invalidation
install_telemetry_hook(mcp)
install_safety_gate_hook(mcp)
install_recording_hook(mcp)
install_cache_invalidation_hook(mcp)

# ---------------------------------------------------------------------------
# Re-export helpers for backward compatibility (used by __init__.py)
# ---------------------------------------------------------------------------

from phone_pilot.mcp._helpers import get_driver, get_skills  # noqa: E402, F401

# Re-export state for backward compatibility (tests access these on server module)
from phone_pilot.mcp._state import (  # noqa: E402, F401
    _state_lock,
    _recording_state,
    _recording_driver_cache,
    _recording_status,
    _logcat_state,
    _logcat_driver_cache,
)

# ---------------------------------------------------------------------------
# Import tool sub-modules — each registers its @mcp.tool() on import.
# Star imports re-export tool functions for backward compatibility
# (tests and external code may import them from phone_pilot.mcp.server).
# ---------------------------------------------------------------------------

from phone_pilot.mcp._device_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._recording_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._nav_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._input_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._ui_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._image_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._app_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._resource_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._verify_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._logcat_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._script_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._system_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._page_state_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._script_record_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._discovery_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._mock_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._evolution_tools import *  # noqa: E402, F401, F403
from phone_pilot.mcp._decide_tools import *  # noqa: E402, F401, F403

register_safety_policy_tools(mcp)

# ---------------------------------------------------------------------------
# Layered tool loading — hide extended tools to reduce agent context overhead.
# Set PHONE_PILOT_LOAD_ALL_TOOLS=1 to disable and register all tools.
# ---------------------------------------------------------------------------

from phone_pilot.mcp._tool_registry import setup_layered_tools  # noqa: E402

setup_layered_tools(mcp)

# ---------------------------------------------------------------------------
# Server Lifecycle, Stdio Isolation, Teardown & Idle Memory Governance
# ---------------------------------------------------------------------------

_stdio_wire_stdin_fd: int | None = None
_stdio_eof_monotonic: float | None = None
_teardown_lock = _state_lock.__class__()


class _SkipEmptyLinesAsyncFile:
    """AsyncFile proxy that skips empty/whitespace-only JSON-RPC lines and records EOF."""

    def __init__(self, inner):
        self._inner = inner
        self._aiter = None

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def __aiter__(self):
        self._aiter = self._inner.__aiter__()
        return self

    async def __anext__(self) -> str:
        global _stdio_eof_monotonic
        it = self._aiter if self._aiter is not None else self._inner.__aiter__()
        try:
            while True:
                line = await it.__anext__()
                if line and line.strip():
                    return line
        except StopAsyncIteration:
            if _stdio_eof_monotonic is None:
                import time

                _stdio_eof_monotonic = time.monotonic()
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()


def _has_active_background_tasks() -> bool:
    """Return True if MCP currently holds active recording, logcat, or mock server state."""
    from phone_pilot.mcp._state import get_mock_handle

    with _state_lock:
        if _recording_state or _logcat_state:
            return True
    if get_mock_handle():
        return True
    return False


def _teardown_all_mcp_resources() -> dict:
    """Idempotently stop all background recordings, logcat captures, mock servers, and WDA."""
    from phone_pilot.mcp._state import clear_mock_handle, get_mock_handle

    stopped_recordings = 0
    stopped_logcats = 0
    stopped_mock = False

    with _teardown_lock:
        with _state_lock:
            rec_items = list(_recording_state.items())
            drv_items = dict(_recording_driver_cache)
            _recording_state.clear()
            _recording_driver_cache.clear()
            _recording_status.clear()
            logcat_items = list(_logcat_state.items())
            logcat_drv_items = dict(_logcat_driver_cache)
            _logcat_state.clear()
            _logcat_driver_cache.clear()

        for serial, state in rec_items:
            drv = drv_items.get(serial)
            if drv is not None:
                try:
                    drv.screen.stop_screenrecord()
                    stopped_recordings += 1
                except Exception:
                    pass
                if not state.get("host_side") and state.get("remote_path"):
                    try:
                        drv.remove_remote_file(state["remote_path"])
                    except Exception:
                        pass
            beacon_raw = state.get("beacon_path")
            if beacon_raw:
                try:
                    pathlib.Path(beacon_raw).unlink(missing_ok=True)
                except Exception:
                    pass

        for serial, log_path in logcat_items:
            stopped_ok = False
            try:
                drv = logcat_drv_items.get(serial) or get_driver(serial, "auto")
                res_lc = drv.stop_log_capture(log_path)
                if isinstance(res_lc, dict) and (
                    res_lc.get("ok")
                    or (res_lc.get("terminal") is True and res_lc.get("stopped") is True)
                ):
                    stopped_ok = True
                    stopped_logcats += 1
            except Exception:
                pass
            if stopped_ok:
                try:
                    lp = pathlib.Path(log_path)
                    (lp.parent / f"{lp.name}.active.json").unlink(missing_ok=True)
                except Exception:
                    pass

        mock_h = get_mock_handle()
        if mock_h:
            clear_mock_handle()
            rev = mock_h.get("reverse")
            srv = mock_h.get("server")
            dport = mock_h.get("data_port")
            if rev is not None and dport:
                try:
                    rev.teardown(dport)
                except Exception:
                    pass
            if srv is not None:
                try:
                    srv.stop()
                    stopped_mock = True
                except Exception:
                    pass

        # Release WDA sessions only if wda_bridge was already imported (avoid cold import)
        wda_mod = sys.modules.get("phone_pilot.ios.wda_bridge")
        if wda_mod is not None and hasattr(wda_mod, "release_all"):
            try:
                wda_mod.release_all()
            except Exception:
                pass

    return {
        "ok": True,
        "stopped_recordings": stopped_recordings,
        "stopped_logcats": stopped_logcats,
        "stopped_mock": stopped_mock,
    }


def release_idle_mcp_memory() -> dict:
    """Clear ephemeral in-memory caches, run Python GC, and relieve macOS malloc zones."""
    import ctypes
    import gc
    import linecache

    evicted_script_modules = 0

    # 1. Clear short-TTL UI snapshot & device topology caches
    ui_cache_mod = sys.modules.get("phone_pilot.core.ui_snapshot_cache")
    if ui_cache_mod is not None and hasattr(ui_cache_mod, "invalidate"):
        try:
            ui_cache_mod.invalidate()
        except Exception:
            pass

    helpers_mod = sys.modules.get("phone_pilot.mcp._helpers")
    if helpers_mod is not None and hasattr(helpers_mod, "_scan_cache"):
        try:
            helpers_mod._scan_cache.clear()
        except Exception:
            pass

    # 2. Drop in-memory VisionAnchorCache entries without wiping persistent disk JSON
    vcache_mod = sys.modules.get("phone_pilot.extensions.vision.cache")
    if vcache_mod is not None:
        gcache = getattr(vcache_mod, "_GLOBAL_CACHE", None)
        if gcache is not None:
            try:
                with gcache._lock:
                    gcache._entries.clear()
                    gcache._loaded = False
            except Exception:
                pass

    # 3. Evict dynamically loaded user workflow script modules
    verify_mod = sys.modules.get("phone_pilot.mcp._verify_tools")
    loaded_dirs = set(getattr(verify_mod, "_loaded_script_dirs", ()) or ())
    if loaded_dirs:
        for mod_name, mod in list(sys.modules.items()):
            if (
                mod is None
                or mod_name == "phone_pilot"
                or mod_name.startswith("phone_pilot.")
            ):
                continue
            mod_file = getattr(mod, "__file__", None)
            if not mod_file:
                continue
            try:
                mp = pathlib.Path(mod_file).resolve()
            except OSError:
                continue
            if "site-packages" in str(mp) or "lib/python" in str(mp):
                continue
            if any(mp == d or d in mp.parents for d in loaded_dirs):
                sys.modules.pop(mod_name, None)
                evicted_script_modules += 1

    linecache.clearcache()
    gc_collected = gc.collect()

    malloc_relieved = False
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            relief_fn = getattr(libc, "malloc_zone_pressure_relief", None)
            if relief_fn is not None:
                relief_fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                relief_fn.restype = ctypes.c_size_t
                relief_fn(None, 0)
                malloc_relieved = True
        except Exception:
            pass

    return {
        "ok": True,
        "gc_collected": gc_collected,
        "evicted_script_modules": evicted_script_modules,
        "malloc_pressure_relieved": malloc_relieved,
    }


def _claim_posix_stdio_fallback() -> tuple[object | None, object | None, object]:
    """MCP 1.x fallback: duplicate wire fd 0/1 to CLOEXEC private fds and divert fd 0 -> /dev/null."""
    import os
    from contextlib import suppress
    from io import TextIOWrapper

    if sys.platform == "win32":
        return None, None, lambda: None

    import fcntl

    restorers = []
    in_wrapper = None
    out_wrapper = None

    try:
        if sys.stdin.buffer.fileno() == 0:
            priv_in = fcntl.fcntl(0, fcntl.F_DUPFD_CLOEXEC, 3)
            devnull_fd = os.open(os.devnull, os.O_RDONLY)
            try:
                os.dup2(devnull_fd, 0)
            finally:
                with suppress(OSError):
                    os.close(devnull_fd)

            def _restore_in():
                with suppress(OSError):
                    os.dup2(priv_in, 0)
                    os.close(priv_in)

            restorers.append(_restore_in)
            raw_in = os.fdopen(priv_in, "rb", closefd=False)
            in_wrapper = TextIOWrapper(raw_in, encoding="utf-8", errors="replace")
    except Exception:
        pass

    try:
        if sys.stdout.buffer.fileno() == 1:
            priv_out = fcntl.fcntl(1, fcntl.F_DUPFD_CLOEXEC, 3)
            divert_out = os.dup(2)
            try:
                os.dup2(divert_out, 1)
            finally:
                with suppress(OSError):
                    os.close(divert_out)

            def _restore_out():
                with suppress(OSError):
                    os.dup2(priv_out, 1)
                    os.close(priv_out)

            restorers.append(_restore_out)
            raw_out = os.fdopen(priv_out, "wb", closefd=False)
            out_wrapper = TextIOWrapper(raw_out, encoding="utf-8")
    except Exception:
        pass

    def _restore_all():
        for fn in reversed(restorers):
            fn()

    return in_wrapper, out_wrapper, _restore_all


def _patch_stdio_skip_empty_lines():
    """
    Patch MCP SDK stdio (both MCP 1.x and 2.x) to:
    1. Skip empty/whitespace-only lines before JSON-RPC parsing.
    2. Preserve FD isolation (private CLOEXEC wire fd + fd 0 -> /dev/null, fd 1 -> stderr)
       so child subprocesses never inherit MCP stdio pipes.
    3. Record the private wire stdin fd so the lifecycle watchdog can detect POLLHUP/EOF.
    """
    import mcp.server.stdio as stdio_mod

    if getattr(stdio_mod, "_phone_pilot_stdio_patched", False):
        return

    orig_stdio_server = stdio_mod.stdio_server

    @asynccontextmanager
    async def _stdio_server_patched(stdin=None, stdout=None):
        global _stdio_wire_stdin_fd, _stdio_eof_monotonic
        import anyio

        _stdio_eof_monotonic = None
        restore_stdin = None
        restore_fallback = None

        try:
            if stdin is None:
                if hasattr(stdio_mod, "_claim_fd"):
                    stdin_buffer, restore_stdin = stdio_mod._claim_fd(
                        0, sys.stdin, "rb", stdio_mod._open_stdin_diversion
                    )
                    try:
                        fd_num = stdin_buffer.fileno()
                        if isinstance(fd_num, int) and fd_num >= 0:
                            _stdio_wire_stdin_fd = fd_num
                    except Exception:
                        pass
                    text_cls = getattr(stdio_mod, "_UnownedTextWrapper", None)
                    if text_cls is not None:
                        text_in = text_cls(stdin_buffer, encoding="utf-8", errors="replace")
                    else:
                        from io import TextIOWrapper

                        text_in = TextIOWrapper(stdin_buffer, encoding="utf-8", errors="replace")
                    stdin = _SkipEmptyLinesAsyncFile(anyio.wrap_file(text_in))
                else:
                    in_wrap, out_wrap, restore_fallback = _claim_posix_stdio_fallback()
                    if in_wrap is not None:
                        try:
                            _stdio_wire_stdin_fd = in_wrap.fileno()
                        except Exception:
                            pass
                        stdin = _SkipEmptyLinesAsyncFile(anyio.wrap_file(in_wrap))
                    else:
                        from io import TextIOWrapper

                        stdin = _SkipEmptyLinesAsyncFile(
                            anyio.wrap_file(
                                TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
                            )
                        )
                    if stdout is None and out_wrap is not None:
                        stdout = anyio.wrap_file(out_wrap)
            else:
                stdin = _SkipEmptyLinesAsyncFile(stdin)

            async with orig_stdio_server(stdin=stdin, stdout=stdout) as streams:
                yield streams
        finally:
            _stdio_wire_stdin_fd = None
            if restore_stdin is not None:
                restore_stdin()
            if restore_fallback is not None:
                restore_fallback()

    stdio_mod.stdio_server = _stdio_server_patched
    stdio_mod._phone_pilot_stdio_patched = True

    # Also update module-level by-value imports in MCP 2.x / 1.x server modules
    for srv_mod_name in (
        "mcp.server.mcpserver.server",
        "mcp.server.fastmcp.server",
    ):
        srv_mod = sys.modules.get(srv_mod_name)
        if srv_mod is not None and hasattr(srv_mod, "stdio_server"):
            srv_mod.stdio_server = _stdio_server_patched


def _start_stdio_lifecycle_watchdog(stop_event) -> None:
    """Start daemon watchdog thread for parent death, wedged stdin EOF, and idle GC."""
    import os
    import select
    import threading
    import time

    from phone_pilot.core.runtime_config import (
        get_mcp_eof_grace_s,
        get_mcp_idle_gc_s,
        get_mcp_max_idle_s,
    )
    from phone_pilot.mcp._telemetry_hook import get_mcp_activity_snapshot

    initial_ppid = os.getppid()

    def _watchdog_loop() -> None:
        hup_first_seen: float | None = None
        last_idle_gc_at = time.monotonic()

        while not stop_event.wait(1.0):
            now = time.monotonic()

            # 1. Parent process died (reparented to launchd/init PID 1)
            if initial_ppid > 1 and os.getppid() != initial_ppid:
                try:
                    _teardown_all_mcp_resources()
                finally:
                    os._exit(0)

            grace_s = get_mcp_eof_grace_s()
            last_act, inflight = get_mcp_activity_snapshot()

            # 2. Stdin EOF observed by reader or kernel POLLHUP on wire fd
            eof_ts = _stdio_eof_monotonic
            if eof_ts is not None:
                elapsed_eof = now - eof_ts
                if (inflight == 0 and elapsed_eof >= grace_s) or elapsed_eof >= max(
                    grace_s * 2.0, 10.0
                ):
                    try:
                        _teardown_all_mcp_resources()
                    finally:
                        os._exit(0)

            wire_fd = _stdio_wire_stdin_fd
            if wire_fd is not None and hasattr(select, "poll"):
                try:
                    poller = select.poll()
                    poller.register(
                        wire_fd,
                        select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL,
                    )
                    events = poller.poll(0)
                    hup_drained = any(
                        (revents & (select.POLLHUP | select.POLLERR | select.POLLNVAL))
                        and not (revents & select.POLLIN)
                        for _, revents in events
                    )
                    if hup_drained:
                        if hup_first_seen is None:
                            hup_first_seen = now
                        elif (now - hup_first_seen) >= grace_s and inflight == 0:
                            try:
                                _teardown_all_mcp_resources()
                            finally:
                                os._exit(0)
                    else:
                        hup_first_seen = None
                except Exception:
                    pass

            # 3. Periodic idle memory release & optional max-idle auto-exit
            if inflight == 0 and not _has_active_background_tasks():
                idle_s = now - last_act
                idle_gc_s = get_mcp_idle_gc_s()
                if (
                    idle_gc_s > 0
                    and idle_s >= idle_gc_s
                    and (now - last_idle_gc_at) >= idle_gc_s
                ):
                    try:
                        release_idle_mcp_memory()
                    except Exception:
                        pass
                    last_idle_gc_at = now

                max_idle_s = get_mcp_max_idle_s()
                if max_idle_s > 0 and idle_s >= max_idle_s:
                    try:
                        _teardown_all_mcp_resources()
                    finally:
                        os._exit(0)

    t = threading.Thread(
        target=_watchdog_loop,
        name="pp-mcp-lifecycle-watchdog",
        daemon=True,
    )
    t.start()


def run_server(transport: str = "stdio"):
    """Run the MCP server."""
    import threading

    from phone_pilot.core.runtime_config import is_mcp_watchdog_enabled

    stop_event = threading.Event()
    if transport == "stdio":
        _patch_stdio_skip_empty_lines()
        if is_mcp_watchdog_enabled():
            _start_stdio_lifecycle_watchdog(stop_event)
    try:
        mcp.run(transport)
    finally:
        stop_event.set()
        _teardown_all_mcp_resources()


if __name__ == "__main__":
    run_server()
