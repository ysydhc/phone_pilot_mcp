"""
Core module - Platform-agnostic coordination layer.

Contains:
- Protocol definitions (Driver interfaces)
- Driver factory (auto-detect platform and create drivers)
- Skills API (combines Driver + Extension)
- Workflow engine
- Storage utilities
"""

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    # Protocols
    "InputDriver": ("phone_pilot.core.protocols", "InputDriver"),
    "ScreenDriver": ("phone_pilot.core.protocols", "ScreenDriver"),
    "UIDriver": ("phone_pilot.core.protocols", "UIDriver"),
    "AppDriver": ("phone_pilot.core.protocols", "AppDriver"),
    "DeviceDriver": ("phone_pilot.core.protocols", "DeviceDriver"),
    # Factory
    "create_driver": ("phone_pilot.core.driver_factory", "create_driver"),
    "detect_device": ("phone_pilot.core.driver_factory", "detect_device"),
    "create_driver_auto": ("phone_pilot.core.driver_factory", "create_driver_auto"),
    # UI Node
    "UINode": ("phone_pilot.core.ui_node", "UINode"),
    "collect_ui_texts": ("phone_pilot.core.ui_node", "collect_ui_texts"),
    # Skills
    "DeviceSkills": ("phone_pilot.core.skills", "DeviceSkills"),
    # Storage
    "now_dirname": ("phone_pilot.core.storage", "now_dirname"),
    "ensure_abs": ("phone_pilot.core.storage", "ensure_abs"),
    "iso_now": ("phone_pilot.core.storage", "iso_now"),
    "safe_name": ("phone_pilot.core.storage", "safe_name"),
    "index_path": ("phone_pilot.core.storage", "index_path"),
    "write_json": ("phone_pilot.core.storage", "write_json"),
    "read_json": ("phone_pilot.core.storage", "read_json"),
    "append_jsonl": ("phone_pilot.core.storage", "append_jsonl"),
    "fold_index_records": ("phone_pilot.core.storage", "fold_index_records"),
    "load_recording_by_key": ("phone_pilot.core.storage", "load_recording_by_key"),
    "infer_start_context": ("phone_pilot.core.storage", "infer_start_context"),
    "now_ts": ("phone_pilot.core.storage", "now_ts"),
    # Healing experience
    "HealingExperienceStore": ("phone_pilot.core.healing_experience", "HealingExperienceStore"),
    "HealingRecord": ("phone_pilot.core.healing_experience", "HealingRecord"),
    # Resource cache
    "RES_PREFIX": ("phone_pilot.core.resource", "RES_PREFIX"),
    "is_res_ref": ("phone_pilot.core.resource", "is_res_ref"),
    "resolve_res_ref": ("phone_pilot.core.resource", "resolve_res_ref"),
    "resolve_or_cache_path": ("phone_pilot.core.resource", "resolve_or_cache_path"),
    "resource_cache_dir": ("phone_pilot.core.resource", "resource_cache_dir"),
    "resource_index_path": ("phone_pilot.core.resource", "resource_index_path"),
    "res_add": ("phone_pilot.core.resource", "res_add"),
    "res_update": ("phone_pilot.core.resource", "res_update"),
    "res_delete": ("phone_pilot.core.resource", "res_delete"),
    "res_get": ("phone_pilot.core.resource", "res_get"),
    "res_list": ("phone_pilot.core.resource", "res_list"),
    "res_resolve": ("phone_pilot.core.resource", "res_resolve"),
    # Device lease & lock
    "DeviceLeaseManager": ("phone_pilot.core.device_lease", "DeviceLeaseManager"),
    "LockInfo": ("phone_pilot.core.device_lease", "LockInfo"),
    "acquire_device_lock": ("phone_pilot.core.device_lease", "acquire_device_lock"),
    "device_lease": ("phone_pilot.core.device_lease", "device_lease"),
    "get_device_lock_status": ("phone_pilot.core.device_lease", "get_device_lock_status"),
    "release_device_lock": ("phone_pilot.core.device_lease", "release_device_lock"),
    "renew_device_lock": ("phone_pilot.core.device_lease", "renew_device_lock"),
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
    # Protocols
    "InputDriver",
    "ScreenDriver",
    "UIDriver",
    "AppDriver",
    "DeviceDriver",
    # Factory
    "create_driver",
    "detect_device",
    "create_driver_auto",
    # UI Node
    "UINode",
    "collect_ui_texts",
    # Skills
    "DeviceSkills",
    # Storage
    "now_dirname",
    "ensure_abs",
    "iso_now",
    "safe_name",
    "index_path",
    "write_json",
    "read_json",
    "append_jsonl",
    "fold_index_records",
    "load_recording_by_key",
    "infer_start_context",
    "now_ts",
    # Healing experience
    "HealingExperienceStore",
    "HealingRecord",
    # Resource cache
    "RES_PREFIX",
    "is_res_ref",
    "resolve_res_ref",
    "resolve_or_cache_path",
    "resource_cache_dir",
    "resource_index_path",
    "res_add",
    "res_update",
    "res_delete",
    "res_get",
    "res_list",
    "res_resolve",
    # Device lease & lock
    "DeviceLeaseManager",
    "LockInfo",
    "acquire_device_lock",
    "device_lease",
    "get_device_lock_status",
    "release_device_lock",
    "renew_device_lock",
]
