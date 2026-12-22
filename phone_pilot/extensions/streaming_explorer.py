"""Endogenous Streaming Line-by-Line DSL Explorer & Auto 0-LLM Trace Solidifier.

Closes the cold-exploration control-loop gap vs Freefall (``brain/loop.py``):
1. Streams multimodal Planner responses via SSE (``stream=True``) through
   ``StreamGuard`` and dispatches the VERY FIRST action line as soon as ``\\n``
   arrives (~600ms TTFA), overlapping action execution with token generation.
2. Enforces pre-action ``check_point_tap_safety`` + ``record_and_assess_typed_input``
   on every DSL line, and checks post-action package/modal surprises to abort
   remaining stale lines mid-stream (``stale_plan_aborted=True``).
3. Supports speculative ``early step_done`` overlap via ``run_speculative_step_done``.
4. Automatically solidifies every visual/coordinate action into a deterministic
   0-LLM replay step (``solidified_replay_steps``) for ``ActionCache`` reuse.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, AsyncIterable, Callable, Iterable

from phone_pilot.core.guard.safety_floor import (
    check_point_tap_safety,
    record_and_assess_typed_input,
)
from phone_pilot.extensions.stream_guard import (
    StreamGuard,
    run_speculative_step_done,
)
from phone_pilot.extensions.vision.grounding import (
    VisionGroundingConfig,
    _prepare_image_for_vlm,
    solidify_point_to_semantic_locator,
)
from phone_pilot.extensions.vision.replan_watch import smart_wait_with_replan


@dataclass(frozen=True)
class DSLAction:
    """One parsed mobile streaming DSL line."""

    op: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""


_UNQUOTE_RE = re.compile(r'^"(.*)"$|^\'(.*)\'$')


def _unquote(val: str) -> str:
    s = val.strip()
    m = _UNQUOTE_RE.match(s)
    if m:
        body = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        return body.replace('\\"', '"').replace("\\'", "'").replace("\\n", "\n")
    return s


def parse_dsl_line(line: str) -> DSLAction | None:
    """Parse one compact streaming DSL line into a ``DSLAction``.

    Supported grammar (norm1000 coordinates for spatial ops):
      - ``note "CPU=Snapdragon"``
      - ``tap #3``
      - ``click 540 320``  (or ``tap 540 320``)
      - ``tap_text "Install"``
      - ``type "cpu-z"``   (or ``enter "cpu-z"`` to submit with Enter)
      - ``swipe 500 800 500 220 [300]``
      - ``long_press 500 500 [600]``
      - ``wait 1200``
      - ``back`` / ``home``
      - ``done "Completed extraction"``
    """
    s = (line or "").strip()
    if not s or s.startswith("#") or s.startswith("```"):
        return None

    low = s.lower()
    if low == "back":
        return DSLAction(op="back", raw=s)
    if low == "home":
        return DSLAction(op="home", raw=s)

    m_idx = re.match(r"^(?:tap|click)\s+#(\d+)\s*$", s, re.I)
    if m_idx:
        return DSLAction(op="tap_element", args={"index": int(m_idx.group(1))}, raw=s)

    m_xy = re.match(r"^(?:click|tap)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*$", s, re.I)
    if m_xy:
        return DSLAction(
            op="click_norm",
            args={"x": int(round(float(m_xy.group(1)))), "y": int(round(float(m_xy.group(2))))},
            raw=s,
        )

    m_sw = re.match(
        r"^swipe\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)(?:\s+(\d+))?\s*$",
        s,
        re.I,
    )
    if m_sw:
        return DSLAction(
            op="swipe_norm",
            args={
                "x1": int(round(float(m_sw.group(1)))),
                "y1": int(round(float(m_sw.group(2)))),
                "x2": int(round(float(m_sw.group(3)))),
                "y2": int(round(float(m_sw.group(4)))),
                "duration_ms": int(m_sw.group(5) or 300),
            },
            raw=s,
        )

    m_lp = re.match(r"^long_press\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)(?:\s+(\d+))?\s*$", s, re.I)
    if m_lp:
        return DSLAction(
            op="long_press_norm",
            args={
                "x": int(round(float(m_lp.group(1)))),
                "y": int(round(float(m_lp.group(2)))),
                "duration_ms": int(m_lp.group(3) or 500),
            },
            raw=s,
        )

    m_wait = re.match(r"^wait\s+(\d+)\s*$", s, re.I)
    if m_wait:
        return DSLAction(op="wait", args={"duration_ms": int(m_wait.group(1))}, raw=s)

    for prefix, op_name in (
        ("note ", "note"),
        ("tap_text ", "tap_text"),
        ("type ", "type"),
        ("enter ", "enter"),
        ("done ", "done"),
    ):
        if low.startswith(prefix):
            payload = _unquote(s[len(prefix) :])
            return DSLAction(op=op_name, args={"text": payload}, raw=s)

    if low == "done":
        return DSLAction(op="done", args={"text": ""}, raw=s)

    return None


def stream_openai_sse_deltas(
    messages: list[dict[str, Any]],
    *,
    config: VisionGroundingConfig | None = None,
    max_tokens: int = 1024,
) -> Iterable[str]:
    """Yield streaming text deltas from an OpenAI-compatible SSE Chat Completions endpoint."""
    cfg = config or VisionGroundingConfig.from_env()
    if not cfg.api_key:
        raise RuntimeError("vision_api_not_configured")

    url = cfg.base_url.rstrip("/") + "/chat/completions"
    body = json.dumps(
        {
            "model": cfg.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.api_key}",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
        for raw_line in resp:
            decoded = raw_line.decode("utf-8", errors="replace").strip()
            if not decoded or not decoded.startswith("data:"):
                continue
            data_str = decoded[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                evt = json.loads(data_str)
                choices = evt.get("choices") or []
                if choices:
                    delta = (choices[0].get("delta") or {}).get("content")
                    if isinstance(delta, str) and delta:
                        yield delta
            except Exception:
                continue


_STREAM_SYSTEM_PROMPT = """You are a fast mobile GUI agent emitting plain-text DSL lines (one command per line, NO markdown fences).
Coordinate grid: 0..1000 normalized (norm1000) for click/swipe/long_press.
Prefer semantic element index `tap #<index>` or `tap_text "<label>"` when listed in STATE, else `click <x> <y>`.
Available commands:
  note "<key=value>"
  tap #<index>
  tap_text "<visible_or_icon_label>"
  click <x_norm1000> <y_norm1000>
  type "<text>"
  enter "<text>"
  swipe <x1> <y1> <x2> <y2> [ms]
  long_press <x> <y> [ms]
  wait <ms>
  back
  home
  done "<final_answer>"
