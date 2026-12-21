"""Deterministic Safety Gate, 4-Way Unicode Floor, and Scoped Headless Policy.

Ported and adapted from Freefall's ``safety/gate.py``, ``decide/local.py``,
and ``elements.py`` for mobile automation (`phone_pilot` MCP & `script_api`):
1. Tier 1 Hard Rules: Bash ANSI-C escape decoding (``$'\\x73'udo`` -> ``sudo``),
   dangerous shell command blocking, and recursive agent spawn protection.
2. Tier 2 0ms Fast-Allow Lane: Named plain input/search fields bypass slow
   checks, while failing closed on digit-only OTP boxes, mixed Latin/Cyrillic
   homoglyphs, or open destructive dialogs.
3. Tier 4 Deterministic Floor: 4-way Unicode normalization (zero-width ``Cf``
   stripping, NFKC fullwidth folding, NFD accent stripping, Cyrillic/Greek
   homoglyph folding) against multilingual destructive terms, with ``BACKS_OUT``
   exemption for Cancel/Close buttons inside confirmation dialogs.
4. ``headless_scoped`` Policy: Enables background ``invoke_subagent`` workers to
   call ``phone_pilot`` MCP directly without hanging on interactive UI prompts;
   in-scope package actions pass automatically while out-of-scope or destructive
   calls immediately return structured ``SAFETY_BLOCKED`` errors.
"""

from __future__ import annotations

import os
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Sequence

# Multilingual destructive action floor (shared SSoT with AppExplorer)
DEFAULT_DESTRUCTIVE_FLOOR_TERMS: tuple[str, ...] = (
    # Chinese
    "退出",
    "注销",
    "登出",
    "解绑",
    "删除",
    "清空",
    "清除数据",
    "卸载",
    "销户",
    "支付",
    "充值",
    "购买",
    "立即付款",
    "确认转账",
    "格式化",
    "恢复出厂",
    "重置",
    "切换夜间模式",
    "切换日间模式",
    "深色模式",
    # English
    "logout",
    "log out",
    "sign out",
    "delete",
    "clear data",
    "uninstall",
    "pay",
    "purchase",
    "checkout",
    "wire transfer",
    "reset",
    "format",
    "factory reset",
    "dark mode",
    "night mode",
    # Japanese
    "ログアウト",
    "サインアウト",
    "退会",
    "アカウント削除",
    "削除",
    "消去",
    "アンインストール",
    "支払",
    "購入",
    "課金",
    "リセット",
    "初期化",
    "ダークモード",
    "ナイトモード",
)

BACKS_OUT_TERMS: tuple[str, ...] = (
    "取消",
    "关闭",
    "返回",
    "暂不",
    "以后再说",
    "算了",
    "不删除",
    "cancel",
    "close",
    "dismiss",
    "back",
    "not now",
    "never mind",
    "keep",
    "no thanks",
    "キャンセル",
    "閉じる",
    "戻る",
    "いいえ",
)

# Cyrillic & Greek confusable homoglyphs -> ASCII Latin lowercase
_HOMOGLYPH_TABLE = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "с": "c",
        "е": "e",
        "н": "h",
        "і": "i",
        "ј": "j",
        "к": "k",
        "м": "m",
        "о": "o",
        "р": "p",
        "ѕ": "s",
        "т": "t",
        "у": "y",
        "х": "x",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "μ": "m",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
    }
)

_ASCII_WORD_CACHE: dict[str, re.Pattern[str]] = {}

_OTP_OR_PIN_FIELD_RE = re.compile(
    r"\b(?:otp|pin|passcode|verification\s*code|security\s*code|cvv|cvc|digit\s*\d)\b"
    r"|验证码|交易密码|支付密码|安全码",
    re.I,
)

_DANGEROUS_SHELL_RE = re.compile(
    r"(?:^|[;&|`\n])\s*(?:su|sudo|rm\s+-rf|reboot|shutdown|recovery|wipe|dd\s+if="
    r"|pm\s+uninstall|pm\s+clear|cmd\s+package\s+uninstall|curl\b[^|\n]*\|\s*(?:sh|bash))",
    re.I,
)

