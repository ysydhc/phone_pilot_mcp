"""
Android Driver implementation.

Implements the DeviceDriver protocol for Android devices using ADB.
"""

from __future__ import annotations

import pathlib
import subprocess
from typing import Any, Optional

from phone_pilot.android.adb.utils import adb_prefix
from phone_pilot.core.protocols import (
    InputDriver,
    ScreenDriver,
    UIDriver,
    AppDriver,
)

# Import implementations from phone_pilot
from phone_pilot.android.device.utils import (
    input_tap,
    input_swipe,
    input_long_press,
    input_text,
    input_keyevent,
    list_installed_packages,
    force_stop_package,
    get_current_focus,
    get_screen_size as _get_screen_size,
)
from phone_pilot.android.adb.screenshot import take_screenshot_png_bytes
from phone_pilot.android.ui.automator import (
    dump_ui_xml,
    parse_uiautomator_nodes,
)

# `auto_uncompressed_fallback` 支持：容器类名启发式清单 + 按 serial 存储的冷却状态，
# 避免压缩 dump 命中为空时对每一次调用都重复触发一次非压缩兜底 dump（代价更高）。
_CONTAINER_CLASS_HEURISTIC = (
    "FrameLayout",
    "ViewGroup",
    "LinearLayout",
)
_fallback_cooldown_until: dict[str, float] = {}
_FALLBACK_COOLDOWN_S = 2.0


def _ensure_str(val: Any) -> str:
    """Ensure a value is a string, decoding bytes if necessary."""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, str):
        return val
    return str(val)


class AndroidInputDriver:
    """Android implementation of InputDriver using ADB."""

    def __init__(self, device_serial: str):
        """Bind input driver to a device serial."""
        self._device_serial = device_serial

    def tap(self, x: int, y: int, wait_s: float = 0.15) -> dict:
        """Tap at screen coordinates."""
        return input_tap(self._device_serial, x, y, wait_s=wait_s)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict:
        """Swipe from (x1, y1) to (x2, y2)."""
        return input_swipe(self._device_serial, x1, y1, x2, y2, duration_ms=duration_ms)

    def long_press(self, x: int, y: int, duration_ms: int = 500) -> dict:
        """Long press at coordinates."""
        return input_long_press(self._device_serial, x, y, duration_ms=duration_ms)

    def input_text(self, text: str, enter: bool = False) -> dict:
        """Input text into focused field."""
        return input_text(self._device_serial, text, enter=enter)

    def keyevent(self, keycode: str) -> dict:
        """Send a key event."""
        return input_keyevent(self._device_serial, keycode)