Emit at most 1-3 tightly coupled lines per turn, then stop so the updated screen can be observed."""


def _solidify_from_elements_or_nodes(
    driver: Any,
    page_elements: list[dict[str, Any]],
    cx: int,
    cy: int,
) -> dict[str, Any]:
    """Bind a tapped pixel ``(cx, cy)`` to a unique 0-LLM UIA, OCR, or icon archetype locator."""
    try:
        ui_drv = getattr(driver, "ui", None)
        dump_fn = getattr(ui_drv, "dump_ui_nodes", None)
        if callable(dump_fn):
            loc = solidify_point_to_semantic_locator(dump_fn() or [], (cx, cy))
            if loc is not None:
                return loc
    except Exception:
        pass

    label_counts: dict[str, int] = {}
    hit_el: dict[str, Any] | None = None
    best_area = 1 << 30
    for el in page_elements or ():
        if not isinstance(el, dict):
            continue
        lbl = str(el.get("label") or "").strip()
        if lbl:
            label_counts[lbl] = label_counts.get(lbl, 0) + 1
        b = el.get("bounds")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            if int(b[0]) <= cx <= int(b[2]) and int(b[1]) <= cy <= int(b[3]):
                area = max(1, (int(b[2]) - int(b[0])) * (int(b[3]) - int(b[1])))
                if area < best_area:
                    best_area = area
                    hit_el = el

    if hit_el is not None:
        lbl = str(hit_el.get("label") or "").strip()
        rid = str(hit_el.get("resource_id") or "").strip()
        if rid:
            return {
                "strategy": "resource_id",
                "value": rid,
                "bounds": hit_el.get("bounds"),
                "zero_llm_replay": {"tool": "phone_find_element", "resource_id": rid},
            }
        if lbl and label_counts.get(lbl) == 1:
            strat = "icon_archetype" if lbl.startswith("[icon:") else "text"
            return {
                "strategy": strat,
                "value": lbl,
                "bounds": hit_el.get("bounds"),
                "zero_llm_replay": {"tool": "phone_tap_text", "text": lbl, "match_mode": "exact"},
            }
    return {
        "strategy": "pixel_fallback",
        "center": [cx, cy],
        "zero_llm_replay": {"tool": "phone_tap", "x": cx, "y": cy, "coord_space": "pixels"},
    }


class StreamingDSLExplorer:
    """Line-by-line streaming mobile explorer with mid-stream stale abort & 0-LLM solidification."""

    def __init__(
        self,
        driver: Any,
        *,
        device_serial: str = "",
        platform: str = "android",
        config: VisionGroundingConfig | None = None,
        stream_fn: Callable[[list[dict[str, Any]]], Iterable[str] | AsyncIterable[str]] | None = None,
        decide_done_fn: Callable[[dict[str, Any], str], Any] | None = None,
    ) -> None:
        self.driver = driver
        self.device_serial = device_serial
        self.platform = platform
        self.config = config or VisionGroundingConfig.from_env()
        self._stream_fn = stream_fn
        self._decide_done_fn = decide_done_fn

    def _norm_to_px(self, nx: int, ny: int, w: int, h: int) -> tuple[int, int]:
        px = max(0, min(w - 1, int(min(999, nx) / 1000.0 * w) if nx < 1000 else w - 1))
        py = max(0, min(h - 1, int(min(999, ny) / 1000.0 * h) if ny < 1000 else h - 1))
        return px, py

    def _capture_turn_state(self, *, include_screenshot: bool = True) -> dict[str, Any]:
        from phone_pilot.mcp._decide_tools import format_compact_state_text
        from phone_pilot.mcp._page_state_tools import _collect_page_elements
        from phone_pilot.mcp._state import get_working_notes

        w, h = self.driver.screen.get_screen_size()
        act = {}
        try:
            act = self.driver.ui.get_current_activity() or {}
        except Exception:
            act = {}
        meta: dict[str, Any] = {}
        elems, scrollables, texts = _collect_page_elements(
            self.driver, allow_ocr_fallback=True, fallback_meta=meta
        )
        png_bytes = meta.get("png_bytes")
        if include_screenshot and png_bytes is None:
            try:
                raw = self.driver.screen.screenshot()
                if isinstance(raw, (bytes, bytearray)):
                    png_bytes = bytes(raw)
            except Exception:
                png_bytes = None

        notes = get_working_notes(self.device_serial)
        ps = {
            "ok": True,
            "activity": act,
            "package": act.get("package") if isinstance(act, dict) else "",
            "screen": {"width": w, "height": h},
            "elements": elems,
            "scrollable_areas": scrollables,
            "all_texts": texts,
            "working_notes": notes,
        }
        ps["state_text"] = format_compact_state_text(ps, limit=45)
        ps["_png_bytes"] = png_bytes
        return ps

    def _build_messages(self, goal: str, state: dict[str, Any], history: list[str]) -> list[dict[str, Any]]:
        hist_txt = "\n".join(history[-8:]) if history else "(none)"
        user_prompt = (
            f"GOAL: {goal}\n"
            f"HISTORY:\n{hist_txt}\n"
            f"CURRENT_STATE:\n{state.get('state_text') or '(empty)'}\n"
            "Emit next 1-3 DSL lines now:"
        )
        png_bytes = state.get("_png_bytes")
        if isinstance(png_bytes, (bytes, bytearray)) and len(png_bytes) >= 64:
            prep, mime = _prepare_image_for_vlm(bytes(png_bytes), max_side=self.config.max_image_side)
            b64 = base64.b64encode(prep).decode("ascii")
            content: Any = [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]
        else:
            content = user_prompt
        return [
            {"role": "system", "content": _STREAM_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    def _execute_action(
        self,
        cmd: DSLAction,
        state: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Execute one ``DSLAction`` synchronously; returns ``(exec_record, solidified_step)``."""
        from phone_pilot.mcp._input_tools import _phone_tap_text_sync
        from phone_pilot.mcp._state import append_working_note

        w = max(1, int((state.get("screen") or {}).get("width") or 1080))
        h = max(1, int((state.get("screen") or {}).get("height") or 2400))
        elems: list[dict[str, Any]] = state.get("elements") or []

        if cmd.op == "note":
            notes = append_working_note(self.device_serial, str(cmd.args.get("text") or ""))
            return ({"ok": True, "op": "note", "note": cmd.args.get("text"), "working_notes": notes}, None)

        if cmd.op == "done":
            return ({"ok": True, "op": "done", "done": True, "answer": str(cmd.args.get("text") or "")}, None)

        if cmd.op == "back":
            go_back_fn = getattr(self.driver, "go_back", None)
            if callable(go_back_fn):
                res = go_back_fn()
            else:
                res = self.driver.input.keyevent("KEYCODE_BACK")
            ok = bool((res or {}).get("ok", True)) if isinstance(res, dict) else bool(res)
            rec: dict[str, Any] = {"ok": ok, "op": "back"}
            if isinstance(res, dict) and res.get("error"):
                rec["error"] = res["error"]
            return (rec, {"action": "back", "zero_llm_replay": {"tool": "phone_go_back"}})

        if cmd.op == "home":
            go_home_fn = getattr(self.driver, "go_home", None)
            if callable(go_home_fn):
                res = go_home_fn()
            else:
                res = self.driver.input.keyevent("KEYCODE_HOME")
            ok = bool((res or {}).get("ok", True)) if isinstance(res, dict) else bool(res)
            return ({"ok": ok, "op": "home"}, {"action": "home", "zero_llm_replay": {"tool": "phone_go_home"}})

        if cmd.op == "wait":
            dur_s = max(0.05, float(cmd.args.get("duration_ms") or 500) / 1000.0)
            w_res = smart_wait_with_replan(self.driver, dur_s, warmup_learn_frames=1)
            return ({"ok": True, "op": "wait", **w_res}, None)

        if cmd.op in ("type", "enter"):
            txt = str(cmd.args.get("text") or "")
            submit = cmd.op == "enter"
            blk = record_and_assess_typed_input(
                self.device_serial, txt, submit=submit, tool_name="phone_stream_explore"
            )
            if blk is not None:
                return (blk, None)
            r_in = self.driver.input.input_text(txt, enter=submit)
            return (
                {"ok": bool(r_in.get("ok", True)), "op": cmd.op, "text": txt},
                {"action": cmd.op, "zero_llm_replay": {"tool": "phone_input_text", "text": txt, "enter": submit}},
            )

        if cmd.op == "swipe_norm":
            sx1, sy1 = self._norm_to_px(cmd.args["x1"], cmd.args["y1"], w, h)
            sx2, sy2 = self._norm_to_px(cmd.args["x2"], cmd.args["y2"], w, h)
            dur = int(cmd.args.get("duration_ms") or 300)
            r_sw = self.driver.input.swipe(sx1, sy1, sx2, sy2, duration_ms=dur)
            return (
                {"ok": bool(r_sw.get("ok", True)), "op": "swipe_norm", "coords": [sx1, sy1, sx2, sy2]},
                {
                    "action": "swipe",
                    "zero_llm_replay": {
                        "tool": "phone_swipe",
                        "x1": cmd.args["x1"],
                        "y1": cmd.args["y1"],
                        "x2": cmd.args["x2"],
                        "y2": cmd.args["y2"],
                        "coord_space": "norm1000",
                    },
                },
            )

        if cmd.op == "long_press_norm":
            lx, ly = self._norm_to_px(cmd.args["x"], cmd.args["y"], w, h)
            blk = check_point_tap_safety(
                plat=self.platform,
                serial=self.device_serial,
                x=lx,
                y=ly,
                tool_name="phone_stream_explore",
                driver=self.driver,
                live_elements=elems,
            )
            if blk is not None:
                return (blk, None)
            r_lp = self.driver.input.long_press(lx, ly, duration_ms=int(cmd.args.get("duration_ms") or 500))
            return ({"ok": bool(r_lp.get("ok", True)), "op": "long_press_norm", "center": [lx, ly]}, None)

        if cmd.op == "tap_text":
            target = str(cmd.args.get("text") or "")
            r_tt = _phone_tap_text_sync(
                self.device_serial, target, self.platform, "contains", 0, 0.45, True, None
            )
            if not r_tt.get("ok"):
                return (r_tt, None)
            return (
                {"ok": True, "op": "tap_text", "text": target, "center": [r_tt.get("center_x"), r_tt.get("center_y")]},
                {"action": "tap_text", "zero_llm_replay": {"tool": "phone_tap_text", "text": target}},
            )

        if cmd.op in ("tap_element", "click_norm"):
            explicit_el: dict[str, Any] | None = None
            if cmd.op == "tap_element":
                idx = int(cmd.args["index"])
                if idx < 0 or idx >= len(elems):
                    return ({"ok": False, "error": "index_out_of_range", "index": idx}, None)
                explicit_el = elems[idx]
                cx, cy = int(explicit_el["center"][0]), int(explicit_el["center"][1])
            else:
                cx, cy = self._norm_to_px(cmd.args["x"], cmd.args["y"], w, h)

            blk = check_point_tap_safety(
                plat=self.platform,
                serial=self.device_serial,
                x=cx,
                y=cy,
                tool_name="phone_stream_explore",
                driver=self.driver,
                explicit_elem=explicit_el,
                live_elements=elems,
            )
            if blk is not None:
                return (blk, None)

            # Solidify BEFORE tap() executes so post-tap navigation cannot pollute
            # the locator with elements from the destination page.
            loc = _solidify_from_elements_or_nodes(self.driver, elems, cx, cy)
            t_res = self.driver.input.tap(cx, cy, wait_s=0.45)
            return (
                {"ok": bool(t_res.get("ok", True)), "op": cmd.op, "center": [cx, cy], "locator": loc},
                {"action": "tap", "locator": loc, "zero_llm_replay": loc.get("zero_llm_replay")},
            )

        return ({"ok": False, "error": f"unsupported_op:{cmd.op}"}, None)

    async def _iter_chunks(self, messages: list[dict[str, Any]]) -> AsyncIterable[str]:
        fn = self._stream_fn
        if fn is None:
            for ch in stream_openai_sse_deltas(messages, config=self.config):
                yield ch
            return
        stream_obj = fn(messages)
        if hasattr(stream_obj, "__aiter__"):
            async for ch in stream_obj:  # type: ignore[union-attr]
                yield str(ch)
        else:
            for ch in stream_obj:  # type: ignore[union-attr]
                yield str(ch)

    async def _run_one_streaming_turn(
        self,
        goal: str,
        state: dict[str, Any],
        history: list[str],
        *,
        release_gate: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        guard = StreamGuard()
        messages = self._build_messages(goal, state, history)
        initial_pkg = str(state.get("package") or "")
        executed: list[dict[str, Any]] = []
        solidified: list[dict[str, Any]] = []
        raw_lines: list[str] = []
        stale_aborted = False
        done_answer: str | None = None
        ttfa_ms: float | None = None
        t_start = time.monotonic()

        def _process_ready_lines(lines: list[str]) -> bool:
            nonlocal stale_aborted, done_answer, ttfa_ms
            for ln in lines:
                raw_lines.append(ln)
                cmd = parse_dsl_line(ln)
                if cmd is None:
                    continue
                if stale_aborted:
                    break
                if ttfa_ms is None:
                    ttfa_ms = round((time.monotonic() - t_start) * 1000.0, 1)
                rec, solid = self._execute_action(cmd, state)
                rec["raw_dsl"] = ln
                executed.append(rec)
                history.append(ln)
                if solid is not None:
                    solidified.append(solid)
                if rec.get("done"):
                    done_answer = str(rec.get("answer") or "")
                    return True
                if not rec.get("ok", True):
                    stale_aborted = True
                    return True
                # Mid-stream stale-plan guard before executing subsequent lines in the same burst
                if cmd.op in ("tap_element", "click_norm", "tap_text", "wait"):
                    if cmd.op == "wait" and rec.get("interrupted"):
                        stale_aborted = True
                        return True
                    try:
                        cur_act = self.driver.ui.get_current_activity() or {}
                        cur_pkg = str(cur_act.get("package") or "")
                        cur_cls = str(cur_act.get("activity") or "").lower()
                        if (initial_pkg and cur_pkg and cur_pkg != initial_pkg) or "adactivity" in cur_cls:
                            stale_aborted = True
                            return True
                    except Exception:
                        pass
            return False

        pending_lines: list[str] = []
        async for chunk in self._iter_chunks(messages):
            ready = guard.feed(chunk)
            if not ready:
                continue
            if release_gate is not None and not release_gate.is_set():
                pending_lines.extend(ready)
                continue
            if pending_lines:
                ready = pending_lines + ready
                pending_lines = []
            if await asyncio.to_thread(_process_ready_lines, ready):
                break

        if not stale_aborted and done_answer is None:
            tail = guard.flush()
            if pending_lines:
                tail = pending_lines + tail
                pending_lines = []
            if tail:
                if release_gate is not None and not release_gate.is_set():
                    await release_gate.wait()
                await asyncio.to_thread(_process_ready_lines, tail)

        return {
            "raw_lines": raw_lines,
            "executed": executed,
            "solidified": solidified,
            "stale_plan_aborted": stale_aborted,
            "done": done_answer is not None,
            "answer": done_answer or "",
            "ttfa_ms": ttfa_ms,
        }

    async def run_goal(
        self,
        goal: str,
        *,
        max_rounds: int = 5,
        include_screenshot: bool = True,
        speculative_done: bool = False,
    ) -> dict[str, Any]:
        """Execute a multi-round streaming DSL exploration loop and return trace + 0-LLM replay steps."""
        from phone_pilot.mcp._state import get_working_notes

        if self._stream_fn is None and not self.config.api_key:
            return {
                "ok": False,
                "error": "vision_api_not_configured",
                "hint": "Set PHONE_PILOT_VISION_API_KEY to enable streaming exploration.",
            }

        history: list[str] = []
        all_executed: list[dict[str, Any]] = []
        all_solidified: list[dict[str, Any]] = []
        stale_aborts = 0
        speculative_cancels = 0
        first_ttfa_ms: float | None = None
        t0 = time.monotonic()

        rounds_cap = max(1, min(15, int(max_rounds)))
        r_idx = 0
        prefetched_turn: dict[str, Any] | None = None

        while r_idx < rounds_cap:
            r_idx += 1
            if prefetched_turn is not None:
                turn_out = prefetched_turn
                prefetched_turn = None
            else:
                state = await asyncio.to_thread(self._capture_turn_state, include_screenshot=include_screenshot)
                turn_out = await self._run_one_streaming_turn(goal, state, history)

            if first_ttfa_ms is None and turn_out.get("ttfa_ms") is not None:
                first_ttfa_ms = turn_out["ttfa_ms"]
            all_executed.extend(turn_out["executed"])
            all_solidified.extend(turn_out["solidified"])
            if turn_out["stale_plan_aborted"]:
                stale_aborts += 1

            if turn_out["done"]:
                return {
                    "ok": True,
                    "done": True,
                    "answer": turn_out["answer"],
                    "rounds": r_idx,
                    "first_action_ttfa_ms": first_ttfa_ms,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "stale_aborts": stale_aborts,
                    "speculative_cancels": speculative_cancels,
                    "steps_executed": all_executed,
                    "solidified_replay_steps": all_solidified,
                    "working_notes": get_working_notes(self.device_serial),
                }

            if not turn_out["raw_lines"]:
                break

            if speculative_done and r_idx < rounds_cap:
                next_state = await asyncio.to_thread(self._capture_turn_state, include_screenshot=include_screenshot)

                async def _decide_done() -> dict[str, Any]:
                    if self._decide_done_fn is not None:
                        out = self._decide_done_fn(next_state, goal)
                        return await out if asyncio.iscoroutine(out) else out
                    from phone_pilot.mcp._decide_tools import run_phone_decide

                    dec = await run_phone_decide(
                        [{"name": "step_done", "kind": "predicate", "instructions": f"Is goal achieved: {goal}?"}],
                        page_state=next_state,
                    )
                    if dec.get("ok") and dec.get("decisions"):
                        d0 = dec["decisions"][0]
                        return {"done": bool(d0.get("answer")), "p": float(d0.get("p") or 0.0)}
                    return {"done": False, "p": 0.0}

                async def _spec_next(gate: asyncio.Event) -> dict[str, Any]:
                    return await self._run_one_streaming_turn(goal, next_state, history, release_gate=gate)

                spec = await run_speculative_step_done(_decide_done, _spec_next, done_threshold=0.8)
                if spec.already_done:
                    speculative_cancels += 1
                    return {
                        "ok": True,
                        "done": True,
                        "answer": "completed_via_speculative_decider",
                        "rounds": r_idx,
                        "first_action_ttfa_ms": first_ttfa_ms,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "stale_aborts": stale_aborts,
                        "speculative_cancels": speculative_cancels,
                        "steps_executed": all_executed,
                        "solidified_replay_steps": all_solidified,
                        "working_notes": get_working_notes(self.device_serial),
                    }
                prefetched_turn = spec.planner_result

        return {
            "ok": True,
            "done": False,
            "answer": "",
            "rounds": r_idx,
            "first_action_ttfa_ms": first_ttfa_ms,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "stale_aborts": stale_aborts,
            "speculative_cancels": speculative_cancels,
            "steps_executed": all_executed,
            "solidified_replay_steps": all_solidified,
            "working_notes": get_working_notes(self.device_serial),
        }
