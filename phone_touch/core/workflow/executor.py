"""
Workflow Executor - Core workflow execution engine.
工作流执行器 - 核心工作流执行引擎。

This module provides the workflow execution engine that can run
structured workflows across different platforms.

For backward compatibility, this re-exports from the original implementation.
Future versions may implement platform-agnostic execution.
"""

from __future__ import annotations

# Re-export from existing implementation
from android_tool.workflow_executor import android_run_workflow

# Alias for platform-agnostic naming
run_workflow = android_run_workflow

__all__ = [
    "android_run_workflow",
    "run_workflow",
]
