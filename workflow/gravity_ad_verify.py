#!/usr/bin/env python3
"""Gravity Ad SDK 集成验证：启动 → 个人中心 → 任务中心 → 观看广告 → 验证计数器 + 内存分析。

设备: 98e516bf0922 (Android)
包名: anonymous.sns.community.gravity
退出码: 0=通过, 1=失败
"""
from __future__ import annotations

import time

from phone_pilot.script_api import (
    Box,
    ScriptContext,
    chain,
    find_image,
    find_text,
    logcat_wait_for,
    run_script,
    scroll_to_find,
)
from phone_pilot.memory_analyze import (
    capture_meminfo,
    check_activity_leak,
    diff_meminfo,
    format_diff,
    format_leak_report,
    format_meminfo,
)

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEVICE_ID = "98e516bf0922"
PACKAGE = "anonymous.sns.community.gravity"
ICON_PERSONAL = "@res:gravity_test_icon_personal"
AD_WAIT_S = 70  # 广告播放等待秒数
MEMORY_LEAK_THRESHOLD_MB = 30  # 内存增长超过此值视为可疑泄漏


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

ctx = ScriptContext(device_serial=DEVICE_ID, auto_log=True, auto_screenshot=True)


def main() -> int:
    # 准备：清后台 + 启动 App
    chain(ctx).clear_background().restart_app_pkg(PACKAGE).wait(5).done()

    # Step 1: 点击底部导航栏 → 个人中心
    icon = find_image(ctx, ICON_PERSONAL, threshold=0.55, box=Box.bottom()) \
        or find_text(ctx, "マイページ")
    icon.tap(wait=3)

    # Step 2: 开始捕获广告 SDK 日志 + 录屏
    ctx.start_logcat("ad_verify", tag="Adm-", level="D")
    ctx.start_record("ad_playback")

    # Step 3: 点击关注数（如 "12.5K"）
    find_text(ctx, r"re:^\d+(?:\.\d+)?K$").tap(wait=3)

    # ---- 内存基线：在进入任务中心前采集 ----
    mem_before = capture_meminfo(DEVICE_ID, PACKAGE)
    print(format_meminfo(mem_before, label="MEM-BEFORE"))
    if ctx.session and mem_before.get("ok"):
        ctx.session.save_meminfo("before", mem_before)

    # Step 4: 进入任务中心
    find_text(ctx, "ディリータスク").tap(wait=3)

    # Step 5: 滚动到广告区域，记录当前观看次数
    scroll_to_find(ctx, "広告")
    old_count = find_text(ctx, r"re:\d+/5回").extract(r"(\d+)/5回", int)
    if old_count == 5:
        raise RuntimeError(f"没有广告额度了: {old_count}")

    # Step 6: 点击 "広告" 右侧的 "チャレンジ" 触发广告
    find_text(ctx, "広告").right("チャレンジ").tap()

    # Step 7: 验证广告 SDK 日志（30s 内必须出现）
    result = logcat_wait_for(
        ctx, "Adm-",
        any_of=["onSuccess messageData", "onPlaybackStateChanged", "pingUrl"],
        timeout_s=30,
        clear_before=False,
    )
    if not result["ok"]:
        raise RuntimeError(f"广告加载失败: {result['missing']}")

    # Step 8: 等待广告播放完毕 + 关闭
    time.sleep(AD_WAIT_S)
    find_text(ctx, r"re:(?i)close|閉じる").tap(wait=3)

    # Step 9: 验证观看次数 +1
    scroll_to_find(ctx, "広告")
    new_count = find_text(ctx, r"re:\d+/5回").extract(r"(\d+)/5回", int)
    assert new_count == old_count + 1, f"计数器验证失败：{old_count} → {new_count}，期望 +1"

    # ---- 内存终态：广告播放完成后采集 & 对比 ----
    mem_after = capture_meminfo(DEVICE_ID, PACKAGE)
    print(format_meminfo(mem_after, label="MEM-AFTER"))
    if ctx.session and mem_after.get("ok"):
        ctx.session.save_meminfo("after", mem_after)

    if mem_before.get("ok") and mem_after.get("ok"):
        mem_diff = diff_meminfo(mem_before, mem_after)
        print(format_diff(mem_diff, threshold_mb=MEMORY_LEAK_THRESHOLD_MB))
        if ctx.session:
            ctx.session.save_meminfo("diff", mem_diff)

    # ---- Activity 泄漏检测：GC → 等 5s → 二次验证 ----
    hprof_dir = str(ctx.session.meminfo_dir) if ctx.session else None
    leak_report = check_activity_leak(
        DEVICE_ID, PACKAGE,
        gc_wait_s=5.0,
        save_hprof=True,
        hprof_out_dir=hprof_dir,
    )
    print(format_leak_report(leak_report))
    if ctx.session:
        ctx.session.save_meminfo("leak_report", leak_report)

    ctx.stop_record()
    ctx.stop_logcat("ad_verify")
    return 0


if __name__ == "__main__":
    run_script(main, ctx=ctx)
