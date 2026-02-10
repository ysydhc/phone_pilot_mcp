## 目标

- 明确 `phone_pilot` MCP 的定位：**面向客户端开发的自动化测试/验收执行器**
- 让外部 AI 能理解“可创建并执行 workflow、可替代人工进行验证”的核心意图
- 统一“输入 → steps → 执行产物”的表达，降低接入成本

---

## 基本信息

- 技能名称：`<skill_name>`
- 适用场景：`客户端自动化测试` / `回归验证` / `验收脚本执行`
- 目标平台：`Android`（iOS/HarmonyOS 规划中）
- 接入方式：`Cursor MCP` / `stdio` / `HTTP`
- 核心能力：
  - 基础操作（截图/点击/滑动/输入/按键）
  - UI 查询（控件树/文字/OCR/图片）
  - workflow 创建与执行（可保存 run.json + artifacts）
  - 录制/回放（monkey 脚本）
- 输出产物：`recordings/` 下的截图、logcat、workflow 运行信息
- 依赖设备：真机或模拟器（需 `adb` 可见）
- 前置条件：`adb` 已安装、USB 调试已授权、目标 App 可安装/可启动

---

## 推荐提示词模板

```
你是 phone_pilot MCP 的调用器，目标是替代人工完成客户端测试验证。
请将用户需求转换为可执行的 workflow steps，并优先使用 workflow 执行。
当信息不足时，请提出最多 2 个关键问题。
```

**提示词示例 1：生成 workflow**
```
把下面的测试目标变成可执行 steps：
“启动设置，截图并导出 logcat，保存产物。”
```

**提示词示例 2：优先用 workflow + 失败兜底**
```
将目标转为 workflow steps；如果步骤失败，请添加 screenshot/logcat_dump 作为兜底。
```

**提示词示例 3：按需提问**
```
如果缺少 app 包名或页面文案，请只问 1-2 个最关键的问题。
```

**提示词示例 4：带断言与等待**
```
请补充必要的 wait_for / assert，确保步骤可验证且可回归。
```

**提示词示例 5：偏好稳定启动**
```
优先使用 launch_using_profile / launch_from_home 启动应用，避免依赖桌面图标位置。
```

---

## 工具调用约定（核心能力清单）

### 设备/基础

- `android_list_devices(...)`
- `android_wake_and_unlock(...)`
- `android_lock_screen(...)`
- `android_screenshot(...)`
- `android_logcat_clear(...)`
- `android_logcat_dump(...)`
- `android_collect_artifacts(...)`
- `android_wait_for(...)`
- `android_assert(...)`

### UI 查找/交互

- `phone_find_element(...)` — UI 树查找（替代原 android_find_on_screen）
- `phone_find_image(...)` — 图片模板匹配
- `phone_ocr_find(...)` — OCR 文字查找
- `phone_tap(...)` — 坐标点击
- `phone_swipe(...)` — 滑动
- `android_ui_dump(...)` — 导出 UI 树 XML
- `android_element_query(...)` — 高级元素查询
- `android_element_exists(...)` — 元素存在检查
- `android_ocr_find_on_screen(...)` — OCR 找字
- ~~`android_find_and_tap`~~ — 已删除，请组合 find + tap
- ~~`android_find_multi_stage`~~ — 已删除

### 应用管理/启动

- `android_launch_app(...)`
- `android_force_stop(...)`
- `android_clear_background_processes(...)`
- `android_launch_from_home(...)`
- `android_launch_profiles_list(...)`
- `android_launch_using_profile(...)`

### 验证管道（新增，重点）

- `phone_run_script(path, device_serial, platform, repo_path?, change_description?)` — 执行 Python 工作流脚本（返回结构化结果 + 可选代码变更记录）
- `phone_verify(device_serial, assertions, platform, evidence_dir?, repo_path?)` — 批量验证断言（UI/日志/内存/性能/截图对比），文本参数支持 `re:` 正则
- `phone_checkpoint_save(device_serial, name, platform)` — 保存屏幕状态检查点
- `phone_checkpoint_diff(device_serial, name, platform)` — 对比当前屏幕与检查点差异

