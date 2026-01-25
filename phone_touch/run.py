#!/usr/bin/env python3
"""
MCP Tool Test Runner - 直接测试 MCP 工具
Usage: uv run python -m phone_touch.run
"""

import asyncio
import json
from typing import Any

# =============================================================================
# 配置 - 修改这里
# =============================================================================

DEVICE = "emulator-5554"  # 设备序列号 (adb devices)
OUT_DIR = "./recordings"   # 输出目录

# =============================================================================
# 工具导入
# =============================================================================

from phone_touch.mcp.server import (
    # 设备
    phone_list_devices, phone_screenshot, phone_get_screen_size, phone_get_current_activity,
    # 输入
    phone_tap, phone_swipe, phone_long_press, phone_input_text, phone_keyevent,
    # UI
    phone_find_element, phone_find_and_tap,
    # 图像/OCR
    phone_find_image, phone_find_image_and_tap, phone_ocr_find,
    # 应用
    phone_launch_app, phone_force_stop, phone_list_packages,
    # 截图对比
    phone_compare_screenshot,
    # 工作流
    phone_run_workflow, phone_run_script, phone_run_workflow_from_doc,
    phone_runlog_summarize, phone_workflow_docs_list, phone_recordings_list,
)


def pp(result: Any) -> None:
    """Pretty print (截断长字符串)"""
    if isinstance(result, dict):
        r = {k: (v[:80] + f"...({len(v)})" if isinstance(v, str) and len(v) > 100 else v) 
             for k, v in result.items()}
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(result)


async def run(coro) -> Any:
    """运行并打印结果"""
    result = await coro
    pp(result)
    return result


# =============================================================================
# 测试函数 - 修改 main() 来测试
# =============================================================================

async def main():
    """取消注释想要运行的代码"""
    
    # === 设备信息 ===
    # await run(phone_list_devices())
    # await run(phone_get_screen_size(DEVICE))
    # await run(phone_get_current_activity(DEVICE))
    
    # === 截图 ===
    # await run(phone_screenshot(DEVICE, save_path="./test.png"))
    
    # === 输入 ===
    # await run(phone_tap(DEVICE, x=540, y=1200))
    # await run(phone_swipe(DEVICE, x1=540, y1=1500, x2=540, y2=500))
    # await run(phone_long_press(DEVICE, x=540, y=1200))
    # await run(phone_input_text(DEVICE, text="hello"))
    # await run(phone_keyevent(DEVICE, keycode="KEYCODE_HOME"))
    # await run(phone_keyevent(DEVICE, keycode="KEYCODE_BACK"))
    
    # === UI 查找 ===
    # await run(phone_find_element(DEVICE, text="设置"))
    # await run(phone_find_element(DEVICE, text_contains="设置"))
    # await run(phone_find_and_tap(DEVICE, query="设置"))
    
    # === OCR ===
    # await run(phone_ocr_find(DEVICE, query="设置", lang="chi_sim"))
    
    # === 图像匹配 ===
    # await run(phone_find_image(DEVICE, template_path="./template.png"))
    # await run(phone_find_image_and_tap(DEVICE, template_path="./template.png"))
    
    # === 应用 ===
    # await run(phone_list_packages(DEVICE))
    # await run(phone_launch_app(DEVICE, package="com.android.settings"))
    # await run(phone_force_stop(DEVICE, package="com.android.settings"))
    
    # === 工作流 ===
    # await run(phone_run_workflow(
    #     device_serial=DEVICE,
    #     name="test",
    #     steps=[
    #         {"type": "restart_app", "package": "com.android.settings"},
    #         {"type": "sleep", "seconds": 2},
    #         {"type": "screenshot", "name": "home"},
    #     ],
    # ))
    
    # await run(phone_run_script(file_path="./workflow/xxx.json", device_serial=DEVICE))
    # await run(phone_run_workflow_from_doc(doc_path="./recordings/workflow_docs/xxx.md", device_serial=DEVICE))
    
    # === 录制管理 ===
    # await run(phone_recordings_list())
    # await run(phone_workflow_docs_list())
    
    # === 默认 ===
    await run(phone_list_devices())


if __name__ == "__main__":
    asyncio.run(main())
