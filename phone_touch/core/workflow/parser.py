"""
Script Parser - Convert human-readable scripts to JSON workflows.
脚本解析器 - 将人类可读的脚本转换为 JSON 工作流。

Supports:
- .script format: Human-readable workflow definition
- .json format: Structured workflow definition

For backward compatibility, this re-exports from the original implementation.
"""

from __future__ import annotations

# Re-export from existing implementation
from android_tool.script_parser import (
    parse_script_file,
    parse_script_text,
    workflow_to_script,
    load_workflow,
)

__all__ = [
    "parse_script_file",
    "parse_script_text",
    "workflow_to_script",
    "load_workflow",
]