### 工作流（旧版）

- ~~`android_run_workflow(...)`~~ — 已删除
- ~~`android_run_workflow_from_doc(...)`~~ — 已删除
- ~~`android_parse_workflow_doc(...)`~~ — 已删除
- ~~`android_run_script(...)`~~ — 请使用 `phone_run_script`
- ~~`android_convert_script(...)`~~ — 已删除
- `android_screenshot_baseline(...)`
- `android_screenshot_compare(...)` — 推荐使用 `phone_checkpoint_diff`

---

## Workflow 可用步骤（Step Types）

以下为 LLM 可生成的主要 `steps.type` 值（与运行时支持保持一致）：

- `reset_home`
- `restart_app`
- `open_deeplink`
- `sleep`
- `tap`
- `input_text`
- `find_text_and_tap_button`
- `screenshot`
- `collect_artifacts`
- `replay_recording`
- `if`
- `elif`
- `else`
- `repeat`
- `break`
- `continue`
- `set_vars`
- `assert`
- `wait_for_logcat`
- `wait_for`
- `assert_element_exists`
- `assert_element_not_exists`
- `assert_activity`
- `assert_screenshot_match`
- `save_baseline`
- `launch_from_home`
- `ensure_launch`
- `force_stop`
- `clear_background_processes`
- `key`
- `keyevent`
- `find_on_screen`
- `find_image_on_screen`
- `find_multi_stage`
- `wait_for_ui`
- `wait_for_focus`
- `tap_search_bar`
- `logcat_clear`
- `logcat_dump`
- `trigger_gc`
- `dump_hprof`
- `diff_hprof`
- `analyze_hprof`
- `capture_meminfo`
- `analyze_bitmaps`
- `heapprofd_session`
- `import_hprof`
- `set_options`
- `element_not_exists`
- `logcat_contains`
- `screenshot_match`
- `swipe`

### 录制/回放类

- `android_record_start(...)`
- `android_record_stop(...)`
- `android_replay_recording(...)`
  
### 录制管理/查询

- `android_recordings_list(...)`
- `android_recordings_get(...)`
- `android_recordings_rename(...)`

---

## 输入输出规范

**输入：**

- `device_serial`（可选，未指定时自动选择）
- `task_text`（自然语言任务描述）
- `out_dir`（可选，默认 `recordings_root` 规则）

**输出：**

- `steps`（可执行的步骤数组）
- `questions`（需要用户补充的信息）
- `artifacts`（截图/日志/索引文件路径）

---

## 示例（2-3 种类型）

### 示例 1：基础冒烟验证（通用可跑）

```json
{
  "name": "basic_smoke_check",
  "steps": [
    { "type": "logcat_clear" },
    { "type": "screenshot", "name": "home_screen" },
    { "type": "collect_artifacts", "name": "smoke_artifacts", "include_screenshot": true }
  ]
}
```

### 示例 2：工具调用链（真实设备可跑）

```python
# 1) 列出设备
android_list_devices()

# 2) 截图（无需解锁也可执行）
android_screenshot(device_serial="SERIAL", name="device_screen")

# 3) 导出 logcat
android_logcat_dump(device_serial="SERIAL", name="boot_log", lines=200)
```

### 示例 3：设置页搜索（需中文系统）

```json
{
  "name": "settings_search",
  "steps": [
    { "type": "launch_from_home", "query": "设置" },
    { "type": "tap_search_bar" },
    { "type": "input_text", "text": "开发者选项" },
    { "type": "tap", "query": "开发者选项" },
    { "type": "screenshot", "name": "developer_options" }
  ]
}
```

---

## 失败处理建议

- 设备未连接：直接返回错误，提醒 `adb devices` 检查
- LLM 失败：提示检查 `OPENAI_API_KEY` / `OLLAMA_BASE_URL`
- 识别失败：提示使用 `template_path` 或开启 `ocr_fallback`

---

## .env 配置（建议）

```
PHONE_TOUCH_CACHE_DIR=/path/to/cache_root
OPENAI_API_KEY=your-key
OPENAI_BASE_URL=https://api.openai.com
OPENAI_MODEL=gpt-4o
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5
```

