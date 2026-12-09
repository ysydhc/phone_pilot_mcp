"""
phone_pilot - Multi-platform mobile automation framework.

Supports Android, iOS, and HarmonyOS through unified interfaces.

Architecture:
- core/: Platform-agnostic coordination (protocols, storage, run session)
- extensions/: Platform-agnostic capabilities (vision, ocr, diff)
- android/: Android platform implementation
- harmony/: HarmonyOS platform implementation
- ios/: iOS platform implementation
- mcp/: MCP Server with phone_* tools
- memory_analyze/: Memory profiling and leak detection

Usage:
    # Script API (recommended for automation scripts)
    from phone_pilot.script_api import (
        ScriptContext, find_text, find_image, screenshot,
        run_script, retry, chain,
    )
    ctx = ScriptContext(device_serial="your_device")
    find_text(ctx, "Settings").tap()

    # Driver-level API
    from phone_pilot.android import AndroidDriver
    driver = AndroidDriver("device_serial")
    driver.input.tap(100, 200)

    # MCP Server (for AI agent integration)
    # Start: phone-pilot-mcp
"""

__version__ = "0.17.0"

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "DeviceSkills": ("phone_pilot.core.skills", "DeviceSkills"),
    "DeviceDriver": ("phone_pilot.core.protocols", "DeviceDriver"),
    "AndroidDriver": ("phone_pilot.android.driver", "AndroidDriver"),
    "HarmonyDriver": ("phone_pilot.harmony", "HarmonyDriver"),
    "res_add": ("phone_pilot.core.resource", "res_add"),
    "res_update": ("phone_pilot.core.resource", "res_update"),
    "res_delete": ("phone_pilot.core.resource", "res_delete"),
    "res_get": ("phone_pilot.core.resource", "res_get"),
    "res_list": ("phone_pilot.core.resource", "res_list"),
    "res_resolve": ("phone_pilot.core.resource", "res_resolve"),
    "resolve_res_ref": ("phone_pilot.core.resource", "resolve_res_ref"),
    "resolve_or_cache_path": ("phone_pilot.core.resource", "resolve_or_cache_path"),
}


def __getattr__(name: str):
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    try:
        mod = importlib.import_module(target[0])
        val = getattr(mod, target[1])
    except ImportError:
        if name == "HarmonyDriver":
            val = None
        else:
            raise
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))


__all__ = [
    "__version__",
    "DeviceSkills",
    "DeviceDriver",
    "AndroidDriver",
    "HarmonyDriver",
    "res_add",
    "res_update",
    "res_delete",
    "res_get",
    "res_list",
    "res_resolve",
    "resolve_res_ref",
    "resolve_or_cache_path",
]

# Emergency rollback switch: restore legacy eager imports when PHONE_PILOT_EAGER_IMPORTS=1
from phone_pilot.core.runtime_config import is_eager_imports_enabled as _is_eager_imports_enabled  # noqa: E402

if _is_eager_imports_enabled():
    for _sym in __all__:
        if _sym != "__version__":
            __getattr__(_sym)
    try:
        import phone_pilot.extensions.diff.screenshot as _eager_diff  # noqa: F401
        import phone_pilot.extensions.vision.template as _eager_tpl  # noqa: F401
    except Exception:
        pass