class AndroidScreenDriver:
    """Android implementation of ScreenDriver using ADB."""

    def __init__(self, device_serial: str):
        """Bind screen driver to a device serial."""
        self._device_serial = device_serial
        self._recording_process = None
        self._recording_path = None
        self._record_guard = None
        self._recording_truncated = False

    def screenshot(self) -> bytes:
        """Capture current screen as PNG bytes."""
        return take_screenshot_png_bytes(self._device_serial)

    def get_screen_size(self) -> tuple[int, int]:
        """Get screen dimensions."""
        size = _get_screen_size(self._device_serial)
        if size is None:
            raise RuntimeError("Failed to get screen size")
        return size

    def start_screenrecord(self, path: str, **kwargs) -> dict:
        """Start screen recording with automatic 180s segment chaining bounded by max_duration_s / max_segments.

        Args:
            path: Filename (e.g. ``record_123456.mp4``).

        Returns:
            dict with ``remote_path`` – the actual on-device path.
        """
        from phone_pilot.android.adb.utils import adb_prefix
        from phone_pilot.core import runtime_config
        from phone_pilot.core.process_guard import RecorderGuardHandle
        import os
        import subprocess
        import threading
        import time

        time_limit = max(1, min(int(kwargs.get("time_limit_s", 180)), 180))
        bitrate = kwargs.get("bitrate", "4M")
        max_duration_s = runtime_config.get_max_record_duration_s(
            kwargs.get("max_duration_s")
        )
        max_segments = runtime_config.get_android_max_segments(
            kwargs.get("max_segments"),
            segment_s=time_limit,
            max_duration_s=max_duration_s,
        )
        orphan_guard = runtime_config.is_record_orphan_guard_enabled(
            kwargs.get("orphan_guard")
        )

        if self._record_guard is not None:
            try:
                self._record_guard.close()
            except Exception:
                pass
            self._record_guard = None

        remote_path = f"/sdcard/{path}"
        stem = path[:-4] if path.endswith(".mp4") else path

        self._recording_path = path
        self._recording_remote = remote_path
        self._recording_segments = [remote_path]
        self._recording_stop_evt = threading.Event()
        self._recording_truncated = False
        started_mono = time.monotonic()

        popen_grp: dict = {"process_group": 0} if os.name == "posix" else {}

        def _spawn_seg(r_path: str, seg_limit: int):
            cmd = adb_prefix(self._device_serial) + [
                "shell",
                "screenrecord",
                "--time-limit",
                str(max(1, min(int(seg_limit), 180))),
                "--bit-rate",
                str(bitrate),
                r_path,
            ]
            return subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                **popen_grp,
            )

        first_limit = (
            min(time_limit, max(1, int(round(max_duration_s))))
            if max_duration_s > 0
            else time_limit
        )
        self._recording_process = _spawn_seg(remote_path, first_limit)

        stop_cmd = adb_prefix(self._device_serial) + [
            "shell",
            "pkill",
            "-INT",
            "screenrecord",
        ]
        cleanup_cmd = adb_prefix(self._device_serial) + [
            "shell",
            "sh",
            "-c",
            f"rm -f '/sdcard/{stem}.mp4' '/sdcard/{stem}_seg'*.mp4",
        ]

        def _on_timeout() -> None:
            self._recording_truncated = True
            self._recording_stop_evt.set()

        self._record_guard = RecorderGuardHandle(
            self._recording_process,
            expected_cmd="screenrecord",
            max_duration_s=max_duration_s,
            orphan_guard=orphan_guard,
            stop_cmds=[stop_cmd],
            cleanup_cmds=[cleanup_cmd],
            on_timeout_cb=_on_timeout,
        )

        def _chain_worker():
            seg_idx = 1
            while not self._recording_stop_evt.is_set():
                if max_duration_s > 0 and (time.monotonic() - started_mono) >= max_duration_s:
                    self._recording_truncated = True
                    self._recording_stop_evt.set()
                    try:
                        subprocess.run(stop_cmd, capture_output=True, timeout=3, stdin=subprocess.DEVNULL)
                    except Exception:
                        pass
                    break
                proc = self._recording_process
                if proc is None:
                    break
                rc = proc.poll()
                if rc is None:
                    self._recording_stop_evt.wait(0.25)
                    continue
                if self._recording_stop_evt.is_set():
                    break
                if max_segments > 0 and seg_idx >= max_segments:
                    self._recording_truncated = True
                    self._recording_stop_evt.set()
                    break
                next_limit = time_limit
                if max_duration_s > 0:
                    rem_s = max_duration_s - (time.monotonic() - started_mono)
                    if rem_s < 1.0:
                        self._recording_truncated = True
                        self._recording_stop_evt.set()
                        break
                    next_limit = min(time_limit, max(1, int(round(rem_s))))
                # Previous segment finished naturally while test is still running -> chain next segment
                next_remote = f"/sdcard/{stem}_seg{seg_idx}.mp4"
                seg_idx += 1
                self._recording_segments.append(next_remote)
                next_proc = _spawn_seg(next_remote, next_limit)
                self._recording_process = next_proc
                prev_guard = self._record_guard
                prev_paths = (
                    list(getattr(prev_guard, "cleanup_paths", []) or [])
                    if prev_guard is not None
                    else []
                )
                if prev_guard is not None:
                    try:
                        prev_guard.close()
                    except Exception:
                        pass
                rem_budget = (
                    max(0.5, max_duration_s - (time.monotonic() - started_mono))
                    if max_duration_s > 0
                    else 0.0
                )
                self._record_guard = RecorderGuardHandle(
                    next_proc,
                    expected_cmd="screenrecord",
                    max_duration_s=rem_budget,
                    orphan_guard=orphan_guard,
                    cleanup_paths=prev_paths,
                    stop_cmds=[stop_cmd],
                    cleanup_cmds=[cleanup_cmd],
                    on_timeout_cb=_on_timeout,
                )

        self._recording_thread = threading.Thread(
            target=_chain_worker, name="pp-screenrecord-chain", daemon=True
        )
        self._recording_thread.start()

        return {
            "ok": True,
            "path": path,
            "remote_path": remote_path,
            "device_serial": self._device_serial,
            "time_limit_s": first_limit,
            "max_duration_s": max_duration_s,
            "max_segments": max_segments,
        }

    def stop_screenrecord(self) -> dict:
        """Stop current screen recording and return all chained segments."""
        import time

        if self._recording_process is None and not getattr(self, "_recording_segments", None):
            return {"ok": False, "error": "no_recording_in_progress"}

        stop_evt = getattr(self, "_recording_stop_evt", None)
        if stop_evt is not None:
            stop_evt.set()

        guard = getattr(self, "_record_guard", None)
        truncated = bool(getattr(self, "_recording_truncated", False))
        if guard is not None:
            try:
                truncated = truncated or bool(guard.check_truncated())
            except Exception:
                pass

        proc = self._recording_process
        if proc is not None:
            try:
                subprocess.run(
                    adb_prefix(self._device_serial) + ["shell", "pkill", "-INT", "screenrecord"],
                    capture_output=True,
                    timeout=3,
                    stdin=subprocess.DEVNULL,
                )
                proc.wait(timeout=3)
            except Exception:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except Exception:
                    proc.kill()

        chain_thread = getattr(self, "_recording_thread", None)
        if chain_thread is not None and chain_thread.is_alive():
            chain_thread.join(timeout=2.0)

        if guard is not None:
            try:
                truncated = truncated or bool(guard.check_truncated())
                guard.close()
            except Exception:
                pass
        self._record_guard = None

        time.sleep(0.6)  # Let file finalize

        path = self._recording_path
        segments = list(getattr(self, "_recording_segments", []) or ([self._recording_remote] if self._recording_remote else []))
        self._recording_process = None
        self._recording_path = None
        self._recording_segments = []
        self._recording_truncated = False

        res: dict = {
            "ok": True,
            "path": path,
            "remote_segments": segments,
            "device_serial": self._device_serial,
        }
        if truncated:
            res["truncated_by_max_duration"] = True
        return res


