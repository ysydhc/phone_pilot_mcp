<!-- 项目核心目标 -->
## 项目战略目标
- **主要价值：** 为客户端开发提供一个开箱即用的 PC（Mac）控制手机设备的通道，可以无缝嵌入到开发流程中，节省开发者的重复工作。
- **架构原则：** 整体采用脚本+技能的架构，两者相互隔离，即可以通过脚本控制设备执行已封装好的重复任务，也可以通过技能命令直接控制设备执行某些任务。
- **包名：** `phone-pilot`（Python 包名 `phone_pilot`）
- **非功能性需求：**
    - **性能：** 核心接口的 95% 响应时间 < 1000ms。

## 开发环境与工作流

### 一些需要遵守的规则
- 全程使用中文进行输出
- 在调试程序遇到错误的情况下，优先到本地的实现里面去找，而不是创建新的函数或者文件
- Data shape: device-related MCP tools and stored JSON use device_serial as the primary identifier.
- Remove unused parameters directly; note the reason in changes.
- Public methods must have bilingual (CN/EN) docstrings; remove unused params.
- 生成的最终文件或者接口返回的数据，务必做到简单明了，没有冗余信息
- 无限兜底执行规则: 当用户要求"无限兜底"或"执行到底"时，你必须自行判断并连续执行所有可行兜底方案与验证，直到没有可用方案为止；禁止反复向用户确认或让用户选择。
- 修改 README.md 时确保内容完整准确。

### 环境设置
- **包管理器**: 使用 `uv` 进行依赖管理和虚拟环境创建。
- **环境变量**: 所有配置通过环境变量管理。参考 `.env` 文件和 README.md 环境变量表。
- **依赖管理**: 项目依赖在 `pyproject.toml` 中声明。核心依赖 3 个必装，可选依赖通过 extras 安装（`harmony`/`vision`/`all`）。

### 核心命令
- **安装依赖**: `pip install -e ".[all]"`
- **运行测试**: `pytest`
- **代码风格检查**: `ruff check .`
- **启动 MCP 服务器**: `phone-pilot-mcp`

## 代码规范与设计原则

### 代码风格
- **类型提示**: 所有函数、方法参数和返回值必须有类型提示。
- **文档字符串**: 公共模块、类、函数及方法使用 Google 风格的双语文档字符串。
- **命名规范**: 
  - 变量/函数: `snake_case`
  - 类: `PascalCase`
  - 常量: `UPPER_SNAKE_CASE`
  - 环境变量: `PHONE_PILOT_*` 前缀

### 设计约束
- **错误处理**: 使用自定义异常类，避免裸露的 `except:`。
- **可选依赖**: 使用 lazy import + 友好报错，不让缺少可选依赖导致核心功能不可用。
- **控制台输出**: 分级日志（quiet/normal/verbose），默认只显示关键步骤摘要。

## 测试策略
- **测试位置**: 测试文件在 `tests/` 目录下，文件名以 `test_` 开头。
- **运行**: `pytest`
- **覆盖**: 新功能或 Bug 修复必须包含测试用例。

## 协作与版本控制

### Git 工作流
- **分支策略**: `feature/<描述>` / `bugfix/<描述>`
- **提交信息**: Conventional Commits 格式

---
**最后更新**: 2026-02-10
**维护者**: [ysydhc]