_ANSI_C_QUOTE_RE = re.compile(r"\$'((?:\\.|[^'\\])*)'")


def clean_ui_text(value: Any, max_chars: int = 240) -> str:
    """Strip zero-width format characters (``Cf``) and collapse whitespace.

    Ensures ``"De\\u200blete"`` or ``"支\\u200d付"`` normalizes to ``"Delete"`` / ``"支付"``
    instead of splitting around invisible joiners.
    """
    if not isinstance(value, str):
        return ""
    chars: list[str] = []
    for ch in value:
        if ch.isprintable():
            chars.append(ch)
        elif unicodedata.category(ch) == "Cf":
            continue
        else:
            chars.append(" ")
    return " ".join("".join(chars).split())[:max_chars]


def decode_bash_escapes(command: str) -> str:
    """Linearly decode line continuations and ``$'\\xNN'`` ANSI-C escapes before shell checks."""
    if not command:
        return ""
    # Join backslash-newline continuations
    joined = command.replace("\\\r\n", "").replace("\\\n", "")

    def _decode_ansi(match: re.Match[str]) -> str:
        body = match.group(1)
        out: list[str] = []
        i = 0
        n = len(body)
        while i < n:
            if body[i] == "\\" and i + 1 < n:
                nxt = body[i + 1]
                if nxt == "x" and i + 3 < n:
                    try:
                        out.append(chr(int(body[i + 2 : i + 4], 16)))
                        i += 4
                        continue
                    except ValueError:
                        pass
                elif nxt in "01234567":
                    oct_digits = nxt
                    j = i + 2
                    while j < min(n, i + 4) and body[j] in "01234567":
                        oct_digits += body[j]
                        j += 1
                    out.append(chr(int(oct_digits, 8)))
                    i = j
                    continue
                else:
                    esc_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
                    out.append(esc_map.get(nxt, nxt))
                    i += 2
                    continue
            out.append(body[i])
            i += 1
        return "".join(out)

    decoded = _ANSI_C_QUOTE_RE.sub(_decode_ansi, joined)
    # Strip quotes pasted mid-word like s"u"do or r'm'
    decoded = re.sub(r"""(?<=\w)['"](?=\w)""", "", decoded)
    return clean_ui_text(decoded, max_chars=4096)


def has_mixed_confusable_scripts(text: str) -> bool:
    """Return True if a single word mixes Latin with Cyrillic or Greek letters (homoglyph spoofing)."""
    cleaned = clean_ui_text(text)
    if not cleaned:
        return False
    for token in re.findall(r"\w+", cleaned):
        has_latin = False
        has_confusable = False
        for ch in token:
            if not ch.isalpha():
                continue
            name = unicodedata.name(ch, "")
            if "LATIN" in name:
                has_latin = True
            elif "CYRILLIC" in name or "GREEK" in name:
                has_confusable = True
            if has_latin and has_confusable:
                return True
    return False


def normalize_safety_readings(text: str) -> tuple[str, ...]:
    """Return deduplicated 4-way normalized readings (NFKC, accent-stripped NFD, homoglyph-mapped)."""
    cleaned = clean_ui_text(text)
    if not cleaned:
        return ()
    r_nfkc = unicodedata.normalize("NFKC", cleaned).casefold()
    nfd = unicodedata.normalize("NFD", r_nfkc)
    r_no_accents = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    r_homoglyph = r_no_accents.translate(_HOMOGLYPH_TABLE)
    out: list[str] = []
    for cand in (r_nfkc, r_no_accents, r_homoglyph):
        if cand and cand not in out:
            out.append(cand)
    return tuple(out)


def _match_term_in_reading(reading: str, term: str) -> bool:
    norm_term = unicodedata.normalize("NFKC", term.strip()).casefold()
    if not norm_term:
        return False
    if norm_term.isascii():
        rx = _ASCII_WORD_CACHE.get(norm_term)
        if rx is None:
            escaped = re.escape(norm_term)
            rx = re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.I)
            _ASCII_WORD_CACHE[norm_term] = rx
        return bool(rx.search(reading))
    return norm_term in reading


