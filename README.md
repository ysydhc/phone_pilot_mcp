# phone_pilot - Multi-Platform Mobile Automation

多平台移动自动化框架，支持 Android 与 HarmonyOS（hmdriver2 驱动），iOS 计划中。
以 MCP (Model Context Protocol) 服务器形式对外提供能力，面向 AI Agent 生成自动化脚本。

## 安装

```bash
# 核心安装（仅 Android 支持）
pip install -e .

# 含 HarmonyOS 支持
pip install -e ".[harmony]"

# 含语言检测与翻译
pip install -e ".[vision]"

# 全部安装
pip install -e ".[all]"
```

## 架构概述

```
phone_pilot/
├── core/                    # 核心协调层
│   ├── protocols.py         # Driver 接口定义
│   ├── skills.py            # 统一技能 API
│   ├── storage.py           # 存储路径管理（.recordings/）
│   ├── run_store.py         # RunSession 运行记录管理
│   ├── resource.py          # @res: 资源缓存管理
│   ├── verify.py            # 验证引擎（多维度断言 + 证据收集）
│   ├── checkpoint.py        # 屏幕状态检查点（保存/对比）
│   └── ui/
│       ├── chain.py         # UIChain 流式 API
│       ├── graph.py         # UIGraph DAG 拓扑引擎
│       └── element.py       # UIElement 数据模型
├── extensions/              # 平台无关的扩展
│   ├── vision/              # 图像处理（模板匹配）
│   ├── ocr/                 # 文字识别（Tesseract）
│   ├── lang/                # 语言检测与翻译（可选）
│   └── diff/                # 截图对比
├── android/                 # Android 平台实现（ADB + UIAutomator）
├── harmony/                 # HarmonyOS 平台实现（hmdriver2 + HDC）
├── ios/                     # iOS 平台（计划中）
├── memory_analyze/          # 内存分析（meminfo / hprof / Activity 泄漏检测）
├── mcp/                     # MCP Server（phone_* 统一工具）
├── script_api.py            # Python 脚本编写唯一入口
└── FEATURE_MATRIX.md        # 三平台功能对照表
```

## 快速开始

### MCP 服务器启动

```bash
# 启动 MCP 服务器（stdio 传输）
phone-pilot-mcp

# 命令行调用工具
phone-pilot-call --list-tools
phone-pilot-call phone_list_devices
phone-pilot-call phone_screenshot --args '{"device_serial":"<serial>"}'
```

### MCP 工具一览

工具使用 `phone_*` 前缀，支持多平台：

```python
# 基础操作
phone_tap(device_serial, x, y, platform="android")
phone_swipe(device_serial, x1, y1, x2, y2, platform="android")
phone_screenshot(device_serial, platform="android")

# UI 查找
phone_find_element(device_serial, text_contains="设置")

# 图像/OCR
phone_find_image(device_serial, template_path="@res:icon_coin")
phone_ocr_find(device_serial, query="登录", lang="chi_sim")

# 应用管理
phone_launch_app(device_serial, package="com.example.app")
phone_force_stop(device_serial, package="com.example.app")

# 验证管道
phone_run_script(path="workflow/navigate.py")
phone_verify(device_serial, assertions='[...]')
phone_checkpoint_save(device_serial, name="before")
phone_checkpoint_diff(device_serial, name="before")
```

### Python 脚本方案（script_api）

面向非程序员的简洁 API，通过 `script_api.py` 编写自动化脚本：

```python
from phone_pilot.script_api import (
    ScriptContext, find_text, find_image, scroll_to_find,
    screenshot, retry, run_script, chain,
)

ctx = ScriptContext(
    device_serial="your_device",
    auto_screenshot=True,
    auto_dump_hprof=False,  # 脚本成功结束后自动 dump 内存快照
)

def main() -> int:
    # 清理后台并启动应用
    chain(ctx).clear_background().restart_app_pkg("com.example").wait(5).done()

    # 查找并点击文本
    find_text(ctx, "任务中心").tap(wait=3)

    # 滚动查找（支持双向搜索）
    elem = scroll_to_find(ctx, "目标文本", direction="up_down", max_count=5)
    elem.tap(wait=2)

    # 日志监控
    ctx.start_logcat("verify", tag="MyTag", level="D")
    # ... 执行操作 ...
    ctx.stop_logcat("verify")

    # 录屏
    ctx.start_record("demo")
    # ... 执行操作 ...
    ctx.stop_record()

    # 手动截图
    screenshot(ctx, "final_state")

    return 0

if __name__ == "__main__":
    run_script(main, ctx=ctx)
```

