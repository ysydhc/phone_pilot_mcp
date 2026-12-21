"""Layered tool registry for MCP server.

Splits 64+ tools into a core set (~15, always visible) and extended
categories (~49, loaded on demand via ``phone_discover_tools``).
This reduces the default tool-description token overhead from ~10K to ~2.3K.

Environment variable ``PHONE_PILOT_LOAD_ALL_TOOLS=1`` disables layering
and registers every tool at startup (backward-compatible mode).
"""

from __future__ import annotations

import functools
import importlib
import os
import sys
import threading
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Core tools — always registered, cover ~90 % of common workflows
# ---------------------------------------------------------------------------

CORE_TOOLS: frozenset[str] = frozenset(
    {
        # Page state (LLM-first)
        "phone_get_page_state",
        "phone_tap_element",
        # High-frequency interaction
        "phone_tap_text",
        "phone_tap",
        "phone_swipe",
        "phone_input_text",
        # Screenshot
        "phone_screenshot",
        # Device discovery
        "phone_list_devices",
        # App lifecycle
        "phone_launch_app",
        "phone_force_stop",
        "phone_install_app",
        # Logcat / Syslog capture & search
        "phone_start_logcat",
        "phone_stop_logcat",
        "phone_search_logcat",
        # Navigation
        "phone_go_back",
        "phone_go_home",
        "phone_go_recents",
        # Smart find
        "phone_smart_find",
        # Script execution
        "phone_run_script",
        # Diff code coverage
        "phone_collect_diff_coverage",
        # Meta-tool (self)
        "phone_discover_tools",
    }
)

# ---------------------------------------------------------------------------
# Extended categories — loaded on demand
# ---------------------------------------------------------------------------

EXTENDED_CATEGORIES: dict[str, list[str]] = {
    "device": [
        "phone_get_screen_size",
        "phone_get_device_info",
        "phone_build_device_profile",
        "phone_export_device_info_md",
        "phone_device_acquire_lock",
        "phone_device_release_lock",
        "phone_device_renew_lock",
        "phone_device_lock_status",
    ],
    "input": [
        "phone_long_press",
        "phone_keyevent",
    ],
    "ui_find": [
        "phone_find_element",
        "phone_find_image",
        "phone_ocr_find",
        "phone_vision_find",
        "phone_vision_scan",
        "phone_ime_find",
        "phone_scroll_to_find",
        "phone_wait_for_element",
        "phone_dismiss_popup",
        "phone_get_current_activity",
        "phone_get_focused_state",
        "phone_navigate_to",
        "phone_decide",
        "phone_detect_icons",
        "phone_smart_wait",
        "phone_stream_explore",
    ],
    "app": [
        "phone_clear_data",
        "phone_clear_background",
        "phone_unlock",
        "phone_open_deeplink",
        "phone_launch_from_home",
        "phone_uninstall_app",
        "phone_list_packages",
    ],
    "recording": [
        "phone_start_recording",
        "phone_recording_status",
        "phone_stop_recording",
        "phone_compare_screenshot",
        "phone_checkpoint_save",
        "phone_checkpoint_diff",
    ],
    "logcat": [
        "phone_logcat_since",
        "phone_logcat_assert_sequence",
    ],
    "advanced": [
        "phone_verify",
        "phone_memory_snapshot",
        "phone_memory_check_leak",
        "phone_pull_file",
        "phone_push_file",
        "phone_read_clipboard",
        "phone_get_notifications",
        "phone_toggle_wifi",
        "phone_toggle_airplane",
        "phone_execute_shell",
        "phone_res_add",
        "phone_res_update",
        "phone_res_delete",
        "phone_res_get",
        "phone_res_list",
        "phone_res_resolve",
        "phone_recordings_list",
        "phone_recordings_get",
        "phone_replay_recording",
        "phone_push_and_run_monkey",
        "phone_check_freshness",
        "phone_verify_ad_format",
        "phone_set_safety_policy",
    ],
    "script_record": [
        "phone_record_script_start",
        "phone_record_script_status",
        "phone_record_script_stop",
        "phone_replay_trace",
    ],
    "graph": [
        "phone_explore_app",
        "phone_generate_dashboard",
        "phone_navigate_to",
        "phone_record_transition",
        "phone_save_ui_graph",
        "phone_load_ui_graph",
    ],
    "mock": [
        "phone_mock_start",
        "phone_mock_stop",
        "phone_mock_set_rule",
        "phone_mock_load_seed",
        "phone_mock_get_rules",
        "phone_mock_delete_rule",
        "phone_mock_get_requests",
        "phone_mock_status",
        "phone_mock_assert_switched",
    ],
}

CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "device": "Device info: screen size, device details, device profile export / 设备信息：屏幕尺寸、设备详情、设备画像导出",
    "input": "Advanced input: long press, key events / 高级输入：长按、按键事件",
    "ui_find": "UI lookup: find element, image match, OCR, scroll-to-find, wait, dismiss popup / UI 查找：元素查找、图片匹配、OCR、滚动查找、等待、关弹窗",
    "app": "App management: clear data, unlock, deeplink, install/uninstall, list packages / 应用管理：清数据、解锁、deeplink、安装卸载、包列表",
    "recording": "Screen recording & checkpoints: start/stop recording, screenshot diff, checkpoint save/diff / 录屏与检查点",
    "logcat": "Log capture & assertions: start/stop/search, since-timestamp, ordered sequence assert / 日志捕获与断言：启停搜索、时间点过滤、有序序列验证",
    "advanced": "Advanced: verify, memory analysis, file transfer, clipboard, notifications, network, shell, resources, monkey / 高级：验证、内存、文件传输、剪贴板、通知、网络、Shell、资源、Monkey",
    "script_record": "Record an MCP session into a runnable script_api script, or replay a captured trace / 录制 MCP 操作生成 script_api 脚本，或回放 trace",
    "graph": "App UI graph exploration & navigation: one-click explore, topological navigation, graph save/load / 应用 UI 记忆图谱：一键应用探索、拓扑寻路与脑图生成",
    "mock": "本地网络打桩 mock server:动态写规则、查命中、判断 App 是否切换 / Local network mock server: set rules, inspect hits, assert app switched",
}

# ---------------------------------------------------------------------------
# Runtime state — hidden tools cache & on-demand extended module loader
# ---------------------------------------------------------------------------

ALL_EXTENDED_TOOLS: frozenset[str] = frozenset(
    {n for names in EXTENDED_CATEGORIES.values() for n in names} - CORE_TOOLS
)

DEFERRED_EXTENDED_MODULES: tuple[str, ...] = (
    "phone_pilot.mcp._recording_tools",
    "phone_pilot.mcp._ui_tools",
    "phone_pilot.mcp._image_tools",
    "phone_pilot.mcp._resource_tools",
    "phone_pilot.mcp._system_tools",
    "phone_pilot.mcp._script_record_tools",
    "phone_pilot.mcp._mock_tools",
    "phone_pilot.mcp._evolution_tools",
    "phone_pilot.mcp._decide_tools",
    "phone_pilot.mcp._explore_stream_tools",
)

CATEGORY_DEFERRED_MODULES: dict[str, tuple[str, ...]] = {
    "device": ("phone_pilot.mcp._system_tools",),
    "input": (),
    "ui_find": (
        "phone_pilot.mcp._ui_tools",
        "phone_pilot.mcp._image_tools",
        "phone_pilot.mcp._evolution_tools",
        "phone_pilot.mcp._decide_tools",
        "phone_pilot.mcp._explore_stream_tools",
    ),
    "app": (),
    "recording": (
        "phone_pilot.mcp._recording_tools",
        "phone_pilot.mcp._image_tools",
    ),
    "logcat": (),
    "advanced": (
        "phone_pilot.mcp._system_tools",
        "phone_pilot.mcp._resource_tools",
        "phone_pilot.mcp._evolution_tools",
    ),
    "script_record": ("phone_pilot.mcp._script_record_tools",),
    "graph": ("phone_pilot.mcp._evolution_tools",),
    "mock": ("phone_pilot.mcp._mock_tools",),
}

_lock = threading.Lock()
_hidden_tools: dict[str, Any] = {}  # name -> Tool object
_active_categories: set[str] = set()
_layered_setup_done: bool = False
_mcp_server_ref: Any = None


def _load_deferred_modules(mod_names: Iterable[str]) -> None:
    """Import any deferred extended tool modules not yet loaded."""
    for mod_name in mod_names:
        if mod_name not in sys.modules:
            importlib.import_module(mod_name)


def ensure_all_extended_modules_loaded() -> None:
    """Import all deferred extended tool modules so every tool is registered."""
    _load_deferred_modules(DEFERRED_EXTENDED_MODULES)