class AndroidUIDriver:
    """Android implementation of UIDriver using UIAutomator."""

    def __init__(self, device_serial: str):
        """Bind UI driver to a device serial."""
        self._device_serial = device_serial
        # 最近一次 auto_uncompressed_fallback 兜底 dump 的错误（若有）。
        # find_elements 的返回类型是 list[dict]，无法在返回值里区分"没找到"
        # 和"兜底 dump 本身失败"，因此把错误信息记录在这里供上层查询。
        self._last_fallback_error: Optional[str] = None
        self._last_dump_error: Optional[str] = None

    def dump_ui_hierarchy(self, *, compressed: bool = True) -> str:
        """Dump current UI hierarchy as XML.

        使用 ui_snapshot_cache 做短 TTL 缓存（默认 500ms），避免同一逻辑步骤内
        多次 dump_ui_nodes / find_elements / collect_all_texts 重复触发底层 dump。
        动作类操作成功后应通过 ui_snapshot_cache.invalidate_device_ui 失效。
        缓存 key 按 compressed 维度隔离，避免压缩/非压缩两种模式的缓存互相读串。
        """
        from phone_pilot.core import ui_snapshot_cache

        key = ("android", self._device_serial, "ui_xml", compressed)

        def _compute() -> str:
            result = dump_ui_xml(self._device_serial, compressed=compressed)
            if not result.get("ok"):
                err_code = str(result.get("error") or "uiautomator_dump_failed")
                self._last_dump_error = err_code
                raise RuntimeError(f"Failed to dump UI: {err_code}")
            self._last_dump_error = None
            return result.get("xml", "")

        return ui_snapshot_cache.get_or_compute(key, _compute)

    def dump_ui_nodes(self, *, compressed: bool = True):
        """Dump UI nodes as universal UINode list."""
        from phone_pilot.core.ui_node import UINode as UnivNode

        xml = self.dump_ui_hierarchy(compressed=compressed)
        if not xml:
            return []
        android_nodes = parse_uiautomator_nodes(xml)
        return [_android_node_to_universal(n, UnivNode) for n in android_nodes]

    def collect_all_texts(self) -> list[str]:
        """Collect all visible texts from UI tree.
        Always returns List[str] — bytes are decoded to str.
        """
        from phone_pilot.android.ui.query import collect_node_texts as _collect

        xml = self.dump_ui_hierarchy()
        if not xml:
            return []
        nodes = parse_uiautomator_nodes(xml)
        raw = _collect(nodes)
        # Defensive: ensure every entry is str, decoding bytes if needed
        return [_ensure_str(t) for t in raw]

    def _match_nodes(self, nodes, selector: dict) -> list[dict]:
        """对已解析的节点列表按 selector 逐字段匹配，返回命中节点的 dict 列表。

        供 `_find_elements_once` 的主匹配路径与 auto_uncompressed_fallback
        兜底路径共用，避免逐字段匹配逻辑重复。
        """
        results = []
        for node in nodes:
            match = True

            # Text / Hint matching
            if "text" in selector:
                val = selector["text"]
                if node.text != val and node.hint != val:
                    match = False
            if "text_contains" in selector and match:
                val = selector["text_contains"]
                text_ok = bool(node.text and val in node.text)
                hint_ok = bool(node.hint and val in node.hint)
                if not (text_ok or hint_ok):
                    match = False
            if "hint" in selector and match:
                if node.hint != selector["hint"]:
                    match = False
            if "hint_contains" in selector and match:
                if not node.hint or selector["hint_contains"] not in node.hint:
                    match = False

            # Description matching
            if "desc" in selector and match:
                if node.content_desc != selector["desc"]:
                    match = False
            if "desc_contains" in selector and match:
                if (
                    not node.content_desc
                    or selector["desc_contains"] not in node.content_desc
                ):
                    match = False

            # Resource ID matching
            if "resource_id" in selector and match:
                if (
                    not node.resource_id
                    or selector["resource_id"] not in node.resource_id
                ):
                    match = False

            # Class name matching
            if "class_name" in selector and match:
                if node.class_name != selector["class_name"]:
                    match = False

            # Boolean attributes
            if "clickable" in selector and match:
                if node.clickable != selector["clickable"]:
                    match = False
            if "enabled" in selector and match:
                if node.enabled != selector["enabled"]:
                    match = False

            if match:
                results.append(node.to_dict())
        return results

    def _enrich_with_visibility(self, results: list[dict]) -> list[dict]:
        """给结果列表统一追加 visible/visible_ratio（基于 bounds_rect + 屏幕尺寸）。

        屏幕尺寸只查询一次（不随节点数线性增长），供 find_elements 的主路径与
        auto_uncompressed_fallback 兜底路径共用同一次富化调用。
        """
        if not results:
            return results
        from phone_pilot.core.geometry import compute_visibility

        try:
            screen_size = self.get_screen_size()
        except Exception:
            screen_size = None

        for r in results:
            bounds_rect = r.get("bounds_rect")
            bounds_tuple = tuple(bounds_rect) if bounds_rect else None
            visible, ratio = compute_visibility(bounds_tuple, screen_size)
            r["visible"] = visible
            r["visible_ratio"] = ratio
            if screen_size is None:
                r["visible_reason"] = "screen_size_unavailable"
        return results

    def get_screen_size(self) -> tuple[int, int]:
        """获取屏幕尺寸，供 `_enrich_with_visibility` 计算 visible/visible_ratio 使用。

        `AndroidUIDriver` 本身不持有 `AndroidScreenDriver`，因此直接复用底层
        `android/device/utils.get_screen_size` 函数（`AndroidScreenDriver.get_screen_size`
        同样是对它的薄封装），避免引入跨子驱动的依赖。
        """
        size = _get_screen_size(self._device_serial)
        if size is None:
            raise RuntimeError("Failed to get screen size")
        return size

    def _find_elements_once(self, selector: dict, *, compressed: bool) -> list[dict]:
        """执行一次 dump + 解析 + 逐字段匹配（含翻译兜底），不含自动降级重试逻辑。"""
        # Dump and parse UI
        xml = self.dump_ui_hierarchy(compressed=compressed)
        nodes = parse_uiautomator_nodes(xml)

        results = self._match_nodes(nodes, selector)

        # Translation fallback for text/desc selectors
        if not results and isinstance(selector, dict):
            try:
                from phone_pilot.extensions.lang.translate import translate_candidates
            except Exception:
                translate_candidates = None  # type: ignore
            if translate_candidates:
                for key in ("text", "text_contains", "desc", "desc_contains"):
                    if key not in selector:
                        continue
                    candidates = translate_candidates(str(selector.get(key) or ""))
                    for cand in candidates[1:]:
                        selector2 = dict(selector)
                        selector2[key] = cand
                        for node in nodes:
                            match = True
                            if "text" in selector2:
                                val = selector2["text"]
                                if node.text != val and node.hint != val:
                                    match = False
                            if "text_contains" in selector2 and match:
                                val = selector2["text_contains"]
                                text_ok = bool(node.text and val in node.text)
                                hint_ok = bool(node.hint and val in node.hint)
                                if not (text_ok or hint_ok):
                                    match = False
                            if "hint" in selector2 and match:
                                if node.hint != selector2["hint"]:
                                    match = False
                            if "hint_contains" in selector2 and match:
                                if (
                                    not node.hint
                                    or selector2["hint_contains"] not in node.hint
                                ):
                                    match = False
                            if "desc" in selector2 and match:
                                if node.content_desc != selector2["desc"]:
                                    match = False
                            if "desc_contains" in selector2 and match:
                                if (
                                    not node.content_desc
                                    or selector2["desc_contains"]
                                    not in node.content_desc
                                ):
                                    match = False
                            if "resource_id" in selector2 and match:
                                if (
                                    not node.resource_id
                                    or selector2["resource_id"] not in node.resource_id
                                ):
                                    match = False
                            if "class_name" in selector2 and match:
                                if node.class_name != selector2["class_name"]:
                                    match = False
                            if "clickable" in selector2 and match:
                                if node.clickable != selector2["clickable"]:
                                    match = False
                            if "enabled" in selector2 and match:
                                if node.enabled != selector2["enabled"]:
                                    match = False
                            if match:
                                node_dict = node.to_dict()
                                node_dict["translated_from"] = selector.get(key)
                                results.append(node_dict)
                        if results:
                            break
                    if results:
                        break

        return results

    def find_elements(
        self,
        selector: dict,
        *,
        compressed: bool = True,
        auto_uncompressed_fallback: bool = False,
    ) -> list[dict]:
        """
        Find UI elements matching selector.

        Selector keys:
        - text: Exact text match
        - text_contains: Partial text match
        - desc: Content description match
        - desc_contains: Partial content description match
        - resource_id: Resource ID match
        - class_name: Class name match
        - clickable: Boolean
        - enabled: Boolean

        Args:
            selector: 选择器字典，见上。
            compressed: 是否使用压缩 dump（默认 True，向后兼容）。压缩模式会剔除
                无 accessibility 意义的纯容器节点（如无 text/desc/clickable 的
                FrameLayout）；如果怀疑目标是这类容器，显式传 compressed=False。
            auto_uncompressed_fallback: 可选开关（默认 False，向后兼容）。开启后，
                当 compressed=True 的查询结果为空、且 selector 的 class_name 命中
                容器类名启发式（FrameLayout/ViewGroup/LinearLayout 子串）时，自动
                触发一次 compressed=False 的兜底查询；命中的兜底结果每个元素会带
                `from_uncompressed: True` 标记。为避免每次空结果都触发一次代价更高
                的非压缩 dump，同一 device_serial 在 `_FALLBACK_COOLDOWN_S` 秒内只
                会触发一次兜底。兜底 dump 本身失败时不会静默当作"没找到"——错误信息
                记录在 `self._last_fallback_error`，供调用方查询区分。
        """
        results = self._find_elements_once(selector, compressed=compressed)
        if results or not auto_uncompressed_fallback or compressed is False:
            return self._enrich_with_visibility(results)

        class_name = str(selector.get("class_name") or "")
        if not any(h in class_name for h in _CONTAINER_CLASS_HEURISTIC):
            return self._enrich_with_visibility(results)

        import time as _time

        now = _time.monotonic()
        if _fallback_cooldown_until.get(self._device_serial, 0) > now:
            return self._enrich_with_visibility(results)
        _fallback_cooldown_until[self._device_serial] = now + _FALLBACK_COOLDOWN_S

        # 命中启发式说明压缩 dump 可能剔除了目标容器节点；连带失效压缩缓存，
        # 避免后续查询在 TTL 窗口内复用同一份"看不到目标"的压缩快照。
        from phone_pilot.core import ui_snapshot_cache

        ui_snapshot_cache.invalidate_device_ui(self._device_serial, platform="android")

        fallback_xml_result = dump_ui_xml(self._device_serial, compressed=False)
        if not fallback_xml_result.get("ok"):
            self._last_fallback_error = fallback_xml_result.get("error")
            return self._enrich_with_visibility(results)
        self._last_fallback_error = None
        fallback_nodes = parse_uiautomator_nodes(fallback_xml_result.get("xml", ""))
        fallback_results = self._match_nodes(fallback_nodes, selector)
        for r in fallback_results:
            r["from_uncompressed"] = True
        return self._enrich_with_visibility(fallback_results)

    def get_current_activity(self) -> dict:
        """Get current foreground activity info."""
        return get_current_focus(self._device_serial)

    def get_ime_state(self) -> dict:
        """Get current Android IME (soft keyboard) visibility, package, and bounds."""
        from phone_pilot.core import ui_snapshot_cache
        from phone_pilot.android.device.utils import get_ime_state as _get_ime_state

        key = ("android", self._device_serial, "ime_state")
        return ui_snapshot_cache.get_or_compute(
            key, lambda: _get_ime_state(self._device_serial)
        )

    def get_window_stack(self) -> list[dict]:
        """Get visible interactive Android windows in Z-order (ime / overlay / dialog / application)."""
        from phone_pilot.core import ui_snapshot_cache
        from phone_pilot.android.device.utils import get_window_stack as _get_window_stack

        key = ("android", self._device_serial, "window_stack")
        return ui_snapshot_cache.get_or_compute(
            key, lambda: _get_window_stack(self._device_serial)
        )


