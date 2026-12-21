"""弹窗自动检测与关闭 / Automatic popup detection and dismissal.

三层本地检测管线：
1. Window 层级检测 — 通过 dumpsys window / hidumper WindowManagerService 快速判断是否有 Dialog Window
2. UI 树结构分析 — 检查 class_name / resource_id / 遮罩层等结构特征
3. 文本规则匹配 — 内置 DEFAULT_RULES 覆盖中/英/日常见弹窗

检测到弹窗后，查找并点击关闭按钮。
Three-layer local detection pipeline:
1. Window layer detection — dumpsys window / hidumper WindowManagerService for Dialog windows
2. UI tree structure analysis — class_name / resource_id / overlay detection
3. Text rule matching — built-in DEFAULT_RULES for common popups
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional, Sequence

if TYPE_CHECKING:
    from phone_pilot.core.ui_node import UINode
    from phone_pilot.script_api.context import ScriptContext


# ---------------------------------------------------------------------------
# PopupRule — 弹窗规则
# ---------------------------------------------------------------------------


@dataclass
class PopupRule:
    """弹窗关闭规则 / Popup dismissal rule.

    字段 / Fields:
        name            — 规则名称（日志用）/ Rule name for logging
        detect_texts    — 检测文本列表（任一匹配即命中）/ Detection texts (any match triggers)
        dismiss_texts   — 关闭按钮文本（按优先级尝试）/ Dismiss button texts (priority order)
        dismiss_resource_ids — 按 resource_id 关闭 / Dismiss by resource_id
        detect_class_names   — 检测 class_name 特征 / Detect by class_name
        detect_resource_ids  — 检测 resource_id 特征 / Detect by resource_id
        priority        — 优先级（越高越先检查）/ Priority (higher = checked first)
        enabled         — 是否启用 / Enabled
    """

    name: str = ""
    detect_texts: list[str] = field(default_factory=list)
    dismiss_texts: list[str] = field(default_factory=list)
    dismiss_resource_ids: list[str] = field(default_factory=list)
    detect_class_names: list[str] = field(default_factory=list)
    detect_resource_ids: list[str] = field(default_factory=list)
    priority: int = 0
    enabled: bool = True


# ---------------------------------------------------------------------------
# 内置默认规则 / Built-in default rules
# ---------------------------------------------------------------------------

DEFAULT_RULES: list[PopupRule] = [
    # 系统 ANR / 崩溃弹窗 / System ANR & crash dialogs
    PopupRule(
        name="system_anr_crash",
        detect_texts=[
            "无响应",
            "没有响应",
            "屡次停止运行",
            "已停止运行",
            "关闭应用",
            "isn't responding",
            "keeps stopping",
            "has stopped",
            "Close app",
        ],
        dismiss_texts=[
            "关闭应用",
            "关闭",
            "Close app",
            "Close",
            "确定",
            "OK",
        ],
        dismiss_resource_ids=[
            "android:id/aerr_close",
            "android:id/button1",
        ],
        detect_class_names=["AlertDialog"],
        detect_resource_ids=[
            "android:id/aerr_close",
            "android:id/aerr_wait",
            "android:id/aerr_restart",
        ],
        priority=110,
    ),
    # 系统权限弹窗 / System permission dialogs
    PopupRule(
        name="system_permission",
        detect_texts=[
            "允许",
            "位置权限",
            "存储权限",
            "相机权限",
            "通知权限",
            "麦克风权限",
            "剪贴板",
            "媒体和文件",
            "仅本次允许",
            "不允许",
            "无线局域网",
            "无线局域网与蜂窝网络",
            "想访问您的",
            "想使用您的",
            "想要访问您的",
            "想要使用您的",
            "想给您发送通知",
            "想要给您发送通知",
            "想要使用蓝牙",
            "想使用蓝牙",
            "是否允许“",
            "允许粘贴",
            "com.ohos.permissionmanager",
            "com.apple.springboard",
            "SpringBoard",
            "Allow",
            "Permission",
            "While using",
            "Only this time",
            "Would Like to Access",
            "Would Like to Use",
            "Would Like to Send You Notifications",
            "Would Like to Find and Connect",
            "Would Like to Paste from",
            "Allow Paste",
            "WLANとデータ通信",
            "WLANとモバイルデータ通信",
            "ワイヤレスデータ",
            "モバイルデータ通信",
            "WLAN & Cellular",
            "Wireless Data",
            "无线局域网与蜂窝移动数据",
            "使用无线局域网与蜂窝网络",
        ],
        dismiss_texts=[
            "仅本次允许",
            "仅在使用中允许",
            "使用App时允许",
            "始终允许",
            "无线局域网与蜂窝网络",
            "无线局域网与蜂窝移动数据",
            "允许使用",
            "允许粘贴",
            "允许",
            "好",
            "Allow While Using App",
            "While using the app",
            "Allow only while in use",
            "Only this time",
            "Always Allow",
            "WLAN & Cellular Data",
            "WLAN & Cellular",
            "Allow Paste",
            "Allow",
            "Keep",
            "OK",
            "WLANとデータ通信",
            "WLANとモバイルデータ通信",
            "Appの使用中は許可",
            "1回だけ許可",
            "許可",
            "許可する",
        ],
        dismiss_resource_ids=[
            "com.android.permissioncontroller:id/permission_allow_button",
            "com.android.packageinstaller:id/permission_allow_button",
            "com.ohos.permissionmanager:id/permission_allow_button",
            "android:id/button1",
        ],
        detect_class_names=[
            "AlertDialog",
            "GrantPermissionsActivity",
            "CustomDialog",
            "DialogComponent",
            "XCUIElementTypeAlert",
        ],
        detect_resource_ids=[
            "android:id/alertTitle",
            "com.android.permissioncontroller:id/permission_message",
            "com.ohos.permissionmanager:id/permission_message",
            "com.ohos.permissionmanager:id/permission_allow_button",
        ],
        priority=100,
    ),
    # 通用确认弹窗 / Generic confirmation dialogs
    PopupRule(
        name="generic_confirm",
        detect_texts=["确定", "确认", "知道了", "OK", "Got it", "了解"],
        dismiss_texts=[
            "确定",
            "确认",
            "知道了",
            "OK",
            "Got it",
            "了解",
            "わかりました",
            "閉じる",
        ],
        dismiss_resource_ids=["android:id/button1"],
        detect_class_names=["AlertDialog"],
        detect_resource_ids=["android:id/alertTitle", "android:id/message"],
        priority=80,
    ),
    # 关闭 / 取消按钮 / Close / Cancel buttons
    PopupRule(
        name="close_cancel",
        detect_texts=[
            "关闭",
            "取消",
            "Close",
            "Cancel",
            "Dismiss",
            "不再提示",
            "Skip",
            "跳过",
        ],
        dismiss_texts=[
            "关闭",
            "取消",
            "Close",
            "Cancel",
            "Dismiss",
            "不再提示",
            "Skip",
            "跳过",
            "閉じる",
            "スキップ",
            "広告を閉じる",
            "キャンセル",
        ],
        priority=60,
    ),
    # 系统更新 / System update dialogs
    PopupRule(
        name="system_update",
        detect_texts=[
            "系统更新",
            "System Update",
            "新版本",
            "升级",
            "アップデート",
            "更新",
        ],
        dismiss_texts=[
            "稍后",
            "Later",
            "Not now",
            "以后再说",
            "取消",
            "あとで",
            "Cancel",
        ],
        priority=70,
    ),
    # 系统打开方式选择器 / System app chooser & intent resolver sheets (MIUI / AOSP)
    PopupRule(
        name="system_app_chooser",
        detect_texts=[
            "打开方式",
            "使用以下方式打开",
            "选择要使用的应用",
            "Open with",
            "Complete action using",
            "com.android.intentresolver",
            "com.xiaomi.mipicks",
        ],
        dismiss_texts=[
            "取消",
            "Cancel",
            "关闭",
            "Close",
        ],
        dismiss_resource_ids=[
            "android:id/button2",
            "miuix.stub:id/alertTitle",
        ],
        detect_class_names=[
            "ResolverActivity",
            "ChooserActivity",
            "AppChooserActivity",
        ],
        priority=85,
    ),
    # 日文常见弹窗 / Japanese common dialogs
    PopupRule(
        name="japanese_common",
        detect_texts=[
            "許可",
            "閉じる",
            "確認",
            "同意",
            "WLANとデータ通信",
            "WLANとモバイルデータ通信",
            "ワイヤレスデータ",
        ],
        dismiss_texts=[
            "WLANとデータ通信",
            "WLANとモバイルデータ通信",
            "Appの使用中は許可",
            "1回だけ許可",
            "許可",
            "許可する",
            "閉じる",
            "OK",
            "はい",
            "同意する",
            "同意して続行",
        ],
        priority=50,
    ),
]


# ---------------------------------------------------------------------------
# 弹窗结构特征常量 / Dialog structure detection constants
# ---------------------------------------------------------------------------

# class_name 子串匹配（任一命中则认为是弹窗节点）
_DIALOG_CLASS_PATTERNS = [
    "Dialog",
    "AlertDialog",
    "BottomSheet",
    "PopupWindow",
    "BottomSheetDialog",
    "DialogFragment",
    "CustomDialog",
    "DialogComponent",
    "XCUIElementTypeAlert",
    "XCUIElementTypeSheet",
    "XCUIElementTypeActionSheet",
]

# resource_id 精确匹配（系统标准弹窗组件）
_DIALOG_RESOURCE_IDS = {
    "android:id/alertTitle",
    "android:id/message",
    "android:id/button1",
    "android:id/button2",
    "android:id/button3",
    "android:id/parentPanel",
    "android:id/contentPanel",
    "android:id/aerr_close",
    "android:id/aerr_wait",
    "android:id/aerr_restart",
    "com.ohos.permissionmanager:id/permission_allow_button",
    "com.ohos.permissionmanager:id/permission_message",
}

# Android Window 层级检测关键字
_DIALOG_WINDOW_PATTERNS = re.compile(
    r"(Dialog|PopupWindow|AlertDialog|BottomSheet|Toast|permission|Application Not Responding|Application Error)",
    re.IGNORECASE,
)

# HarmonyOS Window 层级检测关键字
_DIALOG_WINDOW_PATTERNS_HARMONY = re.compile(
    r"(Dialog|PopupWindow|AlertDialog|BottomSheet|Toast|permission|com\.ohos\.permissionmanager|WINDOW_TYPE_DIALOG|WINDOW_TYPE_FLOAT|WINDOW_TYPE_APP_SUB_WINDOW|subWindowType|isDialog)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# PopupGuard — 弹窗守卫
# ---------------------------------------------------------------------------


class PopupGuard:
    """弹窗守卫 — Window 层级 + UI 树结构 两层本地检测。
    Popup guardian — Window layer + UI tree structure two-layer local detection.

    检测到弹窗后，自动查找并点击关闭按钮。
    Automatically detects and dismisses popups.

    Parameters / 参数:
        ctx: 脚本执行上下文 / Script execution context
        rules: 自定义弹窗规则列表（None 用 DEFAULT_RULES）/ Custom rules (None for defaults)
    """

    def __init__(
        self,
        ctx: "ScriptContext",
        rules: Optional[list[PopupRule]] = None,
    ) -> None:
        self._ctx = ctx
        self._rules = sorted(
            rules or list(DEFAULT_RULES),
            key=lambda r: r.priority,
            reverse=True,
        )

    # ---- 公开接口 ----

    def check_and_dismiss(self, max_rounds: int = 1) -> Optional[dict]:
        """检测并关闭弹窗 / Detect and dismiss popup.

        返回纠正详情 dict（供经验库学习）或 None（无弹窗）。
        Returns fix_detail dict (for experience learning) or None (no popup).

        Parameters / 参数:
            max_rounds: 最大连续关闭轮数（处理多层嵌套弹窗），默认 1 / Max dismissal rounds

        Returns / 返回值:
            dict: {"popup_type": str, "dismiss_text": str, "detect_method": str, ...}
            None: 未检测到弹窗 / No popup detected
        """
        if getattr(self._ctx, "_driver", None) is None:
            return None

        rounds = max(1, int(max_rounds or 1))
        first_result: Optional[dict] = None
        dismissed_count = 0
        for _ in range(rounds):
            single = self._check_and_dismiss_once()
            if not single:
                break
            dismissed_count += 1
            if first_result is None:
                first_result = dict(single)
            first_result["dismissed_count"] = dismissed_count
            first_result["dismissed"] = True
        return first_result

    def _check_and_dismiss_once(self) -> Optional[dict]:
        """Execute a single popup detection + dismissal pass (with OCR fallback on dynamic video ads)."""
        nodes: list[Any] = []
        ui_not_idle = False
        try:
            nodes = list(self._ctx.driver.ui.dump_ui_nodes() or [])
        except Exception as exc:
            err_s = str(exc).lower()
            last_err = str(getattr(getattr(self._ctx.driver, "ui", None), "_last_dump_error", "") or "").lower()
            ui_not_idle = "ui_not_idle" in err_s or "could not get idle state" in err_s or last_err == "ui_not_idle"
            if not ui_not_idle:
                return None

        # 1. Window 层级检测（快速路径）
        has_dialog_window = self._check_window_layer()

        # 2. UI 树结构分析
        structure_info = self._analyze_ui_structure(nodes) if nodes else {"is_popup": False, "type": "", "dialog_nodes": []}

        if nodes and (has_dialog_window or structure_info.get("is_popup")):
            # 先尝试结构化关闭（resource_id）
            result = self._dismiss_by_structure(nodes, structure_info)
            if result:
                result["detect_method"] = (
                    "window_layer" if has_dialog_window else "ui_structure"
                )
                return result

            # 再尝试文本规则关闭
            result = self._dismiss_by_rules(nodes)
            if result:
                result["detect_method"] = "text_rule"
                return result

        # 3. 即使结构检测未命中，也尝试文本规则（覆盖自定义弹窗）
        if nodes and not has_dialog_window and not structure_info.get("is_popup"):
            result = self._dismiss_by_rules(nodes)
            if result:
                result["detect_method"] = "text_rule_fallback"
                return result

        # 4. 全屏插屏广告（AdActivity / Interstitial / AdMob WebView `aclk?sa=`）角标 [×] 或 Back 兜底关闭
        ad_res = self._dismiss_ad_interstitial(nodes)
        if ad_res:
            return ad_res

        # 5. 全屏商业 VIP / 订阅付费墙（含左上/右上角伪装标签或纯图形 [×] 关闭键）安全零内购关闭
        vip_res = self._dismiss_vip_paywall(nodes)
        if vip_res:
            return vip_res

        # 6. 动态视频广告或自定义遮罩触发 ui_not_idle / 空节点时，走单帧 OCR 识别关闭/跳过按钮
        if (ui_not_idle or has_dialog_window) and not nodes:
            ocr_res = self._dismiss_by_ocr_fallback()
            if ocr_res:
                return ocr_res

        return None

    def _dismiss_ad_interstitial(self, nodes: Sequence["UINode"]) -> Optional[dict]:
        """Detect and dismiss full-screen in-app ad interstitials (e.g. AdMob `AdActivity` / `aclk?sa=`)."""
        act_cls = ""
        try:
            act_info = self._ctx.driver.ui.get_current_activity()
            if isinstance(act_info, dict):
                act_cls = str(act_info.get("activity") or "").lower()
        except Exception:
            act_cls = ""

        has_ad_activity = any(
            k in act_cls for k in ("adactivity", "interstitial", "appopenad", "fullscreenvideo")
        )
        has_ad_dom = any(
            "aclk?sa=" in str(getattr(n, "text", "") or "")
            or "app-interstitial-slot" in str(getattr(n, "resource_id", "") or "")
            for n in nodes
        )
        if not (has_ad_activity or has_ad_dom):
            return None

        # 1) Only tap explicit close/skip labels/descriptions/glyphs (NEVER tap arbitrary corner images like AdChoices [i] or app icon!).
        # AdMob interstitials often gate the Close/Skip button behind a ~3-5s countdown after cold start; poll briefly if still counting down.
        close_keywords = (
            "close",
            "skip",
            "dismiss",
            "关闭",
            "跳过",
            "閉じる",
            "スキップ",
        )
        close_glyphs = ("×", "✕", "✖", "╳")

        cur_nodes = list(nodes)
        for attempt in range(3):
            for n in cur_nodes:
                c = n.center() if hasattr(n, "center") else None
                if not c:
                    continue
                nt = str(getattr(n, "text", "") or "").strip()
                nd = str(getattr(n, "content_desc", "") or "").strip()
                rid = str(getattr(n, "resource_id", "") or "").strip().lower()
                comb_low = f"{nt} {nd}".lower()
                is_explicit_close = (
                    nt in close_glyphs
                    or nd in close_glyphs
                    or any(kw in comb_low for kw in close_keywords)
                    or any(rk in rid for rk in ("close", "skip", "dismiss", "btn_skip"))
                )
                if is_explicit_close and "aclk?sa=" not in nt:
                    try:
                        self._ctx.driver.input.tap(int(c[0]), int(c[1]))
                        time.sleep(0.5)
                        return {
                            "popup_type": "ad_interstitial",
                            "dismiss_text": nt or nd or rid or "close",
                            "detect_method": "ad_activity_close",
                            "center": [int(c[0]), int(c[1])],
                        }
                    except Exception:
                        pass

            ocr_res = self._dismiss_by_ocr_fallback()
            if ocr_res:
                return ocr_res

            # Try KEYCODE_BACK; if AdMob countdown blocks Back, wait 1.8s for Close button to unlock and re-dump!
            try:
                if hasattr(self._ctx.driver, "go_back"):
                    self._ctx.driver.go_back()
                else:
                    self._ctx.driver.input.keyevent("KEYCODE_BACK")
            except Exception:
                pass
            time.sleep(1.5 if attempt < 2 else 0.5)
            try:
                post_act = self._ctx.driver.ui.get_current_activity()
                post_cls = str((post_act or {}).get("activity") or "").lower() if isinstance(post_act, dict) else ""
                if post_cls and not any(k in post_cls for k in ("adactivity", "interstitial", "appopenad", "fullscreenvideo")):
                    return {
                        "popup_type": "ad_interstitial",
                        "dismiss_text": "KEYCODE_BACK",
                        "detect_method": "ad_activity_back",
                    }
                if attempt < 2:
                    from phone_pilot.core import ui_snapshot_cache

                    ui_snapshot_cache.invalidate()
                    cur_nodes = list(self._ctx.driver.ui.dump_ui_nodes() or [])
            except Exception:
                break

        return None

    def _dismiss_by_ocr_fallback(self) -> Optional[dict]:
        """Fallback dismissal for animated/video overlays where UIAutomator reports ui_not_idle."""
        strict_tokens = ("跳过广告", "关闭广告", "跳过", "skip ad", "skip", "close", "dismiss")
        try:
            from phone_pilot.mcp._page_state_tools import _ocr_fallback_elements_and_texts

            png_bytes = self._ctx.driver.screen.screenshot()
            if not isinstance(png_bytes, (bytes, bytearray)) or len(png_bytes) < 64:
                return None
            ocr_elems, _ = _ocr_fallback_elements_and_texts(bytes(png_bytes))
            for oe in ocr_elems:
                lbl = str(oe.get("label") or "").strip()
                lbl_low = lbl.lower()
                if any(lbl_low == tok or (len(tok) >= 4 and tok in lbl_low) for tok in strict_tokens):
                    c = oe.get("center") or [0, 0]
                    cx, cy = int(c[0]), int(c[1])
                    if cx > 0 and cy > 0:
                        self._ctx.driver.input.tap(cx, cy)
                        time.sleep(0.4)
                        return {
                            "popup_type": "dynamic_overlay_ocr",
                            "dismiss_text": lbl,
                            "detect_method": "ocr_fallback",
                            "center": [cx, cy],
                        }
        except Exception:
            pass
        return None

    def _dismiss_vip_paywall(self, nodes: Sequence["UINode"]) -> Optional[dict]:
        """Safely dismiss commercial VIP/subscription paywalls (including mislabeled corner [X] buttons)."""
        from phone_pilot.ios.ui.automator import detect_ios_paywall_overlay

        if not nodes or not detect_ios_paywall_overlay(list(nodes)):
            return None

        forbidden_tap_words = (
            "restore",
            "subscribe",
            "continue",
            "trial",
            "unlock",
            "purchase",
            "buy",
            "pay",
            "terms",
            "privacy",
            "policy",
            "redeem",
            "恢复",
            "订阅",
            "继续",
            "试用",
            "购买",
            "支付",
            "协议",
            "隐私",
        )
        explicit_close_words = (
            "close",
            "dismiss",
            "not now",
            "maybe later",
            "no thanks",
            "skip",
            "关闭",
            "跳过",
            "暂不",
            "以后再说",
            "閉じる",
            "スキップ",
        )
        close_glyphs = ("×", "✕", "✖", "╳")

        sw, sh = 0, 0
        try:
            sz = self._ctx.driver.screen.get_screen_size()
            if isinstance(sz, (tuple, list)) and len(sz) == 2:
                sw, sh = int(sz[0] or 0), int(sz[1] or 0)
        except Exception:
            sw, sh = 0, 0
        if sw <= 0 or sh <= 0:
            max_x = max(((n.bounds_tuple() or (0, 0, 0, 0))[2] for n in nodes), default=1080)
            max_y = max(((n.bounds_tuple() or (0, 0, 0, 0))[3] for n in nodes), default=2400)
            sw, sh = max(320, max_x), max(568, max_y)

        forbidden_boxes: list[tuple[int, int, int, int]] = []
        for n in nodes:
            b = n.bounds_tuple() if hasattr(n, "bounds_tuple") else None
            c = n.center() if hasattr(n, "center") else None
            nt = str(getattr(n, "text", "") or "").strip()
            nd = str(getattr(n, "content_desc", "") or "").strip()
            rid = str(getattr(n, "resource_id", "") or "").strip()
            comb_low = f"{nt} {nd} {rid}".lower()
            if any(fw in comb_low for fw in forbidden_tap_words):
                if b:
                    forbidden_boxes.append(b)
                continue
            if not c:
                continue
            if (
                nt in close_glyphs
                or nd in close_glyphs
                or any(cw in comb_low for cw in explicit_close_words)
            ):
                self._ctx.driver.input.tap(int(c[0]), int(c[1]))
                time.sleep(0.45)
                return {
                    "popup_type": "vip_paywall",
                    "dismiss_text": nt or nd or rid or "close",
                    "detect_method": "vip_paywall_explicit_close",
                    "center": [int(c[0]), int(c[1])],
                }

        def _hits_forbidden(px: int, py: int) -> bool:
            return any(
                (fb[0] - 12) <= px <= (fb[2] + 12) and (fb[1] - 12) <= py <= (fb[3] + 12)
                for fb in forbidden_boxes
            )

        try:
            from phone_pilot.extensions.vision.icon_detect import detect_pure_graphic_icons

            png_bytes = self._ctx.driver.screen.screenshot()
            if isinstance(png_bytes, (bytes, bytearray)) and len(png_bytes) > 64:
                icons = detect_pure_graphic_icons(
                    bytes(png_bytes),
                    roi=(0, 0, sw, max(120, int(sh * 0.18))),
                    existing_elements=[],
                    max_icons=6,
                )
                for ic in icons:
                    cx, cy = int(ic["center"][0]), int(ic["center"][1])
                    in_corner = cx <= int(sw * 0.22) or cx >= int(sw * 0.78)
                    if (
                        (ic.get("icon_kind") == "close_x" or in_corner)
                        and not _hits_forbidden(cx, cy)
                    ):
                        self._ctx.driver.input.tap(cx, cy)
                        time.sleep(0.45)
                        return {
                            "popup_type": "vip_paywall",
                            "dismiss_text": str(ic.get("label") or "[icon:close_x]"),
                            "detect_method": "vip_paywall_cv_corner_icon",
                            "center": [cx, cy],
                        }
        except Exception:
            pass

        corner_candidates: list[tuple[int, int, int, str]] = []
        for n in nodes:
            b = n.bounds_tuple() if hasattr(n, "bounds_tuple") else None
            c = n.center() if hasattr(n, "center") else None
            if not b or not c:
                continue
            bw, bh = max(1, b[2] - b[0]), max(1, b[3] - b[1])
            cx, cy = int(c[0]), int(c[1])
            cls_low = str(getattr(n, "class_name", "") or "").lower()
            nt = str(getattr(n, "text", "") or getattr(n, "content_desc", "") or "").strip()
            if (
                cy <= int(sh * 0.16)
                and (cx <= int(sw * 0.20) or cx >= int(sw * 0.80))
                and bw <= int(sw * 0.18)
                and bh <= int(sh * 0.08)
                and (bool(getattr(n, "clickable", False)) or "button" in cls_low or "image" in cls_low)
                and not _hits_forbidden(cx, cy)
            ):
                area = bw * bh
                corner_candidates.append((area, cx, cy, nt or "corner_close"))
        if corner_candidates:
            corner_candidates.sort(key=lambda item: item[0])
            _, tx, ty, t_lbl = corner_candidates[0]
            self._ctx.driver.input.tap(tx, ty)
            time.sleep(0.45)
            return {
                "popup_type": "vip_paywall",
                "dismiss_text": t_lbl,
                "detect_method": "vip_paywall_mislabeled_corner_button",
                "center": [tx, ty],
            }

        return None

    def add_rule(self, rule: PopupRule) -> None:
        """添加自定义规则 / Add custom rule."""
        self._rules.append(rule)
        self._rules.sort(key=lambda r: r.priority, reverse=True)

    # ---- 第一层：Window 层级检测 ----

    def _check_window_layer(self) -> bool:
        """通过 dumpsys / hidumper window / WDA alert 检测是否有 Dialog Window。
        Check for Dialog windows via dumpsys window, hidumper, or WDA alert.
        """
        try:
            platform = getattr(self._ctx.driver, "platform", None)
            if callable(platform):
                platform = platform()
            if platform == "android":
                return self._check_window_android()
            elif platform == "harmony":
                return self._check_window_harmony()
            elif platform == "ios":
                return self._check_window_ios()
        except Exception:
            pass
        return False

    def _check_window_ios(self) -> bool:
        """iOS: 检测是否有 XCUIElementTypeAlert 或 XCUIElementTypeSheet 窗口。"""
        try:
            driver = getattr(self._ctx, "driver", None)
            if driver and hasattr(driver, "ui"):
                alerts = driver.ui.find_elements({"class_name": "XCUIElementTypeAlert"})
                if alerts:
                    return True
                sheets = driver.ui.find_elements({"class_name": "XCUIElementTypeSheet"})
                if sheets:
                    return True
        except Exception:
            pass
        return False

    def _check_window_android(self) -> bool:
        """Android: dumpsys window windows → 检测 Dialog 类型 Window."""
        try:
            from phone_pilot.android.adb.runner import CommandRunner, adb_prefix

            serial = self._ctx.device_serial or ""
            cmd = adb_prefix(serial) + ["shell", "dumpsys", "window", "windows"]
            result = CommandRunner.run(cmd, check=False, log_output=False)
            if result and result.stdout:
                output = result.stdout
                # 查找活动的 Dialog/PopupWindow/Alert 窗口
                return bool(_DIALOG_WINDOW_PATTERNS.search(output))
        except Exception:
            pass
        return False

    def _check_window_harmony(self) -> bool:
        """HarmonyOS: hidumper -s WindowManagerService -a -a → 检测 Dialog / Permission 等窗口。
        HarmonyOS: inspect active windows via hidumper WindowManagerService.
        """
        try:
            output = ""
            try:
                from phone_pilot.harmony.hdc.runner import HdcCommandRunner
                from phone_pilot.harmony.hdc.utils import hdc_prefix

                serial = getattr(self._ctx, "device_serial", "") or ""
                cmd = hdc_prefix(serial) + [
                    "shell",
                    "hidumper",
                    "-s",
                    "WindowManagerService",
                    "-a",
                    "-a",
                ]
                result = HdcCommandRunner.run(cmd, check=False, log_output=False)
                if result and getattr(result, "stdout", None):
                    output = result.stdout
            except Exception:
                pass

            # Fallback: driver.shell if available
            if not output and hasattr(self._ctx, "driver") and hasattr(self._ctx.driver, "shell"):
                try:
                    res = self._ctx.driver.shell("hidumper -s WindowManagerService -a -a")
                    if isinstance(res, dict):
                        output = res.get("stdout", "") or ""
                    elif isinstance(res, str):
                        output = res
                except Exception:
                    pass

            if output:
                return bool(_DIALOG_WINDOW_PATTERNS_HARMONY.search(output))
        except Exception:
            pass
        return False

    # ---- 第二层：UI 树结构分析 ----

    def _analyze_ui_structure(self, nodes: Sequence["UINode"]) -> dict:
        """分析 UI 树结构特征判断是否有弹窗。
        Analyze UI tree structure to detect popup characteristics.

        检查点 / Checks:
        1. class_name 包含 Dialog/AlertDialog/BottomSheet/PopupWindow/CustomDialog/DialogComponent
        2. package / bundleName 命中系统权限弹窗 (com.ohos.permissionmanager)
        3. resource_id 命中系统标准弹窗组件 (含 com.ohos.permissionmanager)
        4. 是否有覆盖大面积的遮罩层
        """
        info: dict[str, Any] = {"is_popup": False, "type": "", "dialog_nodes": []}

        screen_size = None
        try:
            screen_size = self._ctx.driver.screen.get_screen_size()
        except Exception:
            pass

        for node in nodes:
            # 检查 class_name
            cls = getattr(node, "class_name", "") or ""
            for pattern in _DIALOG_CLASS_PATTERNS:
                if pattern.lower() in cls.lower():
                    info["is_popup"] = True
                    info["type"] = "dialog_class"
                    info["dialog_nodes"].append(node)
                    break

            # 检查 package / bundleName / class_name 命中 HarmonyOS 权限弹窗或 iOS SpringBoard
            pkg = (
                getattr(node, "package", "")
                or getattr(node, "bundle_name", "")
                or getattr(node, "bundleName", "")
                or ""
            )
            pkg_lower = pkg.lower()
            if "com.ohos.permissionmanager" in pkg or "com.ohos.permissionmanager" in cls:
                info["is_popup"] = True
                if not info["type"]:
                    info["type"] = "permission_dialog"
                if node not in info["dialog_nodes"]:
                    info["dialog_nodes"].append(node)
            elif "springboard" in pkg_lower or "com.apple.springboard" in pkg_lower:
                if any(p.lower() in cls.lower() for p in ("alert", "sheet", "dialog", "action")):
                    info["is_popup"] = True
                    if not info["type"]:
                        info["type"] = "permission_dialog"
                    if node not in info["dialog_nodes"]:
                        info["dialog_nodes"].append(node)

            # 检查 resource_id
            res_id = getattr(node, "resource_id", "") or ""
            if res_id in _DIALOG_RESOURCE_IDS or "com.ohos.permissionmanager" in res_id:
                info["is_popup"] = True
                if not info["type"]:
                    info["type"] = (
                        "permission_dialog"
                        if "com.ohos.permissionmanager" in res_id
                        else "dialog_resource_id"
                    )
                if node not in info["dialog_nodes"]:
                    info["dialog_nodes"].append(node)

            # 检查覆盖面积（遮罩层检测）
            if screen_size and not info["is_popup"]:
                bounds = getattr(node, "bounds_tuple", lambda: None)()
                if bounds and not getattr(node, "clickable", False):
                    x1, y1, x2, y2 = bounds
                    sw, sh = screen_size
                    area = (x2 - x1) * (y2 - y1)
                    screen_area = sw * sh
                    if screen_area > 0 and area / screen_area > 0.7:
                        # 大面积非可点击元素 → 可能是遮罩层
                        text = getattr(node, "text", "") or ""
                        if not text:  # 遮罩层通常没有文字
                            info["is_popup"] = True
                            info["type"] = "overlay_mask"

        return info

    # ---- 关闭逻辑 ----

    def _dismiss_by_structure(
        self, nodes: Sequence["UINode"], structure_info: dict
    ) -> Optional[dict]:
        """通过系统标准 resource_id 关闭弹窗。
        Dismiss popup using standard Android resource_ids.
        """
        # 查找 button1/button2/button3（Android AlertDialog 标准按钮）
        for target_id in [
            "android:id/button1",
            "android:id/button2",
            "android:id/button3",
        ]:
            for node in nodes:
                res_id = getattr(node, "resource_id", "") or ""
                if res_id == target_id and getattr(node, "clickable", False):
                    center = node.center()
                    if center:
                        try:
                            self._ctx.driver.input.tap(center[0], center[1])
                            time.sleep(0.5)
                            return {
                                "popup_type": structure_info.get("type", "dialog"),
                                "dismiss_text": getattr(node, "text", "") or target_id,
                                "dismiss_resource_id": target_id,
                            }
                        except Exception:
                            pass
        return None

    def _dismiss_by_rules(self, nodes: Sequence["UINode"]) -> Optional[dict]:
        """通过文本规则匹配并关闭弹窗。
        Dismiss popup using text-based rules.
        """
        # 收集所有可见文本与标识
        all_texts: list[str] = []
        for node in nodes:
            for attr in ("text", "content_desc"):
                val = getattr(node, attr, "") or ""
                if val:
                    all_texts.append(val)
            for attr in ("package", "bundle_name", "bundleName"):
                val = getattr(node, attr, "") or ""
                if val:
                    all_texts.append(val)

        for rule in self._rules:
            if not rule.enabled:
                continue

            # 检测是否有弹窗特征文本
            detected = False
            for dt in rule.detect_texts:
                if any(dt in t for t in all_texts):
                    detected = True
                    break

            if not detected:
                # 也检查 detect_class_names / detect_resource_ids / package
                for node in nodes:
                    cls = getattr(node, "class_name", "") or ""
                    for dcls in rule.detect_class_names:
                        if dcls.lower() in cls.lower():
                            detected = True
                            break
                    if detected:
                        break
                    res_id = getattr(node, "resource_id", "") or ""
                    for drid in rule.detect_resource_ids:
                        if drid == res_id:
                            detected = True
                            break
                    if detected:
                        break
                    pkg = (
                        getattr(node, "package", "")
                        or getattr(node, "bundle_name", "")
                        or getattr(node, "bundleName", "")
                        or ""
                    )
                    for dt in rule.detect_texts:
                        if dt and dt in pkg:
                            detected = True
                            break
                    if detected:
                        break

            if not detected:
                continue

            # 尝试点击关闭按钮（按 resource_id 优先）
            for dismiss_rid in rule.dismiss_resource_ids:
                for node in nodes:
                    res_id = getattr(node, "resource_id", "") or ""
                    if res_id == dismiss_rid and getattr(node, "clickable", False):
                        center = node.center()
                        if center:
                            try:
                                self._ctx.driver.input.tap(center[0], center[1])
                                time.sleep(0.5)
                                return {
                                    "popup_type": rule.name,
                                    "dismiss_text": getattr(node, "text", "")
                                    or dismiss_rid,
                                    "dismiss_resource_id": dismiss_rid,
                                    "rule_name": rule.name,
                                }
                            except Exception:
                                pass

            # Fallback: 按文本查找关闭按钮
            for dismiss_text in rule.dismiss_texts:
                for node in nodes:
                    node_text = getattr(node, "text", "") or ""
                    node_desc = getattr(node, "content_desc", "") or ""

                    # 避免 "允许" 误匹配 "不允许" / "Allow" 误匹配 "Don't allow" 等否定按钮
                    if ("不允许" in node_text or "不允许" in node_desc) and "允许" in dismiss_text and "不允许" not in dismiss_text:
                        continue
                    if dismiss_text.lower() == "allow":
                        lower_combined = f"{node_text} {node_desc}".lower()
                        if any(
                            neg in lower_combined
                            for neg in ("don't allow", "dont allow", "not allow", "never allow", "disallow")
                        ):
                            continue

                    is_clickable = getattr(node, "clickable", False) or "button" in getattr(node, "class_name", "").lower()
                    if (
                        dismiss_text in node_text or dismiss_text in node_desc
                    ) and is_clickable:
                        center = node.center()
                        if center:
                            try:
                                self._ctx.driver.input.tap(center[0], center[1])
                                time.sleep(0.5)
                                return {
                                    "popup_type": rule.name,
                                    "dismiss_text": dismiss_text,
                                    "rule_name": rule.name,
                                }
                            except Exception:
                                pass

        return None


# ---------------------------------------------------------------------------
# Z-Axis Window Occlusion Probe & 2-Strike Circuit Breaker (v2)
# ---------------------------------------------------------------------------

_SYSTEM_HEADS_UP_WINDOW_HINTS = (
    "notificationshade",
    "headsup",
    "floatingnotification",
    "miui_notification",
)

# Pass-through decorative / system chrome windows on MIUI/HyperOS/AOSP that sit at top Z-order
# (e.g. Xiaomi HyperOS `RoundCornerBottom` [0,1900][1080,2400]) and MUST NOT be treated as popup occluders.
_SYSTEM_PASS_THROUGH_WINDOW_HINTS = (
    "roundcorner",
    "screendecoroverlay",
    "navigationbar",
    "statusbar",
    "edgebackgesture",
    "secondaryhomehandle",
    "pipmenuview",
    "inputmethod",
    "wallpaper",
    "shelldroptarget",
    "pointerlocation",
)

_EXTERNAL_NOISE_PACKAGES = (
    "com.android.systemui",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.packageinstaller",
    "com.miui.securitycenter",
    "com.miui.notification",
    "com.huawei.systemmanager",
    "com.hihonor.systemmanager",
    "com.coloros.safecenter",
    "com.vivo.permissionmanager",
)


@dataclass
class WindowOcclusionInfo:
    """Result of inspecting Z-axis visible windows above a target tap coordinate."""

    occluded: bool
    occluder_package: str = ""
    occluder_window: str = ""
    occluder_bounds: Optional[tuple[int, int, int, int]] = None
    is_heads_up_banner: bool = False
    is_external_window: bool = False
    top_window_package: str = ""
    top_window_title: str = ""
    windows_checked: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "occluded": self.occluded,
            "occluder_package": self.occluder_package,
            "occluder_window": self.occluder_window,
            "occluder_bounds": list(self.occluder_bounds) if self.occluder_bounds else None,
            "is_heads_up_banner": self.is_heads_up_banner,
            "is_external_window": self.is_external_window,
            "top_window_package": self.top_window_package,
            "top_window_title": self.top_window_title,
            "windows_checked": self.windows_checked,
        }


def parse_dumpsys_windows(output: str) -> list[dict[str, Any]]:
    """Parse `adb shell dumpsys window windows` into ordered visible window descriptors (top-most first)."""
    windows: list[dict[str, Any]] = []
    if not output:
        return windows

    blocks = re.split(r"(?=^\s*Window\s+#\d+\s+Window\{)", output, flags=re.MULTILINE)
    for block in blocks:
        m_hdr = re.match(r"^\s*Window\s+#(\d+)\s+Window\{[^}]*\s+u\d+\s+([^}\r\n]+)\}", block)
        if not m_hdr:
            continue
        idx = int(m_hdr.group(1))
        title = m_hdr.group(2).strip()

        m_pkg = re.search(r"\bpackage=([A-Za-z0-9_.-]+)", block)
        pkg = m_pkg.group(1) if m_pkg else ""
        if not pkg and "/" in title:
            pkg = title.split("/", 1)[0].strip()
        if not pkg and any(h in title.lower() for h in _SYSTEM_HEADS_UP_WINDOW_HINTS):
            pkg = "com.android.systemui"

        on_screen = bool(
            re.search(r"\bisOnScreen=true\b", block)
            or re.search(r"\bmHasSurface=true\b", block)
        )
        visible_false = bool(re.search(r"\bisVisible=false\b|\bmViewVisibility=0x8\b|\bmViewVisibility=0x4\b", block))
        if not on_screen or visible_false:
            continue

        # Extract frame bounds: Frames: containing=[0,0][1080,2400] or mFrame=[0,0][1080,260]
        bounds: Optional[tuple[int, int, int, int]] = None
        for pat in (
            r"\bmFrame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
            r"\bframe=\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
            r"\bparent=\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
            r"\bcontaining=\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
        ):
            m_fr = re.search(pat, block)
            if m_fr:
                x1, y1, x2, y2 = (int(m_fr.group(i)) for i in range(1, 5))
                if x2 > x1 and y2 > y1:
                    bounds = (x1, y1, x2, y2)
                    break

        is_focused = bool(re.search(r"\bmHasFocus=true\b|\bisFocused=true\b", block))
        windows.append(
            {
                "z_index": idx,
                "title": title,
                "package": pkg,
                "bounds": bounds,
                "is_focused": is_focused,
            }
        )

    windows.sort(key=lambda w: w["z_index"])
    return windows


def inspect_window_occlusion(
    serial: str,
    target_package: str,
    tap_xy: tuple[int, int],
    *,
    dumpsys_output: Optional[str] = None,
    runner: Optional[Any] = None,
) -> WindowOcclusionInfo:
    """Inspect Z-axis visible windows to determine whether `tap_xy` is occluded by an external window."""
    import subprocess

    raw = dumpsys_output
    if raw is None:
        exec_fn = runner or subprocess.run
        try:
            proc = exec_fn(
                ["adb", "-s", serial, "shell", "dumpsys", "window", "windows"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            raw = getattr(proc, "stdout", "") or ""
        except Exception:
            raw = ""

    windows = parse_dumpsys_windows(raw)
    tx, ty = int(tap_xy[0]), int(tap_xy[1])
    top_pkg = windows[0]["package"] if windows else ""
    top_title = windows[0]["title"] if windows else ""

    for win in windows:
        pkg = str(win.get("package") or "")
        title = str(win.get("title") or "")
        title_low = title.lower()
        bounds = win.get("bounds")

        # Skip non-blocking decorative/system chrome overlays (e.g. HyperOS RoundCornerBottom/Top, NavigationBar)
        if any(p in title_low for p in _SYSTEM_PASS_THROUGH_WINDOW_HINTS):
            continue

        # Stop once we reach the target application's own window layer
        if target_package and pkg == target_package:
            return WindowOcclusionInfo(
                occluded=False,
                top_window_package=pkg,
                top_window_title=title,
                windows_checked=len(windows),
            )

        # Skip pure thin status/navigation bars that do not cover the tap point
        covers_tap = False
        if bounds is not None:
            x1, y1, x2, y2 = bounds
            covers_tap = (x1 <= tx <= x2) and (y1 <= ty <= y2)
        else:
            # If bounds unavailable on a known heads-up/system top window and tap is in top 25% region
            if ty <= 480 and any(h in title_low for h in _SYSTEM_HEADS_UP_WINDOW_HINTS):
                covers_tap = True

        if not covers_tap:
            continue

        is_external = bool(pkg) and (not target_package or pkg != target_package)
        in_top_banner_band = bounds is None or (bounds[1] <= 200 and bounds[3] <= 800)
        is_heads_up = any(h in title_low for h in _SYSTEM_HEADS_UP_WINDOW_HINTS) or (
            pkg == "com.android.systemui" and in_top_banner_band
        )
        if is_external or is_heads_up:
            return WindowOcclusionInfo(
                occluded=True,
                occluder_package=pkg or "com.android.systemui",
                occluder_window=title,
                occluder_bounds=bounds,
                is_heads_up_banner=is_heads_up,
                is_external_window=True,
                top_window_package=top_pkg or pkg,
                top_window_title=top_title or title,
                windows_checked=len(windows),
            )

    return WindowOcclusionInfo(
        occluded=False,
        top_window_package=top_pkg,
        top_window_title=top_title,
        windows_checked=len(windows),
    )


def dismiss_heads_up_banner(
    driver: Any,
    banner_bounds: Optional[tuple[int, int, int, int]] = None,
    *,
    serial: Optional[str] = None,
    runner: Optional[Any] = None,
) -> dict[str, Any]:
    """Dismiss a top heads-up notification banner without ever tapping it (prevents jumping into 3rd-party apps).

    Step 1: `cmd statusbar collapse`.
    Step 2: Fast short upward swipe from `y=banner_bottom` to `y=10` (duration_ms=120).
    """
    import subprocess

    exec_fn = runner or subprocess.run
    dev_serial = serial or getattr(driver, "device_serial", "") or getattr(driver, "serial", "")
    if dev_serial:
        try:
            exec_fn(
                ["adb", "-s", str(dev_serial), "shell", "cmd", "statusbar", "collapse"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass

    if banner_bounds and len(banner_bounds) == 4:
        x1, _y1, x2, y2 = banner_bounds
        sx = max(100, (int(x1) + int(x2)) // 2)
        sy = max(120, min(int(y2) - 10, 420))
    else:
        w = 1080
        try:
            if driver is not None and hasattr(driver, "screen") and hasattr(driver.screen, "get_screen_size"):
                w, _ = driver.screen.get_screen_size()
        except Exception:
            pass
        sx = int(w * 0.5)
        sy = 240

    ey = 10
    duration_ms = 120
    swiped = False
    if driver is not None and hasattr(driver, "input") and hasattr(driver.input, "swipe"):
        try:
            driver.input.swipe(sx, sy, sx, ey, duration_ms=duration_ms)
            swiped = True
        except TypeError:
            driver.input.swipe(sx, sy, sx, ey, duration_ms)
            swiped = True
        except Exception:
            swiped = False
    elif dev_serial:
        try:
            proc = exec_fn(
                ["adb", "-s", str(dev_serial), "shell", "input", "swipe", str(sx), str(sy), str(sx), str(ey), str(duration_ms)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            swiped = int(getattr(proc, "returncode", 1)) == 0
        except Exception:
            swiped = False

    return {
        "action": "swipe_up_heads_up",
        "swiped": swiped,
        "from_xy": [sx, sy],
        "to_xy": [sx, ey],
        "duration_ms": duration_ms,
    }


class TwoStrikeOcclusionGuard:
    """2-Strike anti-dead-loop circuit breaker + Z-axis external occlusion clearer.

    Invariant:
    - Never blindly taps the same coordinate more than 2 times without progress.
    - On the 2nd no-progress tap, inspects Z-axis top windows:
      * External occluder (package != target_package): clears via upward swipe (heads-up) or
        PopupGuard rules / optional single VLM call, records `ENV_NOISE_CLEARED`, resets strikes.
      * Own app window on top (no external occlusion): after 3rd unresponsive attempt, trips
        immediately with `TARGET_CONTROL_UNRESPONSIVE` (NEVER presses Back to hide a real bug).
    """

    def __init__(
        self,
        *,
        serial: str,
        target_package: str,
        driver: Any = None,
        popup_guard: Optional[PopupGuard] = None,
        vlm_client: Optional[Any] = None,
        coord_tol_px: int = 24,
        max_noise_clears: int = 3,
        runner: Optional[Any] = None,
    ) -> None:
        self.serial = serial
        self.target_package = target_package
        self.driver = driver
        self.popup_guard = popup_guard
        self.vlm_client = vlm_client
        self.coord_tol_px = coord_tol_px
        self.max_noise_clears = max_noise_clears
        self.runner = runner
        self._last_xy: Optional[tuple[int, int]] = None
        self._no_progress_strikes: int = 0
        self._noise_clears: int = 0
        self.events: list[dict[str, Any]] = []

    def reset(self) -> None:
        self._last_xy = None
        self._no_progress_strikes = 0

    def record_no_progress_tap(
        self,
        tap_xy: tuple[int, int],
        *,
        dumpsys_output: Optional[str] = None,
    ) -> dict[str, Any]:
        """Register a tap that did not produce expected state change and decide next action.

        Returns a dict with `decision` in {"CONTINUE", "CLEARED_RETRY", "FAIL_FAST"}:
        - CONTINUE: strike < 2, allow next attempt
        - CLEARED_RETRY: external noise cleared, strikes reset, caller should retry target tap
        - FAIL_FAST: app's own control is unresponsive (`error_code="TARGET_CONTROL_UNRESPONSIVE"`)
        """
        tx, ty = int(tap_xy[0]), int(tap_xy[1])
        if (
            self._last_xy is not None
            and abs(tx - self._last_xy[0]) <= self.coord_tol_px
            and abs(ty - self._last_xy[1]) <= self.coord_tol_px
        ):
            self._no_progress_strikes += 1
        else:
            self._last_xy = (tx, ty)
            self._no_progress_strikes = 1

        if self._no_progress_strikes < 2:
            return {"decision": "CONTINUE", "strikes": self._no_progress_strikes}

        occ = inspect_window_occlusion(
            self.serial,
            self.target_package,
            (tx, ty),
            dumpsys_output=dumpsys_output,
            runner=self.runner,
        )

        if occ.occluded and occ.is_external_window and self._noise_clears < self.max_noise_clears:
            self._noise_clears += 1
            if occ.is_heads_up_banner:
                clear_res = dismiss_heads_up_banner(
                    self.driver,
                    banner_bounds=occ.occluder_bounds,
                    serial=self.serial,
                    runner=self.runner,
                )
                action_name = clear_res.get("action", "swipe_up_heads_up")
            else:
                dismissed = None
                if self.popup_guard is not None:
                    try:
                        dismissed = self.popup_guard.check_and_dismiss(max_rounds=1)
                    except Exception:
                        dismissed = None
                action_name = "popup_guard_dismiss" if dismissed else "external_overlay_clear"
                if not dismissed and self.vlm_client is not None and hasattr(self.vlm_client, "chat_vision_json"):
                    action_name = "vlm_guided_clear"
                elif not dismissed:
                    # External non-heads-up overlay (e.g. MIUI AppChooserActivity / system sheet with spinner):
                    # send KEYCODE_BACK safely because we verified occluder_package != target_package!
                    back_sent = False
                    if self.driver is not None and hasattr(self.driver, "input") and hasattr(self.driver.input, "keyevent"):
                        try:
                            self.driver.input.keyevent("KEYCODE_BACK")
                            back_sent = True
                        except Exception:
                            back_sent = False
                    if not back_sent and self.serial:
                        import subprocess

                        exec_fn = self.runner or subprocess.run
                        try:
                            proc = exec_fn(
                                ["adb", "-s", str(self.serial), "shell", "input", "keyevent", "KEYCODE_BACK"],
                                capture_output=True,
                                text=True,
                                timeout=5,
                                check=False,
                            )
                            back_sent = int(getattr(proc, "returncode", 1)) == 0
                        except Exception:
                            back_sent = False
                    if back_sent:
                        action_name = "back_external_overlay"
                    else:
                        dismiss_heads_up_banner(
                            self.driver,
                            banner_bounds=occ.occluder_bounds,
                            serial=self.serial,
                            runner=self.runner,
                        )
                        action_name = "swipe_up_external_overlay"

            ev = {
                "type": "ENV_NOISE_CLEARED",
                "occluder": occ.occluder_package or occ.occluder_window,
                "occluder_window": occ.occluder_window,
                "action": action_name,
                "tap_xy": [tx, ty],
                "ts": time.time(),
            }
            self.events.append(ev)
            self._no_progress_strikes = 0
            return {
                "decision": "CLEARED_RETRY",
                "event": ev,
                "occlusion": occ.to_dict(),
            }

        # Top window is target_package itself (no external occlusion).
        # Allow at most 1 final confirmation retry (strike 2 -> 3), then FAIL_FAST!
        if self._no_progress_strikes >= 3:
            return {
                "decision": "FAIL_FAST",
                "error_code": "TARGET_CONTROL_UNRESPONSIVE",
                "reason": (
                    f"Target control at ({tx}, {ty}) unresponsive after {self._no_progress_strikes} taps "
                    f"with no external window occlusion (top={occ.top_window_package or self.target_package})."
                ),
                "occlusion": occ.to_dict(),
            }

        return {
            "decision": "CONTINUE",
            "strikes": self._no_progress_strikes,
            "occlusion": occ.to_dict(),
        }
