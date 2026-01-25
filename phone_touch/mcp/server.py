#!/usr/bin/env python3
"""
Unified MCP Server for Multi-Platform Mobile Automation.
统一 MCP 服务器 - 多平台移动自动化。

This module provides MCP tools with unified `phone_*` prefix,
supporting Android (and future iOS/HarmonyOS) through the Driver architecture.

Tool Naming Convention:
- phone_*: New unified tools (recommended)
- android_*: Legacy tools (deprecated, for backward compatibility)

Tool Categories:
- Device: phone_list_devices, phone_screenshot, etc.
- Input: phone_tap, phone_swipe, phone_input_text, etc.
- UI: phone_find_element, phone_find_and_tap, etc.
- Image: phone_find_image, phone_find_image_and_tap, etc.
- OCR: phone_ocr_find, etc.
- App: phone_launch_app, phone_force_stop, etc.
"""

from __future__ import annotations

import asyncio
import base64
import pathlib
from typing import Optional

from mcp.server import FastMCP

from phone_touch.core.protocols import DeviceDriver
from phone_touch.core.skills import DeviceSkills
from phone_touch.android.driver import AndroidDriver

# Create MCP server instance
mcp = FastMCP("phone_touch")


# =============================================================================
# Driver Factory
# =============================================================================

def get_driver(device_serial: str, platform: str = "android") -> DeviceDriver:
    """
    Get a device driver instance based on platform.
    
    Args:
        device_serial: Device serial/identifier
        platform: Platform type ("android", "ios", "harmony")
        
    Returns:
        DeviceDriver instance
    """
    platform = (platform or "android").strip().lower()
    
    if platform == "android":
        return AndroidDriver(device_serial)
    elif platform == "ios":
        raise NotImplementedError("iOS support is planned for a future release")
    elif platform == "harmony":
        raise NotImplementedError("HarmonyOS support is planned for a future release")
    else:
        raise ValueError(f"Unknown platform: {platform}")


def get_skills(device_serial: str, platform: str = "android") -> DeviceSkills:
    """Get a DeviceSkills instance for the given device."""
    driver = get_driver(device_serial, platform)
    return DeviceSkills(driver)


# =============================================================================
# Device Management Tools
# =============================================================================

@mcp.tool()
async def phone_list_devices() -> dict:
    """
    List connected devices.
    列出已连接的设备。
    
    Returns:
        {
            "ok": bool,
            "devices": [{"serial": str, "status": str, "platform": str}]
        }
    """
    from phone_touch.android.adb.utils import adb_executable
    from phone_touch.android.adb.runner import CommandRunner
    from phone_touch.android.adb.parsers import parse_adb_devices
    
    proc = CommandRunner.run([adb_executable(), "devices", "-l"], check=False)
    devices = parse_adb_devices(proc.stdout or "")
    
    result = []
    for d in devices:
        result.append({
            "serial": d.get("serial"),
            "status": d.get("status"),
            "platform": "android",  # Currently only Android
            "description": d.get("description"),
        })
    
    return {"ok": True, "devices": result}