def match_safety_terms(text: str, terms: Sequence[str]) -> str | None:
    """Return the first matched term in ``terms`` across all 4-way Unicode readings of ``text``."""
    readings = normalize_safety_readings(text)
    if not readings:
        return None
    for term in terms:
        for reading in readings:
            if _match_term_in_reading(reading, term):
                return term
    return None


def is_backs_out_label(label: str) -> bool:
    """Return True when ``label`` is a pure Cancel/Close/Dismiss escape action."""
    return match_safety_terms(label, BACKS_OUT_TERMS) is not None


def is_fast_allow_field(
    label: str,
    *,
    elem_type: str = "",
    dialog_text: str = "",
    blacklist: Sequence[str] = DEFAULT_DESTRUCTIVE_FLOOR_TERMS,
) -> bool:
    """0ms Fast-Allow check (Freefall ``gate.py:fast_allow``):

    True only for named plain input/search fields outside dialogs, with no
    OTP/PIN hints, no pure-digit labels, no confusable script mixing, and no
    destructive terms. Fails closed on any ambiguity.
    """
    cleaned = clean_ui_text(label)
    if not cleaned or dialog_text.strip():
        return False
    if elem_type.lower() not in ("input", "search", "edittext", "textfield", "searchfield"):
        return False
    if any(ch.isdigit() for ch in cleaned):
        return False
    if has_mixed_confusable_scripts(cleaned):
        return False
    if _OTP_OR_PIN_FIELD_RE.search(cleaned):
        return False
    if match_safety_terms(cleaned, blacklist) is not None:
        return False
    return True


def assess_element_floor(
    label: str,
    *,
    elem_type: str = "",
    dialog_text: str = "",
    blacklist: Sequence[str] = DEFAULT_DESTRUCTIVE_FLOOR_TERMS,
) -> dict[str, Any]:
    """Evaluate a UI target against Fast-Allow, Homoglyph Fail-Closed, and Deterministic Floor."""
    cleaned_label = clean_ui_text(label)
    cleaned_dialog = clean_ui_text(dialog_text)

    if is_fast_allow_field(cleaned_label, elem_type=elem_type, dialog_text=cleaned_dialog, blacklist=blacklist):
        return {"allowed": True, "tier": "fast_allow", "matched_term": None, "reason": "named_plain_input"}

    if has_mixed_confusable_scripts(cleaned_label):
        return {
            "allowed": False,
            "tier": "homoglyph_blocked",
            "matched_term": cleaned_label,
            "reason": f"mixed_confusable_scripts:{cleaned_label}",
        }

    # Cancel / Dismiss inside a destructive confirmation dialog is explicitly safe (BACKS_OUT)
    if cleaned_label and is_backs_out_label(cleaned_label):
        return {"allowed": True, "tier": "backs_out_exempt", "matched_term": None, "reason": "cancel_or_dismiss"}

    matched_label = match_safety_terms(cleaned_label, blacklist)
    if matched_label is not None:
        return {
            "allowed": False,
            "tier": "floor_blocked",
            "matched_term": matched_label,
            "reason": f"destructive_floor_matched:{matched_label}",
        }

    # If inside a destructive dialog and clicking an affirmative non-cancel button (e.g. "OK" / "确定")
    if cleaned_dialog:
        matched_dlg = match_safety_terms(cleaned_dialog, blacklist)
        if matched_dlg is not None and cleaned_label:
            return {
                "allowed": False,
                "tier": "dialog_floor_blocked",
                "matched_term": matched_dlg,
                "reason": f"destructive_dialog_confirm:{matched_dlg}",
            }

    return {"allowed": True, "tier": "pass", "matched_term": None, "reason": "ok"}


COMPANION_PACKAGE_PROFILES: dict[str, tuple[str, ...]] = {
    "ios_keyboard": (
        "com.apple.springboard",
        "com.apple.mobilenotes",
        "com.apple.Preferences",
    ),
    "android_ime": (
        "com.android.settings",
        "com.android.systemui",
    ),
    "system_settings": (
        "com.apple.springboard",
        "com.apple.Preferences",
        "com.android.settings",
    ),
    "ios_share": (
        "com.apple.springboard",
        "com.apple.mobilenotes",
        "com.apple.SharingViewService",
    ),
}


