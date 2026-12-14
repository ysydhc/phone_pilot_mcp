"""Unified runtime governance configuration and dynamic feature switches.

统一运行时治理配置与动态降级开关中心（零第三方依赖）。

Resolution priority (highest -> lowest):
1. Explicit function arguments (kwargs)
2. Environment variables (`PHONE_PILOT_*`)
3. JSON config files:
   - Project `pp_profile.json` -> `"governance"` object
   - Explicit `$PHONE_PILOT_CONFIG_FILE`
   - `~/.cache/phone_pilot/config.json`
   - `~/.config/phone_pilot/config.json`
4. Safe built-in defaults
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import time
from typing import Any, Optional

_TRUTHY = frozenset({"1", "true", "yes", "on", "y"})
_FALSY = frozenset({"0", "false", "no", "off", "n"})

_CONFIG_CACHE_TTL_S: float = 5.0
_cached_cfg: Optional[tuple[float, str, dict[str, Any]]] = None


def invalidate_config_cache() -> None:
    """Clear cached file configuration (primarily for tests and hot reload)."""
    global _cached_cfg
    _cached_cfg = None


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in _TRUTHY:
            return True
        if s in _FALSY:
            return False
    return default


def _parse_float(val: Any, default: float) -> float:
    if val is None or val == "":
        return default
    try:
        v = float(val)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


def _parse_int(val: Any, default: int) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def _read_json_best_effort(path: pathlib.Path) -> Optional[dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _cache_base_dir() -> pathlib.Path:
    xdg = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        return pathlib.Path(xdg).expanduser()
    return pathlib.Path.home() / ".cache"


def load_governance_config(cwd: Optional[pathlib.Path] = None) -> dict[str, Any]:
    """Load merged governance config dict from disk with short TTL caching."""
    global _cached_cfg
    now = time.monotonic()
    env_cfg = (os.environ.get("PHONE_PILOT_CONFIG_FILE") or "").strip()
    env_prof = (os.environ.get("PHONE_PILOT_PP_PROFILE") or "").strip()
    eff_cwd = str(cwd) if cwd is not None else ""
    cache_sig = f"{env_cfg}|{env_prof}|{eff_cwd}"

    if _cached_cfg is not None:
        ts, sig, data = _cached_cfg
        if sig == cache_sig and (now - ts) < _CONFIG_CACHE_TTL_S:
            return data

    merged: dict[str, Any] = {}

    # 1. ~/.config/phone_pilot/config.json (lowest file priority)
    try:
        xdg_cfg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
        cfg_root = (
            pathlib.Path(xdg_cfg).expanduser()
            if xdg_cfg
            else (pathlib.Path.home() / ".config")
        )
        raw = _read_json_best_effort(cfg_root / "phone_pilot" / "config.json")
        if raw:
            gov = raw.get("governance") if isinstance(raw.get("governance"), dict) else raw
            merged = _merge_dict(merged, gov)
    except Exception:
        pass

    # 2. ~/.cache/phone_pilot/config.json (sandbox-friendly user config)
    try:
        raw = _read_json_best_effort(_cache_base_dir() / "phone_pilot" / "config.json")
        if raw:
            gov = raw.get("governance") if isinstance(raw.get("governance"), dict) else raw
            merged = _merge_dict(merged, gov)
    except Exception:
        pass

    # 3. Explicit PHONE_PILOT_CONFIG_FILE
    if env_cfg:
        raw = _read_json_best_effort(pathlib.Path(env_cfg).expanduser())
        if raw:
            gov = raw.get("governance") if isinstance(raw.get("governance"), dict) else raw
            merged = _merge_dict(merged, gov)

    # 4. Project pp_profile.json -> "governance" block
    prof_candidates: list[pathlib.Path] = []
    if env_prof:
        prof_candidates.append(pathlib.Path(env_prof).expanduser())
    try:
        base_cwd = pathlib.Path(cwd) if cwd is not None else pathlib.Path.cwd()
        prof_candidates.append(base_cwd / "pp_profile.json")
        prof_candidates.append(base_cwd / ".recordings" / "pp_profile.json")
    except Exception:
        pass
    for cand in prof_candidates:
        raw = _read_json_best_effort(cand)
        if raw and isinstance(raw.get("governance"), dict):
            merged = _merge_dict(merged, raw["governance"])

    _cached_cfg = (now, cache_sig, merged)
    return merged


def _cfg_lookup(section: str, key: str, default: Any = None) -> Any:
    cfg = load_governance_config()
    if section:
        sec = cfg.get(section)
        if isinstance(sec, dict) and key in sec:
            return sec[key]
    if key in cfg:
        return cfg[key]
    return default


# ---------------------------------------------------------------------------
# Master Kill-Switch
# ---------------------------------------------------------------------------


def is_governance_enabled() -> bool:
    """Return True unless master governance switch is explicitly disabled."""
    env_val = os.environ.get("PHONE_PILOT_GOVERNANCE_ENABLED")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, True)
    cfg_val = _cfg_lookup("", "enabled", None)
    if cfg_val is None:
        cfg_val = _cfg_lookup("governance", "enabled", None)
    return _parse_bool(cfg_val, True)


# ---------------------------------------------------------------------------
# Pillar 1: Recording Duration Fuse & Orphan Guard
# ---------------------------------------------------------------------------


def get_max_record_duration_s(explicit: Optional[float] = None) -> float:
    """Maximum recording duration in seconds (default 300s; <= 0 means unlimited)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    if not is_governance_enabled():
        return 0.0
    env_val = os.environ.get("PHONE_PILOT_MAX_RECORD_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 300.0))
    cfg_val = _cfg_lookup("recording", "max_duration_s", 300.0)
    return max(0.0, _parse_float(cfg_val, 300.0))


def is_record_orphan_guard_enabled(explicit: Optional[bool] = None) -> bool:
    """Whether out-of-process parent-death watchdog is enabled for screen recording."""
    if explicit is not None:
        return bool(explicit)
    if not is_governance_enabled():
        return False
    env_val = os.environ.get("PHONE_PILOT_RECORD_ORPHAN_GUARD")
    if env_val is None or env_val.strip() == "":
        env_val = os.environ.get("PHONE_PILOT_ORPHAN_GUARD")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, True)
    return _parse_bool(_cfg_lookup("recording", "orphan_guard", True), True)


