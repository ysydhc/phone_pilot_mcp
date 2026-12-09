"""脚本执行上下文与异常类 / Script execution context and exception classes.

包含 ScriptContext（脚本运行环境）和 RetryExhausted（重试耗尽异常）。
Contains ScriptContext (script runtime environment) and RetryExhausted (retry exhaustion exception).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import tempfile
import uuid
from phone_pilot.core.safe_io import safe_directory
from phone_pilot.core.run_store import _safe
from dataclasses import dataclass, field
from typing import Any, Optional

from phone_pilot.core.protocols import DeviceDriver
from phone_pilot.core.driver_factory import (
    create_driver,
    detect_device,
    detect_device_for_platform,
)
from phone_pilot.core.run_store import RunSession
from phone_pilot.core.log import _log as _runner_log

_ORIG_DETECT_DEVICE = detect_device


# ---------------------------------------------------------------------------
# 异常类
# ---------------------------------------------------------------------------


def _optimize_mp4_for_web(mp4_path: pathlib.Path) -> bool:
    """Remux/transcode Android screenrecord MP4 so HTML5 <video> supports instant seeking (+faststart & clean PTS)."""
    import shutil
    import subprocess

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not mp4_path.exists() or mp4_path.stat().st_size == 0:
        return False
    out_tmp = mp4_path.with_suffix(".faststart.mp4")
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-fflags",
                "+genpts",
                "-i",
                str(mp4_path),
                "-map",
                "0:v:0",
                "-vf",
                "scale='min(720,iw)':-2,fps=24",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "28",
                "-g",
                "24",
                "-keyint_min",
                "12",
                "-pix_fmt",
                "yuv420p",
                "-video_track_timescale",
                "90000",
                "-movflags",
                "+faststart",
                str(out_tmp),
            ],
            capture_output=True,
            timeout=120,
        )
        if proc.returncode == 0 and out_tmp.exists() and out_tmp.stat().st_size > 0:
            out_tmp.replace(mp4_path)
            return True
    except Exception:
        pass
    finally:
        if out_tmp.exists():
            try:
                out_tmp.unlink()
            except OSError:
                pass
    return False


def _annotate_screenshot(png_bytes: bytes, element: Any) -> bytes:
    """在截图上标注找到的元素位置（绿色矩形 + 标签）/ Annotate found element on screenshot."""
    try:
        bounds = (
            element.bounds() if callable(getattr(element, "bounds", None)) else None
        )
        if not bounds:
            return png_bytes
        x1, y1, x2, y2 = bounds
        label = getattr(element, "display_text", "") or ""

        import io
        from PIL import Image, ImageDraw, ImageFont

        img = Image.open(io.BytesIO(png_bytes))
        draw = ImageDraw.Draw(img)

        # Green rectangle with 3px border
        color = (34, 197, 94)  # #22c55e green
        for offset in range(3):
            draw.rectangle(
                [x1 - offset, y1 - offset, x2 + offset, y2 + offset],
                outline=color,
            )

        # Label background + text
        if label:
            label_text = label[:30]
            font_size = max(18, min(28, img.width // 40))
            try:
                font = ImageFont.truetype(
                    "/System/Library/Fonts/PingFang.ttc", font_size
                )
            except Exception:
                try:
                    font = ImageFont.truetype(
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", font_size
                    )
                except Exception:
                    font = ImageFont.load_default()

            bbox = draw.textbbox((0, 0), label_text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            lx = x1
            ly = max(0, y1 - th - 8)
            draw.rectangle([lx, ly, lx + tw + 10, ly + th + 6], fill=(34, 197, 94, 200))
            draw.text((lx + 5, ly + 2), label_text, fill=(255, 255, 255), font=font)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return png_bytes  # Return original on any error


class RetryExhausted(RuntimeError):
    """重试耗尽异常 / Retry exhaustion exception.

    当 retry() 或 scroll_to_find() 等函数的多次重试均失败后抛出。
    用于中断脚本流程并返回非零退出码。
    Raised when all retry attempts of retry() or scroll_to_find() have failed.
    Used to abort script flow with non-zero exit code.
    """

    pass


class BusinessStepContext:
    """Explicit business attempt scope; never suppresses a business exception.

    Captures are optional and remain evidence, not automatic assertions.
    """

    def __init__(
        self,
        ctx,
        case_id,
        business_step_id,
        *,
        capture_before=False,
        capture_after=False,
        capture_on_failure=True,
        **kwargs,
    ):
        self.ctx = ctx
        self.case_id = case_id
        self.business_step_id = business_step_id
        self.kwargs = kwargs
        self.capture_before = capture_before
        self.capture_after = capture_after
        self.capture_on_failure = capture_on_failure
        self.status = "PASS"
        self.actual = ""
        self.result = None

    def __enter__(self):
        session = self.ctx._ensure_business_session()
        self.result = session.begin_business_step(
            self.case_id, self.business_step_id, **self.kwargs
        )
        if self.capture_before:
            try:
                self.capture("before")
            except BaseException as error:
                try:
                    self.result = session.end_business_step(
                        "FAIL", failure_class="capture", error_message=str(error)
                    )
                except Exception as finalize_error:
                    error.add_note(
                        f"entry attempt finalization failed: {finalize_error}"
                    )
                raise
        return self

    def add_evidence(self, kind, **kwargs) -> dict:
        return self.ctx._ensure_business_session().add_evidence(kind, **kwargs)

    def add_assertion(self, dimension, status, expected, actual, **kwargs) -> dict:
        return self.ctx._ensure_business_session().add_assertion(
            dimension, status, expected, actual, **kwargs
        )

    def capture(self, phase="after") -> dict:
        try:
            png = self.ctx.driver.screen.screenshot()
            if not png:
                raise RuntimeError("screenshot returned no bytes")
        except Exception as exc:
            return self.add_evidence(
                "screenshot",
                capture_error=str(exc),
                source="driver.screen.screenshot",
                metadata={"phase": phase},
            )
        return self.add_evidence(
            "screenshot",
            data=png,
            source="driver.screen.screenshot",
            metadata={"phase": phase, "original": True},
        )

    def __exit__(self, exc_type, exc, tb):
        session = self.ctx._ensure_business_session()
        if exc is not None:
            # Reporting must not replace the original business exception.
            try:
                if self.capture_on_failure:
                    self.capture("failure")
            except Exception as report_error:
                exc.add_note(f"failure evidence recording failed: {report_error}")
            try:
                self.result = session.end_business_step(
                    "FAIL",
                    self.actual,
                    failure_class="business",
                    error_message=f"{exc_type.__name__}: {exc}",
                )
            except Exception as report_error:
                exc.add_note(f"business step finalization failed: {report_error}")
            return False
        if self.capture_after:
            try:
                self.capture("after")
            except BaseException as error:
                try:
                    self.result = session.end_business_step(
                        "FAIL",
                        self.actual,
                        failure_class="capture",
                        error_message=str(error),
                    )
                except Exception as finalize_error:
                    error.add_note(
                        f"post-capture attempt finalization failed: {finalize_error}"
                    )
                raise
        self.result = session.end_business_step(self.status, self.actual)
        return False


@dataclass
class ScriptContext:
    """脚本执行上下文 / Script execution context.

    懒加载创建 DeviceDriver，封装平台差异。脚本应通过 ctx.driver 调用
    input/screen/ui 等能力，而非直接依赖平台包。
    Lazily creates a DeviceDriver, encapsulating platform differences.
    Scripts should use ctx.driver.input, ctx.driver.screen, ctx.driver.ui, etc.

    观测控制 / Observation Control:
    --------------------------------
    - ``auto_log``          — 自动打印每步操作日志 / Auto-print step logs
    - ``auto_screenshot``   — 自动截图到 RunSession 步骤目录 / Auto-screenshot to RunSession
    - ``auto_dump_hprof``   — 脚本成功结束后自动 dump hprof（默认关闭）/ Auto hprof on success (off by default)
    - ``auto_report``       — 脚本结束后自动生成 HTML 可视化报告（默认开启）/ Auto HTML report (on by default)
    - ``clear_logcat_on_start`` — 启动时清空 logcat buffer（默认开启）/ Clear logcat buffer on start (on by default)
    - ``start_record()`` / ``stop_record()`` — 录屏控制 / Screen recording control

    错误自愈 / Error Self-Healing:
    ------------------------------
    - ``on_step_fail``      — 步骤失败策略 / Step failure policy: "abort" | "retry" | "screenshot_and_continue"
    - ``popup_guard``       — 启用弹窗自动检测与关闭 / Enable popup auto-detection (default True)
    - ``llm_healing``       — 启用 LLM 全局分析兜底 / Enable LLM analysis fallback (default False)
    - ``max_heal_attempts`` — 单步最大自愈尝试次数 / Max heal attempts per step
    - ``popup_rules``       — 自定义弹窗规则 / Custom popup rules (None for defaults)

    存储 / Storage:
    --------------
    - ``recordings_dir``  — 运行产物根目录（默认 <cwd>/.recordings）/ Run output root
    - ``script_name``     — 脚本名称（用于 RunSession 目录命名）/ Script name for run dir
    - ``script_path``     — 脚本文件路径（会被拷贝到 RunSession）/ Script path to copy into run

    字段说明 / Field descriptions:
    ------------------------------
    - device_serial: 设备序列号，为空时自动检测 / Device serial, auto-detect if None
    - out_dir: 输出根目录 / Output root directory
    - platform: 平台（"android" / "harmony" / "auto"）/ Platform identifier
    - screen_size: 屏幕尺寸缓存（自动获取）/ Screen size cache (auto-fetched)
    """

    device_serial: Optional[str] = None
    out_dir: str = "./.recordings"
    platform: str = "auto"
    screen_size: Optional[tuple[int, int]] = None
    auto_log: bool = False
    auto_screenshot: bool = False
    auto_dump_hprof: bool = False
    auto_meminfo: bool = (
        False  # 自动 before/after meminfo 快照 / Auto before/after meminfo snapshots
    )
    meminfo_interval_s: float = (
        0  # 后台采样间隔秒数（0=关闭）/ Background sampling interval (0=off)
    )
    perfetto_heap_profile: bool = (
        False  # 启用 Perfetto heapprofd / Enable Perfetto heapprofd
    )
    perfetto_duration_s: float = (
        0  # Perfetto 采集时长（0=跟随脚本全程）/ Perfetto duration (0=full script)
    )
    auto_report: bool = (
        True  # 脚本结束后自动生成 HTML 报告 / Auto HTML report on finish
    )
    clear_logcat_on_start: bool = True  # 脚本启动时清空 logcat buffer，避免历史日志干扰 / Clear logcat buffer on start
    recordings_dir: Optional[str] = None
    script_name: str = ""
    script_path: Optional[str] = None

    # ---- 错误自愈配置 / Error self-healing config ----
    on_step_fail: str = "abort"  # "abort" | "retry" | "screenshot_and_continue"
    popup_guard: bool = True  # 启用弹窗自动检测与关闭 / Enable popup auto-detection
    llm_healing: bool = False  # 启用 LLM 全局分析兜底 / Enable LLM analysis fallback
    max_heal_attempts: int = 3  # 单步最大自愈尝试次数 / Max heal attempts per step
    popup_rules: Optional[list] = (
        None  # 自定义弹窗规则 / Custom popup rules (None for defaults)
    )

    # ---- 内部状态 / Internal state ----
    _driver: Any = field(default=None, repr=False)
    _air: Any = field(default=None, repr=False)
    _poco: Any = field(default=None, repr=False)
    _recording: bool = field(default=False, repr=False)
    _record_name: str = field(default="", repr=False)
    _record_remote: str = field(default="", repr=False)
    _step_counter: int = field(default=0, repr=False)
    _session: Optional[RunSession] = field(default=None, repr=False)
    _started_at: float = field(default_factory=time.time, repr=False)
    _self_healer: Any = field(default=None, repr=False)
    _healing_events: list = field(default_factory=list, repr=False)
    _mock_server: Any = field(
        default=None, repr=False
    )  # mock server handle / Mock 服务句柄
    _cancelled: bool = field(default=False, repr=False)
    _cancel_reason: str = field(default="", repr=False)
    _teardown_depth: int = field(default=0, repr=False)

    def cancel(self, reason: str = "script_cancelled") -> None:
        """Mark context cancelled so subsequent device/recording calls abort immediately."""
        self._cancelled = True
        self._cancel_reason = reason or "script_cancelled"

    # ---- driver accessor ----

    @property
    def driver(self) -> DeviceDriver:
        """Return (and lazily create) the platform DeviceDriver."""
        if self._cancelled and self._teardown_depth <= 0:
            raise RuntimeError(self._cancel_reason or "script_cancelled")
        if self._driver is not None:
            return self._driver
        self._init_driver()
        return self._driver  # type: ignore[return-value]

    def _init_driver(self) -> None:
        """Detect the device (if needed), instantiate driver, create RunSession."""
        # Suppress verbose DEBUG logging from ALL internal libraries.
        # Must run before any detection/import to avoid noisy output.
        import logging as _logging

        _suppress_names = [
            "phone_pilot.harmony",
            "hdc",
            "airtest",
            "airtest.core",
            "airtest.core.android",
            "airtest.core.android.cap_methods",
            "airtest.utils",
        ]
        # hmdriver2 configures its own handler at import; trigger import first
        try:
            import hmdriver2 as _hm  # noqa: F401

            _suppress_names.append("hmdriver2")
        except ImportError:
            pass
        for _lname in _suppress_names:
            _lg = _logging.getLogger(_lname)
            _lg.setLevel(_logging.CRITICAL)
            for _h in list(_lg.handlers):
                _h.setLevel(_logging.CRITICAL)

        if not self.device_serial:
            req_plat = (self.platform or "auto").strip().lower()
            if req_plat != "auto" and detect_device is _ORIG_DETECT_DEVICE:
                serial, plat = detect_device_for_platform(req_plat)
            else:
                serial, plat = detect_device()
            self.device_serial = serial
            if req_plat == "auto":
                self.platform = plat
        elif (self.platform or "auto").lower() == "auto":
            pass

        self._driver = create_driver(self.device_serial, self.platform)
        self.platform = self._driver.platform

        # Clear logcat buffer so this run only sees its own logs (best-effort).
        # Use archive=False on initial startup so pre-session logs are not archived.
        if self.clear_logcat_on_start:
            try:
                self._driver.clear_log(archive=False)
            except TypeError:
                try:
                    self._driver.clear_log()
                except Exception:
                    pass
            except Exception:
                pass
            if hasattr(self._driver, "reset_session_log"):
                try:
                    self._driver.reset_session_log()
                except Exception:
                    pass

        # Auto-infer script_name from sys.argv if not set
        if not self.script_name:
            try:
                main_file = sys.argv[0] if sys.argv else ""
                if main_file:
                    self.script_name = pathlib.Path(main_file).stem
                    if not self.script_path:
                        self.script_path = main_file
            except Exception:
                self.script_name = "script"

        # Create RunSession for this run
        if self._session is None:
            try:
                self._session = RunSession.create(
                    self.script_name or "script",
                    script_path=self.script_path,
                    recordings_dir=self.recordings_dir,
                    device_serial=self.device_serial,
                    platform=self.platform,
                )
            except Exception:
                pass

        if self._session is not None:
            self._session._device_info.update(
                serial=self.device_serial, platform=self.platform
            )

        # Print startup banner
        self._print_banner()

    def _print_banner(self) -> None:
        """Print a concise startup banner to stderr."""
        sep = "\u2500" * 52
        _runner_log("")
        _runner_log(sep)
        _runner_log(f"  phone_pilot | {self.device_serial} ({self.platform})")
        if self._session:
            rel = self._session.run_dir
            try:
                rel = self._session.run_dir.relative_to(pathlib.Path.cwd())
            except ValueError:
                rel = self._session.run_dir
            _runner_log(f"  数据目录   | {rel}/")
        _runner_log(sep)
        _runner_log("")

    @property
    def session(self) -> Optional[RunSession]:
        """Return the current RunSession (or None if not created)."""
        return self._session

    def _ensure_business_session(self) -> RunSession:
        """Create host-side reporting without detecting or touching a device."""
        if not self.script_name:
            main_file = self.script_path or (sys.argv[0] if sys.argv else "")
            self.script_name = pathlib.Path(main_file).stem if main_file else "script"
            if main_file and not self.script_path:
                self.script_path = main_file
        if self._session is None:
            self._session = RunSession.create(
                self.script_name or "script",
                script_path=self.script_path,
                recordings_dir=self.recordings_dir,
                device_serial=self.device_serial,
                platform=self.platform,
            )
        return self._session

    def declare_cases(self, cases: list[dict]) -> None:
        """Declare the planned acceptance denominator before any device action."""
        self._ensure_business_session().declare_cases(cases)

    def business_step(
        self, case_id: str, business_step_id: str, **kwargs
    ) -> BusinessStepContext:
        """Return a business attempt context; yields a mutable status/actual handle."""
        return BusinessStepContext(self, case_id, business_step_id, **kwargs)

    # ---- Airtest / Poco (Android-only) ----

    def ensure_air(self):
        if self.driver.platform != "android":
            raise RuntimeError("Airtest/Poco is Android-only.")
        if self._air is not None:
            return self._air
        try:
            import airtest.core.api as air
        except Exception as e:
            air = self._try_install_and_import("airtest.core.api", "airtest", e)
        # Suppress airtest's verbose logging (DEBUG adb paths, ERROR minicap noise, etc.)
        import logging as _logging

        for name in (
            "airtest",
            "airtest.core",
            "airtest.core.android",
            "airtest.core.android.cap_methods",
            "airtest.utils",
        ):
            _logging.getLogger(name).setLevel(_logging.CRITICAL)
        serial = self.device_serial or ""
        uri = f"Android:///{serial}" if serial else "Android:///"
        air.connect_device(uri)
        if not self.device_serial:
            try:
                dev = air.device()
                self.device_serial = getattr(dev, "serialno", None) or getattr(
                    dev, "serial", None
                )
            except Exception:
                pass
        self._air = air
        return air

    def ensure_poco(self):
        if self._poco is not None:
            return self._poco
        try:
            from poco.drivers.android.uiautomation import AndroidUiautomationPoco
        except Exception as e:
            AndroidUiautomationPoco = self._try_install_and_import(
                "poco.drivers.android.uiautomation",
                "pocoui",
                e,
                attr_name="AndroidUiautomationPoco",
            )
        self._poco = AndroidUiautomationPoco()
        return self._poco

    def _try_install_and_import(
        self,
        module_name: str,
        pkg_name: str,
        err: Exception,
        *,
        attr_name: str | None = None,
    ):
        import importlib, subprocess, sys  # noqa: E401

        try:
            mod = importlib.import_module(module_name)
            return getattr(mod, attr_name) if attr_name else mod
        except Exception:
            pass
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pkg_name])
            mod = importlib.import_module(module_name)
            return getattr(mod, attr_name) if attr_name else mod
        except Exception as e:
            conda_prefix = os.environ.get("CONDA_PREFIX")
            if conda_prefix:
                try:
                    subprocess.check_call(
                        [
                            "conda",
                            "run",
                            "-p",
                            conda_prefix,
                            "python",
                            "-m",
                            "pip",
                            "install",
                            pkg_name,
                        ]
                    )
                    mod = importlib.import_module(module_name)
                    return getattr(mod, attr_name) if attr_name else mod
                except Exception:
                    pass
            raise RuntimeError(
                f"{pkg_name} is required but not available in this Python. "
                f"Interpreter: {sys.executable}. Install failed: {e}. "
                f"Original error: {err}"
            ) from e

    # ---- 录屏控制 ----

    def start_record(self, name: str = "") -> dict:
        """开始录屏 / Start screen recording.

        name 为空时自动生成（如 record_HHMMSS）。
        When done, call stop_record() to save to RunSession recordings_dir.
        If name empty, auto-generates (e.g. record_HHMMSS).
        """
        if self._cancelled:
            return {"ok": False, "error": self._cancel_reason or "script_cancelled"}
        if self._recording:
            return {"ok": False, "error": "already_recording"}
        if not name:
            name = f"record_{time.strftime('%H%M%S')}"
        # iOS simulator records on the host, never give it an archive pathname.
        local_temporary = None
        driver_path = f"{name}.mp4"
        if self.platform == "ios" or getattr(self.driver, "platform", None) == "ios":
            local_temporary = tempfile.TemporaryDirectory(
                prefix="pp-record-local-", delete=False
            )
            try:
                (pathlib.Path(local_temporary.name) / ".owner.json").write_text(
                    json.dumps({"pid": os.getpid()}), encoding="utf-8"
                )
            except OSError:
                pass
            driver_path = str(
                pathlib.Path(local_temporary.name).resolve() / "capture.mp4"
            )
        try:
            result = self.driver.screen.start_screenrecord(driver_path)
        except BaseException:
            if local_temporary:
                local_temporary.cleanup()
            raise
        if not result.get("ok") and local_temporary:
            local_temporary.cleanup()
        self._record_local_temporary = local_temporary if result.get("ok") else None
        self._record_local_path = (
            result.get("path", "") if local_temporary and result.get("ok") else ""
        )
        if result.get("ok"):
            if local_temporary:
                drv_guard = getattr(self.driver.screen, "_record_guard", None)
                if drv_guard is not None and hasattr(drv_guard, "register_cleanup_path"):
                    try:
                        drv_guard.register_cleanup_path(local_temporary.name)
                    except Exception:
                        pass
            self._recording = True
            self._record_name = name
            # 从 driver 返回值获取实际远程路径，不再硬编码 /sdcard/
            self._record_remote = result.get("remote_path", "")
            self._register_recording_atexit()
            _runner_log(f"  [rec] 开始录屏 → {name}")
        return result

    def _register_recording_atexit(self) -> None:
        if getattr(self, "_atexit_registered", False):
            return
        self._atexit_registered = True
        import atexit
        import weakref

        weak_self = weakref.ref(self)

        def _cleanup_on_exit() -> None:
            inst = weak_self()
            if inst is not None and getattr(inst, "_recording", False):
                try:
                    inst.stop_record()
                except Exception:
                    pass

        atexit.register(_cleanup_on_exit)

    def stop_record(self) -> dict:
        """停止录屏并自动 pull 到 RunSession 目录。
        Stop recording and auto-pull to RunSession recordings dir.

        Returns / 返回值:
            dict: {"ok": bool, "local_path": str, ...}
        """
        if not self._recording:
            return {"ok": False, "error": "not_recording"}
        self._teardown_depth += 1
        try:
            return self._stop_record_impl()
        finally:
            self._teardown_depth = max(0, self._teardown_depth - 1)

    def _stop_record_impl(self) -> dict:
        result = self.driver.screen.stop_screenrecord()
        self._recording = False
        name = self._record_name
        remote = self._record_remote
        self._record_name = ""
        self._record_remote = ""

        local_temporary = getattr(self, "_record_local_temporary", None)
        if local_temporary:
            try:
                (pathlib.Path(local_temporary.name) / ".owner.json").unlink(missing_ok=True)
            except OSError:
                pass
            capture = pathlib.Path(getattr(self, "_record_local_path", ""))
            try:
                if not result.get("ok") or not self._session:
                    raise ValueError(result.get("error", "host recording not archived"))
                if (
                    capture
                    != pathlib.Path(local_temporary.name).resolve() / "capture.mp4"
                ):
                    raise ValueError("host recording path differs from private capture")
                filename = f"{_safe(name)}_{uuid.uuid4().hex}.mp4"
                with safe_directory(capture.parent) as source:
                    if source.stat(capture.name).st_size == 0:
                        raise ValueError("host recording empty")
                _optimize_mp4_for_web(capture)
                with safe_directory(self._session.run_dir, writable=True) as root:
                    with root.subdir("recordings", create=True) as folder:
                        folder.copy_file(filename, capture)
                result["local_path"] = str(self._session.recordings_dir / filename)
                local_temporary.cleanup()
                self._record_local_temporary = None
            except Exception as error:
                if capture.is_file() and capture.stat().st_size > 0:
                    return dict(
                        result,
                        ok=False,
                        error=str(error),
                        retained_capture_path=str(capture),
                    )
                local_temporary.cleanup()
                self._record_local_temporary = None
                return dict(
                    result,
                    ok=False,
                    error=str(error),
                )
            return result

        # Keep at least one recoverable copy until successful safe archival.
        archived = False
        remote_segments = result.get("remote_segments") if isinstance(result, dict) else None
        if not remote_segments and remote:
            remote_segments = [remote]

        if self._session and remote and result.get("ok"):
            temporary = tempfile.TemporaryDirectory(prefix="pp-record-", delete=False)
            temp_dir = pathlib.Path(temporary.name).resolve()
            capture = temp_dir / "capture.mp4"
            try:
                time.sleep(1)  # 等设备文件写入完成
                filename = f"{_safe(name)}_{uuid.uuid4().hex}.mp4"
                local_path = self._session.recordings_dir / filename
                if remote_segments and len(remote_segments) > 1:
                    import shutil
                    import subprocess

                    valid_seg_paths: list[pathlib.Path] = []
                    all_optimized = True
                    for idx, seg_remote in enumerate(remote_segments):
                        seg_local = temp_dir / f"seg_{idx:03d}.mp4"
                        pulled = self.driver.pull_file(seg_remote, str(seg_local))
                        if isinstance(pulled, dict) and not pulled.get("ok"):
                            continue
                        if seg_local.is_file() and seg_local.stat().st_size > 0:
                            if not _optimize_mp4_for_web(seg_local):
                                all_optimized = False
                            valid_seg_paths.append(seg_local)
                    if not valid_seg_paths:
                        raise ValueError("recording segments empty")
                    if len(valid_seg_paths) == 1:
                        valid_seg_paths[0].replace(capture)
                    else:
                        concat_list = temp_dir / "concat.txt"
                        concat_list.write_text(
                            "\n".join(f"file '{p.name}'" for p in valid_seg_paths) + "\n",
                            encoding="utf-8",
                        )
                        ffmpeg_bin = shutil.which("ffmpeg")
                        if ffmpeg_bin:
                            concat_cmd = [
                                ffmpeg_bin,
                                "-y",
                                "-fflags",
                                "+genpts",
                                "-f",
                                "concat",
                                "-safe",
                                "0",
                                "-i",
                                str(concat_list),
                            ]
                            if all_optimized:
                                concat_cmd.extend(["-c", "copy"])
                            else:
                                concat_cmd.extend(
                                    [
                                        "-vf",
                                        "scale='min(720,iw)':-2,fps=24",
                                        "-c:v",
                                        "libx264",
                                        "-preset",
                                        "ultrafast",
                                        "-crf",
                                        "28",
                                        "-g",
                                        "24",
                                        "-pix_fmt",
                                        "yuv420p",
                                        "-video_track_timescale",
                                        "90000",
                                    ]
                                )
                            concat_cmd.extend(["-movflags", "+faststart", str(capture)])
                            proc = subprocess.run(
                                concat_cmd,
                                cwd=str(temp_dir),
                                capture_output=True,
                                timeout=180,
                            )
                            if proc.returncode != 0 or not capture.is_file() or capture.stat().st_size == 0:
                                valid_seg_paths[0].replace(capture)
                        else:
                            valid_seg_paths[0].replace(capture)
                else:
                    pulled = self.driver.pull_file(remote, str(capture))
                    if isinstance(pulled, dict) and not pulled.get("ok"):
                        raise ValueError(pulled.get("error", "recording pull failed"))
                    with safe_directory(capture.parent) as source:
                        if source.stat(capture.name).st_size == 0:
                            raise ValueError("recording capture empty")
                    _optimize_mp4_for_web(capture)
                with safe_directory(self._session.run_dir, writable=True) as root:
                    with root.subdir("recordings", create=True) as folder:
                        folder.copy_file(filename, capture)
                result["local_path"] = str(local_path)
                archived = True
                temporary.cleanup()
            except Exception as error:
                _runner_log(
                    f"  [rec] 录屏导入失败，材料保留于 {capture} / {remote}: {error}"
                )
                result = dict(
                    result,
                    ok=False,
                    error=str(error),
                    retained_remote_path=remote,
                )
                if capture.is_file():
                    result["retained_capture_path"] = str(capture)
                else:
                    temporary.cleanup()
        elif remote:
            result = dict(
                result,
                ok=False,
                error=result.get("error", "recording not archived"),
                retained_remote_path=remote,
            )
        else:
            result = dict(
                result, ok=False, error="recording remote path missing; not archived"
            )

        if archived and remote_segments:
            for seg_rem in remote_segments:
                try:
                    self.driver.remove_remote_file(seg_rem)
                except Exception:
                    pass
        return result

    # ---- logcat 捕获控制 ----

    def start_logcat(
        self,
        name: str = "",
        *,
        tag: str = "",
        exclude_tag: str = "",
        level: str = "",
        process: str = "",
        clear_before: bool = True,
    ) -> dict:
        """开始后台捕获 logcat/hilog，支持 Android Studio 风格过滤。
        Start background log capture (logcat/hilog) with tag/level filtering.

        tag / exclude_tag 支持前缀和关键字匹配（非精确匹配），多个用逗号分隔。

        Parameters
        ----------
        name : str
            日志文件名（无需扩展名），为空时自动生成。
        tag : str
            包含的 Tag 或关键字（如 ``"Adm-"``，多个用逗号分隔）。
        exclude_tag : str
            排除的 Tag 或关键字（如 ``"chatty"``，多个用逗号分隔）。
        level : str
            最低日志级别：V/D/I/W/E/F。
        process : str
            进程名或 PID 过滤。

        Returns
        -------
        dict
            ``{"ok": True/False, "name": ..., "pid": ...}``
        """
        if self._cancelled:
            return {"ok": False, "error": self._cancel_reason or "script_cancelled"}
        if clear_before:
            try:
                self.driver.clear_log()
            except Exception:
                pass
            time.sleep(0.5)

        if not name:
            name = f"logcat_{time.strftime('%H%M%S')}"
        if hasattr(self, "_logcat_processes") and name in self._logcat_processes:
            return {"ok": False, "error": f"logcat '{name}' already running"}

        # Keep the driver's ordinary-path writer inside a private temporary root.
        out_root = (
            self._session.logcat_dir
            if self._session
            else pathlib.Path(self.out_dir).absolute()
        )
        out_path = out_root / f"{_safe(name)}_{uuid.uuid4().hex}.txt"
        with safe_directory(out_root, create=True, writable=True):
            pass
        # Keep failed captures after context destruction as well as for retry.
        # Python >=3.13: delete=False disables implicit cleanup, explicit cleanup
        # still runs on successful import or unsuccessful capture startup.
        temporary = tempfile.TemporaryDirectory(prefix="pp-log-", delete=False)
        try:
            (pathlib.Path(temporary.name) / ".owner.json").write_text(
                json.dumps({"pid": os.getpid()}), encoding="utf-8"
            )
        except OSError:
            pass
        driver_path = pathlib.Path(temporary.name).resolve() / "capture.txt"

        # Delegate to driver's platform-specific log capture
        try:
            result = self.driver.start_log_capture(
                str(driver_path),
                tags=tag,
                exclude_tags=exclude_tag,
                level=level,
                process=process,
            )
        except BaseException:
            temporary.cleanup()
            raise
        if not result.get("ok"):
            temporary.cleanup()

        if result.get("ok"):
            if not hasattr(self, "_logcat_processes"):
                self._logcat_processes: dict[str, dict] = {}
            self._logcat_processes[name] = {
                "path": out_path,
                "driver_output_path": str(driver_path),
                "temporary": temporary,
            }
            desc_parts = []
            if tag:
                desc_parts.append(f"tag={tag}")
            if level:
                desc_parts.append(f"level>={level.upper()}")
            if exclude_tag:
                desc_parts.append(f"exclude={exclude_tag}")
            desc = f" ({', '.join(desc_parts)})" if desc_parts else ""
            _runner_log(f"  [log] 开始捕获 logcat → {name}{desc}")
        return {
            "ok": result.get("ok", False),
            "name": name,
            "pid": result.get("pid"),
            "path": str(out_path),
        }

    def stop_logcat(self, name: str = "") -> dict:
        """停止 logcat/hilog 捕获并保存文件。
        Stop log capture and save file.

        如果 ``name`` 为空且只有一个在运行，则自动停止它。
        If ``name`` is empty and only one is running, auto-stop it.
        """
        if not hasattr(self, "_logcat_processes"):
            return {"ok": False, "error": "no logcat running"}
        self._teardown_depth += 1
        try:
            return self._stop_logcat_impl(name)
        finally:
            self._teardown_depth = max(0, self._teardown_depth - 1)

    def _stop_logcat_impl(self, name: str = "") -> dict:
        procs = self._logcat_processes

        # Auto-resolve name if only one running
        if not name and len(procs) == 1:
            name = next(iter(procs))
        if name not in procs:
            return {"ok": False, "error": f"logcat '{name}' not found"}

        info = procs[name]
        if info.get("temporary") is not None:
            try:
                (pathlib.Path(info["temporary"].name) / ".owner.json").unlink(missing_ok=True)
            except OSError:
                pass
        out_path = info["path"]
        driver_output_path = info.get("driver_output_path", str(out_path))

        try:
            if not info.get("stopped"):
                result = self.driver.stop_log_capture(driver_output_path)
                if not result.get("ok"):
                    if result.get("terminal") is True and result.get("stopped") is True:
                        procs.pop(name)
                        if not hasattr(self, "_retained_logcat_captures"):
                            self._retained_logcat_captures = {}
                        self._retained_logcat_captures[name] = info
                    _runner_log(
                        f"  [log] 捕获停止失败，原始材料保留于 {driver_output_path}"
                    )
                    return {
                        "ok": False,
                        "name": name,
                        "error": result.get("error", "capture stop failed"),
                        "retained_capture_path": driver_output_path,
                    }
                info["stopped"] = True
                info["stop_result"] = result
            result = info["stop_result"]
            with safe_directory(out_path.parent, writable=True) as folder:
                folder.copy_file(out_path.name, pathlib.Path(driver_output_path))
        except (ValueError, OSError) as error:
            _runner_log(
                f"  [log] 捕获导入失败，原始材料保留于 {driver_output_path}: {error}"
            )
            # Keep the TemporaryDirectory object alive and allow explicit retry;
            # losing the only raw capture is worse than a failed archive import.
            return {
                "ok": False,
                "name": name,
                "error": str(error),
                "retained_capture_path": driver_output_path,
            }
        procs.pop(name)
        if info.get("temporary"):
            info["temporary"].cleanup()
        lines = result.get("lines", 0)
        _runner_log(f"  [log] logcat 已保存 → {out_path.name} ({lines} 行)")
        return {
            "ok": result.get("ok", False),
            "name": name,
            "path": str(out_path),
            "lines": lines,
        }

    # ---- 自动观测辅助 ----

    def _observe(
        self,
        action: str,
        detail: str = "",
        *,
        status: str = "ok",
        element: Any = None,
    ) -> None:
        """内部方法：在 API 调用后执行自动日志/截图，并保存到 RunSession。

        Parameters:
            action: 操作名称（find_text / find_image / scroll_to_find 等）
            detail: 操作详情
            status: "ok" | "fail"
            element: 可选 UIElement，成功时传入以在截图上标注元素位置
        """
        self._step_counter += 1
        step = self._step_counter

        # Formatted console output
        if self.auto_log:
            ts = time.strftime("%H:%M:%S")
            mark = "\u2713" if status == "ok" else "\u2717"
            step_str = f"Step {step:>2d}"
            line = f"  [{ts}] {mark} {step_str} | {action}"
            if detail:
                line += f"  {detail}"
            _runner_log(line)

        # Screenshot
        png_bytes: bytes | None = None
        capture_error = ""
        annotated_path = None
        if self.auto_screenshot:
            try:
                png_bytes = self.driver.screen.screenshot()
                if not png_bytes:
                    capture_error = "screenshot returned no bytes"
            except Exception as exc:
                capture_error = str(exc)

        # Preserve the original; annotated views are separate artifacts.
        if png_bytes and element is not None and status == "ok" and self._session:
            annotated = _annotate_screenshot(png_bytes, element)
            if annotated != png_bytes:
                try:
                    annotated_path = self._session.save_screenshot(
                        f"{step:03d}_{action}_annotated", annotated
                    ).name
                except Exception as exc:
                    capture_error = f"annotation save failed: {exc}"

        # Save to RunSession (consolidated steps.json + screenshot to screenshots/)
        if self._session:
            try:
                self._session.add_step(
                    step,
                    action,
                    status,
                    detail,
                    png_bytes=png_bytes,
                    extra={
                        "capture_error": capture_error,
                        "annotated_screenshot": annotated_path,
                    },
                )
            except Exception:
                if self._session._business.active is not None:
                    raise
        elif png_bytes:
            try:
                out_root = pathlib.Path(self.out_dir)
                path = (
                    out_root
                    / f"auto_step{step:03d}_{_safe(action, 30)}_{uuid.uuid4().hex}.png"
                )
                with safe_directory(out_root, create=True, writable=True) as folder:
                    folder.write_bytes(path.name, png_bytes)
            except Exception:
                pass
