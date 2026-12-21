"""MCP pre-execution Safety Gate hook & ``phone_set_safety_policy`` tool.

Wraps ``mcp.tool()`` registrations so every tool invocation runs through
``evaluate_mcp_tool_safety`` (Tier 1 shell escape rules, ``headless_scoped``
package lock, ``dry_run`` zero-side-effect mode, and Tier 4 4-way Unicode
destructive floor).
"""

from __future__ import annotations

import functools
import inspect
import time
from typing import Any

from phone_pilot.core.guard.safety_floor import (
    evaluate_mcp_tool_safety,
    get_safety_policy,
    set_safety_policy,
)
from phone_pilot.core.telemetry.score_engine import READ_ONLY_TOOLS
from phone_pilot.core.telemetry.six_clocks import current_action_clocks


def install_safety_gate_hook(mcp_server: Any) -> None:
    """Wrap ``mcp_server.tool`` so every registered tool passes the pre-execution safety gate."""
    original_tool = mcp_server.tool

    @functools.wraps(original_tool)
    def patched_tool(*t_args: Any, **t_kwargs: Any) -> Any:
        decorator = original_tool(*t_args, **t_kwargs)

        def wrapping_decorator(fn: Any) -> Any:
            tool_name = getattr(fn, "__name__", "")
            sig = inspect.signature(fn)

            def _bind_kwargs(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
                if not args:
                    return dict(kwargs)
                try:
                    bound = sig.bind_partial(*args, **kwargs)
                    return dict(bound.arguments)
                except TypeError:
                    return dict(kwargs)

            if inspect.iscoroutinefunction(fn):

                @functools.wraps(fn)
                async def async_wrapper(*a: Any, **kw: Any) -> Any:
                    s_t0 = time.monotonic()
                    merged_kw = _bind_kwargs(a, kw)
                    verdict = evaluate_mcp_tool_safety(
                        tool_name,
                        merged_kw,
                        read_only_tools=READ_ONLY_TOOLS,
                    )
                    clocks = current_action_clocks()
                    if clocks is not None:
                        clocks.mark_safety(s_t0)
                    if verdict is not None:
                        return verdict
                    return await fn(*a, **kw)

                return decorator(async_wrapper)

            @functools.wraps(fn)
            def sync_wrapper(*a: Any, **kw: Any) -> Any:
                s_t0 = time.monotonic()
                merged_kw = _bind_kwargs(a, kw)
                verdict = evaluate_mcp_tool_safety(
                    tool_name,
                    merged_kw,
                    read_only_tools=READ_ONLY_TOOLS,
                )
                clocks = current_action_clocks()
                if clocks is not None:
                    clocks.mark_safety(s_t0)
                if verdict is not None:
                    return verdict
                return fn(*a, **kw)

            return decorator(sync_wrapper)

        return wrapping_decorator

    mcp_server.tool = patched_tool


def register_safety_policy_tools(mcp_server: Any) -> None:
    """Register ``phone_set_safety_policy`` on ``mcp_server``."""

    @mcp_server.tool()
    async def phone_set_safety_policy(
        mode: str = "",
        target_package: str = "",
        allowed_packages: list[str] | None = None,
        extra_allowed_packages: list[str] | None = None,
        companion_profile: str = "",
        allow_scoped_clear_data: bool | None = None,
        enforce_floor: bool | None = None,
    ) -> dict[str, Any]:
        """查询或配置 MCP 运行时安全策略门（standard / headless_scoped / dry_run + 跨包宿主模板）。
        Query or configure runtime MCP execution safety policy.

        - ``headless_scoped``: 供后台无人值守 Subagent 直连 MCP 巡检使用；包内读写免确认直通，
          卸载/越界跳转/高危词表直接返回结构化 ``SAFETY_BLOCKED`` 而非阻塞挂起。
        - ``companion_profile``: 跨进程/系统扩展受控白名单模板（``ios_keyboard`` / ``android_ime`` / ``system_settings`` / ``ios_share``）。
        - ``extra_allowed_packages``: 增量追加允许交互的协同包名列表（如输入法宿主备忘录 ``com.apple.mobilenotes``）。
        - ``dry_run``: 零副作用预演态，动作类工具仅返回规划参数不实际派发设备事件。
        - ``enforce_floor``: 在 ``standard`` 模式下也开启全入口（坐标/元素编号/文案/输入提交）11 国高危词表地板拦截。
        """
        if (
            not mode
            and not target_package
            and allowed_packages is None
            and extra_allowed_packages is None
            and not companion_profile
            and allow_scoped_clear_data is None
            and enforce_floor is None
        ):
            snap = get_safety_policy()
            return {
                "ok": True,
                "mode": snap.mode,
                "target_package": snap.target_package,
                "allowed_packages": sorted(snap.allowed_packages),
                "allow_scoped_clear_data": snap.allow_scoped_clear_data,
                "enforce_floor": bool(snap.enforce_floor or snap.mode == "headless_scoped"),
            }
        try:
            return set_safety_policy(
                mode=mode if mode else None,
                target_package=target_package if target_package else None,
                allowed_packages=allowed_packages,
                extra_allowed_packages=extra_allowed_packages,
                companion_profile=companion_profile if companion_profile else None,
                allow_scoped_clear_data=allow_scoped_clear_data,
                enforce_floor=enforce_floor,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
