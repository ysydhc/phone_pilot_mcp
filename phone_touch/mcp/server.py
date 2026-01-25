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


# =============================================================================
# Server Entry Point
# =============================================================================

def run_server(transport: str = "stdio"):
    """Run the MCP server."""
    mcp.run(transport)


if __name__ == "__main__":
    run_server()
