"""Extended MCP tools for Streaming DSL Exploration, Pure-Graphic Icon Detection, and Replan-Aware Smart Wait."""

from __future__ import annotations

import asyncio
from typing import Any

from phone_pilot.mcp._helpers import _resolve_device_serial, get_driver
from phone_pilot.mcp.server import mcp


def _parse_roi_str(roi: str) -> tuple[int, int, int, int] | None:
    s = (roi or "").strip()
    if not s or s.lower() in ("full", "auto", "none"):
        return None
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"Invalid roi {roi!r}; expected 'x1,y1,x2,y2'")
    x1, y1, x2, y2 = (int(float(v)) for v in parts)
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Invalid roi bounds {roi!r}; expected x2>x1 and y2>y1")
    return (x1, y1, x2, y2)


@mcp.tool()
async def phone_detect_icons(
    device_serial: str = "",
    platform: str = "auto",
    roi: str = "",
    max_icons: int = 12,
    exclude_uia_elements: bool = True,
) -> dict[str, Any]:
    """零大模型（0-LLM）端侧纯图形无字图标检测（<25ms 识别 Canvas/广告/H5 上的 ×、菜单、更多等纯像素图标）。
    Zero-LLM fast geometric icon detector for textless graphic buttons on Canvas, WebView, and ad overlays.
    """
    resolved, plat, err = _resolve_device_serial(device_serial or None, platform)
    if err:
        return err
    serial = resolved or ""
    plat_str = plat or "android"

    def _run() -> dict[str, Any]:
        from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons
        from phone_pilot.mcp._page_state_tools import _collect_page_elements

        roi_box = _parse_roi_str(roi)
        drv = get_driver(serial, plat_str)
        existing: list[dict[str, Any]] = []
        if exclude_uia_elements:
            try:
                existing, _, _ = _collect_page_elements(drv, allow_ocr_fallback=False)
            except Exception:
                existing = []
        png_bytes = drv.screen.screenshot()
        if not png_bytes or len(png_bytes) < 64:
            return {
                "ok": False,
                "error": "screenshot_unavailable",
                "device_serial": serial,
                "platform": plat_str,
            }
        icons = detect_pure_graphic_icons(
            bytes(png_bytes),
            existing_elements=existing,
            roi=roi_box,
            max_icons=max_icons,
        )
        return {
            "ok": True,
            "device_serial": serial,
            "platform": plat_str,
            "icon_count": len(icons),
            "icons": icons,
        }

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "device_serial": serial, "platform": plat_str}


@mcp.tool()
async def phone_smart_wait(
    duration_ms: int = 3000,
    device_serial: str = "",
    platform: str = "auto",
    prefer_stream: bool = False,
    auto_dismiss_popup: bool = False,
) -> dict[str, Any]:
    """带视频动态区豁免与突发弹窗即时中断的智能等待（基于 FrameRing + BackgroundReplanMonitor）。
    Smart wait backed by FrameRing + ReplanWatch: exempts playing video rectangles while interrupting
    immediately if an unexpected popup or close icon appears in a static screen region.
    """
    resolved, plat, err = _resolve_device_serial(device_serial or None, platform)
    if err:
        return err
    serial = resolved or ""
    plat_str = plat or "android"

    def _run() -> dict[str, Any]:
        from phone_pilot.extensions.vision.replan_watch import smart_wait_with_replan

        drv = get_driver(serial, plat_str)
        out = smart_wait_with_replan(
            drv,
            max(0.05, float(duration_ms) / 1000.0),
            prefer_stream=prefer_stream,
            auto_dismiss_popup=auto_dismiss_popup,
        )
        out["device_serial"] = serial
        out["platform"] = plat_str
        return out

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "device_serial": serial, "platform": plat_str}


@mcp.tool()
async def phone_stream_explore(
    goal: str,
    device_serial: str = "",
    platform: str = "auto",
    max_rounds: int = 5,
    include_screenshot: bool = True,
    speculative_done: bool = False,
) -> dict[str, Any]:
    """内生流式行级 DSL 开放探索引擎：边流式生成边执行首行动作（~600ms TTFA），内置过期熔断并自动沉淀 0-LLM 回放步骤。
    Endogenous streaming line-by-line DSL explorer with mid-stream stale-plan abort, SafetyGate,
    optional speculative step_done overlap, and automatic 0-LLM semantic locator solidification.
    """
    if not goal or not goal.strip():
        return {"ok": False, "error": "goal_required"}
    resolved, plat, err = _resolve_device_serial(device_serial or None, platform)
    if err:
        return err
    serial = resolved or ""
    plat_str = plat or "android"

    try:
        from phone_pilot.extensions.streaming_explorer import StreamingDSLExplorer

        drv = await asyncio.to_thread(get_driver, serial, plat_str)
        explorer = StreamingDSLExplorer(drv, device_serial=serial, platform=plat_str)
        res = await explorer.run_goal(
            goal.strip(),
            max_rounds=max_rounds,
            include_screenshot=include_screenshot,
            speculative_done=speculative_done,
        )
        res["device_serial"] = serial
        res["platform"] = plat_str
        return res
    except Exception as exc:
        return {"ok": False, "error": str(exc), "device_serial": serial, "platform": plat_str}


__all__ = [
    "phone_detect_icons",
    "phone_smart_wait",
    "phone_stream_explore",
]
