"""Verification & Script Tools for phone_pilot MCP server.

This module registers MCP tools for executing workflow scripts, running batch
verification assertions, and managing screen state checkpoints.

Tools:
    phone_run_script        – Execute a Python workflow script via script_api + chain.
    phone_verify            – Run batch verification assertions on the current screen.
    phone_checkpoint_save   – Save the current screen state as a named checkpoint.
    phone_checkpoint_diff   – Compare the current screen against a saved checkpoint.
"""

from __future__ import annotations

import asyncio  # noqa: F401 – available for downstream use
import contextlib
import ctypes
import io
import json
import pathlib
import re  # noqa: F401 – available for downstream use
import sys
import threading
import weakref
from pathlib import Path  # noqa: F401 – available for downstream use
from typing import Any, Optional  # noqa: F401 – available for downstream use

from phone_pilot.mcp.server import mcp
from phone_pilot.mcp._helpers import (
    get_driver,
    _resolve_device_serial,
)


class _ThreadLocalStdoutProxy:
    """Thread-safe stdout proxy routing only the active worker thread's writes to its StringIO."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def _target(self) -> Any:
        buf = getattr(self._local, "buf", None)
        return buf if buf is not None else self._fallback

    def write(self, s: str) -> int:
        return self._target().write(s)

    def flush(self) -> None:
        self._target().flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)


class _ScriptTerminated(BaseException):
    """Uncatchable-by-Exception signal injected into timed-out/cancelled script threads."""


_stdout_proxy_lock = threading.Lock()
_stdout_proxy: Optional[_ThreadLocalStdoutProxy] = None
_script_locks_guard = threading.Lock()
_script_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_lingering_worker: Optional[threading.Thread] = None


def _get_script_exec_lock() -> asyncio.Lock:
    """Return per-event-loop asyncio.Lock serializing sys.path/sys.modules script execution."""
    loop = asyncio.get_running_loop()
    with _script_locks_guard:
        lock = _script_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _script_locks[loop] = lock
        return lock


@contextlib.contextmanager
def _capture_thread_stdout(buf: io.StringIO):
    """Capture `print()` output on the current thread without mutating global stdout for other threads."""
    global _stdout_proxy
    with _stdout_proxy_lock:
        if not isinstance(sys.stdout, _ThreadLocalStdoutProxy):
            _stdout_proxy = _ThreadLocalStdoutProxy(sys.stdout)
            sys.stdout = _stdout_proxy  # type: ignore[assignment]
        proxy = sys.stdout
    prev = getattr(proxy._local, "buf", None)
    proxy._local.buf = buf
    try:
        yield buf
    finally:
        proxy._local.buf = prev


def _interrupt_worker_thread(
    thread: threading.Thread, exc_type: type[BaseException] = _ScriptTerminated
) -> bool:
    """Best-effort async exception injection into a running CPython worker thread."""
    ident = thread.ident
    if ident is None or not thread.is_alive():
        return False
    try:
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(ident),
            ctypes.py_object(exc_type),
        )
        if res > 1:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), None)
            return False
        return res == 1
    except Exception:
        return False


# =============================================================================
# Verification & Pipeline Tools (验证管道工具)
# =============================================================================

# Track script directories loaded by phone_run_script so sibling helper modules
# (e.g. atomic_ops.py, utils.py, conftest.py) from a previous workspace/directory
# never pollute sys.modules or sys.path when switching projects.
_loaded_script_dirs: set[pathlib.Path] = set()


def _isolate_script_modules(script_path: pathlib.Path, repo_path: str = "") -> None:
    """Ensure local helper modules in ``script_path.parent`` are isolated across runs.

    When ``phone_run_script`` runs scripts across different repositories in the
    same long-lived MCP server process (for example ``project-ios/tests/e2e``
    followed by ``project-android/tests/e2e``), both directories may contain
    same-named helper modules such as ``atomic_ops.py`` with different exports.
    This helper:
    1. Discovers local ``.py`` modules and packages in ``script_dir``.
    2. Evicts any non-stdlib/non-phone_pilot module in ``sys.modules`` whose
       top-level name collides with a local module in ``script_dir`` or whose
       ``__file__`` resides inside a previously executed ``script_dir``.
    3. Removes previous ``script_dir`` entries from ``sys.path``, places the
       current ``script_dir`` at ``sys.path[0]``, and invalidates import caches.
    """
    import importlib
    import sys

    script_dir = script_path.parent.resolve()
    local_mod_names: set[str] = set()
    try:
        for p in script_dir.glob("*.py"):
            if p.is_file() and p.stem != "__init__":
                local_mod_names.add(p.stem)
        for p in script_dir.iterdir():
            if p.is_dir() and (p / "__init__.py").is_file():
                local_mod_names.add(p.name)
    except OSError:
        pass

    other_script_dirs = {d for d in _loaded_script_dirs if d != script_dir}

    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod_name == "phone_pilot" or mod_name.startswith("phone_pilot."):
            continue
        top_name = mod_name.split(".")[0]
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        try:
            mod_path = pathlib.Path(mod_file).resolve()
        except OSError:
            continue

        # Never evict stdlib / virtualenv / site-packages modules
        mod_path_str = str(mod_path)
        if "site-packages" in mod_path_str or "lib/python" in mod_path_str:
            continue

        should_evict = False
        # Case 1: Current script_dir has a same-named module/package (e.g. atomic_ops.py)
        if top_name in local_mod_names:
            should_evict = True
        # Case 2: Module was imported from a previous script_dir in another workspace
        elif any(
            mod_path == prev_dir or prev_dir in mod_path.parents
            for prev_dir in other_script_dirs
        ):
            should_evict = True

        if should_evict:
            sys.modules.pop(mod_name, None)

    # Clean up previous script_dirs from sys.path and bind sys.path[0] = str(script_dir)
    cleaned_sys_path: list[str] = []
    for entry in sys.path:
        if not entry:
            cleaned_sys_path.append(entry)
            continue
        try:
            resolved_entry = pathlib.Path(entry).resolve()
        except OSError:
            cleaned_sys_path.append(entry)
            continue
        if resolved_entry == script_dir or resolved_entry in other_script_dirs:
            continue
        cleaned_sys_path.append(entry)

    sys.path[:] = [str(script_dir), *cleaned_sys_path]
    _loaded_script_dirs.add(script_dir)
    importlib.invalidate_caches()


def _cleanup_script_context(ctx: Any, error_msg: str | None = None) -> None:
    """Best-effort teardown of any resources started on ``ctx`` during ``phone_run_script``."""
    if ctx is None:
        return
    if hasattr(ctx, "_teardown_depth"):
        ctx._teardown_depth += 1
    try:
        if getattr(ctx, "_mock_server", None) is not None:
            try:
                from phone_pilot.script_api.mock import mock_server_stop

                mock_server_stop(ctx)
            except Exception:
                pass
        if getattr(ctx, "_recording", False):
            try:
                ctx.stop_record()
            except Exception:
                drv = getattr(ctx, "_driver", None)
                scr = getattr(drv, "screen", None) if drv is not None else None
                guard = getattr(scr, "_record_guard", None) if scr is not None else None
                if guard is not None:
                    try:
                        guard.close()
                    except Exception:
                        pass
                ctx._recording = False
        logcat_procs = getattr(ctx, "_logcat_processes", None)
        if isinstance(logcat_procs, dict):
            for name in list(logcat_procs.keys()):
                try:
                    ctx.stop_logcat(name)
                except Exception:
                    pass
        session = getattr(ctx, "_session", None)
        if session is not None:
            try:
                if not (session.run_dir / "run_meta.json").exists():
                    steps_total = int(getattr(ctx, "_step_counter", 0) or 0)
                    session.finalize(
                        exit_code=0 if error_msg is None else 1,
                        steps_total=steps_total,
                        steps_passed=steps_total if error_msg is None else max(0, steps_total - 1),
                        steps_failed=0 if error_msg is None else 1,
                        error_message=error_msg or "",
                    )
                else:
                    session.close()
            except Exception:
                try:
                    session.close()
                except Exception:
                    pass
    finally:
        if hasattr(ctx, "_teardown_depth"):
            ctx._teardown_depth = max(0, ctx._teardown_depth - 1)


@mcp.tool()
async def phone_run_script(
    path: str,
    device_serial: str = "",
    platform: str = "auto",
    timeout_s: float = 120.0,
    repo_path: str = "",
    change_description: str = "",
    install_apk: str = "",
) -> dict:
    """
    Execute a Python workflow script that uses script_api + chain.
    执行一个 Python 工作流脚本（使用 script_api + chain），返回结构化结果。

    The script must define a `main(ctx: ScriptContext) -> dict | None` function.
    脚本需定义 `main(ctx: ScriptContext) -> dict | None` 函数。
    每次执行前会自动将脚本所在目录置于 `sys.path[0]` 并清理跨目录同名本地辅助模块
    （如 `atomic_ops.py`、`utils.py`）的 `sys.modules` 缓存，防止跨仓库串扰。

    .. note::
        phone_pilot is an automation test tool, NOT a build tool.
        It does NOT automatically compile APKs — use ``install_apk`` to install
        a pre-built APK, or build externally before running the script.
        phone_pilot 是自动化测试工具，不是构建工具。
        不会自动编译 APK。使用 ``install_apk`` 安装预构建的 APK，
        或在外部构建后再执行脚本。

    Args:
        path: Python script file path. 脚本文件路径。
        device_serial: Device serial (empty = auto-detect). 设备序列号。
        platform: Platform ("android"|"harmony"|"auto"). 平台。
        timeout_s: Execution timeout in seconds. 执行超时秒数。
        repo_path: Git repo path for git diff tracking. 被测项目 git 仓库路径（仅记录 diff，不触发构建）。
        change_description: Optional change description from agent. Agent 变更说明。
        install_apk: Optional APK path to install before running the script.
            运行脚本前先安装此 APK。空则跳过。

    Returns:
        {ok, result, stdout, elapsed_ms, git_diff?, apk_installed?, error?}
    """
    import importlib.util
    import os
    import time as _time
    from phone_pilot.script_api import ScriptContext

    raw_p = pathlib.Path(path).expanduser()
    if not raw_p.is_absolute() and repo_path:
        candidate = (pathlib.Path(repo_path).expanduser() / raw_p).resolve()
        script_path = candidate if candidate.exists() else raw_p.resolve()
    else:
        script_path = raw_p.resolve()
    if not script_path.exists():
        return {"ok": False, "error": f"script not found: {path}"}

    # Resolve device (offload to thread so adb/simctl never blocks event loop)
    resolved = await asyncio.to_thread(
        _resolve_device_serial, device_serial or None, platform
    )
    serial, plat, err = resolved
    if err:
        return {"ok": False, "error": err}

    # Install APK if requested
    apk_installed: dict | None = None
    if install_apk:
        from phone_pilot.mcp._script_tools import _phone_install_app_sync

        install_result = await asyncio.to_thread(
            _phone_install_app_sync, serial, plat, install_apk
        )
        if not install_result.get("ok"):
            return {
                "ok": False,
                "error": f"install_apk failed: {install_result.get('error', 'unknown')}",
                "install_result": install_result,
            }
        apk_installed = {"ok": True, "apk_path": str(install_apk)}

    base_out_dir = "./.recordings"
    try:
        if os.getcwd() == "/":
            anchor = pathlib.Path(repo_path).expanduser().resolve() if repo_path else script_path.parent
            base_out_dir = str(anchor / ".recordings")
    except Exception:
        pass

    ctx = ScriptContext(
        device_serial=serial or "",
        platform=plat or "auto",
        out_dir=base_out_dir,
        recordings_dir=base_out_dir if base_out_dir != "./.recordings" else None,
        script_path=str(script_path),
    )

    # Serialize script module isolation + execution so concurrent phone_run_script calls
    # never clobber process-wide sys.path[0] / sibling helper modules in sys.modules.
    stdout_buf = io.StringIO()
    result = None
    error_msg: str | None = None
    timed_out = False
    missing_main = False

    async with _get_script_exec_lock():
        global _lingering_worker
        if _lingering_worker is not None and _lingering_worker.is_alive():
            _interrupt_worker_thread(_lingering_worker, _ScriptTerminated)
            wait_cap = max(0.5, min(float(timeout_s or 5.0), 5.0))
            await asyncio.to_thread(_lingering_worker.join, wait_cap)
            if _lingering_worker.is_alive():
                return {
                    "ok": False,
                    "error": "previous_script_still_terminating: previous timed-out script is still blocked in an uninterruptible call",
                }
        _lingering_worker = None

        _isolate_script_modules(script_path, repo_path=repo_path)

        spec = importlib.util.spec_from_file_location("_workflow_script", str(script_path))
        if spec is None or spec.loader is None:
            return {"ok": False, "error": f"cannot load script: {path}"}

        module = importlib.util.module_from_spec(spec)

        def _exec_sync():
            nonlocal result, error_msg, missing_main
            try:
                with _capture_thread_stdout(stdout_buf):
                    assert spec is not None and spec.loader is not None
                    spec.loader.exec_module(module)

                    main_fn = getattr(module, "main", None)
                    if main_fn is None:
                        missing_main = True
                        return

                    result = main_fn(ctx)
            except BaseException as exc:
                if not timed_out:
                    error_msg = f"{type(exc).__name__}: {exc}"
            finally:
                _cleanup_script_context(ctx, error_msg=error_msg)

        loop = asyncio.get_running_loop()
        done_fut: asyncio.Future[None] = loop.create_future()

        def _daemon_runner() -> None:
            try:
                _exec_sync()
            finally:
                try:
                    loop.call_soon_threadsafe(
                        lambda: None if done_fut.done() else done_fut.set_result(None)
                    )
                except RuntimeError:
                    pass

        worker_thread = threading.Thread(
            target=_daemon_runner,
            name=f"pp-run-script-{script_path.stem}",
            daemon=True,
        )
        t0 = _time.monotonic()
        worker_thread.start()
        try:
            if timeout_s is not None and float(timeout_s) > 0:
                await asyncio.wait_for(done_fut, timeout=float(timeout_s))
            else:
                await done_fut
        except asyncio.TimeoutError:
            timed_out = True
            error_msg = f"script_timeout: exceeded {timeout_s}s"
            ctx.cancel(error_msg)
            _interrupt_worker_thread(worker_thread, _ScriptTerminated)
            try:
                await asyncio.to_thread(worker_thread.join, 0.5)
            except Exception:
                pass
            if worker_thread.is_alive():
                _lingering_worker = worker_thread
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(_cleanup_script_context, ctx, error_msg),
                    timeout=5.0,
                )
            except Exception:
                pass
        except asyncio.CancelledError:
            timed_out = True
            ctx.cancel("script_cancelled")
            _interrupt_worker_thread(worker_thread, _ScriptTerminated)
            try:
                await asyncio.shield(asyncio.to_thread(worker_thread.join, 0.5))
            except Exception:
                pass
            if worker_thread.is_alive():
                _lingering_worker = worker_thread
            try:
                await asyncio.shield(
                    asyncio.wait_for(
                        asyncio.to_thread(_cleanup_script_context, ctx, "script_cancelled"),
                        timeout=5.0,
                    )
                )
            except Exception:
                pass
            raise
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            try:
                await asyncio.to_thread(_cleanup_script_context, ctx, error_msg)
            except Exception:
                pass
        elapsed_ms = (_time.monotonic() - t0) * 1000

    if missing_main:
        return {"ok": False, "error": "script has no main(ctx) function"}

    # Git diff tracking (renamed from code_changes for clarity)
    git_diff = None
    if repo_path:
        from phone_pilot.core.code_changes import capture_code_changes

        git_diff = await asyncio.to_thread(
            capture_code_changes,
            repo_path=repo_path,
            description=change_description,
        )

    response: dict = {
        "ok": error_msg is None,
        "result": result,
        "stdout": stdout_buf.getvalue(),
        "elapsed_ms": round(elapsed_ms, 1),
    }
    if timed_out:
        response["timed_out"] = True
    if error_msg:
        response["error"] = error_msg
    if git_diff:
        response["git_diff"] = git_diff
        # Backward-compat alias
        response["code_changes"] = git_diff
    if apk_installed:
        response["apk_installed"] = apk_installed

    return response


@mcp.tool()
async def phone_verify(
    device_serial: str,
    assertions: str,
    platform: str = "auto",
    evidence_dir: str = "",
    repo_path: str = "",
    change_description: str = "",
) -> dict:
    """在当前屏幕上批量执行多维度验证断言。
    Run batch verification assertions on the current screen.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        assertions: 断言列表的 JSON 字符串 / JSON array of assertions
        platform: "android" | "harmony" | "auto" / Platform type
        evidence_dir: 证据保存目录，默认 recordings / Evidence output dir
        repo_path: Git 仓库路径，用于 code_changes 追踪 / Git repo for change tracking
        change_description: Agent 变更说明 / Change description

    Returns / 返回值:
        dict: {"ok", "passed", "failed", "total", "results": [...], "evidence_dir", "code_changes"?}

    Notes / 特殊逻辑:
        - 断言类型: element_exists, element_not_exists, text_equals, text_contains,
          screen_contains_text, screenshot_match; activity_equals, app_foreground;
          logcat_contains, logcat_not_contains; memory_snapshot, memory_no_growth; elapsed_under
        - 文本参数支持 re: 前缀表示正则
    """
    # Parse assertions from JSON string
    try:
        assertion_list = json.loads(assertions)
        if not isinstance(assertion_list, list):
            return {"ok": False, "error": "assertions must be a JSON array"}
    except (json.JSONDecodeError, TypeError) as e:
        return {"ok": False, "error": f"invalid assertions JSON: {e}"}

    resolved = _resolve_device_serial(device_serial or None, platform)
    serial, plat, err = resolved
    if err:
        return {"ok": False, "error": err}

    driver = get_driver(serial, plat or "android")

    from phone_pilot.core.verify import run_assertions

    result = run_assertions(
        driver,
        assertion_list,
        evidence_dir=evidence_dir or None,
    )

    # Code changes tracking
    if repo_path:
        from phone_pilot.core.code_changes import capture_code_changes

        ev_dir = result.get("evidence_dir", "")
        diff_save = str(pathlib.Path(ev_dir) / "code_changes.diff") if ev_dir else None
        result["code_changes"] = capture_code_changes(
            repo_path=repo_path,
            description=change_description,
            save_diff_to=diff_save,
        )

    return result


@mcp.tool()
async def phone_checkpoint_save(
    device_serial: str,
    name: str,
    platform: str = "auto",
) -> dict:
    """保存当前屏幕完整状态作为命名检查点。
    Save current screen state as a named checkpoint.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        name: 检查点名称，用于后续 diff / Checkpoint name for later diff
        platform: "android" | "harmony" | "auto" / Platform type

    Returns / 返回值:
        dict: {"ok": True, "name", "path", "screenshot_path", "ui_texts": [], "activity"}
        或 {"ok": False, "error": str}

    Notes / 特殊逻辑:
        - 保存内容：截图、UI 可见文本、当前 Activity、元信息
        - 存储到 .recordings/checkpoints/ 目录
    """
    resolved = _resolve_device_serial(device_serial or None, platform)
    serial, plat, err = resolved
    if err:
        return {"ok": False, "error": err}

    driver = get_driver(serial, plat or "android")

    from phone_pilot.core.checkpoint import save_checkpoint

    return save_checkpoint(driver, name)


@mcp.tool()
async def phone_checkpoint_diff(
    device_serial: str,
    name: str,
    platform: str = "auto",
) -> dict:
    """对比当前屏幕与已保存检查点的差异。
    Compare current screen with a previously saved checkpoint.

    Parameters / 参数:
        device_serial: 设备序列号 / Device serial
        name: 要对比的检查点名称 / Checkpoint name to compare against
        platform: "android" | "harmony" | "auto" / Platform type

    Returns / 返回值:
        dict: {"ok": True, "similarity", "text_added": [], "text_removed": [],
               "activity_changed", "diff_screenshot_path"}
        或 {"ok": False, "error": str}

    Notes / 特殊逻辑:
        - 检查点由 phone_checkpoint_save 保存，位于 .recordings/checkpoints/
    """
    resolved = _resolve_device_serial(device_serial or None, platform)
    serial, plat, err = resolved
    if err:
        return {"ok": False, "error": err}

    driver = get_driver(serial, plat or "android")

    from phone_pilot.core.checkpoint import diff_checkpoint

    return diff_checkpoint(driver, name)


@mcp.tool()
async def phone_collect_diff_coverage(
    repo_path: str = ".",
    platform: str = "android",
    base_ref: str = "HEAD",
    host: str = "127.0.0.1",
    port: int = 18999,
    class_dirs: Optional[list[str]] = None,
    source_dirs: Optional[list[str]] = None,
    binary_path: str = "",
    extra_binaries: Optional[list[str]] = None,
    jacococli_jar: str = "",
    merge_lcov: str = "",
    merge_jacoco_xml: str = "",
    jacoco_xml: str = "",
    lcov_file: str = "",
    out_html: str = "",
    out_json: str = "",
    run_dir: str = "",
) -> dict:
    """采集真机增量代码覆盖率并计算双口径 Diff Coverage %（支持合并单测 LCOV 与输出未覆盖区间）。
    Collect real-device diff code coverage from `/pp/v1/coverage/dump` or offline reports.
    """
    from phone_pilot.core.diff_coverage import collect_diff_coverage

    try:
        return collect_diff_coverage(
            repo_path=repo_path,
            platform=platform,
            base_ref=base_ref,
            host=host,
            port=port,
            class_dirs=class_dirs or None,
            source_dirs=source_dirs or None,
            binary_path=binary_path or None,
            extra_binaries=extra_binaries or None,
            jacococli_jar=jacococli_jar or None,
            jacoco_xml=jacoco_xml or None,
            lcov_file=lcov_file or None,
            merge_lcov=merge_lcov or None,
            merge_jacoco_xml=merge_jacoco_xml or None,
            out_html=out_html or None,
            out_json=out_json or None,
            run_dir=run_dir or None,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
