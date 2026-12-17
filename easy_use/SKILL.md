# phone-pilot 自动化技能指引（统一 SSoT 入口）

> **提示**：本目录保留基础示例脚本 [example_script.py](example_script.py) 以兼容历史引用。
>
> 请按使用场景直接读取仓库内权威文档与源码定义（`v0.12.0+`）：
>
> 1. **仓库门面与快速开始**：[../README.md](../README.md)
> 2. **跨端能力成熟度矩阵（Android / HarmonyOS / iOS）**：[../phone_pilot/FEATURE_MATRIX.md](../phone_pilot/FEATURE_MATRIX.md)
> 3. **MCP 工具与 `script_api` 接口定义**：[../phone_pilot/mcp/server.py](../phone_pilot/mcp/server.py)、[../phone_pilot/script_api/__init__.py](../phone_pilot/script_api/__init__.py)
> 4. **项目零侵入配置契约（`pp_profile.v2` + `acceptance_profile.v1`）**：[../phone_pilot/core/pp_profile.py](../phone_pilot/core/pp_profile.py)、[../phone_pilot/core/acceptance_profile.py](../phone_pilot/core/acceptance_profile.py)
>
> ### 常见签名防坑提醒
> - `ScriptContext` 中 `auto_screenshot`、`auto_log`、`auto_meminfo` 默认均为 `False`，`auto_report`、`popup_guard`、`clear_logcat_on_start` 默认为 `True`；
> - 跨平台等待并点击请优先使用 `tap_when_ready(ctx, text="...", timeout_s=10)`；旧版 `wait_for_*` 系列函数当前首参为 `device_serial: str`（而非 `ctx`）且仅限 Android。