def get_android_max_segments(
    explicit: Optional[int] = None,
    *,
    segment_s: int = 180,
    max_duration_s: Optional[float] = None,
) -> int:
    """Maximum chained Android screenrecord segments (default derived from max_duration_s or 4; 0 = unlimited)."""
    if explicit is not None:
        return max(0, _parse_int(explicit, 0))
    if not is_governance_enabled():
        return 0
    env_val = os.environ.get("PHONE_PILOT_ANDROID_MAX_SEGMENTS")
    if env_val is not None and env_val.strip() != "":
        return max(0, _parse_int(env_val, 4))
    cfg_val = _cfg_lookup("recording", "android_max_segments", None)
    if cfg_val is not None:
        return max(0, _parse_int(cfg_val, 4))
    eff_max_dur = (
        max_duration_s
        if max_duration_s is not None
        else get_max_record_duration_s()
    )
    if eff_max_dur > 0 and segment_s > 0:
        return max(1, int(math.ceil(eff_max_dur / float(segment_s))))
    return 0


# ---------------------------------------------------------------------------
# Pillar 2: iOS WDA Controlled Workspace, Idle TTL & Log Cap
# ---------------------------------------------------------------------------


def get_wda_workspace_dir(explicit: Optional[str | pathlib.Path] = None) -> pathlib.Path:
    """Controlled root directory for WDA DerivedData, xctestrun, heartbeats, and capped logs."""
    if explicit is not None and str(explicit).strip():
        return pathlib.Path(explicit).expanduser().resolve()
    env_val = (os.environ.get("PHONE_PILOT_WDA_DIR") or "").strip()
    if env_val:
        return pathlib.Path(env_val).expanduser().resolve()
    cfg_val = _cfg_lookup("wda", "workspace_dir", None)
    if isinstance(cfg_val, str) and cfg_val.strip():
        return pathlib.Path(cfg_val.strip()).expanduser().resolve()
    env_home = (os.environ.get("PHONE_PILOT_HOME") or "").strip()
    if env_home:
        return (pathlib.Path(env_home).expanduser() / "wda").resolve()
    return (_cache_base_dir() / "phone_pilot" / "wda").resolve()