@mcp.tool()
async def phone_screenshot(
    device_serial: str,
    platform: str = "android",
    save_path: Optional[str] = None,
) -> dict:
    """
    Capture a screenshot from the device.
    从设备截取屏幕截图。
    
    Args:
        device_serial: Device serial / 设备序列号
        platform: Platform type ("android") / 平台类型
        save_path: Optional path to save the screenshot / 可选的保存路径
        
    Returns:
        {
            "ok": bool,
            "device_serial": str,
            "screenshot_base64": str (if save_path not provided),
            "screenshot_path": str (if save_path provided)
        }
    """
    try:
        driver = get_driver(device_serial, platform)
        png_bytes = driver.screen.screenshot()
        
        if save_path:
            path = pathlib.Path(save_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(png_bytes)
            return {
                "ok": True,
                "device_serial": device_serial,
                "platform": platform,
                "screenshot_path": str(path),
            }
        else:
            return {
                "ok": True,
                "device_serial": device_serial,
                "platform": platform,
                "screenshot_base64": base64.b64encode(png_bytes).decode("ascii"),
            }
    except Exception as e:
        return {"ok": False, "error": str(e), "device_serial": device_serial}


@mcp.tool()
async def phone_get_screen_size(
    device_serial: str,
    platform: str = "android",
) -> dict:
    """
    Get screen dimensions.
    获取屏幕尺寸。
    
    Returns:
        {"ok": bool, "width": int, "height": int}
    """
    try:
        driver = get_driver(device_serial, platform)
        width, height = driver.screen.get_screen_size()
        return {
            "ok": True,
            "device_serial": device_serial,
            "platform": platform,
            "width": width,
            "height": height,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# Input Tools
# =============================================================================

@mcp.tool()
async def phone_tap(
    device_serial: str,
    x: int,
    y: int,
    platform: str = "android",
    wait_s: float = 0.15,
) -> dict:
    """
    Tap at screen coordinates.
    点击屏幕坐标。
    
    Args:
        device_serial: Device serial / 设备序列号
        x: X coordinate / X 坐标
        y: Y coordinate / Y 坐标
        platform: Platform type / 平台类型
        wait_s: Wait time after tap / 点击后等待时间
        
    Returns:
        {"ok": bool, "x": int, "y": int}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.input.tap(x, y, wait_s=wait_s)
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_swipe(
    device_serial: str,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    platform: str = "android",
    duration_ms: int = 300,
) -> dict:
    """
    Swipe from (x1, y1) to (x2, y2).
    从 (x1, y1) 滑动到 (x2, y2)。
    
    Args:
        device_serial: Device serial / 设备序列号
        x1, y1: Start coordinates / 起始坐标
        x2, y2: End coordinates / 结束坐标
        platform: Platform type / 平台类型
        duration_ms: Swipe duration in milliseconds / 滑动持续时间（毫秒）
        
    Returns:
        {"ok": bool, "x1": int, "y1": int, "x2": int, "y2": int}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.input.swipe(x1, y1, x2, y2, duration_ms=duration_ms)
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_long_press(
    device_serial: str,
    x: int,
    y: int,
    platform: str = "android",
    duration_ms: int = 500,
) -> dict:
    """
    Long press at coordinates.
    长按坐标。
    
    Args:
        device_serial: Device serial / 设备序列号
        x: X coordinate / X 坐标
        y: Y coordinate / Y 坐标
        platform: Platform type / 平台类型
        duration_ms: Press duration in milliseconds / 按压持续时间（毫秒）
        
    Returns:
        {"ok": bool, "x": int, "y": int}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.input.long_press(x, y, duration_ms=duration_ms)
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_input_text(
    device_serial: str,
    text: str,
    platform: str = "android",
    enter: bool = False,
) -> dict:
    """
    Input text into focused field.
    在焦点字段中输入文本。
    
    Args:
        device_serial: Device serial / 设备序列号
        text: Text to input / 要输入的文本
        platform: Platform type / 平台类型
        enter: Press Enter after input / 输入后按回车
        
    Returns:
        {"ok": bool, "text": str}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.input.input_text(text, enter=enter)
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_keyevent(
    device_serial: str,
    keycode: str,
    platform: str = "android",
) -> dict:
    """
    Send a key event.
    发送按键事件。
    
    Common keycodes:
    - KEYCODE_HOME: Go to home screen
    - KEYCODE_BACK: Go back
    - KEYCODE_ENTER: Enter/confirm
    - KEYCODE_VOLUME_UP/DOWN: Volume control
    
    Args:
        device_serial: Device serial / 设备序列号
        keycode: Key code (e.g., "KEYCODE_HOME") / 按键代码
        platform: Platform type / 平台类型
        
    Returns:
        {"ok": bool, "key": str}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.input.keyevent(keycode)
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# UI Tools
# =============================================================================

@mcp.tool()
async def phone_find_element(
    device_serial: str,
    platform: str = "android",
    text: Optional[str] = None,
    text_contains: Optional[str] = None,
    desc: Optional[str] = None,
    desc_contains: Optional[str] = None,
    resource_id: Optional[str] = None,
    class_name: Optional[str] = None,
    clickable: Optional[bool] = None,
    enabled: Optional[bool] = None,
) -> dict:
    """
    Find UI elements matching criteria.
    查找匹配条件的 UI 元素。
    
    Args:
        device_serial: Device serial / 设备序列号
        platform: Platform type / 平台类型
        text: Exact text match / 精确文本匹配
        text_contains: Partial text match / 部分文本匹配
        desc: Content description match / 内容描述匹配
        desc_contains: Partial description match / 部分描述匹配
        resource_id: Resource ID match / 资源 ID 匹配
        class_name: Class name match / 类名匹配
        clickable: Is clickable / 是否可点击
        enabled: Is enabled / 是否启用
        
    Returns:
        {
            "ok": bool,
            "count": int,
            "elements": [{"text", "bounds", "center_x", "center_y", ...}]
        }
    """
    try:
        driver = get_driver(device_serial, platform)
        
        selector = {}
        if text is not None:
            selector["text"] = text
        if text_contains is not None:
            selector["text_contains"] = text_contains
        if desc is not None:
            selector["desc"] = desc
        if desc_contains is not None:
            selector["desc_contains"] = desc_contains
        if resource_id is not None:
            selector["resource_id"] = resource_id
        if class_name is not None:
            selector["class_name"] = class_name
        if clickable is not None:
            selector["clickable"] = clickable
        if enabled is not None:
            selector["enabled"] = enabled
        
        elements = driver.ui.find_elements(selector)
        
        return {
            "ok": True,
            "device_serial": device_serial,
            "platform": platform,
            "count": len(elements),
            "elements": elements,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_find_and_tap(
    device_serial: str,
    platform: str = "android",
    query: str = "",
    template_path: str = "",
    prefer_ui: bool = True,
    lang: str = "eng",
) -> dict:
    """
    Smart find and tap - tries multiple methods with fallback.
    智能查找并点击 - 尝试多种方法自动回退。
    
    Strategy (when prefer_ui=True):
    1. UIAutomator (text/desc matching) - fastest
    2. OCR (text recognition) - works for any visible text
    3. Image matching (template) - works for icons/images
    
    Args:
        device_serial: Device serial / 设备序列号
        platform: Platform type / 平台类型
        query: Text to search for / 要搜索的文本
        template_path: Template image path / 模板图片路径
        prefer_ui: Try UIAutomator first / 优先使用 UIAutomator
        lang: OCR language code / OCR 语言代码
        
    Returns:
        {"ok": bool, "method": str, "match": {...}}
    """
    try:
        skills = get_skills(device_serial, platform)
        result = skills.find_and_tap(
            query=query,
            template_path=template_path,
            prefer_ui=prefer_ui,
            lang=lang,
        )
        result["device_serial"] = device_serial
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_get_current_activity(
    device_serial: str,
    platform: str = "android",
) -> dict:
    """
    Get current foreground activity info.
    获取当前前台 Activity 信息。
    
    Returns:
        {"ok": bool, "package": str, "activity": str}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.ui.get_current_activity()
        return {
            "ok": True,
            "device_serial": device_serial,
            "platform": platform,
            **result,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# Image Tools
# =============================================================================

@mcp.tool()
async def phone_find_image(
    device_serial: str,
    template_path: str,
    platform: str = "android",
    threshold: float = 0.85,
    grayscale: bool = True,
    method: str = "auto",
    max_results: int = 5,
) -> dict:
    """
    Find template image on screen.
    在屏幕上查找模板图片。
    
    Args:
        device_serial: Device serial / 设备序列号
        template_path: Path to template image / 模板图片路径
        platform: Platform type / 平台类型
        threshold: Match threshold (0.0-1.0) / 匹配阈值
        grayscale: Convert to grayscale / 转为灰度图
        method: Matching method (auto, ccoeff_normed, edge, etc.) / 匹配方法
        max_results: Maximum results / 最大结果数
        
    Returns:
        {
            "ok": bool,
            "count": int,
            "matches": [{"x", "y", "w", "h", "score", "center_x", "center_y"}]
        }
    """
    try:
        skills = get_skills(device_serial, platform)
        result = skills.find_image_on_screen(
            template_path,
            threshold=threshold,
            grayscale=grayscale,
            method=method,
            max_results=max_results,
        )
        result["device_serial"] = device_serial
        result["platform"] = platform
        result["template_path"] = template_path
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_find_image_and_tap(
    device_serial: str,
    template_path: str,
    platform: str = "android",
    threshold: float = 0.85,
    index: int = 0,
) -> dict:
    """
    Find template image and tap on it.
    查找模板图片并点击。
    
    Args:
        device_serial: Device serial / 设备序列号
        template_path: Path to template image / 模板图片路径
        platform: Platform type / 平台类型
        threshold: Match threshold / 匹配阈值
        index: Which match to tap (0 = first/best) / 点击哪个匹配项
        
    Returns:
        {"ok": bool, "match": {...}, "tap_result": {...}}
    """
    try:
        skills = get_skills(device_serial, platform)
        result = skills.find_image_on_screen(
            template_path,
            threshold=threshold,
            method="auto",
        )
        
        if not result.get("ok"):
            return result
        
        matches = result.get("matches", [])
        if not matches:
            return {
                "ok": False,
                "error": "image_not_found",
                "device_serial": device_serial,
                "template_path": template_path,
            }
        
        idx = min(max(0, int(index)), len(matches) - 1)
        match = matches[idx]
        
        cx = match.get("center_x")
        cy = match.get("center_y")
        
        if cx is None or cy is None:
            return {"ok": False, "error": "invalid_match_center"}
        
        tap_result = skills.tap(cx, cy)
        
        return {
            "ok": tap_result.get("ok", False),
            "device_serial": device_serial,
            "platform": platform,
            "template_path": template_path,
            "match": match,
            "tap_result": tap_result,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# OCR Tools
# =============================================================================

@mcp.tool()
async def phone_ocr_find(
    device_serial: str,
    query: str,
    platform: str = "android",
    lang: str = "eng",
    exact: bool = False,
    case_sensitive: bool = False,
    limit: int = 10,
) -> dict:
    """
    Find text on screen using OCR.
    使用 OCR 在屏幕上查找文本。
    
    Args:
        device_serial: Device serial / 设备序列号
        query: Text to search for / 要搜索的文本
        platform: Platform type / 平台类型
        lang: Tesseract language code (eng, chi_sim, etc.) / 语言代码
        exact: Require exact match / 精确匹配
        case_sensitive: Case-sensitive matching / 区分大小写
        limit: Maximum results / 最大结果数
        
    Returns:
        {
            "ok": bool,
            "boxes_count": int,
            "matches_count": int,
            "matches": [{"text", "x", "y", "w", "h", "center_x", "center_y"}]
        }
    """
    try:
        skills = get_skills(device_serial, platform)
        result = skills.find_text_on_screen(
            query,
            lang=lang,
            exact=exact,
            case_sensitive=case_sensitive,
            limit=limit,
        )
        result["device_serial"] = device_serial
        result["platform"] = platform
        result["query"] = query
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# App Management Tools
# =============================================================================

@mcp.tool()
async def phone_launch_app(
    device_serial: str,
    package: str,
    platform: str = "android",
    activity: Optional[str] = None,
) -> dict:
    """
    Launch an application.
    启动应用程序。
    
    Args:
        device_serial: Device serial / 设备序列号
        package: Package name / 包名
        platform: Platform type / 平台类型
        activity: Activity name (optional) / Activity 名称（可选）
        
    Returns:
        {"ok": bool, "package": str}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.app.launch_app(package, activity)
        result["device_serial"] = device_serial
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_force_stop(
    device_serial: str,
    package: str,
    platform: str = "android",
) -> dict:
    """
    Force stop an application.
    强制停止应用程序。
    
    Args:
        device_serial: Device serial / 设备序列号
        package: Package name / 包名
        platform: Platform type / 平台类型
        
    Returns:
        {"ok": bool, "package": str}
    """
    try:
        driver = get_driver(device_serial, platform)
        result = driver.app.force_stop(package)
        result["device_serial"] = device_serial
        result["platform"] = platform
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def phone_list_packages(
    device_serial: str,
    platform: str = "android",
    include_system: bool = False,
) -> dict:
    """
    List installed packages.
    列出已安装的应用包。
    
    Args:
        device_serial: Device serial / 设备序列号
        platform: Platform type / 平台类型
        include_system: Include system packages / 包含系统应用
        
    Returns:
        {"ok": bool, "packages": [str]}
    """
    try:
        driver = get_driver(device_serial, platform)
        packages = driver.app.list_packages(include_system=include_system)
        return {
            "ok": True,
            "device_serial": device_serial,
            "platform": platform,
            "count": len(packages),
            "packages": packages,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# Screenshot Comparison Tools
# =============================================================================

@mcp.tool()
async def phone_compare_screenshot(
    device_serial: str,
    baseline_path: str,
    platform: str = "android",
    threshold: float = 0.95,
) -> dict:
    """
    Compare current screen with a baseline screenshot.
    将当前屏幕与基准截图进行比较。
    
    Args:
        device_serial: Device serial / 设备序列号
        baseline_path: Path to baseline image / 基准图片路径
        platform: Platform type / 平台类型
        threshold: Similarity threshold (0.0-1.0) / 相似度阈值
        
    Returns:
        {
            "ok": bool,
            "match": bool,
            "similarity": float,
            "threshold": float
        }
    """
    try:
        skills = get_skills(device_serial, platform)
        baseline_bytes = pathlib.Path(baseline_path).read_bytes()
        
        result = skills.compare_screenshot(
            baseline_bytes,
            threshold=threshold,
        )
        result["device_serial"] = device_serial
        result["platform"] = platform
        result["baseline_path"] = baseline_path
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


# =============================================================================
# Workflow Tools
# =============================================================================

@mcp.tool()
async def phone_run_workflow(
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    name: str = "workflow",
    steps: Optional[list[dict]] = None,
    clear_logcat_first: bool = True,
    final_collect_artifacts: bool = True,
    logcat_lines: int = 5000,
    logcat_filter_spec: Optional[str] = None,
    logcat_tag_filter: Optional[str] = None,
    logcat_package: Optional[str] = None,
    record_screen: bool = False,
    screenrecord_bit_rate: int = 8_000_000,
    screenrecord_size: Optional[str] = None,
    screenrecord_segment_limit_s: int = 170,
    retry_on_fail_clear_cache: bool = False,
    workflow_retry_times: int = 3,
) -> dict:
    """
    Execute a structured workflow (chain multiple tools into a test).
    执行一个"结构化工作流"（用于把多个 tool 能力串联成一次测试）。

    Design goal / 设计目标:
    - AI translates natural language tasks into `steps` (JSON) / AI 把自然语言任务翻译成 steps
    - Single call executes and persists artifacts / 一次调用即可执行并自动落盘产物

    Output directory / 输出目录:
    - `<out_dir>/workflows/<timestamp>_<serial>_<name>_<workflow_id>/`
      - `run.json`: Step event log (JSONL) / 每步事件日志
      - `meta.json`: Workflow summary / 工作流汇总
      - `steps/`: Screenshots per step / 按步骤截图
      - `artifacts/`: Final artifacts / 最终归档
      - `screenrecord/`: Screen recording / 屏幕录制

    Step types / 步骤类型:
    - reset_home, restart_app, open_deeplink, sleep
    - find_and_tap, find_image_and_tap, tap, input_text
    - screenshot, collect_artifacts, replay_recording
    - if/elif/else, repeat, break, continue, set_vars, assert
    - wait_for_logcat: 等待日志输出指定内容
    - Memory: trigger_gc, dump_hprof, analyze_hprof, diff_hprof
    """
    from phone_touch.core.workflow.executor import android_run_workflow as _run_workflow_impl
    return await _run_workflow_impl(
        device_serial=device_serial,
        out_dir=out_dir,
        name=name,
        steps=steps,
        clear_logcat_first=clear_logcat_first,
        final_collect_artifacts=final_collect_artifacts,
        logcat_lines=logcat_lines,
        logcat_filter_spec=logcat_filter_spec,
        logcat_tag_filter=logcat_tag_filter,
        logcat_package=logcat_package,
        record_screen=record_screen,
        screenrecord_bit_rate=screenrecord_bit_rate,
        screenrecord_size=screenrecord_size,
        screenrecord_segment_limit_s=screenrecord_segment_limit_s,
        retry_on_fail_clear_cache=retry_on_fail_clear_cache,
        workflow_retry_times=workflow_retry_times,
    )


@mcp.tool()
async def phone_run_script(
    file_path: str,
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    name: Optional[str] = None,
    clear_logcat_first: bool = True,
    final_collect_artifacts: bool = True,
    logcat_lines: int = 5000,
    logcat_filter_spec: Optional[str] = None,
    logcat_tag_filter: Optional[str] = None,
    logcat_package: Optional[str] = None,
    record_screen: bool = False,
    screenrecord_bit_rate: int = 8_000_000,
    screenrecord_size: Optional[str] = None,
    screenrecord_segment_limit_s: int = 170,
    initial_vars: Optional[dict] = None,
    retry_on_fail_clear_cache: bool = False,
    workflow_retry_times: int = 3,
) -> dict:
    """
    Run a workflow script from file (.json or .script).
    从文件运行工作流脚本。
    
    Script formats:
    - .json: JSON array of steps / JSON 步骤数组
    - .script: Simple text format / 简单文本格式
    
    Args:
        file_path: Path to script file / 脚本文件路径
        device_serial: Device serial / 设备序列号
        out_dir: Output directory / 输出目录
        name: Workflow name / 工作流名称
        initial_vars: Initial variables / 初始变量
    """
    from phone_touch.core.workflow import load_workflow
    from phone_touch.core.workflow.executor import android_run_workflow as _run_workflow_impl
    
    p = pathlib.Path(file_path).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "file_not_found", "file_path": str(p)}
    
    wf = load_workflow(str(p))
    if not wf.get("ok"):
        return wf
    
    steps = wf.get("steps", [])
    wf_name = name or wf.get("name") or p.stem
    
    return await _run_workflow_impl(
        device_serial=device_serial,
        out_dir=out_dir,
        name=wf_name,
        steps=steps,
        clear_logcat_first=clear_logcat_first,
        final_collect_artifacts=final_collect_artifacts,
        logcat_lines=logcat_lines,
        logcat_filter_spec=logcat_filter_spec,
        logcat_tag_filter=logcat_tag_filter,
        logcat_package=logcat_package,
        record_screen=record_screen,
        screenrecord_bit_rate=screenrecord_bit_rate,
        screenrecord_size=screenrecord_size,
        screenrecord_segment_limit_s=screenrecord_segment_limit_s,
        initial_vars=initial_vars,
        retry_on_fail_clear_cache=retry_on_fail_clear_cache,
        workflow_retry_times=workflow_retry_times,
    )


@mcp.tool()
async def phone_convert_script(
    input_path: str,
    output_path: Optional[str] = None,
    output_format: str = "json",
) -> dict:
    """
    Convert workflow script between formats.
    转换工作流脚本格式。
    
    Args:
        input_path: Input file path / 输入文件路径
        output_path: Output file path (optional) / 输出文件路径
        output_format: Output format (json or script) / 输出格式
    """
    from phone_touch.core.workflow import load_workflow, workflow_to_script
    import json
    
    p = pathlib.Path(input_path).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "file_not_found", "input_path": str(p)}
    
    wf = load_workflow(str(p))
    if not wf.get("ok"):
        return wf
    
    steps = wf.get("steps", [])
    
    if output_format == "script":
        content = workflow_to_script(steps)
        ext = ".script"
    else:
        content = json.dumps(steps, ensure_ascii=False, indent=2)
        ext = ".json"
    
    if output_path:
        out_p = pathlib.Path(output_path).expanduser().resolve()
    else:
        out_p = p.with_suffix(ext)
    
    out_p.write_text(content, encoding="utf-8")
    
    return {
        "ok": True,
        "input_path": str(p),
        "output_path": str(out_p),
        "output_format": output_format,
        "steps_count": len(steps),
    }


@mcp.tool()
async def phone_runlog_summarize(
    workflow_dir: str,
    run_log_file: str = "run.json",
) -> dict:
    """
    Summarize workflow run log.
    汇总工作流运行日志。
    
    Args:
        workflow_dir: Workflow output directory / 工作流输出目录
        run_log_file: Run log file name / 运行日志文件名
    """
    from phone_touch.core.workflow.tools import android_runlog_summarize
    return await asyncio.to_thread(
        android_runlog_summarize,
        workflow_dir=workflow_dir,
        run_log_file=run_log_file,
    )


@mcp.tool()
async def phone_workflow_doc_save(
    device_serial: Optional[str] = None,
    doc_text: str = "",
    name: str = "workflow",
    out_dir: str = "./recordings",
) -> dict:
    """
    Save workflow documentation.
    保存工作流文档。
    
    Args:
        device_serial: Device serial / 设备序列号
        doc_text: Workflow documentation text / 工作流文档文本
        name: Document name / 文档名称
        out_dir: Output directory / 输出目录
    """
    from phone_touch.core.storage import ensure_abs, safe_name, now_dirname
    
    out_root = ensure_abs(out_dir)
    docs_dir = out_root / "workflow_docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    
    ts = now_dirname()
    safe = safe_name(name)
    doc_path = docs_dir / f"{ts}_{safe}.md"
    doc_path.write_text(doc_text, encoding="utf-8")
    
    return {
        "ok": True,
        "doc_path": str(doc_path),
        "name": name,
        "device_serial": device_serial,
    }


@mcp.tool()
async def phone_workflow_docs_list(
    out_dir: str = "./recordings",
) -> dict:
    """
    List saved workflow documents.
    列出保存的工作流文档。
    """
    from phone_touch.core.storage import ensure_abs
    
    out_root = ensure_abs(out_dir)
    docs_dir = out_root / "workflow_docs"
    
    if not docs_dir.exists():
        return {"ok": True, "docs": [], "count": 0}
    
    docs = []
    for f in sorted(docs_dir.glob("*.md"), reverse=True):
        docs.append({
            "name": f.stem,
            "path": str(f),
            "size": f.stat().st_size,
        })
    
    return {"ok": True, "docs": docs, "count": len(docs)}


@mcp.tool()
async def phone_parse_workflow_doc(
    doc_path: str,
) -> dict:
    """
    Parse workflow documentation into steps.
    解析工作流文档为步骤。
    """
    from phone_touch.core.workflow import parse_workflow_doc, load_workflow_doc_text
    
    p = pathlib.Path(doc_path).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "file_not_found", "doc_path": str(p)}
    
    text = load_workflow_doc_text(str(p))
    steps = parse_workflow_doc(text)
    
    return {
        "ok": True,
        "doc_path": str(p),
        "steps": steps,
        "steps_count": len(steps),
    }


@mcp.tool()
async def phone_run_workflow_from_doc(
    doc_path: str,
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    name: Optional[str] = None,
    clear_logcat_first: bool = True,
    final_collect_artifacts: bool = True,
    record_screen: bool = False,
) -> dict:
    """
    Run workflow from documentation file.
    从文档文件运行工作流。
    """
    from phone_touch.core.workflow import parse_workflow_doc, load_workflow_doc_text
    from phone_touch.core.workflow.executor import android_run_workflow as _run_workflow_impl
    
    p = pathlib.Path(doc_path).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "file_not_found", "doc_path": str(p)}
    
    text = load_workflow_doc_text(str(p))
    steps = parse_workflow_doc(text)
    
    if not steps:
        return {"ok": False, "error": "no_steps_parsed", "doc_path": str(p)}
    
    wf_name = name or p.stem
    
    return await _run_workflow_impl(
        device_serial=device_serial,
        out_dir=out_dir,
        name=wf_name,
        steps=steps,
        clear_logcat_first=clear_logcat_first,
        final_collect_artifacts=final_collect_artifacts,
        record_screen=record_screen,
    )


@mcp.tool()
async def phone_recordings_list(
    out_dir: str = "./recordings",
    limit: int = 50,
) -> dict:
    """
    List recorded workflows and touch recordings.
    列出录制的工作流和触摸录制。
    """
    from phone_touch.core.storage import ensure_abs
    
    out_root = ensure_abs(out_dir)
    
    recordings = []
    
    # List workflow recordings
    workflows_dir = out_root / "workflows"
    if workflows_dir.exists():
        for d in sorted(workflows_dir.iterdir(), reverse=True):
            if d.is_dir():
                meta_path = d / "meta.json"
                recordings.append({
                    "type": "workflow",
                    "name": d.name,
                    "path": str(d),
                    "has_meta": meta_path.exists(),
                })
                if len(recordings) >= limit:
                    break
    
    return {
        "ok": True,
        "recordings": recordings[:limit],
        "count": len(recordings),
        "out_dir": str(out_root),
    }


@mcp.tool()
async def phone_recordings_get(
    recording_key: str,
    out_dir: str = "./recordings",
) -> dict:
    """
    Get recording details by key.
    根据键获取录制详情。
    """
    from phone_touch.core.storage import load_recording_by_key
    return await asyncio.to_thread(
        load_recording_by_key,
        recording_key,
        out_dir,
    )


@mcp.tool()
async def phone_replay_recording(
    recording_key: str,
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    speed: float = 1.0,
) -> dict:
    """
    Replay a recorded touch sequence.
    重放录制的触摸序列。
    
    Args:
        recording_key: Recording key/name / 录制键/名称
        device_serial: Device serial / 设备序列号
        out_dir: Recordings directory / 录制目录
        speed: Playback speed multiplier / 播放速度倍数
    """
    from phone_touch.core.storage import load_recording_by_key
    from phone_touch.android.recording.touch import push_script
    from phone_touch.android.touch.monkey import MonkeyRunner
    
    rec = load_recording_by_key(recording_key, out_dir)
    if not rec.get("ok"):
        return rec
    
    mks_data = rec.get("mks_data")
    if not mks_data:
        return {"ok": False, "error": "no_mks_data", "recording_key": recording_key}
    
    if not device_serial:
        return {"ok": False, "error": "device_serial_required"}
    
    # Scale timing by speed
    if speed != 1.0:
        for event in mks_data:
            if "t" in event:
                event["t"] = int(event["t"] / speed)
    
    # Push and run
    result = push_script(device_serial, mks_data)
    if not result.get("ok"):
        return result
    
    remote_path = result.get("remote_path")
    runner = MonkeyRunner(device_serial)
    run_result = runner.run_script(remote_path)
    
    return {
        "ok": run_result.get("ok", False),
        "device_serial": device_serial,
        "recording_key": recording_key,
        "speed": speed,
        "run_result": run_result,
    }


@mcp.tool()
async def phone_push_and_run_monkey(
    device_serial: str,
    script_path: str,
) -> dict:
    """
    Push and run a Monkey script on device.
    推送并运行 Monkey 脚本。
    """
    from phone_touch.android.touch.monkey import MonkeyRunner
    
    p = pathlib.Path(script_path).expanduser().resolve()
    if not p.exists():
        return {"ok": False, "error": "script_not_found", "script_path": str(p)}
    
    runner = MonkeyRunner(device_serial)
    result = runner.push_and_run(str(p))
    
    return {
        "ok": result.get("ok", False),
        "device_serial": device_serial,
        "script_path": str(p),
        **result,
    }


# =============================================================================
# Backward Compatibility (Deprecated android_* tools)
# =============================================================================

@mcp.tool()
async def android_tap(device_serial: str, x: int, y: int) -> dict:
    """[Deprecated] Use phone_tap instead. 请使用 phone_tap。"""
    return await phone_tap(device_serial, x, y, platform="android")


@mcp.tool()
async def android_swipe(
    device_serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
) -> dict:
    """[Deprecated] Use phone_swipe instead. 请使用 phone_swipe。"""
    return await phone_swipe(device_serial, x1, y1, x2, y2, platform="android", duration_ms=duration_ms)


@mcp.tool()
async def android_screenshot(device_serial: str, save_path: Optional[str] = None) -> dict:
    """[Deprecated] Use phone_screenshot instead. 请使用 phone_screenshot。"""
    return await phone_screenshot(device_serial, platform="android", save_path=save_path)


@mcp.tool()
async def android_run_workflow(
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    name: str = "workflow",
    steps: Optional[list[dict]] = None,
    clear_logcat_first: bool = True,
    final_collect_artifacts: bool = True,
    logcat_lines: int = 5000,
    logcat_filter_spec: Optional[str] = None,
    logcat_tag_filter: Optional[str] = None,
    logcat_package: Optional[str] = None,
    record_screen: bool = False,
    screenrecord_bit_rate: int = 8_000_000,
    screenrecord_size: Optional[str] = None,
    screenrecord_segment_limit_s: int = 170,
    retry_on_fail_clear_cache: bool = False,
    workflow_retry_times: int = 3,
) -> dict:
    """[Deprecated] Use phone_run_workflow instead."""
    return await phone_run_workflow(
        device_serial=device_serial,
        out_dir=out_dir,
        name=name,
        steps=steps,
        clear_logcat_first=clear_logcat_first,
        final_collect_artifacts=final_collect_artifacts,
        logcat_lines=logcat_lines,
        logcat_filter_spec=logcat_filter_spec,
        logcat_tag_filter=logcat_tag_filter,
        logcat_package=logcat_package,
        record_screen=record_screen,
        screenrecord_bit_rate=screenrecord_bit_rate,
        screenrecord_size=screenrecord_size,
        screenrecord_segment_limit_s=screenrecord_segment_limit_s,
        retry_on_fail_clear_cache=retry_on_fail_clear_cache,
        workflow_retry_times=workflow_retry_times,
    )


@mcp.tool()
async def android_run_script(
    file_path: str,
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    name: Optional[str] = None,
    clear_logcat_first: bool = True,
    final_collect_artifacts: bool = True,
    record_screen: bool = False,
) -> dict:
    """[Deprecated] Use phone_run_script instead."""
    return await phone_run_script(
        file_path=file_path,
        device_serial=device_serial,
        out_dir=out_dir,
        name=name,
        clear_logcat_first=clear_logcat_first,
        final_collect_artifacts=final_collect_artifacts,
        record_screen=record_screen,
    )


@mcp.tool()
async def android_runlog_summarize(
    workflow_dir: str,
    run_log_file: str = "run.json",
) -> dict:
    """[Deprecated] Use phone_runlog_summarize instead."""
    return await phone_runlog_summarize(
        workflow_dir=workflow_dir,
        run_log_file=run_log_file,
    )


@mcp.tool()
async def android_recordings_list(
    out_dir: str = "./recordings",
    limit: int = 50,
) -> dict:
    """[Deprecated] Use phone_recordings_list instead."""
    return await phone_recordings_list(out_dir=out_dir, limit=limit)


@mcp.tool()
async def android_replay_recording(
    recording_key: str,
    device_serial: Optional[str] = None,
    out_dir: str = "./recordings",
    speed: float = 1.0,
) -> dict:
    """[Deprecated] Use phone_replay_recording instead."""
    return await phone_replay_recording(
        recording_key=recording_key,
        device_serial=device_serial,
        out_dir=out_dir,
        speed=speed,
    )


# =============================================================================
# Server Entry Point
# =============================================================================

def run_server(transport: str = "stdio"):
    """Run the MCP server."""
    mcp.run(transport)


if __name__ == "__main__":
    run_server()
