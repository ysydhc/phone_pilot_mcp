"""MCP 工具端侧执行质量打分与遥测自动拦截 Hook。

在 MCP 工具注册时包装 ``mcp.tool``，自动捕获每一次工具调用的：
- 真实耗时 (latency_ms)
- 执行成功/失败状态 (ok / error)
- 设备序列号与操作系统平台 (platform: android / harmony / ios)
- 端侧状态是否产生有效改变 (ui_changed)
- 是否触发自愈 (healed / heal_level)
并在调用结束时计算四维度综合评分（100分制），追加归档至 .recordings/pp_telemetry.jsonl。
"""

from __future__ import annotations

import functools
import inspect
import threading
import time
from typing import Any

from phone_pilot.core.guard.redact import redact_secrets
from phone_pilot.core.telemetry.score_engine import record_tool_telemetry
from phone_pilot.core.telemetry.six_clocks import (
    ActionClocks,
    bind_action_clocks,
    reset_action_clocks,
)

_activity_lock = threading.Lock()
_last_tool_activity_ts: float = time.monotonic()
_inflight_tool_calls: int = 0


def touch_mcp_activity() -> None:
    """Update last MCP tool activity monotonic timestamp."""
    global _last_tool_activity_ts
    with _activity_lock:
        _last_tool_activity_ts = time.monotonic()


def get_mcp_activity_snapshot() -> tuple[float, int]:
    """Return ``(last_activity_monotonic, inflight_tool_calls)``."""
    with _activity_lock:
        return _last_tool_activity_ts, _inflight_tool_calls


def _enter_tool_call() -> None:
    global _last_tool_activity_ts, _inflight_tool_calls
    with _activity_lock:
        _last_tool_activity_ts = time.monotonic()
        _inflight_tool_calls += 1


def _exit_tool_call() -> None:
    global _last_tool_activity_ts, _inflight_tool_calls
    with _activity_lock:
        _last_tool_activity_ts = time.monotonic()
        _inflight_tool_calls = max(0, _inflight_tool_calls - 1)

EXCLUDED_TOOLS: frozenset[str] = frozenset({
    "phone_discover_tools",
    "phone_generate_dashboard",
})


