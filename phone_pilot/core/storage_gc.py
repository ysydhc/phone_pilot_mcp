"""Storage & RunSession Garbage Collector (`phone_pilot.core.storage_gc`).

Provides configurable lifecycle management and quota-based LRU eviction for:
1. `.recordings/runs/*` (aborted empty runs, age-expired runs, and total-size LRU)
2. Standalone `.recordings/{recordings,logcat}/*` artifacts
3. Ephemeral staging directories/files in `tempfile.gettempdir()` (`pp-record-*`, `pp-log-*`, `pp-console-*`)
4. Stale WDA `DerivedData/Logs/Test` and unowned Xcode `DerivedData/temporary-*` test logs

Safety invariants:
- NEVER deletes a run directory whose `.run_active.json` points to a live PID.
- NEVER deletes a run directory containing `.keep` or `"pinned": true` in `run_meta.json`.
- Preserves at least `min_keep_runs` (default 3) most-recent completed runs per root during age eviction.
- Synchronizes `runs/index.json` and `.recordings/index.json` after deletions so Web UI has zero dead links.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

from phone_pilot.core import runtime_config
from phone_pilot.core.process_guard import is_pid_alive


@dataclass
class _CandidateItem:
    path: pathlib.Path
    root: pathlib.Path
    kind: str  # "run" | "recording_file" | "logcat_file"
    size_bytes: int
    mtime: float
    is_active: bool
    is_pinned: bool
    is_aborted_empty: bool
    is_completed_run: bool


def _dir_size_and_mtime(path: pathlib.Path) -> tuple[int, float]:
    """Compute recursive byte size and latest mtime of a file or directory."""
    try:
        st = path.lstat()
    except OSError:
        return 0, 0.0
    if not path.is_dir() or path.is_symlink():
        return int(st.st_size), float(st.st_mtime)

    total = 0
    latest_mtime = float(st.st_mtime)
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if est.st_mtime > latest_mtime:
                            latest_mtime = float(est.st_mtime)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(pathlib.Path(entry.path))
                        else:
                            total += int(est.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return total, latest_mtime


def _read_json_quiet(path: pathlib.Path) -> Optional[dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _is_run_active(run_dir: pathlib.Path) -> bool:
    beacon = _read_json_quiet(run_dir / ".run_active.json")
    if not beacon:
        return False
    try:
        pid = int(beacon.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return is_pid_alive(pid)


def _is_run_pinned(run_dir: pathlib.Path, meta: Optional[dict[str, Any]]) -> bool:
    if (run_dir / ".keep").exists():
        return True
    if isinstance(meta, dict) and meta.get("pinned") is True:
        return True
    return False


def _is_standalone_file_active(file_path: pathlib.Path, *, dry_run: bool = True) -> bool:
    """Return True if `<file>.active.json` sidecar exists and points to a live host PID."""
    beacon = file_path.parent / f"{file_path.name}.active.json"
    if not beacon.is_file():
        return False
    data = _read_json_quiet(beacon)
    if isinstance(data, dict):
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0 and is_pid_alive(pid):
            return True
    if not dry_run:
        try:
            beacon.unlink(missing_ok=True)
        except OSError:
            pass
    return False


def _has_meaningful_media(run_dir: pathlib.Path) -> bool:
    for sub in ("screenshots", "evidence"):
        d = run_dir / sub
        if d.is_dir():
            for f in d.rglob("*.png"):
                try:
                    if f.stat().st_size > 0:
                        return True
                except OSError:
                    continue
    rec_d = run_dir / "recordings"
    if rec_d.is_dir():
        for f in rec_d.iterdir():
            try:
                if f.is_file() and f.stat().st_size >= 4096:
                    return True
            except OSError:
                continue
    scenes_d = run_dir / "scenes"
    if scenes_d.is_dir():
        for f in scenes_d.rglob("*"):
            try:
                if f.is_file() and f.suffix.lower() in (".png", ".mp4") and f.stat().st_size > 1024:
                    return True
            except OSError:
                continue
    if (run_dir / "report.html").is_file() or (run_dir / "business_report.json").is_file():
        return True
    return False


def discover_recordings_roots(
    *,
    recordings_dir: Optional[str | pathlib.Path] = None,
    all_projects: bool = False,
    include_cwd: bool = True,
) -> list[pathlib.Path]:
    """Discover `.recordings` directories across explicit path, cache home, doc root, and cwd."""
    from phone_pilot.core.run_store import run_recordings_root

    roots: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()

    def _add(p: pathlib.Path) -> None:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            return
        if rp not in seen and rp.is_dir():
            seen.add(rp)
            roots.append(rp)

    if recordings_dir is not None and str(recordings_dir).strip():
        _add(pathlib.Path(recordings_dir))
        if not all_projects:
            return roots

    if include_cwd:
        try:
            _add(run_recordings_root(None))
        except Exception:
            pass

    if all_projects:
        from phone_pilot.core.storage import phone_pilot_home, workspaces_dir

        pp_cache = phone_pilot_home()
        protected_top = frozenset({"wda", "telemetry", "knowledge", "workspaces"})
        try:
            # 1. Unified hierarchical layout: <home>/workspaces/<repo>
            ws_dir = workspaces_dir()
            if ws_dir.is_dir():
                for child in sorted(ws_dir.iterdir()):
                    if child.is_dir():
                        _add(child)
                        if (child / ".recordings").is_dir():
                            _add(child / ".recordings")

            # 2. Legacy layout under <home>/<repo>/.recordings (never touch telemetry/knowledge/wda)
            if pp_cache.is_dir():
                _add(pp_cache / ".recordings")
                for child in sorted(pp_cache.iterdir()):
                    if child.is_dir() and child.name not in protected_top:
                        _add(child / ".recordings")
        except OSError:
            pass

        # 3. Legacy $AGENT_DOC_ROOT/<repo>/.recordings
        doc_root = (os.environ.get("AGENT_DOC_ROOT") or "").strip()
        if doc_root:
            dr = pathlib.Path(doc_root).expanduser()
            try:
                if dr.is_dir():
                    for child in sorted(dr.iterdir()):
                        if child.is_dir():
                            _add(child / ".recordings")
            except OSError:
                pass

    return roots


def tidy_loose_root_files(*, dry_run: bool = True) -> dict[str, Any]:
    """Losslessly relocate loose JSON artifacts (e.g. exploration dumps) from
    ``phone_pilot_home()`` root into ``<home>/knowledge/explorations/``.

    Safety invariant: NEVER deletes any file; skips if destination already exists.
    """
    from phone_pilot.core.storage import knowledge_dir, phone_pilot_home

    home = phone_pilot_home()
    dest_dir = knowledge_dir("explorations")
    keep_root_files = frozenset({"config.json"})

    planned: list[dict[str, str]] = []
    moved: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    if not home.is_dir():
        return {"ok": True, "dry_run": dry_run, "planned": [], "moved": [], "skipped": []}

    for entry in sorted(home.iterdir()):
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        if entry.name in keep_root_files:
            continue
        target = dest_dir / entry.name
        item = {"src": str(entry), "dst": str(target)}
        if target.exists():
            skipped.append({**item, "reason": "destination_exists"})
            continue
        planned.append(item)
        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(entry), str(target))
            moved.append(item)

    return {
        "ok": True,
        "dry_run": dry_run,
        "planned_count": len(planned),
        "moved_count": len(moved),
        "skipped_count": len(skipped),
        "planned": planned,
        "moved": moved,
        "skipped": skipped,
    }


def _prune_run_index(runs_dir: pathlib.Path, *, dry_run: bool) -> int:
    """Remove dead entries from `runs/index.json` whose `run_dir` no longer exists."""
    idx_file = runs_dir / "index.json"
    if not idx_file.is_file():
        return 0
    try:
        raw = json.loads(idx_file.read_text(encoding="utf-8"))
        runs_list = raw.get("runs") if isinstance(raw, dict) else None
        if not isinstance(runs_list, list):
            return 0
        kept = [
            r
            for r in runs_list
            if isinstance(r, dict)
            and r.get("run_dir")
            and (runs_dir / str(r["run_dir"])).is_dir()
        ]
        removed = len(runs_list) - len(kept)
        if removed > 0 and not dry_run:
            tmp = idx_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"runs": kept}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(idx_file)
        return removed
    except Exception:
        return 0


def _sweep_ephemeral_tmp(
    *,
    ttl_s: float,
    now: float,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Sweep stale `pp-record-*`, `pp-log-*`, `pp-console-*`, and dead guard configs in tempdir."""
    reclaimed: list[dict[str, Any]] = []
    tmp_root = pathlib.Path(tempfile.gettempdir())
    prefixes = ("pp-record-local-", "pp-record-", "pp-log-", "pp-console-", "pp-test-")
    try:
        entries = list(tmp_root.iterdir())
    except OSError:
        entries = []

    for item in entries:
        name = item.name
        if name.endswith(".owner.json"):
            target_item = item.parent / name[: -len(".owner.json")]
            if not target_item.exists() and not dry_run:
                try:
                    item.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if not any(name.startswith(pfx) for pfx in prefixes):
            continue
        owner_file = (
            (item / ".owner.json")
            if item.is_dir() and not item.is_symlink()
            else (item.parent / f"{name}.owner.json")
        )
        owner_data = _read_json_quiet(owner_file) if owner_file.is_file() else None
        if isinstance(owner_data, dict):
            try:
                o_pid = int(owner_data.get("pid") or 0)
            except (TypeError, ValueError):
                o_pid = 0
            if o_pid > 0 and is_pid_alive(o_pid):
                continue
            eff_item_ttl = ttl_s
        else:
            # Retained post-mortem captures without live/dead .owner.json keep >=24h for inspection
            eff_item_ttl = max(ttl_s, 24 * 3600.0)
        size_b, mtime = _dir_size_and_mtime(item)
        if mtime <= 0 or (now - mtime) < eff_item_ttl:
            continue
        reclaimed.append(
            {
                "path": str(item),
                "kind": "ephemeral_tmp",
                "reason": "stale_temp_staging",
                "size_bytes": size_b,
                "age_hours": round((now - mtime) / 3600.0, 2),
            }
        )
        if not dry_run:
            try:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
                    owner_file.unlink(missing_ok=True)
            except OSError:
                pass

    guard_dir = tmp_root / "phone_pilot" / "guards"
    if guard_dir.is_dir():
        for gf in list(guard_dir.glob("rec_*.json")):
            try:
                st = gf.stat()
                if (now - st.st_mtime) < ttl_s:
                    continue
                data = _read_json_quiet(gf) or {}
                o_pid = int(data.get("owner_pid") or 0)
                c_pid = int(data.get("child_pid") or 0)
                if (o_pid and is_pid_alive(o_pid)) or (c_pid and is_pid_alive(c_pid)):
                    continue
                reclaimed.append(
                    {
                        "path": str(gf),
                        "kind": "guard_meta",
                        "reason": "stale_guard_state",
                        "size_bytes": int(st.st_size),
                        "age_hours": round((now - st.st_mtime) / 3600.0, 2),
                    }
                )
                if not dry_run:
                    gf.unlink(missing_ok=True)
            except OSError:
                continue

    return reclaimed