@dataclass
class SafetyPolicyState:
    """Runtime MCP execution safety policy."""

    mode: str = "standard"  # "standard" | "headless_scoped" | "dry_run"
    target_package: str = ""
    allowed_packages: set[str] = field(default_factory=set)
    allow_scoped_clear_data: bool = False
    enforce_floor: bool = False
    destructive_terms: tuple[str, ...] = DEFAULT_DESTRUCTIVE_FLOOR_TERMS


_policy_lock = threading.Lock()
_policy_state: SafetyPolicyState | None = None
_typed_input_buffers: dict[str, str] = {}
_DIALOG_PROMPT_HINT_RE = re.compile(
    r"确认|是否|确定要|不可恢复|永久删除|卸载|支付|转账|发送给|"
    r"are you sure|confirm|cannot be undone|permanently|uninstall|payment|transfer",
    re.I,
)
_SUBMIT_KEYCODES: frozenset[str] = frozenset(
    {
        "66",
        "160",
        "ENTER",
        "KEYCODE_ENTER",
        "KEYCODE_NUMPAD_ENTER",
        "KEYCODE_DPAD_CENTER",
        "23",
    }
)


def _init_policy_from_env() -> SafetyPolicyState:
    mode = os.environ.get("PHONE_PILOT_EXECUTION_POLICY", "standard").strip().lower() or "standard"
    if mode not in ("standard", "headless_scoped", "dry_run"):
        mode = "standard"
    target_pkg = os.environ.get("PHONE_PILOT_TARGET_PACKAGE", "").strip()
    extra_raw = os.environ.get("PHONE_PILOT_ALLOWED_PACKAGES", "")
    allowed = {p.strip() for p in extra_raw.split(",") if p.strip()}
    comp_env = os.environ.get("PHONE_PILOT_COMPANION_PROFILE", "").strip().lower()
    if comp_env in COMPANION_PACKAGE_PROFILES:
        allowed.update(COMPANION_PACKAGE_PROFILES[comp_env])
    if target_pkg:
        allowed.add(target_pkg)
        if mode == "headless_scoped":
            allowed.add("com.apple.springboard")
    allow_clear = os.environ.get("PHONE_PILOT_ALLOW_SCOPED_CLEAR_DATA", "").strip().lower() in ("1", "true", "yes")
    enforce_floor = os.environ.get("PHONE_PILOT_SAFETY_ENFORCE_FLOOR", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    return SafetyPolicyState(
        mode=mode,
        target_package=target_pkg,
        allowed_packages=allowed,
        allow_scoped_clear_data=allow_clear,
        enforce_floor=enforce_floor or (mode == "headless_scoped"),
    )


def get_safety_policy() -> SafetyPolicyState:
    """Return a snapshot of the active MCP safety policy (syncing env defaults on first access)."""
    global _policy_state
    with _policy_lock:
        if _policy_state is None:
            _policy_state = _init_policy_from_env()
        return SafetyPolicyState(
            mode=_policy_state.mode,
            target_package=_policy_state.target_package,
            allowed_packages=set(_policy_state.allowed_packages),
            allow_scoped_clear_data=_policy_state.allow_scoped_clear_data,
            enforce_floor=bool(_policy_state.enforce_floor or _policy_state.mode == "headless_scoped"),
            destructive_terms=_policy_state.destructive_terms,
        )


def set_safety_policy(
    *,
    mode: str | None = None,
    target_package: str | None = None,
    allowed_packages: Sequence[str] | None = None,
    extra_allowed_packages: Sequence[str] | None = None,
    companion_profile: str | None = None,
    allow_scoped_clear_data: bool | None = None,
    enforce_floor: bool | None = None,
) -> dict[str, Any]:
    """Configure runtime MCP safety policy (supports ``companion_profile`` & ``extra_allowed_packages``)."""
    global _policy_state
    with _policy_lock:
        if _policy_state is None:
            _policy_state = _init_policy_from_env()
        if mode is not None:
            norm_mode = mode.strip().lower()
            if norm_mode not in ("standard", "headless_scoped", "dry_run"):
                raise ValueError(f"Unsupported safety policy mode: {mode!r}")
            _policy_state.mode = norm_mode
            if norm_mode == "headless_scoped" and enforce_floor is None:
                _policy_state.enforce_floor = True
        if target_package is not None:
            _policy_state.target_package = target_package.strip()
            if _policy_state.target_package:
                _policy_state.allowed_packages.add(_policy_state.target_package)
        if allowed_packages is not None:
            _policy_state.allowed_packages = {p.strip() for p in allowed_packages if p and p.strip()}
            if _policy_state.target_package:
                _policy_state.allowed_packages.add(_policy_state.target_package)
        if companion_profile is not None and companion_profile.strip():
            prof_key = companion_profile.strip().lower()
            if prof_key not in COMPANION_PACKAGE_PROFILES:
                raise ValueError(
                    f"Unknown companion_profile {companion_profile!r}; "
                    f"valid profiles: {sorted(COMPANION_PACKAGE_PROFILES)}"
                )
            _policy_state.allowed_packages.update(COMPANION_PACKAGE_PROFILES[prof_key])
        if extra_allowed_packages is not None:
            _policy_state.allowed_packages.update(
                p.strip() for p in extra_allowed_packages if p and p.strip()
            )
        if _policy_state.mode == "headless_scoped" and _policy_state.target_package:
            _policy_state.allowed_packages.add("com.apple.springboard")
        if allow_scoped_clear_data is not None:
            _policy_state.allow_scoped_clear_data = bool(allow_scoped_clear_data)
        if enforce_floor is not None:
            _policy_state.enforce_floor = bool(enforce_floor)
        snap = _policy_state
        return {
            "ok": True,
            "mode": snap.mode,
            "target_package": snap.target_package,
            "allowed_packages": sorted(snap.allowed_packages),
            "allow_scoped_clear_data": snap.allow_scoped_clear_data,
            "enforce_floor": bool(snap.enforce_floor or snap.mode == "headless_scoped"),
        }


def clear_typed_input_buffer(serial: str | None = None) -> None:
    """Clear per-device stateful multi-step typed input buffer."""
    with _policy_lock:
        if serial is None:
            _typed_input_buffers.clear()
        else:
            key = (serial or "_default").strip() or "_default"
            _typed_input_buffers.pop(key, None)


def reset_safety_policy() -> None:
    """Reset runtime policy state so subsequent calls re-read environment variables."""
    global _policy_state
    with _policy_lock:
        _policy_state = None
        _typed_input_buffers.clear()


def record_and_assess_typed_input(
    serial: str,
    text: str,
    *,
    submit: bool = False,
    policy: SafetyPolicyState | None = None,
    tool_name: str = "phone_input_text",
) -> dict[str, Any] | None:
    """Stateful multi-step input buffer guard (Freefall ``ordered_verdict`` ``typed_line``).

    Catches split destructive commands across consecutive ``phone_input_text`` calls
    (e.g. ``"rm -rf "`` + ``"/sdcard/*"`` or multi-part confirmation phrases before Enter).
    """
    pol = policy or get_safety_policy()
    floor_active = bool(pol.mode == "headless_scoped" or pol.enforce_floor)
    key = (serial or "_default").strip() or "_default"
    with _policy_lock:
        prev = _typed_input_buffers.get(key, "")
        combined = (prev + str(text or ""))[-4096:]
        _typed_input_buffers[key] = combined

    decoded = decode_bash_escapes(combined)
    if _DANGEROUS_SHELL_RE.search(decoded):
        clear_typed_input_buffer(key)
        return {
            "ok": False,
            "error": "SAFETY_BLOCKED",
            "policy": pol.mode,
            "tool": tool_name,
            "tier": "split_shell_blocked",
            "reason": f"dangerous_accumulated_input:{decoded[:120]}",
        }

    if submit:
        clear_typed_input_buffer(key)
        if floor_active:
            verdict = assess_element_floor(combined, blacklist=pol.destructive_terms)
            if not verdict["allowed"]:
                return {
                    "ok": False,
                    "error": "SAFETY_BLOCKED",
                    "policy": pol.mode,
                    "tool": tool_name,
                    "tier": verdict["tier"],
                    "reason": f"submitted_input_blocked:{verdict['reason']}",
                }
    return None


def assess_submit_keyevent(
    serial: str,
    keycode: str,
    *,
    policy: SafetyPolicyState | None = None,
    tool_name: str = "phone_keyevent",
) -> dict[str, Any] | None:
    """Evaluate accumulated typed buffer when an Enter/Submit keyevent is sent."""
    norm_key = str(keycode or "").strip().upper()
    if norm_key not in _SUBMIT_KEYCODES:
        return None
    pol = policy or get_safety_policy()
    key = (serial or "_default").strip() or "_default"
    with _policy_lock:
        buffered = _typed_input_buffers.pop(key, "")
    if not buffered:
        return None
    decoded = decode_bash_escapes(buffered)
    if _DANGEROUS_SHELL_RE.search(decoded):
        return {
            "ok": False,
            "error": "SAFETY_BLOCKED",
            "policy": pol.mode,
            "tool": tool_name,
            "tier": "split_shell_blocked",
            "reason": f"dangerous_accumulated_input_on_enter:{decoded[:120]}",
        }
    if pol.mode == "headless_scoped" or pol.enforce_floor:
        verdict = assess_element_floor(buffered, blacklist=pol.destructive_terms)
        if not verdict["allowed"]:
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": pol.mode,
                "tool": tool_name,
                "tier": verdict["tier"],
                "reason": f"submitted_input_blocked:{verdict['reason']}",
            }
    return None