## 存储结构

所有运行时产物统一存储在 `.recordings/` 目录下（通过 `.gitignore` 排除）：

```
.recordings/
├── cache/                   # 图片缓存、SQLite DB
├── devices/                 # 设备信息
├── hprof/                   # 非脚本环境的 hprof dump
├── verify/                  # 验证报告
└── runs/                    # RunSession 脚本运行产物
    └── {script}_{git}_{ts}/
        ├── script.py        # 脚本副本
        ├── git_info.json    # Git 信息（commit, branch, dirty）
        ├── git_diff.patch   # 未提交变更
        ├── console.log      # 完整控制台日志
        ├── steps.json       # 所有步骤结果汇总
        ├── run_meta.json    # 运行元信息
        ├── screenshots/     # 步骤截图 + 手动截图
        ├── recordings/      # 录屏文件
        ├── logcat/          # Logcat 日志文件
        └── meminfo/         # 内存快照与泄漏分析
```

## HarmonyOS 支持

需要额外安装：`pip install phone-pilot[harmony]`

通过 [hmdriver2](https://github.com/codematrixer/hmdriver2) 库实现完整 UI 自动化：

- 输入操作：tap/swipe/long_press/double_click/input_text/keyevent
- 屏幕操作：screenshot、get_screen_size、screenrecord
- UI 树：dump_hierarchy、find_elements
- 应用管理：launch/stop/clear/install/uninstall
- 设备管理：unlock/screen_on/screen_off、device_info

详见 `phone_pilot/FEATURE_MATRIX.md` 获取完整三平台功能对照。

## 在 Cursor 中注册 MCP

```json
{
  "mcpServers": {
    "phone_pilot": {
      "command": "phone-pilot-mcp",
      "args": []
    }
  }
}
```

开发模式（使用 uv）：

```json
{
  "mcpServers": {
    "phone_pilot": {
      "command": "uv",
      "args": ["run", "--project", "<project_path>", "phone-pilot-mcp"],
      "cwd": "<project_path>"
    }
  }
}
```

详细配置示例见 `cursor_mcp_config.example.json`。

## 资源缓存与 @res 引用

```bash
# 添加资源（图片等）
phone-pilot-call phone_res_add --args '{"path":"phone_pilot/resource/icon_Coin.png"}'

# 通过 @res: 引用（在脚本或 MCP 中均可使用）
phone-pilot-call phone_find_image --args '{"device_serial":"<serial>","template_path":"@res:icon_coin"}'
```

资源缓存存储在 `.recordings/cache/pic/` 目录下。

## 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `PHONE_PILOT_CACHE_DIR` | 缓存根目录（设备信息、图片缓存等），设置后使用 `<值>/.recordings/` | 项目根目录 |
| `PHONE_PILOT_RECORDINGS_DIR` | RunSession 运行记录根目录 | `<cwd>/.recordings/` |
| `PHONE_PILOT_LOG_LEVEL` | 日志级别 (quiet/normal/verbose) | `normal` |
| `PHONE_PILOT_CMD_DELAY_S` | ADB/HDC 命令间延迟秒数 | `0.4` |
| `PHONE_PILOT_DISABLE_TRANSLATION` | 禁用翻译功能 | 未设置 |

## 前置条件

- Python >= 3.13
- `adb` 已安装且设备已连接授权
- HarmonyOS 支持需要 `hdc` 命令行工具

## 开发

```bash
# 安装开发依赖
pip install -e ".[all]"

# 运行测试
pytest

# 代码风格检查
ruff check .
```

---
**版本**: 0.5.0
**许可**: MIT
