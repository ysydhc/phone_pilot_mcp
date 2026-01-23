"""
Android UI automation utilities.

Provides UIAutomator integration and UI element interaction.
"""

from phone_touch.android.ui.automator import (
    UINode,
    dump_ui_xml,
    parse_uiautomator_nodes,
    pick_scrollable_bounds,
    ui_signature,
    find_nodes,
)

__all__ = [
    "UINode",
    "dump_ui_xml",
    "parse_uiautomator_nodes",
    "pick_scrollable_bounds",
    "ui_signature",
    "find_nodes",
]