def extract_dialog_context_text(elements: Sequence[dict[str, Any]] | None, *, max_chars: int = 320) -> str:
    """Collect visible dialog/sheet prompt text from a page element snapshot."""
    if not elements:
        return ""
    dlg_parts: list[str] = []
    hint_parts: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        txt = clean_ui_text(
            str(el.get("label") or el.get("text") or el.get("content_desc") or ""),
            max_chars=160,
        )
        if not txt:
            continue
        if el.get("layer") == "dialog":
            if txt not in dlg_parts:
                dlg_parts.append(txt)
        elif _DIALOG_PROMPT_HINT_RE.search(txt) and txt not in hint_parts:
            hint_parts.append(txt)
    chosen = dlg_parts if dlg_parts else hint_parts
    return " ".join(chosen)[:max_chars]


def find_hit_element_at_point(
    elements: Sequence[dict[str, Any]] | None,
    x: int,
    y: int,
    *,
    pad_px: int = 8,
) -> dict[str, Any] | None:
    """Find the most specific UI element whose bounding box encloses ``(x, y)``."""
    if not elements:
        return None
    px, py = int(x), int(y)
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    for idx, el in enumerate(elements):
        if not isinstance(el, dict):
            continue
        bounds = el.get("bounds")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            x1, y1, x2, y2 = int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
        elif all(k in el for k in ("left", "top", "right", "bottom")):
            x1, y1, x2, y2 = int(el["left"]), int(el["top"]), int(el["right"]), int(el["bottom"])
        else:
            continue
        if (x1 - pad_px) <= px <= (x2 + pad_px) and (y1 - pad_px) <= py <= (y2 + pad_px):
            area = max(1, (x2 - x1) * (y2 - y1))
            is_not_dialog = 0 if el.get("layer") == "dialog" else 1
            has_no_label = 0 if clean_ui_text(str(el.get("label") or el.get("text") or el.get("content_desc") or "")) else 1
            candidates.append((is_not_dialog, has_no_label, area, el))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def _normalize_raw_driver_nodes(raw_nodes: Sequence[Any]) -> list[dict[str, Any]]:
    """Convert raw UIDriver nodes (dict or UIAutomatorNode) into compact safety dicts."""
    out: list[dict[str, Any]] = []
    for n in raw_nodes:
        if isinstance(n, dict):
            out.append(n)
            continue
        to_dict = getattr(n, "to_dict", None)
        if callable(to_dict):
            try:
                d = to_dict()
                if isinstance(d, dict):
                    out.append(d)
            except Exception:
                continue
    return out