def install_layered_registration_hook(mcp_server: Any) -> None:
    """Route late-imported extended tools into ``_hidden_tools`` when layered mode is active.

    Must be installed BEFORE runtime decorator hooks (telemetry/safety/recording/cache)
    so the registered Tool object captures all four wrappers before moving to ``_hidden_tools``.
    """
    original_tool = mcp_server.tool

    @functools.wraps(original_tool)
    def layered_tool(*t_args: Any, **t_kwargs: Any) -> Any:
        decorator = original_tool(*t_args, **t_kwargs)

        def post_register(fn: Any) -> Any:
            res = decorator(fn)
            tool_name = getattr(fn, "__name__", "")
            if (
                _layered_setup_done
                and is_layered_mode()
                and tool_name in ALL_EXTENDED_TOOLS
            ):
                with _lock:
                    is_active = any(
                        tool_name in EXTENDED_CATEGORIES.get(cat, ())
                        for cat in _active_categories
                    )
                    if not is_active:
                        tool_obj = mcp_server._tool_manager._tools.pop(tool_name, None)
                        if tool_obj is not None:
                            _hidden_tools[tool_name] = tool_obj
            return res

        return post_register

    mcp_server.tool = layered_tool


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_layered_mode() -> bool:
    """Return True unless PHONE_PILOT_LOAD_ALL_TOOLS=1."""
    return os.environ.get("PHONE_PILOT_LOAD_ALL_TOOLS", "").strip() not in (
        "1",
        "true",
        "yes",
    )


def setup_layered_tools(mcp_server: Any) -> None:
    """Remove extended tools from the MCP server and cache them.

    Call this **once** after core tool sub-modules have been imported.
    In non-layered mode (env var override) this is a no-op.
    """
    global _layered_setup_done, _mcp_server_ref
    _mcp_server_ref = mcp_server
    if not is_layered_mode():
        _layered_setup_done = False
        return

    with _lock:
        _layered_setup_done = True
        for name in ALL_EXTENDED_TOOLS:
            if any(
                name in EXTENDED_CATEGORIES.get(cat, ()) for cat in _active_categories
            ):
                continue
            tool = mcp_server._tool_manager._tools.pop(name, None)
            if tool is not None:
                _hidden_tools[name] = tool


def activate_category(mcp_server: Any, category: str) -> list[str]:
    """Re-register all tools in *category* and return their names.

    Already-active categories are returned immediately (idempotent).
    """
    names = EXTENDED_CATEGORIES.get(category, [])
    if not names:
        return []

    _load_deferred_modules(CATEGORY_DEFERRED_MODULES.get(category, ()))

    activated: list[str] = []
    with _lock:
        _active_categories.add(category)
        for name in names:
            tool = _hidden_tools.pop(name, None)
            if tool is not None:
                mcp_server._tool_manager._tools[name] = tool
                activated.append(name)
            elif name in mcp_server._tool_manager._tools:
                # Already active from a previous call
                activated.append(name)
    return activated


def activate_by_keyword(mcp_server: Any, keyword: str) -> list[str]:
    """Activate hidden tools whose name or description matches *keyword*."""
    ensure_all_extended_modules_loaded()
    kw = keyword.lower()
    activated: list[str] = []
    with _lock:
        to_restore = [
            name
            for name, tool in _hidden_tools.items()
            if kw in name.lower() or kw in (tool.description or "").lower()
        ]
        for name in to_restore:
            tool = _hidden_tools.pop(name)
            mcp_server._tool_manager._tools[name] = tool
            activated.append(name)
    return activated


def get_category_summary() -> list[dict[str, Any]]:
    """Return a summary of all extended categories for display."""
    summary: list[dict[str, Any]] = []
    with _lock:
        reg_tools = (
            set(_mcp_server_ref._tool_manager._tools.keys())
            if _mcp_server_ref is not None
            else set()
        )
        layered = _layered_setup_done and is_layered_mode()
        for cat_id, names in EXTENDED_CATEGORIES.items():
            loaded = cat_id in _active_categories
            hidden_count = sum(
                1
                for n in names
                if n in _hidden_tools
                or (
                    layered
                    and not loaded
                    and n in ALL_EXTENDED_TOOLS
                    and n not in reg_tools
                )
            )
            summary.append(
                {
                    "category": cat_id,
                    "description": CATEGORY_DESCRIPTIONS.get(cat_id, ""),
                    "tool_count": len(names),
                    "loaded": loaded,
                    "tools": names,
                    "pending_count": hidden_count,
                }
            )
    return summary


def get_hidden_tool_info() -> dict[str, str]:
    """Return {name: description} for all currently hidden tools."""
    ensure_all_extended_modules_loaded()
    with _lock:
        return {name: tool.description or "" for name, tool in _hidden_tools.items()}
