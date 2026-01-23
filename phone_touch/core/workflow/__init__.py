"""
Workflow engine for automated test execution.

Provides:
- Script parsing (simple text format and JSON)
- Workflow document parsing
- Workflow execution
"""

from phone_touch.core.workflow.parser import (
    parse_script,
    parse_script_file,
    parse_script_text,
    workflow_to_script,
    load_workflow,
    parse_markdown_workflow,
)
from phone_touch.core.workflow.doc import (
    load_workflow_doc_text,
    parse_workflow_doc,
)

__all__ = [
    # Parser functions
    "parse_script",
    "parse_script_file",
    "parse_script_text",
    "workflow_to_script",
    "load_workflow",
    "parse_markdown_workflow",
    # Doc functions
    "load_workflow_doc_text",
    "parse_workflow_doc",
]
