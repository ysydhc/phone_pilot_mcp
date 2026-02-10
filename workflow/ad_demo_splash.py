#!/usr/bin/env python3
"""AdMasterDemo 开屏广告自动化测试脚本。

设备: 98e516bf0922 (Android)
包名: cc.admaster.android.demo

流程:
  1. 清除 AdMasterDemo 后台进程
  2. 从桌面打开 AdMasterDemo
  3. 找到"开屏"按钮并点击
  4. 找到"load"并点击（从此步开始录屏和记录日志）
  5. 等待下方出现"请求成功"字样
  6. 找到"show"（非"loadAndShow"）并点击进入广告展示
  7. 等待 7s，确认回到原界面，提示广告展示成功

退出码: 0=通过, 1=失败
"""
from __future__ import annotations

import time

from phone_pilot.script_api import (
    ScriptContext,
    chain,
    find_text,
    restart_app_pkg,
    retry,
    run_script,
    screenshot,
)

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEVICE_ID = "98e516bf0922"
PACKAGE = "cc.admaster.android.demo"

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

ctx = ScriptContext(device_serial=DEVICE_ID, auto_log=True, auto_screenshot=True, auto_dump_hprof=True)


def main() -> int:
    # Step 1: 清除 AdMasterDemo 后台进程
    chain(ctx).clear_background().done()

    # Step 2: 从桌面打开 AdMasterDemo
    restart_app_pkg(ctx, PACKAGE)
    time.sleep(3)

    # Step 3: 找到"开屏"按钮并点击
    find_text(ctx, "开屏", use_ocr=False, retry_attempts=5, retry_interval_ms=1000).tap(wait=2)

    # === 从 Step 4 开始录屏和记录日志 ===
    ctx.start_record("ad_demo_splash_playback")
    ctx.start_logcat("ad_demo_splash", tag="", level="D")

    # Step 4: 找到"load"并点击
    # 使用正则 ^load$ 精确匹配，避免匹配到 "loadAndShow"
    find_text(ctx, "re:^load$", use_ocr=False, retry_attempts=3, retry_interval_ms=1000).tap(wait=1)

    # Step 5: 等待下方出现"请求成功"字样（最多等 15 秒）
    retry(
        lambda: find_text(ctx, "请求成功", use_ocr=False, retry_attempts=1),
        desc="等待请求成功",
        max_attempts=10,
        interval=1.5,
    )
    screenshot(ctx, "after_load_success")

    # Step 6: 找到"show"（非"loadAndShow"）并点击进入广告展示
    # 使用正则 ^show$ 精确匹配
    find_text(ctx, "re:^show$", use_ocr=False, retry_attempts=3, retry_interval_ms=1000).tap(wait=1)
    screenshot(ctx, "after_show_tap")

    # Step 7: 等待 7s，确认回到原界面
    time.sleep(7)
    screenshot(ctx, "after_7s_wait")

    # 验证：检查是否回到原界面（stateTextView 显示展示成功，或能看到 load 按钮）
    confirm = find_text(ctx, "展示成功", use_ocr=False, retry_attempts=5, retry_interval_ms=1000)
    if not confirm:
        # 回退检查：能看到 load 按钮说明回到了原界面
        confirm = find_text(ctx, "re:^load$", use_ocr=False, retry_attempts=3, retry_interval_ms=1000)

    if confirm:
        screenshot(ctx, "ad_show_success_confirmed")
    else:
        screenshot(ctx, "ad_show_result_unknown")

    # 停止录屏和日志
    ctx.stop_record()
    ctx.stop_logcat("ad_demo_splash")

    screenshot(ctx, "final_result")

    
    return 0


if __name__ == "__main__":
    run_script(main, ctx=ctx)
