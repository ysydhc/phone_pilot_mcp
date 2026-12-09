"""Language utilities (detection/translation)."""

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "detect_language": ("phone_pilot.extensions.lang.translate", "detect_language"),
    "translate_text": ("phone_pilot.extensions.lang.translate", "translate_text"),
    "translate_candidates": ("phone_pilot.extensions.lang.translate", "translate_candidates"),
    "get_synonyms": ("phone_pilot.extensions.lang.translate", "get_synonyms"),
    "record_synonym": ("phone_pilot.extensions.lang.translate", "record_synonym"),
}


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

__all__ = [
    "detect_language",
    "translate_text",
    "translate_candidates",
    "get_synonyms",
    "record_synonym",
]
