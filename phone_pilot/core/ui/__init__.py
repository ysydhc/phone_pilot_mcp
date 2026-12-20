from __future__ import annotations

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "UIChain": ("phone_pilot.core.ui.chain", "UIChain"),
    "chain": ("phone_pilot.core.ui.chain", "chain"),
    "Box": ("phone_pilot.core.ui.element", "Box"),
    "ImageElement": ("phone_pilot.core.ui.element", "ImageElement"),
    "TextElement": ("phone_pilot.core.ui.element", "TextElement"),
    "UIElement": ("phone_pilot.core.ui.element", "UIElement"),
    "UIElementList": ("phone_pilot.core.ui.element", "UIElementList"),
    "CognitiveUINode": ("phone_pilot.core.ui.graph", "CognitiveUINode"),
    "GraphNode": ("phone_pilot.core.ui.graph", "GraphNode"),
    "UIEdge": ("phone_pilot.core.ui.graph", "UIEdge"),
    "UIGraph": ("phone_pilot.core.ui.graph", "UIGraph"),
    "UIKnowledgeGraph": ("phone_pilot.core.ui.graph", "UIKnowledgeGraph"),
    "UINode": ("phone_pilot.core.ui.graph", "UINode"),
    "graph": ("phone_pilot.core.ui.graph", "graph"),
    "UIKnowledgeBase": ("phone_pilot.core.ui.knowledge_base", "UIKnowledgeBase"),
    "UINavigator": ("phone_pilot.core.ui.navigator", "UINavigator"),
    "PageFlowAssembler": ("phone_pilot.core.ui.page", "PageFlowAssembler"),
    "PageNode": ("phone_pilot.core.ui.page", "PageNode"),
    "PageSignature": ("phone_pilot.core.ui.page", "PageSignature"),
    "PageTransition": ("phone_pilot.core.ui.page", "PageTransition"),
    "SemanticProjector": ("phone_pilot.core.ui.projection", "SemanticProjector"),
    "assert_contract_events": ("phone_pilot.core.ui.projection", "assert_contract_events"),
    "compute_state_delta": ("phone_pilot.core.ui.projection", "compute_state_delta"),
    "project_page_state": ("phone_pilot.core.ui.projection", "project_page_state"),
}

__all__ = [
    "UIElement",
    "TextElement",
    "ImageElement",
    "UIElementList",
    "Box",
    "UIChain",
    "chain",
    "GraphNode",
    "UIGraph",
    "graph",
    "UINode",
    "CognitiveUINode",
    "UIEdge",
    "UIKnowledgeGraph",
    "UIKnowledgeBase",
    "UINavigator",
    "PageSignature",
    "PageNode",
    "PageTransition",
    "PageFlowAssembler",
    "SemanticProjector",
    "project_page_state",
    "compute_state_delta",
    "assert_contract_events",
]


def __getattr__(name: str):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod = importlib.import_module(target[0])
    val = getattr(mod, target[1])
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