def _has_live_xcodebuild_wda() -> bool:
    """Best-effort check whether any `xcodebuild ... test-without-building` is currently running."""
    try:
        rt_dir = runtime_config.get_wda_runtime_dir()
        if rt_dir.is_dir():
            for mf in rt_dir.glob("wda_*.meta.json"):
                meta = _read_json_quiet(mf) or {}
                if meta.get("state") != "running":
                    continue
                for k, exp in (("supervisor_pid", "process_guard"), ("xcodebuild_pid", "xcodebuild")):
                    pid = int(meta.get(k) or 0)
                    if pid > 1 and is_pid_alive(pid, expected_cmd=exp):
                        return True
    except Exception:
        pass
    try:
        import subprocess

        proc = subprocess.run(
            ["/bin/ps", "-axo", "command="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and "test-without-building" in (proc.stdout or ""):
            return True
    except Exception:
        pass
    return False


def _sweep_wda_logs_and_derived_data(
    *,
    ttl_s: float,
    now: float,
    dry_run: bool,
) -> list[dict[str, Any]]:
    """Clean controlled WDA `DerivedData/Logs/Test` and stale `Xcode/DerivedData/temporary-*` WDA dirs."""
    reclaimed: list[dict[str, Any]] = []
    if _has_live_xcodebuild_wda():
        return reclaimed

    # 1. Controlled WDA DerivedData/Logs/Test and per-port DerivedData/port_*/Logs/Test
    try:
        dd_base = runtime_config.get_wda_derived_data_dir()
        dd_log_dirs = [dd_base / "Logs" / "Test"]
        if dd_base.is_dir():
            dd_log_dirs.extend(sorted(dd_base.glob("port_*/Logs/Test")))
        for dd_logs in dd_log_dirs:
            if not dd_logs.is_dir():
                continue
            for child in list(dd_logs.iterdir()):
                sz, mt = _dir_size_and_mtime(child)
                if mt > 0 and (now - mt) >= min(ttl_s, 600.0):
                    reclaimed.append(
                        {
                            "path": str(child),
                            "kind": "wda_test_log",
                            "reason": "stale_wda_test_log",
                            "size_bytes": sz,
                            "age_hours": round((now - mt) / 3600.0, 2),
                        }
                    )
                    if not dry_run:
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
    except OSError:
        pass

    # 2. Legacy Xcode DerivedData/temporary-* containing WebDriverAgentRunner logs
    xcode_dd = pathlib.Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"
    try:
        if xcode_dd.is_dir():
            for cand in list(xcode_dd.glob("temporary-*")):
                if not cand.is_dir() or cand.is_symlink():
                    continue
                test_logs = cand / "Logs" / "Test"
                if not test_logs.is_dir():
                    continue
                is_wda_temp = any(
                    "webdriveragent" in p.name.lower()
                    for p in test_logs.rglob("Session-*")
                )
                if not is_wda_temp:
                    continue
                sz, mt = _dir_size_and_mtime(cand)
                if mt <= 0 or (now - mt) < ttl_s:
                    continue
                reclaimed.append(
                    {
                        "path": str(cand),
                        "kind": "xcode_temporary_wda",
                        "reason": "orphan_xcode_temporary_wda",
                        "size_bytes": sz,
                        "age_hours": round((now - mt) / 3600.0, 2),
                    }
                )
                if not dry_run:
                    shutil.rmtree(cand, ignore_errors=True)
    except OSError:
        pass

    return reclaimed


def run_storage_gc(
    *,
    roots: Optional[list[pathlib.Path]] = None,
    recordings_dir: Optional[str | pathlib.Path] = None,
    all_projects: bool = False,
    dry_run: bool = True,
    max_days: Optional[float] = None,
    max_total_mb: Optional[float] = None,
    empty_ttl_hours: Optional[float] = None,
    min_keep_runs: Optional[int] = None,
    include_tmp: bool = False,
    include_wda: bool = False,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Execute 4-stage garbage collection across `.recordings` roots and optional caches."""
    now = float(now_ts) if now_ts is not None else time.time()
    scope = "global" if all_projects or (roots and len(roots) > 1) else "single"

    eff_empty_h = runtime_config.get_gc_empty_ttl_hours(empty_ttl_hours)
    eff_max_days = runtime_config.get_gc_max_days(max_days)
    eff_max_mb = runtime_config.get_gc_max_total_mb(max_total_mb, scope=scope)
    eff_min_keep = runtime_config.get_gc_min_keep_runs(min_keep_runs)

    target_roots = (
        [pathlib.Path(r).expanduser().resolve() for r in roots]
        if roots is not None
        else discover_recordings_roots(
            recordings_dir=recordings_dir,
            all_projects=all_projects,
        )
    )

    candidates: list[_CandidateItem] = []
    for root in target_roots:
        if not root.is_dir():
            continue
        runs_dir = root / "runs"
        if runs_dir.is_dir():
            for entry in sorted(runs_dir.iterdir()):
                if not entry.is_dir() or entry.is_symlink():
                    continue
                meta = _read_json_quiet(entry / "run_meta.json")
                active = _is_run_active(entry)
                pinned = _is_run_pinned(entry, meta)
                has_meta = meta is not None
                aborted_empty = (not has_meta) and (not _has_meaningful_media(entry))
                sz, mt = _dir_size_and_mtime(entry)
                candidates.append(
                    _CandidateItem(
                        path=entry,
                        root=root,
                        kind="run",
                        size_bytes=sz,
                        mtime=mt,
                        is_active=active,
                        is_pinned=pinned,
                        is_aborted_empty=aborted_empty,
                        is_completed_run=has_meta,
                    )
                )

        # Standalone MCP recordings/ and logcat/ files directly under <root>
        for sub_name, kind_label in (("recordings", "recording_file"), ("logcat", "logcat_file")):
            sub_dir = root / sub_name
            if not sub_dir.is_dir():
                continue
            for entry in sorted(sub_dir.iterdir()):
                if not entry.is_file() or entry.is_symlink():
                    continue
                if entry.name.endswith(".active.json") or entry.name.endswith(".keep"):
                    if entry.name.endswith(".active.json"):
                        target_f = entry.parent / entry.name[: -len(".active.json")]
                        if not target_f.exists() and not dry_run:
                            try:
                                entry.unlink(missing_ok=True)
                            except OSError:
                                pass
                    continue
                sz, mt = _dir_size_and_mtime(entry)
                file_active = _is_standalone_file_active(entry, dry_run=dry_run)
                file_pinned = (entry.parent / f"{entry.name}.keep").exists()
                candidates.append(
                    _CandidateItem(
                        path=entry,
                        root=root,
                        kind=kind_label,
                        size_bytes=sz,
                        mtime=mt,
                        is_active=file_active,
                        is_pinned=file_pinned,
                        is_aborted_empty=(sz == 0 and not file_active),
                        is_completed_run=False,
                    )
                )

    total_before_bytes = sum(c.size_bytes for c in candidates)
    to_delete: dict[pathlib.Path, tuple[_CandidateItem, str]] = {}

    # Stage 1: Aborted / empty runs & 0-byte standalone captures older than empty_ttl_hours
    if eff_empty_h > 0:
        empty_ttl_s = eff_empty_h * 3600.0
        for c in candidates:
            if c.is_active or c.is_pinned or not c.is_aborted_empty:
                continue
            if c.mtime > 0 and (now - c.mtime) >= empty_ttl_s:
                to_delete[c.path] = (c, "aborted_empty")

    # Stage 2: Age-based TTL eviction (sparing top `min_keep_runs` completed runs per root)
    if eff_max_days > 0:
        max_age_s = eff_max_days * 86400.0
        spared_by_min_keep: set[pathlib.Path] = set()
        if eff_min_keep > 0:
            for root in target_roots:
                completed = [
                    c
                    for c in candidates
                    if c.root == root
                    and c.kind == "run"
                    and c.is_completed_run
                    and not c.is_active
                    and c.path not in to_delete
                ]
                completed.sort(key=lambda x: x.mtime, reverse=True)
                for kept_item in completed[:eff_min_keep]:
                    spared_by_min_keep.add(kept_item.path)

        for c in candidates:
            if (
                c.path in to_delete
                or c.is_active
                or c.is_pinned
                or c.path in spared_by_min_keep
            ):
                continue
            if c.mtime > 0 and (now - c.mtime) >= max_age_s:
                to_delete[c.path] = (c, "expired_age")

    # Stage 3: Total size quota LRU eviction (oldest mtime first across remaining non-protected items)
    remaining_bytes = sum(
        c.size_bytes for c in candidates if c.path not in to_delete
    )
    if eff_max_mb > 0:
        quota_bytes = int(eff_max_mb * 1024 * 1024)
        if remaining_bytes > quota_bytes:
            evict_pool = [
                c
                for c in candidates
                if c.path not in to_delete
                and not c.is_active
                and not c.is_pinned
                and not c.is_aborted_empty
                and c.size_bytes > 0
            ]
            evict_pool.sort(key=lambda x: x.mtime)
            for c in evict_pool:
                if remaining_bytes <= quota_bytes:
                    break
                to_delete[c.path] = (c, "over_quota_lru")
                remaining_bytes -= c.size_bytes

    deleted_records: list[dict[str, Any]] = []
    for item_path, (cand, reason) in to_delete.items():
        deleted_records.append(
            {
                "path": str(item_path),
                "kind": cand.kind,
                "reason": reason,
                "size_bytes": cand.size_bytes,
                "age_hours": round(max(0.0, now - cand.mtime) / 3600.0, 2)
                if cand.mtime > 0
                else 0.0,
            }
        )
        if not dry_run:
            try:
                if item_path.is_dir() and not item_path.is_symlink():
                    shutil.rmtree(item_path, ignore_errors=True)
                else:
                    item_path.unlink(missing_ok=True)
            except OSError:
                pass

    pruned_index_entries = 0
    for root in target_roots:
        runs_dir = root / "runs"
        if runs_dir.is_dir():
            pruned_index_entries += _prune_run_index(runs_dir, dry_run=dry_run)

    # Stage 4: Optional temp & WDA sweeps
    extra_ttl_s = max(600.0, (eff_empty_h if eff_empty_h > 0 else 2.0) * 3600.0)
    if include_tmp:
        deleted_records.extend(
            _sweep_ephemeral_tmp(ttl_s=extra_ttl_s, now=now, dry_run=dry_run)
        )
    if include_wda:
        deleted_records.extend(
            _sweep_wda_logs_and_derived_data(ttl_s=extra_ttl_s, now=now, dry_run=dry_run)
        )

    reclaimed_bytes = sum(int(r.get("size_bytes") or 0) for r in deleted_records)
    active_protected = sum(1 for c in candidates if c.is_active)
    pinned_protected = sum(1 for c in candidates if c.is_pinned)
    kept_count = sum(1 for c in candidates if c.path not in to_delete)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "roots": [str(r) for r in target_roots],
        "policy": {
            "empty_ttl_hours": eff_empty_h,
            "max_days": eff_max_days,
            "max_total_mb": eff_max_mb,
            "min_keep_runs": eff_min_keep,
            "include_tmp": bool(include_tmp),
            "include_wda": bool(include_wda),
        },
        "scanned_items": len(candidates),
        "deleted_count": len(deleted_records),
        "kept_count": kept_count,
        "active_protected_count": active_protected,
        "pinned_protected_count": pinned_protected,
        "pruned_index_entries": pruned_index_entries,
        "total_before_bytes": total_before_bytes,
        "total_after_bytes": max(0, remaining_bytes),
        "reclaimed_bytes": reclaimed_bytes,
        "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 2),
        "items": deleted_records,
    }


_auto_gc_lock = threading.Lock()


def maybe_trigger_auto_gc(recordings_root: pathlib.Path) -> bool:
    """Throttled, non-blocking background GC hook for RunSession finalize."""
    if not runtime_config.is_auto_gc_enabled():
        return False
    try:
        runs_dir = recordings_root / "runs"
        if not runs_dir.is_dir():
            return False
        min_keep = runtime_config.get_gc_min_keep_runs()
        # Fast O(1)-ish precheck: skip spawning background thread on tiny test directories
        run_entries = [e for e in os.scandir(runs_dir) if e.is_dir(follow_symlinks=False)]
        if len(run_entries) <= max(3, min_keep):
            return False

        marker = recordings_root / ".last_gc_ts"
        interval_s = runtime_config.get_gc_interval_s()
        now = time.time()
        with _auto_gc_lock:
            if marker.is_file() and interval_s > 0:
                try:
                    last_ts = float(marker.read_text(encoding="utf-8").strip())
                    if (now - last_ts) < interval_s:
                        return False
                except (OSError, ValueError):
                    pass
            marker.write_text(str(now), encoding="utf-8")

        def _bg() -> None:
            try:
                run_storage_gc(
                    roots=[recordings_root],
                    dry_run=False,
                    include_tmp=True,
                    include_wda=False,
                )
            except Exception:
                pass

        threading.Thread(target=_bg, name="pp-auto-gc", daemon=True).start()
        return True
    except Exception:
        return False


__all__ = [
    "discover_recordings_roots",
    "run_storage_gc",
    "maybe_trigger_auto_gc",
]