class AndroidAppDriver:
    """Android implementation of AppDriver using ADB."""

    def __init__(self, device_serial: str):
        """Bind app driver to a device serial."""
        self._device_serial = device_serial

    def list_packages(self, include_system: bool = False) -> list[str]:
        """List installed packages."""
        return list_installed_packages(
            self._device_serial, include_system=include_system
        )

    def launch_app(
        self,
        package: str,
        activity: Optional[str] = None,
        args: Optional[list[str]] = None,
    ) -> dict:
        """Launch an application via explicit resolved activity (`am start -W -n`) and verify foreground transition."""
        import time as _time
        from phone_pilot.android.adb.runner import CommandRunner
        from phone_pilot.android.device.utils import (
            get_launcher_component_for_package,
            pick_best_launcher_component,
        )

        pkg = (package or "").strip()
        if not pkg:
            return {"ok": False, "error": "package is required", "package": package}

        resolved_component: Optional[str] = None
        if activity and activity.strip():
            act_s = activity.strip()
            resolved_component = act_s if "/" in act_s else f"{pkg}/{act_s}"
        else:
            # 1) Direct `cmd package resolve-activity --brief <pkg>` (avoids MIUI monkey injection block)
            proc_res = CommandRunner.run(
                adb_prefix(self._device_serial)
                + ["shell", "cmd", "package", "resolve-activity", "--brief", pkg],
                check=False,
                delay_s=0.0,
                log_output=False,
                silent=True,
                timeout_s=5.0,
            )
            for raw_ln in (proc_res.stdout or "").splitlines():
                ln = raw_ln.strip()
                if (
                    ln
                    and "/" in ln
                    and not ln.lower().startswith(("no activity", "priority="))
                ):
                    resolved_component = ln
                    break
            if not resolved_component:
                resolved_component = get_launcher_component_for_package(
                    self._device_serial, pkg
                ) or pick_best_launcher_component(self._device_serial, pkg)

        launch_method = "am_start"
        if resolved_component:
            proc_launch = CommandRunner.run(
                adb_prefix(self._device_serial)
                + ["shell", "am", "start", "-W", "-n", resolved_component],
                check=False,
                delay_s=0.0,
                log_output=False,
                timeout_s=12.0,
            )
        else:
            launch_method = "monkey_fallback"
            proc_launch = CommandRunner.run(
                adb_prefix(self._device_serial)
                + [
                    "shell",
                    "monkey",
                    "-p",
                    pkg,
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "1",
                ],
                check=False,
                delay_s=0.0,
                log_output=False,
                timeout_s=12.0,
            )

        launch_out = _ensure_str(proc_launch.stdout or "").strip()
        launch_err = _ensure_str(proc_launch.stderr or "").strip()
        combined_low = f"{launch_out}\n{launch_err}".lower()
        cmd_failed = (
            proc_launch.returncode != 0
            or "error:" in combined_low
            or "exception" in combined_low
            or "does not exist" in combined_low
            or "no activities found" in combined_low
            or "monkey aborted" in combined_low
        )
        if cmd_failed:
            return {
                "ok": False,
                "error": f"launch_command_failed: {(launch_err or launch_out)[:300]}",
                "package": pkg,
                "activity": activity,
                "component": resolved_component,
                "method": launch_method,
            }

        allowed_overlay_pkgs = {
            pkg,
            "com.google.android.permissioncontroller",
            "com.android.permissioncontroller",
            "com.lbe.security.miui",
        }
        fg = get_current_focus(self._device_serial)
        fg_pkg = (fg or {}).get("package")
        for _ in range(3):
            if fg_pkg in allowed_overlay_pkgs or fg_pkg is None:
                break
            _time.sleep(0.3)
            fg = get_current_focus(self._device_serial)
            fg_pkg = (fg or {}).get("package")

        if fg_pkg is not None and fg_pkg not in allowed_overlay_pkgs:
            return {
                "ok": False,
                "error": f"launch_foreground_mismatch: expected {pkg}, got {fg_pkg}",
                "package": pkg,
                "activity": activity,
                "component": resolved_component,
                "method": launch_method,
                "foreground": fg,
            }

        return {
            "ok": True,
            "package": pkg,
            "activity": activity
            or (
                resolved_component.split("/", 1)[1]
                if resolved_component and "/" in resolved_component
                else None
            ),
            "component": resolved_component,
            "method": launch_method,
            "foreground": fg,
        }

    def force_stop(self, package: str) -> dict:
        """Force stop an application."""
        return force_stop_package(self._device_serial, package)

    def clear_data(self, package: str) -> dict:
        """Clear application data."""
        from phone_pilot.android.adb.utils import adb_prefix
        from phone_pilot.android.adb.runner import CommandRunner

        proc = CommandRunner.run(
            adb_prefix(self._device_serial) + ["shell", "pm", "clear", package],
            check=False,
            delay_s=0.0,
            log_output=False,
        )
        return {
            "ok": proc.returncode == 0,
            "package": package,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "").strip(),
        }

    def uninstall(self, package: str, keep_data: bool = False) -> dict:
        """卸载应用（通过 adb shell pm uninstall）。
        Uninstall app via adb shell pm uninstall.
        """
        from phone_pilot.android.adb.runner import CommandRunner
        from phone_pilot.android.adb.utils import adb_prefix

        cmd = adb_prefix(self._device_serial) + ["shell", "pm", "uninstall"]
        if keep_data:
            cmd.append("-k")
        cmd.append(package)
        try:
            proc = CommandRunner.run(cmd, check=False)
            # pm uninstall 成功时 stdout 包含 "Success"
            success = proc.returncode == 0 and "Success" in (proc.stdout or "")
            return {
                "ok": success,
                "package": package,
                "output": (proc.stdout or "").strip(),
            }
        except Exception as e:
            return {"ok": False, "error": str(e), "package": package}