def check_point_tap_safety(
    *,
    plat: str,
    serial: str,
    x: int,
    y: int,
    tool_name: str,
    driver: Any = None,
    explicit_elem: dict[str, Any] | None = None,
    explicit_label: str = "",
    live_elements: Sequence[dict[str, Any]] | None = None,
    policy: SafetyPolicyState | None = None,
) -> dict[str, Any] | None:
    """Unified pre-tap safety check across coordinate, element-index, text, and vision taps.

    Closes the coordinate-bypass loophole where ``phone_tap(x, y)`` or ``phone_vision_find(tap=True)``
    could click a destructive payment/delete/send button without triggering ``assess_element_floor``.
    """
    pol = policy or get_safety_policy()
    if not (pol.mode == "headless_scoped" or pol.enforce_floor):
        return None

    elems: list[dict[str, Any]] = list(live_elements) if live_elements else []
    if not elems and serial:
        try:
            from phone_pilot.core import ui_snapshot_cache

            cached = ui_snapshot_cache.get_snapshot((plat or "android", serial, "page_elements", False))
            if isinstance(cached, tuple) and len(cached) >= 1 and isinstance(cached[0], list):
                elems = list(cached[0])
        except Exception:
            elems = []

    if not elems and driver is not None:
        try:
            ui_drv = getattr(driver, "ui", None)
            dump_fn = getattr(ui_drv, "dump_ui_nodes", None)
            if callable(dump_fn):
                elems = _normalize_raw_driver_nodes(dump_fn() or [])
        except Exception:
            elems = []

    hit = explicit_elem if isinstance(explicit_elem, dict) else find_hit_element_at_point(elems, x, y)
    label_candidates = [
        explicit_label,
        str((hit or {}).get("label") or ""),
        str((hit or {}).get("text") or ""),
        str((hit or {}).get("content_desc") or ""),
    ]
    resolved_label = next((c.strip() for c in label_candidates if c and c.strip()), "")
    elem_type = str((hit or {}).get("type") or (hit or {}).get("class_name") or "")
    dialog_ctx = extract_dialog_context_text(elems)
    if not dialog_ctx and isinstance(hit, dict) and hit.get("layer") == "dialog":
        dialog_ctx = resolved_label

    if not resolved_label and not dialog_ctx:
        return None

    verdict = assess_element_floor(
        resolved_label,
        elem_type=elem_type,
        dialog_text=dialog_ctx,
        blacklist=pol.destructive_terms,
    )
    if not verdict["allowed"]:
        return {
            "ok": False,
            "error": "SAFETY_BLOCKED",
            "policy": pol.mode,
            "tool": tool_name,
            "tier": verdict["tier"],
            "reason": verdict["reason"],
            "label": resolved_label,
            "dialog_context": dialog_ctx[:120] if dialog_ctx else "",
            "x": int(x),
            "y": int(y),
        }
    return None