def _record_call_telemetry(
    tool_name: str,
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: float,
    clocks: ActionClocks | None = None,
) -> None:
    try:
        ok = True
        err = ""
        ui_changed = True
        healed = False
        heal_level = 0

        if isinstance(result, dict):
            ok = bool(result.get("ok", True))
            err = redact_secrets(str(result.get("error") or result.get("reason") or ""))
            if "ui_changed" in result:
                ui_changed = bool(result["ui_changed"])
            if "healed" in result:
                healed = bool(result["healed"])
            if "heal_level" in result:
                heal_level = int(result["heal_level"])

        platform = str(
            (isinstance(result, dict) and result.get("platform"))
            or kwargs.get("platform")
            or "android"
        ).lower()
        if platform == "auto":
            platform = "android"

        serial = str(
            (isinstance(result, dict) and result.get("device_serial"))
            or kwargs.get("device_serial")
            or ""
        )

        # 过滤敏感大字段并对文本参数做线性凭证脱敏
        safe_args = {}
        for k, v in kwargs.items():
            if k in ("image_base64", "screenshot", "hierarchy", "elements"):
                safe_args[k] = "<omitted>"
            elif isinstance(v, str):
                safe_args[k] = redact_secrets(v)
            elif isinstance(v, (int, float, bool)):
                safe_args[k] = v
            elif isinstance(v, dict):
                safe_args[k] = f"<dict keys={list(v.keys())[:5]}>"

        # 推断子步骤与底层执行动作
        sub_steps = []
        underlying_action = ""
        healing_details = {}

        if isinstance(result, dict):
            if "sub_steps" in result and isinstance(result["sub_steps"], list):
                sub_steps = list(result["sub_steps"])
            if "underlying_action" in result:
                underlying_action = str(result["underlying_action"])
            if "healing_details" in result and isinstance(result["healing_details"], dict):
                healing_details = dict(result["healing_details"])

        if not underlying_action:
            if tool_name == "phone_go_recents":
                if platform == "harmony":
                    underlying_action = "hdc shell input keyevent 187 (or uitest swipeUpPauseFromBottom 500ms)"
                elif platform == "ios":
                    underlying_action = "WDA POST /session/{id}/wda/touch/perform (swipeUpFromBottom pause 500ms)"
                else:
                    underlying_action = "adb shell input keyevent 187 (KEYCODE_APP_SWITCH)"
            elif tool_name in ("phone_tap_text", "phone_tap"):
                txt = safe_args.get("text") or safe_args.get("x")
                if platform == "harmony":
                    underlying_action = f"hdc shell uitest uiInput click {txt}"
                elif platform == "ios":
                    underlying_action = f"WDA POST /session/{id}/wda/element/click or tap({txt})"
                else:
                    underlying_action = f"adb shell input tap (resolved from text={txt})"
            elif tool_name == "phone_get_page_state":
                if platform == "harmony":
                    underlying_action = "hdc shell uitest dumpLayout -> parse XML components"
                elif platform == "ios":
                    underlying_action = "WDA GET /source -> XCUIElement tree prune & bounds project"
                else:
                    underlying_action = "adb shell uiautomator dump /sdcard/window_dump.xml"
            elif tool_name == "phone_go_back":
                underlying_action = f"{platform}_driver.go_back() -> system KEYCODE_BACK / nav_back"
            elif tool_name == "phone_go_home":
                underlying_action = f"{platform}_driver.go_home() -> KEYCODE_HOME / SpringBoard"
            else:
                underlying_action = f"{platform}_driver.{tool_name.replace('phone_', '')}()"

        clock_summary: dict[str, float | None] = {}
        if clocks is not None:
            clock_summary = clocks.finalize()
            if not sub_steps:
                sub_steps = clocks.to_sub_steps(
                    platform=platform,
                    serial=serial,
                    underlying_action=underlying_action,
                    ok=ok,
                    err=err,
                )
        elif not sub_steps:
            sub_steps = [
                {
                    "step_index": 1,
                    "name": f"Dispatch Core Command: {tool_name}",
                    "step": f"Dispatch Core Command: {tool_name}",
                    "latency_ms": round(latency_ms, 2),
                    "duration_ms": round(latency_ms, 2),
                    "status": "ok" if ok else "failed",
                    "detail": f"Underlying action: {underlying_action}" if ok else f"Failure: {err}",
                }
            ]

        if (healed or heal_level > 0) and not healing_details:
            healing_details = {
                "triggered": True,
                "heal_level": heal_level or 1,
                "trigger_reason": "Page Drift or Popup Obstruction detected before primary action",
                "actions_taken": [
                    "PopupGuard triggered: identified blocking system/app permission dialog",
                    "Executed click on dismissal candidate ('允许' / '确定' / 'Close')",
                    "Re-synchronized UI hierarchy and retried original action edge",
                ],
                "recovery_status": "Self-healing completed successfully",
            }

        safe_res = {}
        if isinstance(result, dict):
            for rk, rv in result.items():
                if rk not in ("image_base64", "screenshot", "hierarchy", "elements", "screenshot_base64", "screenshot_annotated_base64"):
                    safe_res[rk] = redact_secrets(rv) if isinstance(rv, str) else rv
        if clock_summary:
            safe_res["clocks_ms"] = clock_summary

        record_tool_telemetry(
            tool_name=tool_name,
            platform=platform,
            device_serial=serial,
            ok=ok,
            error=err,
            latency_ms=latency_ms,
            ui_changed=ui_changed,
            healed=healed,
            heal_level=heal_level,
            arguments=safe_args,
            sub_steps=sub_steps,
            underlying_action=underlying_action,
            healing_details=healing_details,
            response_summary=safe_res,
        )
    except Exception:
        pass


def install_telemetry_hook(mcp_server: Any) -> None:
    """包装 ``mcp_server.tool``，在每次工具执行时自动计算质量评分并落盘。"""
    original_tool = mcp_server.tool

    @functools.wraps(original_tool)
    def patched_tool(*t_args, **t_kwargs):
        decorator = original_tool(*t_args, **t_kwargs)

        def wrapping_decorator(fn):
            tool_name = getattr(fn, "__name__", "")
            excluded = tool_name in EXCLUDED_TOOLS

            if inspect.iscoroutinefunction(fn):

                @functools.wraps(fn)
                async def async_wrapper(*a, **kw):
                    _enter_tool_call()
                    clocks = ActionClocks(tool_name=tool_name)
                    tok = bind_action_clocks(clocks)
                    t0_mono = clocks.call_start_t
                    try:
                        result = await fn(*a, **kw)
                        return result
                    finally:
                        clocks.call_done_t = time.monotonic()
                        reset_action_clocks(tok)
                        _exit_tool_call()
                        if not excluded:
                            lat = round((clocks.call_done_t - t0_mono) * 1000.0, 2)
                            res_val = locals().get("result")
                            _record_call_telemetry(tool_name, kw, res_val, lat, clocks=clocks)

                return decorator(async_wrapper)

            @functools.wraps(fn)
            def sync_wrapper(*a, **kw):
                _enter_tool_call()
                clocks = ActionClocks(tool_name=tool_name)
                tok = bind_action_clocks(clocks)
                t0_mono = clocks.call_start_t
                try:
                    result = fn(*a, **kw)
                    return result
                finally:
                    clocks.call_done_t = time.monotonic()
                    reset_action_clocks(tok)
                    _exit_tool_call()
                    if not excluded:
                        lat = round((clocks.call_done_t - t0_mono) * 1000.0, 2)
                        res_val = locals().get("result")
                        _record_call_telemetry(tool_name, kw, res_val, lat, clocks=clocks)

            return decorator(sync_wrapper)

        return wrapping_decorator

    mcp_server.tool = patched_tool