class AndroidDriver:
    """
    Android DeviceDriver implementation.

    Combines all Android sub-drivers and implements the DeviceDriver protocol.

    Usage:
        driver = AndroidDriver("device_serial")
        driver.input.tap(100, 200)
        screenshot = driver.screen.screenshot()
    """

    def __init__(self, device_serial: str):
        """Initialize Android driver and sub-drivers."""
        if not device_serial:
            raise ValueError("device_serial is required")
        self._device_serial = device_serial
        self._input = AndroidInputDriver(device_serial)
        self._screen = AndroidScreenDriver(device_serial)
        self._ui = AndroidUIDriver(device_serial)
        self._app = AndroidAppDriver(device_serial)
        self._session_log_buffer: list[str] = []
        self._session_log_seen: set[str] = set()
        self._session_log_max_lines: int = 25000

    # ---- sub-driver accessors ----

    @property
    def input(self) -> InputDriver:
        return self._input

    @property
    def screen(self) -> ScreenDriver:
        return self._screen

    @property
    def ui(self) -> UIDriver:
        return self._ui

    @property
    def app(self) -> AppDriver:
        return self._app

    # ---- identity ----

    @property
    def device_serial(self) -> str:
        return self._device_serial

    @property
    def platform(self) -> str:
        return "android"

    # ---- device-level control ----

    def go_home(self) -> dict:
        """Navigate to home screen."""
        return self._input.keyevent("KEYCODE_HOME")

    def go_back(self) -> dict:
        """Press back button.
        Tries KEYCODE_BACK first; if that fails (e.g. fullscreen ad intercepts),
        falls back to numeric keyevent 4. Catches exceptions to avoid crashing
        the automation script.
        """
        try:
            res = self._input.keyevent("KEYCODE_BACK")
            if isinstance(res, dict) and res.get("ok"):
                return res
        except Exception:
            pass
        # Fallback: numeric keycode (some devices/ads handle this differently)
        try:
            return self._input.keyevent("4")
        except Exception as e:
            return {"ok": False, "error": f"go_back_failed: {e}"}

    def go_recents(self) -> dict:
        """Navigate to recent apps / task switcher screen."""
        try:
            res = self._input.keyevent("KEYCODE_APP_SWITCH")
            if isinstance(res, dict) and res.get("ok"):
                return res
        except Exception:
            pass
        return self._input.keyevent("187")

    def unlock(self, pin: Optional[str] = None) -> dict:
        """Wake + unlock device screen."""
        from phone_pilot.android.device.lock import wake_and_unlock

        return wake_and_unlock(self._device_serial, pin=pin)

    def get_lock_state(self) -> dict:
        """Return wakefulness and keyguard lock state summary."""
        from phone_pilot.android.device.lock import get_device_state

        return get_device_state(self._device_serial)

    def lock_screen(self) -> dict:
        """Lock / turn off screen."""
        return self._input.keyevent("KEYCODE_POWER")

    def clear_background(self) -> dict:
        """Best-effort clear background apps (only currently running 3p apps)."""
        from phone_pilot.android.device.utils import (
            clear_background_processes as _clear,
        )

        return _clear(self._device_serial, mode="force_stop_running_3p")

    def device_info(self) -> dict:
        """Return device profile dict."""
        from phone_pilot.android.device.store import capture_device_profile

        return capture_device_profile(self._device_serial)

    # ---- file transfer ----

    def push_file(self, local_path: str, remote_path: str) -> dict:
        """推送文件到设备，委托 adb/utils.push_file。
        Push file to device, delegating to adb/utils.push_file.
        """
        from phone_pilot.android.adb.utils import push_file as _push

        try:
            _push(self._device_serial, local_path, remote_path)
            return {"ok": True, "local_path": local_path, "remote_path": remote_path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def pull_file(self, remote_path: str, local_path: str) -> dict:
        """Pull a file from device to host via ``adb pull``."""
        from phone_pilot.android.adb.utils import adb_prefix
        from phone_pilot.android.adb.runner import CommandRunner
        import pathlib

        pathlib.Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        proc = CommandRunner.run(
            adb_prefix(self._device_serial) + ["pull", remote_path, local_path],
            check=False,
            delay_s=0.0,
            log_output=False,
        )
        return {
            "ok": proc.returncode == 0,
            "remote": remote_path,
            "local": local_path,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "").strip(),
        }

    def remove_remote_file(self, remote_path: str) -> dict:
        """Remove a file from the device via ``adb shell rm``."""
        from phone_pilot.android.adb.utils import adb_prefix
        from phone_pilot.android.adb.runner import CommandRunner

        proc = CommandRunner.run(
            adb_prefix(self._device_serial) + ["shell", "rm", "-f", remote_path],
            check=False,
            delay_s=0.0,
            log_output=False,
        )
        return {
            "ok": proc.returncode == 0,
            "remote": remote_path,
            "returncode": proc.returncode,
        }

    # ---- high-level skills ----

    def open_deeplink(self, uri: str, package: Optional[str] = None, **kwargs) -> dict:
        """通过深链接打开页面，委托 device/utils.open_deeplink。
        Open page via deeplink, delegating to device/utils.open_deeplink.
        """
        from phone_pilot.android.device.utils import open_deeplink

        return open_deeplink(self._device_serial, uri, package=package)

    def launch_from_home(self, app_name: str, **kwargs) -> dict:
        """Launch an app from the home screen."""
        import asyncio
        from phone_pilot.android.ui.finder import launch_from_home_impl

        return asyncio.run(
            launch_from_home_impl(
                device_serial=self._device_serial,
                query=app_name,
                out_dir=kwargs.get("out_dir", "./.recordings"),
                **{k: v for k, v in kwargs.items() if k != "out_dir"},
            )
        )

    def dump_memory_profile(self, package: str, **kwargs) -> dict:
        """Dump heap profile (hprof) for the given package."""
        from phone_pilot.memory_analyze.dumper import dump_hprof

        return dump_hprof(
            self._device_serial,
            package,
            out_dir=kwargs.get("out_dir", "./.recordings"),
            name=kwargs.get("name", "hprof"),
            timeout_s=kwargs.get("timeout_s", 60.0),
        )

    # ---- log capture (stream) ----

    def start_log_capture(
        self,
        output_path: str,
        *,
        tags: str = "",
        exclude_tags: str = "",
        level: str = "",
        process: str = "",
    ) -> dict:
        """Start background logcat capture to a file.
        启动后台 logcat 捕获，输出到文件。
        """
        import os
        import re
        from phone_pilot.android.adb.utils import adb_prefix

        # A shell pipeline cannot be stopped safely without a private process group.
        if os.name != "posix":
            return {"ok": False, "error": "log capture requires POSIX process groups"}

        if output_path in getattr(self, "_retained_log_captures", {}):
            return {"ok": False, "error": "retained_capture_use_new_path", "path": output_path}
        if not hasattr(self, "_log_captures"):
            self._log_captures: dict[str, dict] = {}
        if output_path in self._log_captures:
            return {
                "ok": False,
                "error": f"log capture already running for {output_path}",
            }

        out = pathlib.Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)

        logcat_cmd = adb_prefix(self._device_serial) + ["logcat", "-v", "threadtime"]
        if level and not tags:
            logcat_cmd += [f"*:{level.upper()}"]

        include_tags = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
        exclude_list = (
            [t.strip() for t in exclude_tags.split(",") if t.strip()]
            if exclude_tags
            else []
        )
        proc_kw = process.strip() if process else ""

        from phone_pilot.core.capture_pipeline import start_pipeline

        filters = []
        if include_tags:
            filters.append(["grep", "--line-buffered", "-E", "|".join(re.escape(t) for t in include_tags)])
        for ex in exclude_list:
            filters.append(["grep", "--line-buffered", "-v", re.escape(ex)])
        if proc_kw:
            filters.append(["grep", "--line-buffered", re.escape(proc_kw)])
        fh = None
        try:
            fh = open(out, "w", encoding="utf-8")
            info = start_pipeline(logcat_cmd, filters, fh)
        except Exception as e:
            if fh is not None:
                fh.close()
            return {"ok": False, "error": str(e)}
        info.update(exclude_tags=exclude_tags, process=process)
        self._log_captures[output_path] = info
        proc = info["proc"]
        return {"ok": True, "pid": proc.pid, "path": output_path}

    def stop_log_capture(self, output_path: str) -> dict:
        """Stop background logcat capture.
        停止指定 output_path 的后台 logcat 捕获。
        """
        if not hasattr(self, "_log_captures") or output_path not in self._log_captures:
            return {"ok": False, "error": f"no log capture running for {output_path}"}

        from phone_pilot.core.capture_pipeline import stop_pipeline

        info = self._log_captures[output_path]
        result = stop_pipeline(info)
        if not result.get("ok"):
            if result.get("terminal") is True and result.get("stopped") is True:
                if not hasattr(self, "_retained_log_captures"):
                    self._retained_log_captures = {}
                self._retained_log_captures[output_path] = info
                self._log_captures.pop(output_path)
            return {**result, "path": output_path}
        self._log_captures.pop(output_path)

        # Post-process: apply exclude_tag filter in-place
        out = pathlib.Path(output_path)
        exclude_tag = info.get("exclude_tags", "")
        process_filter = info.get("process", "")
        if (exclude_tag or process_filter) and out.exists():
            try:
                self._filter_log_file(out, exclude_tag, process_filter)
            except Exception:
                pass

        lines = 0
        if out.exists():
            try:
                lines = sum(1 for _ in open(out, encoding="utf-8", errors="replace"))
            except Exception:
                pass

        return {"ok": True, "path": output_path, "lines": lines}

    @staticmethod
    def _filter_log_file(
        path: pathlib.Path, exclude_tag: str, process_filter: str
    ) -> None:
        """In-place filter log file by exclude_tag and process."""
        excludes = (
            {t.strip() for t in exclude_tag.split(",") if t.strip()}
            if exclude_tag
            else set()
        )
        proc_kw = process_filter.strip() if process_filter else ""
        if not excludes and not proc_kw:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        filtered = []
        for ln in lines:
            skip = False
            if excludes:
                for ex in excludes:
                    if ex in ln:
                        skip = True
                        break
            if not skip and proc_kw and proc_kw not in ln:
                skip = True
            if not skip:
                filtered.append(ln)
        path.write_text("\n".join(filtered) + "\n", encoding="utf-8")

    # ---- log ----

    def _append_session_log_text(self, content: str) -> int:
        """Append non-duplicate log lines into the in-memory session log accumulator."""
        if not content:
            return 0
        if not hasattr(self, "_session_log_buffer"):
            self._session_log_buffer = []
            self._session_log_seen = set()
            self._session_log_max_lines = 25000

        added = 0
        for raw_line in content.splitlines():
            line = raw_line.rstrip("\r")
            if not line.strip():
                continue
            if line not in self._session_log_seen:
                self._session_log_seen.add(line)
                self._session_log_buffer.append(line)
                added += 1

        max_lines = getattr(self, "_session_log_max_lines", 25000)
        if len(self._session_log_buffer) > max_lines:
            self._session_log_buffer = self._session_log_buffer[-max_lines:]
            self._session_log_seen = set(self._session_log_buffer)
        return added

    def reset_session_log(self) -> None:
        """Reset the accumulated session log buffer."""
        if hasattr(self, "_session_log_buffer"):
            self._session_log_buffer.clear()
        if hasattr(self, "_session_log_seen"):
            self._session_log_seen.clear()

    def read_session_log(
        self,
        *,
        include_current: bool = True,
        current_lines: int = 2500,
    ) -> str:
        """Return accumulated session logs preserved across mid-session clear_log() calls."""
        if not hasattr(self, "_session_log_buffer"):
            self._session_log_buffer = []
            self._session_log_seen = set()
            self._session_log_max_lines = 25000

        if include_current:
            try:
                live = self.read_log(lines=current_lines)
                self._append_session_log_text(live)
            except Exception:
                pass
        return "\n".join(self._session_log_buffer)

    def read_log(self, lines: int = 200, **kwargs) -> str:
        """Read recent logcat output.

        Pass ``since="MM-DD HH:MM:SS.mmm"`` to only read logs at/after a device
        timestamp (see ``logcat_time``); it takes precedence over ``lines``.
        Pass ``include_session_history=True`` to include logs archived before ``clear_log()``.
        """
        if kwargs.get("include_session_history"):
            return self.read_session_log(include_current=True, current_lines=lines)

        from phone_pilot.android.adb.logcat import read_logcat

        content, _meta = read_logcat(
            self._device_serial,
            lines=lines,
            since=kwargs.get("since"),
            tag_filter=kwargs.get("tag_filter"),
        )
        if content:
            try:
                self._append_session_log_text(content)
            except Exception:
                pass
        return content

    def logcat_time(self) -> Optional[str]:
        """Return the device's current time as a logcat timestamp (for ``since``)."""
        from phone_pilot.android.adb.logcat import device_logcat_time

        return device_logcat_time(self._device_serial)

    def shell(self, cmd: str) -> dict:
        """Execute arbitrary command on device via adb shell.
        通过 adb shell 在设备上执行任意命令。

        Args:
            cmd: 命令字符串 / Command string

        Returns:
            dict: {"ok": bool, "stdout": str, "stderr": str, "returncode": int}
        """
        from phone_pilot.android.adb.runner import CommandRunner
        from phone_pilot.android.adb.utils import adb_prefix

        proc = CommandRunner.run(
            adb_prefix(self._device_serial) + ["shell", cmd],
            check=False,
            delay_s=0.0,
            log_output=False,
        )
        return {
            "ok": proc.returncode == 0,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
            "returncode": proc.returncode,
        }

    def clear_log(self, *, archive: bool = True, archive_lines: int = 2500) -> dict:
        """Clear logcat buffer.

        When ``archive=True`` (default), snapshots current logcat lines into the
        session log accumulator before clearing device logcat so end-of-session
        full-funnel verifiers (e.g. ``verify_ad_format``) do not lose earlier stages.
        """
        from phone_pilot.android.adb.logcat import clear_logcat

        archived = 0
        if archive:
            try:
                snapshot = self.read_log(lines=archive_lines)
                archived = self._append_session_log_text(snapshot)
            except Exception:
                pass

        res = clear_logcat(self._device_serial)
        if isinstance(res, dict):
            res = {
                **res,
                "archived_lines": archived,
                "session_buffer_lines": len(getattr(self, "_session_log_buffer", ())),
            }
        return res

    def dump_log(self, path: str, **kwargs) -> dict:
        """Export logcat to a file on host."""
        from phone_pilot.android.adb.logcat import dump_logcat

        return dump_logcat(
            self._device_serial,
            path,
            lines=kwargs.get("lines", 500),
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _android_node_to_universal(node, UnivNode):
    """Convert Android UINode to universal UINode."""
    center = node.center()
    return UnivNode(
        text=node.text or "",
        content_desc=node.content_desc or "",
        hint=node.hint or "",
        resource_id=node.resource_id or "",
        class_name=node.class_name or "",
        package=node.package or "",
        bounds=node.bounds or "",
        clickable=bool(node.clickable),
        enabled=bool(node.enabled),
        focusable=bool(node.focusable) if node.focusable is not None else False,
        focused=bool(node.focused) if node.focused is not None else False,
        selected=bool(node.selected) if node.selected is not None else False,
        checkable=bool(node.checkable) if node.checkable is not None else False,
        checked=bool(node.checked) if node.checked is not None else False,
        long_clickable=bool(node.long_clickable)
        if node.long_clickable is not None
        else False,
        scrollable=bool(node.scrollable) if node.scrollable is not None else False,
        password=bool(node.password) if node.password is not None else False,
        _center_x=center[0] if center else 0,
        _center_y=center[1] if center else 0,
    )
