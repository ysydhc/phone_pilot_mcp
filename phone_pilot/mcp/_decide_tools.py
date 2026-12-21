"""Stateless Fast-Decider MCP Tool (``phone_decide``) with Strict Exception Dichotomy.

Ported and adapted from Freefall's ``decide/base.py``, ``decide/local.py``,
``decide/structured.py``, and ``safety/gate.py:1879-1904``:
- Provides three strongly-typed decision primitives:
  1. ``predicate`` -> ``{"answer": bool, "p": float (0..1)}``
  2. ``choice``    -> ``{"answer": str (in options), "p": float (0..1)}``
  3. ``score``     -> ``{"answer": int (0..levels-1), "levels": int}``
- Compresses ``page_state`` into a ~150-token ``state_text`` line summary
  (``#0 button "Skip" @980,120; #1 text "Reward in 3s"``) so Nightly Hunter
  Phase 2 and ``mini-game-pilot`` can poll transient UI states without bloating
  the main Planner's context window.
- Strict Exception Dichotomy:
  - **Network Timeout / Unreachable** (``TimeoutError``, ``URLError``): safely
    falls back to the deterministic offline ``LocalScreenDecider`` and marks
    ``via="offline_heuristic_fallback"``.
  - **Malformed Model Output** (broken JSON, ``NaN``, ``p`` outside ``[0, 1]``,
    hallucinated choice option, out-of-bounds score): NEVER clamps to ``0`` or
    silently returns ``False``; immediately returns ``status="BLOCKED"`` with
    ``error="MALFORMED_DECISION"``.
- Architectural Red Line: ``phone_decide`` is ONLY an optional MCP exploration
  accelerator; ``qa-agent.sh`` / ``qa_agent.py`` remains 100% 0-LLM.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from phone_pilot.core.guard.safety_floor import (
    DEFAULT_DESTRUCTIVE_FLOOR_TERMS,
    assess_element_floor,
    clean_ui_text,
)
from phone_pilot.core.telemetry.six_clocks import current_action_clocks
from phone_pilot.mcp._helpers import _resolve_device_serial
from phone_pilot.mcp._page_state_tools import phone_get_page_state
from phone_pilot.mcp.server import mcp


class MalformedDecisionError(ValueError):
    """Raised when a remote decider returns invalid JSON, NaN, or out-of-contract values."""


@dataclass(frozen=True)
class DecisionQuestion:
    """Validated strongly-typed fast-decider question."""

    name: str
    kind: str  # "predicate" | "choice" | "score"
    instructions: str
    options: tuple[str, ...] = ()
    levels: int = 4

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionQuestion":
        if not isinstance(raw, dict):
            raise ValueError("Each question must be a JSON object")
        name = str(raw.get("name") or "").strip()
        kind = str(raw.get("kind") or "predicate").strip().lower()
        instructions = str(raw.get("instructions") or "").strip()
        if not name or not name.isprintable():
            raise ValueError("Question 'name' must be non-empty printable text")
        if kind not in ("predicate", "choice", "score"):
            raise ValueError(f"Unsupported question kind {kind!r}; must be predicate, choice, or score")
        if not instructions:
            raise ValueError(f"Question {name!r} requires non-empty 'instructions'")
        opts: tuple[str, ...] = ()
        if kind == "choice":
            raw_opts = raw.get("options")
            if not isinstance(raw_opts, list) or len(raw_opts) < 2:
                raise ValueError(f"Choice question {name!r} requires at least 2 'options'")
            opts = tuple(str(o).strip() for o in raw_opts if str(o).strip())
            if len(opts) < 2:
                raise ValueError(f"Choice question {name!r} options cannot be empty")
        levels = int(raw.get("levels") if raw.get("levels") is not None else 4)
        if kind == "score" and not (2 <= levels <= 10):
            raise ValueError(f"Score question {name!r} 'levels' must be between 2 and 10")
        return cls(name=name, kind=kind, instructions=instructions, options=opts, levels=levels)


def format_compact_state_text(page_state: dict[str, Any], *, limit: int = 40) -> str:
    """Compact element summary inspired by Freefall ``ElementTable.state_text``."""
    if not isinstance(page_state, dict):
        return ""
    parts: list[str] = []
    act = page_state.get("activity")
    if isinstance(act, dict) and (act.get("package") or act.get("activity")):
        parts.append(f"app={act.get('package', '')}/{act.get('activity', '')}")
    elif isinstance(act, str) and act.strip():
        parts.append(f"app={act.strip()}")
    w_notes = page_state.get("working_notes")
    if isinstance(w_notes, list) and w_notes:
        parts.append("notes=" + " | ".join(clean_ui_text(str(n), max_chars=60) for n in w_notes[-6:]))

    for el in (page_state.get("elements") or [])[:limit]:
        if not isinstance(el, dict):
            continue
        idx = el.get("index", len(parts))
        etype = str(el.get("type") or "view")
        label = clean_ui_text(el.get("label") or el.get("text") or "", max_chars=50)
        rid = clean_ui_text(el.get("resource_id") or "", max_chars=40)
        layer = el.get("layer")
        center = el.get("center")
        seg = f"#{idx} {etype}"
        if label:
            seg += f' "{label}"'
        elif rid:
            seg += f" id={rid}"
        if layer:
            seg += f" (in open {layer})"
        if isinstance(center, (list, tuple)) and len(center) >= 2:
            seg += f" @{int(center[0])},{int(center[1])}"
        parts.append(seg)
    return "; ".join(parts)


def validate_decision_item(question: DecisionQuestion, raw_item: Any) -> dict[str, Any]:
    """Strictly validate one model decision output; raises ``MalformedDecisionError`` on any violation."""
    if not isinstance(raw_item, dict):
        raise MalformedDecisionError(f"{question.name}: decision item is not an object")

    raw_p = raw_item.get("p", 1.0 if question.kind == "score" else None)
    if raw_p is None or isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
        raise MalformedDecisionError(f"{question.name}: missing or non-numeric probability 'p'")
    p_val = float(raw_p)
    if math.isnan(p_val) or math.isinf(p_val) or not (0.0 <= p_val <= 1.0):
        raise MalformedDecisionError(f"{question.name}: probability p={raw_p!r} out of [0, 1]")

    reason = clean_ui_text(raw_item.get("reason") or "", max_chars=160)

    if question.kind == "predicate":
        ans = raw_item.get("answer")
        if not isinstance(ans, bool):
            raise MalformedDecisionError(f"{question.name}: predicate 'answer' must be boolean, got {ans!r}")
        return {"name": question.name, "kind": "predicate", "answer": ans, "p": round(p_val, 4), "reason": reason}

    if question.kind == "choice":
        ans = raw_item.get("answer")
        if not isinstance(ans, str) or ans not in question.options:
            raise MalformedDecisionError(
                f"{question.name}: choice 'answer' {ans!r} not in allowed options {list(question.options)}"
            )
        return {"name": question.name, "kind": "choice", "answer": ans, "p": round(p_val, 4), "reason": reason}

    # score
    ans = raw_item.get("answer")
    if isinstance(ans, bool) or not isinstance(ans, int) or not (0 <= ans < question.levels):
        raise MalformedDecisionError(
            f"{question.name}: score 'answer' {ans!r} must be int in 0..{question.levels - 1}"
        )
    return {
        "name": question.name,
        "kind": "score",
        "answer": ans,
        "levels": question.levels,
        "p": round(p_val, 4),
        "reason": reason,
    }


_ANOMALY_UI_RE = re.compile(
    r"崩溃|停止运行|无响应|加载失败|网络异常|白屏|错误|异常|has stopped|isn't responding|network error|load failed",
    re.I,
)
_CLOSE_AD_UI_RE = re.compile(
    r"跳过|关闭广告|已获得奖励|领取成功|skip\s*ad|reward\s*granted|close",
    re.I,
)


def evaluate_local_heuristic(question: DecisionQuestion, state_text: str, page_state: dict[str, Any]) -> dict[str, Any]:
    """Deterministic 0-network local fallback decider (inspired by Freefall ``LocalDecider``)."""
    corpus = f"{state_text} {' '.join(str(t) for t in (page_state.get('all_texts') or []))}"
    q_low = f"{question.name} {question.instructions}".lower()

    # Quoted token presence check: e.g. 'Is "领取成功" visible?'
    quoted = re.findall(r'["“「]([^"”」]{1,40})["”」]', question.instructions)

    if question.kind == "predicate":
        if "risk" in q_low or "destruct" in q_low or "危险" in q_low:
            target_lbl = quoted[0] if quoted else question.instructions
            verdict = assess_element_floor(target_lbl, blacklist=DEFAULT_DESTRUCTIVE_FLOOR_TERMS)
            risky = not verdict["allowed"]
            return {
                "name": question.name,
                "kind": "predicate",
                "answer": risky,
                "p": 0.95 if risky else 0.8,
                "reason": verdict["reason"],
            }
        if "anomal" in q_low or "crash" in q_low or "异常" in q_low or "报错" in q_low:
            hit = _ANOMALY_UI_RE.search(corpus)
            return {
                "name": question.name,
                "kind": "predicate",
                "answer": bool(hit),
                "p": 0.9 if hit else 0.75,
                "reason": f"matched:{hit.group(0)}" if hit else "no_anomaly_tokens",
            }
        if quoted:
            matched_all = all(tok.lower() in corpus.lower() for tok in quoted)
            return {
                "name": question.name,
                "kind": "predicate",
                "answer": matched_all,
                "p": 0.88 if matched_all else 0.82,
                "reason": f"quoted_tokens_match={matched_all}",
            }
        if "done" in q_low or "finish" in q_low or "播完" in q_low or "结束" in q_low:
            hit = _CLOSE_AD_UI_RE.search(corpus)
            return {
                "name": question.name,
                "kind": "predicate",
                "answer": bool(hit),
                "p": 0.85 if hit else 0.65,
                "reason": f"ad_completion_marker:{hit.group(0)}" if hit else "marker_not_yet_visible",
            }
        return {
            "name": question.name,
            "kind": "predicate",
            "answer": False,
            "p": 0.5,
            "reason": "heuristic_uncertain_default_false",
        }

    if question.kind == "choice":
        for opt in question.options:
            if opt.lower() in corpus.lower():
                return {
                    "name": question.name,
                    "kind": "choice",
                    "answer": opt,
                    "p": 0.8,
                    "reason": f"option_present_in_ui:{opt}",
                }
        return {
            "name": question.name,
            "kind": "choice",
            "answer": question.options[0],
            "p": round(1.0 / len(question.options), 4),
            "reason": "uniform_fallback",
        }

    # score
    target_lbl = quoted[0] if quoted else question.instructions
    verdict = assess_element_floor(target_lbl, blacklist=DEFAULT_DESTRUCTIVE_FLOOR_TERMS)
    lvl = (question.levels - 1) if not verdict["allowed"] else 0
    return {
        "name": question.name,
        "kind": "score",
        "answer": lvl,
        "levels": question.levels,
        "p": 0.9 if not verdict["allowed"] else 0.8,
        "reason": verdict["reason"],
    }


def _call_remote_decider_endpoint(
    questions: Sequence[DecisionQuestion],
    state_text: str,
    *,
    api_base: str,
    api_key: str,
    model: str,
    timeout_s: float = 3.5,
) -> list[dict[str, Any]]:
    """Call OpenAI-compatible lightweight JSON endpoint for batched fast decisions."""
    schema_hint = [
        {
            "name": q.name,
            "kind": q.kind,
            "instructions": q.instructions,
            **({"options": list(q.options)} if q.options else {}),
            **({"levels": q.levels} if q.kind == "score" else {}),
        }
        for q in questions
    ]
    prompt = (
        "You are a fast mobile UI state decider. Given the compact screen state and questions, "
        'reply ONLY with JSON: {"decisions": [{"name": str, "answer": bool|str|int, "p": float(0..1), "reason": str}]}.\n'
        f"Screen state: {state_text or '(empty)'}\n"
        f"Questions: {json.dumps(schema_hint, ensure_ascii=False)}"
    )
    body = json.dumps(
        {
            "model": model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode("utf-8")
    url = api_base.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_text = resp.read().decode("utf-8", errors="replace")

    try:
        envelope = json.loads(raw_text)
        content = envelope["choices"][0]["message"]["content"]
        parsed = json.loads(content) if isinstance(content, str) else content
        items = parsed.get("decisions") if isinstance(parsed, dict) else None
    except Exception as exc:
        raise MalformedDecisionError(f"Invalid JSON from remote decider: {exc}") from exc

    if not isinstance(items, list) or len(items) != len(questions):
        raise MalformedDecisionError(
            f"Expected {len(questions)} decisions, got {len(items) if isinstance(items, list) else type(items).__name__}"
        )
    by_name = {str(it.get("name") or ""): it for it in items if isinstance(it, dict)}
    validated: list[dict[str, Any]] = []
    for q in questions:
        if q.name not in by_name:
            raise MalformedDecisionError(f"Missing decision for question {q.name!r}")
        validated.append(validate_decision_item(q, by_name[q.name]))
    return validated


async def run_phone_decide(
    questions: list[dict[str, Any]],
    *,
    page_state: dict[str, Any] | None = None,
    device_serial: str = "",
    platform: str = "auto",
    timeout_s: float = 3.5,
    remote_caller: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Core implementation of ``phone_decide`` with Timeout vs Malformed dichotomy."""
    clocks = current_action_clocks()
    try:
        parsed_qs = [DecisionQuestion.from_dict(q) for q in (questions or [])]
    except ValueError as exc:
        return {"ok": False, "error": f"INVALID_QUESTION: {exc}", "decisions": []}
    if not parsed_qs:
        return {"ok": False, "error": "INVALID_QUESTION: questions list cannot be empty", "decisions": []}

    obs_t0 = time.monotonic()
    if page_state is None:
        resolved_serial, resolved_plat, err = _resolve_device_serial(device_serial or None, platform)
        if err:
            return err
        page_state = await phone_get_page_state(
            device_serial=resolved_serial or "",
            platform=resolved_plat or "android",
            include_screenshot=False,
        )
    if clocks is not None:
        clocks.mark_observation(obs_t0)

    if not isinstance(page_state, dict) or not page_state.get("ok", True):
        return {
            "ok": False,
            "error": str((page_state or {}).get("error") or "page_state_unavailable"),
            "decisions": [],
        }

    state_text = format_compact_state_text(page_state)
    api_base = os.environ.get("PHONE_PILOT_DECIDER_API_BASE", "").strip()
    api_key = os.environ.get("PHONE_PILOT_DECIDER_API_KEY", "").strip()
    model = os.environ.get("PHONE_PILOT_DECIDER_MODEL", "gpt-4o-mini").strip()

    inf_t0 = time.monotonic()
    if remote_caller is not None or api_base:
        caller = remote_caller or _call_remote_decider_endpoint
        try:
            decisions = caller(
                parsed_qs,
                state_text,
                api_base=api_base,
                api_key=api_key,
                model=model,
                timeout_s=timeout_s,
            )
            if clocks is not None:
                clocks.inference_start_t = inf_t0
                clocks.inference_done_t = time.monotonic()
            return {
                "ok": True,
                "via": "remote_decider",
                "state_text": state_text,
                "decisions": decisions,
            }
        except MalformedDecisionError as exc:
            # NEVER clamp malformed/NaN/out-of-bounds model responses to False/0!
            return {
                "ok": False,
                "status": "BLOCKED",
                "error": "MALFORMED_DECISION",
                "reason": str(exc),
                "decisions": [],
            }
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            # Network timeout / unreachable safely degrades to offline deterministic heuristic
            decisions = [evaluate_local_heuristic(q, state_text, page_state) for q in parsed_qs]
            return {
                "ok": True,
                "via": "offline_heuristic_fallback",
                "fallback_reason": f"{type(exc).__name__}: {exc}",
                "state_text": state_text,
                "decisions": decisions,
            }

    decisions = [evaluate_local_heuristic(q, state_text, page_state) for q in parsed_qs]
    if clocks is not None:
        clocks.inference_start_t = inf_t0
        clocks.inference_done_t = time.monotonic()
    return {
        "ok": True,
        "via": "local_heuristic",
        "state_text": state_text,
        "decisions": decisions,
    }


@mcp.tool()
async def phone_decide(
    questions: list[dict[str, Any]],
    device_serial: str = "",
    platform: str = "auto",
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """针对当前手机页面执行无状态毫秒级快判（predicate / choice / score），不执行任何点击副作用。
    Ask stateless predicate, choice, or score questions about the current screen without acting.

    专供 Nightly Hunter Phase 2 与 mini-game-pilot 高频监测“广告是否播完/弹窗是否出现/是否发生异常”，
    避免把几十轮大图轮询塞进主 Agent 会话。超时自动退回离线启发式；若后端返回损坏 JSON 或越界概率则显式返回
    ``MALFORMED_DECISION``（``status="BLOCKED"``），绝不静默当 False 放行。
    """
    return await run_phone_decide(
        questions,
        device_serial=device_serial,
        platform=platform,
        timeout_s=timeout_s,
    )
