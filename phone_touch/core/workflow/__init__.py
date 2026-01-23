"""
Workflow engine - Script execution and automation.

Contains:
- executor.py: Workflow step execution
- runner.py: High-level workflow utilities
- parser.py: Script file parsing (.json, .script)

Usage:
    from phone_touch.core.workflow import run_workflow, parse_script_file
    
    # Run a workflow
    result = await run_workflow(
        device_serial="xxx",
        steps=[{"type": "tap", "x": 100, "y": 200}]
    )
    
    # Parse a script file
    workflow = parse_script_file("workflow.script")
"""

from phone_touch.core.workflow.executor import run_workflow, android_run_workflow
from phone_touch.core.workflow.parser import (
    parse_script_file,
    parse_script_text,
    workflow_to_script,
    load_workflow,
)
from phone_touch.core.workflow.runner import (
    VisionCache,
    WorkflowExprError,
    workflow_eval_expr,
)

__all__ = [
    # Executor
    "run_workflow",
    "android_run_workflow",
    # Parser
    "parse_script_file",
    "parse_script_text",
    "workflow_to_script",
    "load_workflow",
    # Runner utilities
    "VisionCache",
    "WorkflowExprError",
    "workflow_eval_expr",
]