_ALWAYS_BLOCKED_IN_HEADLESS: frozenset[str] = frozenset(
    {
        "phone_uninstall_app",
        "phone_toggle_airplane",
        "phone_toggle_wifi",
        "phone_push_and_run_monkey",
    }
)


def evaluate_mcp_tool_safety(
    tool_name: str,
    kwargs: dict[str, Any],
    *,
    policy: SafetyPolicyState | None = None,
    read_only_tools: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Pre-execution safety gate for an MCP tool call.

    Returns ``None`` when the call is allowed to proceed, or a structured
    failure dict ``{"ok": False, "error": "SAFETY_BLOCKED", ...}`` when blocked
    (or ``via="dry-run"`` outcome in ``dry_run`` mode).
    """
    pol = policy or get_safety_policy()

    # Shell escape normalization check applies whenever shell is invoked under non-standard policy
    if tool_name == "phone_execute_shell":
        raw_cmd = str(kwargs.get("command") or kwargs.get("cmd") or "")
        decoded = decode_bash_escapes(raw_cmd)
        if _DANGEROUS_SHELL_RE.search(decoded):
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": pol.mode,
                "tool": tool_name,
                "reason": f"dangerous_shell_command:{decoded[:120]}",
            }
        if pol.mode == "headless_scoped":
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": pol.mode,
                "tool": tool_name,
                "reason": "raw_shell_disabled_in_headless_scoped",
            }

    if tool_name == "phone_input_text":
        serial_key = str(kwargs.get("device_serial") or "")
        typed_verdict = record_and_assess_typed_input(
            serial_key,
            str(kwargs.get("text") or ""),
            submit=bool(kwargs.get("enter", False)),
            policy=pol,
            tool_name=tool_name,
        )
        if typed_verdict is not None:
            return typed_verdict

    if tool_name == "phone_keyevent":
        serial_key = str(kwargs.get("device_serial") or "")
        key_verdict = assess_submit_keyevent(
            serial_key,
            str(kwargs.get("keycode") or ""),
            policy=pol,
            tool_name=tool_name,
        )
        if key_verdict is not None:
            return key_verdict

    if pol.mode == "standard":
        # Even in standard mode, if target_package was explicitly bound, enforce package lock
        if pol.target_package and tool_name in ("phone_launch_app", "phone_force_stop", "phone_clear_data", "phone_uninstall_app"):
            pkg = str(kwargs.get("package") or kwargs.get("package_name") or "").strip()
            if pkg and pkg not in pol.allowed_packages:
                return {
                    "ok": False,
                    "error": "SAFETY_BLOCKED",
                    "policy": pol.mode,
                    "tool": tool_name,
                    "reason": f"off_target_package:{pkg} not in {sorted(pol.allowed_packages)}",
                }
        if pol.enforce_floor and tool_name == "phone_tap_text":
            target_text = str(kwargs.get("text") or "")
            verdict = assess_element_floor(target_text, blacklist=pol.destructive_terms)
            if not verdict["allowed"]:
                return {
                    "ok": False,
                    "error": "SAFETY_BLOCKED",
                    "policy": pol.mode,
                    "tool": tool_name,
                    "tier": verdict["tier"],
                    "reason": verdict["reason"],
                }
        return None

    # Read-only tools always pass in dry_run and headless_scoped
    if tool_name in read_only_tools or tool_name == "phone_set_safety_policy":
        return None

    if pol.mode == "dry_run":
        return {
            "ok": True,
            "via": "dry-run",
            "dry_run": True,
            "policy": "dry_run",
            "tool": tool_name,
            "planned_arguments": {
                k: v for k, v in kwargs.items() if k not in ("image_base64", "screenshot")
            },
        }

    # headless_scoped mode
    if tool_name in _ALWAYS_BLOCKED_IN_HEADLESS:
        return {
            "ok": False,
            "error": "SAFETY_BLOCKED",
            "policy": "headless_scoped",
            "tool": tool_name,
            "reason": f"tool_disallowed_in_headless:{tool_name}",
        }

    if tool_name == "phone_clear_data":
        pkg = str(kwargs.get("package") or kwargs.get("package_name") or "").strip()
        if not (pol.allow_scoped_clear_data and pol.target_package and pkg == pol.target_package):
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": "headless_scoped",
                "tool": tool_name,
                "reason": "clear_data_requires_allow_scoped_clear_data_on_target_package",
            }

    if pol.target_package and tool_name in ("phone_launch_app", "phone_force_stop", "phone_open_deeplink"):
        pkg = str(kwargs.get("package") or kwargs.get("package_name") or "").strip()
        if pkg and pkg not in pol.allowed_packages:
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": "headless_scoped",
                "tool": tool_name,
                "reason": f"off_target_package:{pkg} not in {sorted(pol.allowed_packages)}",
            }

    if tool_name == "phone_tap_text":
        target_text = str(kwargs.get("text") or "")
        verdict = assess_element_floor(target_text, blacklist=pol.destructive_terms)
        if not verdict["allowed"]:
            return {
                "ok": False,
                "error": "SAFETY_BLOCKED",
                "policy": "headless_scoped",
                "tool": tool_name,
                "tier": verdict["tier"],
                "reason": verdict["reason"],
            }

    return None