def get_wda_derived_data_dir(
    workspace_dir: Optional[str | pathlib.Path] = None,
) -> pathlib.Path:
    """Fixed `-derivedDataPath` passed to `xcodebuild test-without-building`."""
    return get_wda_workspace_dir(workspace_dir) / "DerivedData"


def get_wda_runtime_dir(
    workspace_dir: Optional[str | pathlib.Path] = None,
) -> pathlib.Path:
    """Directory storing WDA `.xctestrun`, `.meta.json`, `.heartbeat`, and capped `.log`."""
    return get_wda_workspace_dir(workspace_dir) / "runtime"


def get_wda_idle_ttl_s(explicit: Optional[float] = None) -> float:
    """WDA idle auto-reclaim timeout in seconds (default 3600s = 60m; 0 = disabled)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    if not is_governance_enabled():
        return 0.0
    env_val = os.environ.get("PHONE_PILOT_WDA_IDLE_TTL_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 3600.0))
    return max(0.0, _parse_float(_cfg_lookup("wda", "idle_ttl_s", 3600.0), 3600.0))


def get_wda_max_age_s(explicit: Optional[float] = None) -> float:
    """Maximum total lifetime for a background WDA Runner session (default 14400s = 4h; 0 = disabled)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    if not is_governance_enabled():
        return 0.0
    env_val = os.environ.get("PHONE_PILOT_WDA_MAX_AGE_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 14400.0))
    return max(0.0, _parse_float(_cfg_lookup("wda", "max_age_s", 14400.0), 14400.0))


def get_wda_log_max_bytes(explicit_mb: Optional[float] = None) -> int:
    """Maximum WDA log file size in bytes (default 10 MB; 0 = unlimited)."""
    if explicit_mb is not None:
        mb = max(0.0, _parse_float(explicit_mb, 0.0))
        return int(mb * 1024 * 1024)
    if not is_governance_enabled():
        return 0
    env_val = os.environ.get("PHONE_PILOT_WDA_LOG_MAX_MB")
    if env_val is not None and env_val.strip() != "":
        mb = max(0.0, _parse_float(env_val, 10.0))
        return int(mb * 1024 * 1024)
    mb = max(0.0, _parse_float(_cfg_lookup("wda", "log_max_mb", 10.0), 10.0))
    return int(mb * 1024 * 1024)


# ---------------------------------------------------------------------------
# Pillar 3: RunStore / .recordings Quota & Auto GC
# ---------------------------------------------------------------------------


def is_auto_gc_enabled(explicit: Optional[bool] = None) -> bool:
    """Whether automatic throttled GC runs on RunSession lifecycle boundaries."""
    if explicit is not None:
        return bool(explicit)
    if not is_governance_enabled():
        return False
    env_val = os.environ.get("PHONE_PILOT_AUTO_GC")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, True)
    return _parse_bool(_cfg_lookup("storage", "auto_gc", True), True)


def get_gc_interval_s(explicit: Optional[float] = None) -> float:
    """Minimum seconds between automatic GC runs on the same recordings root (default 1800s)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    env_val = os.environ.get("PHONE_PILOT_GC_INTERVAL_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 1800.0))
    return max(
        0.0, _parse_float(_cfg_lookup("storage", "gc_interval_s", 1800.0), 1800.0)
    )


def get_gc_empty_ttl_hours(explicit: Optional[float] = None) -> float:
    """Minimum age in hours before an incomplete/empty run directory is purged (default 2.0h; 0 = disabled)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    env_val = os.environ.get("PHONE_PILOT_GC_EMPTY_TTL_HOURS")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 2.0))
    return max(
        0.0, _parse_float(_cfg_lookup("storage", "empty_ttl_hours", 2.0), 2.0)
    )


def get_gc_max_days(explicit: Optional[float] = None) -> float:
    """Maximum retention age in days for completed runs (default 7.0d; 0 = disabled)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    env_val = os.environ.get("PHONE_PILOT_GC_MAX_DAYS")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 7.0))
    return max(0.0, _parse_float(_cfg_lookup("storage", "max_age_days", 7.0), 7.0))


def get_gc_max_total_mb(
    explicit: Optional[float] = None,
    *,
    scope: str = "single",
) -> float:
    """Maximum total size in MB before LRU eviction (default 1024 MB per repo, 2048 MB global; 0 = disabled)."""
    if explicit is not None:
        return max(0.0, _parse_float(explicit, 0.0))
    default_mb = 2048.0 if scope == "global" else 1024.0
    env_val = os.environ.get("PHONE_PILOT_GC_MAX_TOTAL_MB")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, default_mb))
    key = "max_global_mb" if scope == "global" else "max_total_mb"
    cfg_val = _cfg_lookup("storage", key, None)
    if cfg_val is None and scope == "global":
        cfg_val = _cfg_lookup("storage", "max_total_mb", None)
    return max(0.0, _parse_float(cfg_val, default_mb))


def get_gc_min_keep_runs(explicit: Optional[int] = None) -> int:
    """Minimum number of most-recent completed runs spared from age-based eviction per root (default 3)."""
    if explicit is not None:
        return max(0, _parse_int(explicit, 0))
    env_val = os.environ.get("PHONE_PILOT_GC_MIN_KEEP_RUNS")
    if env_val is not None and env_val.strip() != "":
        return max(0, _parse_int(env_val, 3))
    return max(0, _parse_int(_cfg_lookup("storage", "min_keep_runs", 3), 3))


# ---------------------------------------------------------------------------
# Pillar 4: MCP Lazy Loading, Lifecycle Watchdog & Idle Memory Trim
# ---------------------------------------------------------------------------


def is_eager_imports_enabled() -> bool:
    """Rollback switch: when True, preloads vision/diff/ocr/script_api at startup like legacy <=v0.16."""
    env_val = os.environ.get("PHONE_PILOT_EAGER_IMPORTS")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, False)
    return _parse_bool(_cfg_lookup("mcp", "eager_imports", False), False)


def is_mcp_watchdog_enabled() -> bool:
    """Whether MCP stdio server monitors parent-death / stdin hangup for zero-orphan exit."""
    if not is_governance_enabled():
        return False
    env_val = os.environ.get("PHONE_PILOT_MCP_WATCHDOG")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, True)
    return _parse_bool(_cfg_lookup("mcp", "watchdog", True), True)


def get_mcp_idle_gc_s() -> float:
    """Seconds of MCP inactivity before purging in-memory caches and releasing malloc pages (default 300s)."""
    if not is_governance_enabled():
        return 0.0
    env_val = os.environ.get("PHONE_PILOT_MCP_IDLE_GC_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 300.0))
    return max(0.0, _parse_float(_cfg_lookup("mcp", "idle_gc_s", 300.0), 300.0))


def get_mcp_max_idle_s() -> float:
    """Optional ultra-long idle auto-exit threshold in seconds (default 0 = disabled)."""
    if not is_governance_enabled():
        return 0.0
    env_val = os.environ.get("PHONE_PILOT_MCP_MAX_IDLE_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.0, _parse_float(env_val, 0.0))
    return max(0.0, _parse_float(_cfg_lookup("mcp", "max_idle_s", 0.0), 0.0))


def get_mcp_eof_grace_s() -> float:
    """Grace period in seconds after stdin EOF / parent death before forced MCP exit (default 5.0s)."""
    env_val = os.environ.get("PHONE_PILOT_MCP_EOF_GRACE_S")
    if env_val is not None and env_val.strip() != "":
        return max(0.5, _parse_float(env_val, 5.0))
    return max(0.5, _parse_float(_cfg_lookup("mcp", "eof_grace_s", 5.0), 5.0))


__all__ = [
    "invalidate_config_cache",
    "load_governance_config",
    "is_governance_enabled",
    "get_max_record_duration_s",
    "is_record_orphan_guard_enabled",
    "get_android_max_segments",
    "get_wda_workspace_dir",
    "get_wda_derived_data_dir",
    "get_wda_runtime_dir",
    "get_wda_idle_ttl_s",
    "get_wda_max_age_s",
    "get_wda_log_max_bytes",
    "is_auto_gc_enabled",
    "get_gc_interval_s",
    "get_gc_empty_ttl_hours",
    "get_gc_max_days",
    "get_gc_max_total_mb",
    "get_gc_min_keep_runs",
    "is_eager_imports_enabled",
    "is_mcp_watchdog_enabled",
    "get_mcp_idle_gc_s",
    "get_mcp_max_idle_s",
    "get_mcp_eof_grace_s",
]
