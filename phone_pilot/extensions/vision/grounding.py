"""
Vision Grounding Client and Coordinate Transformation Engine.
多模态视觉定位客户端与归一化坐标转换引擎。

Provides:
- Graceful bypass when API is not configured (zero error, zero overhead).
- OpenAI-compatible multimodal Chat Completions client for VLM grounding.
- Robust JSON and Markdown coordinate parsing.
- Normalized [ymin, xmin, ymax, xmax] -> screen physical pixel bounding box and center coordinate translation.
- Zero local heavy dependencies (uses standard library urllib.request).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Sequence

logger = logging.getLogger("phone_pilot.vision.grounding")


@dataclass
class VisionGroundingConfig:
    """Configuration for VLM Vision Grounding."""

    enabled: bool | None = None
    base_url: str = "https://api.openai.com/v1"
    api_key: str | None = None
    model: str = "qwen-vl-max"
    timeout: float = 30.0
    max_retries: int = 1
    max_image_side: int = 1080
    jpeg_quality: int = 85

    @classmethod
    def from_env(cls) -> VisionGroundingConfig:
        """Load configuration from environment variables."""
        env_enabled = os.environ.get("PHONE_PILOT_VISION_ENABLED")
        enabled = None
        if env_enabled is not None:
            enabled = env_enabled.strip().lower() in ("1", "true", "yes", "on")

        base_url = os.environ.get("PHONE_PILOT_VISION_BASE_URL", "").strip() or "https://api.openai.com/v1"
        api_key = os.environ.get("PHONE_PILOT_VISION_API_KEY", "").strip() or None
        model = os.environ.get("PHONE_PILOT_VISION_MODEL", "").strip() or "qwen-vl-max"

        raw_timeout = os.environ.get("PHONE_PILOT_VISION_TIMEOUT", "").strip()
        timeout = float(raw_timeout) if raw_timeout else 30.0

        return cls(
            enabled=enabled,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
        )


@dataclass
class GroundingResult:
    """Result of visual grounding attempt."""

    ok: bool
    center: tuple[int, int] | None = None
    bounds: tuple[int, int, int, int] | None = None  # (x1, y1, x2, y2)
    normalized_box: list[int] | None = None  # [ymin, xmin, ymax, xmax] in [0, 1000]
    confidence: float = 0.0
    label: str = ""
    reason: str | None = None
    raw_response: dict[str, Any] | None = None
    roi: tuple[int, int, int, int] | None = None  # (rx1, ry1, rx2, ry2) if ROI-cropped

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "center": list(self.center) if self.center else None,
            "bounds": list(self.bounds) if self.bounds else None,
            "normalized_box": self.normalized_box,
            "confidence": self.confidence,
            "label": self.label,
            "reason": self.reason,
        }
        if self.roi is not None:
            out["roi"] = list(self.roi)
        return out


def clamp_roi(
    roi: Sequence[int | float],
    screen_width: int,
    screen_height: int,
    padding: int = 0,
) -> tuple[int, int, int, int]:
    """Clamp ROI [x1, y1, x2, y2] with optional padding into valid screen pixel bounds."""
    if len(roi) != 4:
        raise ValueError(f"ROI must contain 4 elements [x1, y1, x2, y2], got {len(roi)}")
    x1, y1, x2, y2 = (int(round(float(v))) for v in roi)
    if x1 > x2:
        x1, x2 = x2, x1
    if y1 > y2:
        y1, y2 = y2, y1
    pad = max(0, int(padding))
    rx1 = max(0, min(screen_width - 1, x1 - pad))
    ry1 = max(0, min(screen_height - 1, y1 - pad))
    rx2 = max(rx1 + 1, min(screen_width, x2 + pad))
    ry2 = max(ry1 + 1, min(screen_height, y2 + pad))
    return (rx1, ry1, rx2, ry2)


def denormalize_box(
    box: Sequence[float | int] | dict[str, Any],
    screen_width: int,
    screen_height: int,
    scale: float = 1000.0,
    *,
    raw_pixels: bool = False,
) -> tuple[int, int, int, int, tuple[int, int]]:
    """Convert normalized bounding box to screen pixel coordinates.

    Supports:
    - Sequence of 4 elements: [ymin, xmin, ymax, xmax]
    - Dict with keys: {"ymin", "xmin", "ymax", "xmax"}, {"top", "left", "bottom", "right"}, or {"x1", "y1", "x2", "y2"}
    - Supports scale 1000 (0..1000) or scale 1.0 (0.0..1.0).
    Returns (x1, y1, x2, y2, (center_x, center_y)) with strict viewport clipping.
    """
    if isinstance(box, dict):
        if "ymin" in box and "xmin" in box and "ymax" in box and "xmax" in box:
            ymin, xmin, ymax, xmax = float(box["ymin"]), float(box["xmin"]), float(box["ymax"]), float(box["xmax"])
        elif "top" in box and "left" in box and "bottom" in box and "right" in box:
            ymin, xmin, ymax, xmax = float(box["top"]), float(box["left"]), float(box["bottom"]), float(box["right"])
        elif "x1" in box and "y1" in box and "x2" in box and "y2" in box:
            xmin, ymin, xmax, ymax = float(box["x1"]), float(box["y1"]), float(box["x2"]), float(box["y2"])
        elif "xmin" in box and "xmax" in box and ("ymin" in box or "ymax" in box):
            # Recover when a VLM duplicates a key (e.g. emits "ymin" twice instead of "ymax")
            xmin, xmax = float(box["xmin"]), float(box["xmax"])
            span = max(20.0, abs(xmax - xmin))
            if "ymin" in box:
                ymin = float(box["ymin"])
                ymax = ymin + span
            else:
                ymax = float(box["ymax"])
                ymin = max(0.0, ymax - span)
        else:
            raise ValueError(f"Unsupported dict box format: {box}")
    elif isinstance(box, (list, tuple)):
        if len(box) != 4:
            raise ValueError(f"Box sequence must contain 4 elements, got {len(box)}: {box}")
        ymin, xmin, ymax, xmax = float(box[0]), float(box[1]), float(box[2]), float(box[3])
    else:
        raise ValueError(f"Box must be a list/tuple or dict, got {type(box).__name__}: {box}")

    # Auto-detect unit [0..1] scale when scale==1000; honor explicit raw_pixels or scale <= 0
    raw_pixel_mode = bool(raw_pixels or scale <= 0.0)
    if not raw_pixel_mode and scale == 1000.0 and max(ymin, xmin, ymax, xmax) <= 1.05:
        scale = 1.0

    # Ensure min <= max
    if ymin > ymax:
        ymin, ymax = ymax, ymin
    if xmin > xmax:
        xmin, xmax = xmax, xmin

    if raw_pixel_mode:
        x1 = max(0, min(screen_width - 1, int(round(xmin))))
        y1 = max(0, min(screen_height - 1, int(round(ymin))))
        x2 = max(0, min(screen_width - 1, int(round(xmax))))
        y2 = max(0, min(screen_height - 1, int(round(ymax))))
    else:
        x1 = max(0, min(screen_width - 1, int(round((xmin / scale) * screen_width))))
        y1 = max(0, min(screen_height - 1, int(round((ymin / scale) * screen_height))))
        x2 = max(0, min(screen_width - 1, int(round((xmax / scale) * screen_width))))
        y2 = max(0, min(screen_height - 1, int(round((ymax / scale) * screen_height))))

    # Ensure bounding box has minimal dimension
    if x1 >= x2:
        x2 = min(screen_width - 1, x1 + 1)
    if y1 >= y2:
        y2 = min(screen_height - 1, y1 + 1)

    center = ((x1 + x2) // 2, (y1 + y2) // 2)
    return x1, y1, x2, y2, center


def parse_vlm_grounding_response(raw_text: str) -> dict[str, Any] | None:
    """Robustly parse VLM output JSON for grounding results."""
    text = raw_text.strip()
    if not text:
        return None

    # 1. Direct JSON parse
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    # 2. Extract markdown code block ```json ... ```
    code_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    if code_match:
        try:
            data = json.loads(code_match.group(1).strip())
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    # 3. Search for outermost JSON object with regex
    obj_match = re.search(r"\{[\s\S]*?\}", text)
    if obj_match:
        try:
            data = json.loads(obj_match.group(0))
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    # 4. Fallback: extract box pattern [num, num, num, num]
    box_match = re.search(
        r"\[\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]",
        text,
    )
    if box_match:
        try:
            nums = [float(box_match.group(i)) for i in range(1, 5)]
            return {
                "found": True,
                "box": nums,
                "confidence": 0.8,
                "description": "extracted_from_regex",
            }
        except Exception:
            pass

    # 5. Fallback: Freefall plain-text DSL (`note "..."` + `click <x> <y>`)
    click_m = re.search(r"^\s*click\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\b", text, re.IGNORECASE | re.MULTILINE)
    if click_m:
        cx_f, cy_f = float(click_m.group(1)), float(click_m.group(2))
        note_m = re.search(r'^\s*note\s+"([^"]*)"', text, re.IGNORECASE | re.MULTILINE)
        note_txt = note_m.group(1).strip() if note_m else ""
        pad = 12.0 if max(cx_f, cy_f) > 1.05 else 0.012
        return {
            "found": True,
            "box": [max(0.0, cy_f - pad), max(0.0, cx_f - pad), cy_f + pad, cx_f + pad],
            "confidence": 0.85,
            "description": note_txt or "freefall_dsl_click",
            "note": note_txt,
        }

    return None


def solidify_point_to_semantic_locator(
    nodes: Sequence[Any],
    center: tuple[int, int],
) -> dict[str, Any] | None:
    """Bind a visual grounding coordinate ``(cx, cy)`` back to a unique 0-LLM UIA semantic locator if present."""
    if not nodes or not center:
        return None
    cx, cy = int(center[0]), int(center[1])
    rid_counts: dict[str, int] = {}
    txt_counts: dict[str, int] = {}
    desc_counts: dict[str, int] = {}
    candidates: list[tuple[int, int, Any]] = []

    for n in nodes:
        if getattr(n, "enabled", True) is False:
            continue
        rid = str(getattr(n, "resource_id", "") or "").strip()
        txt = str(getattr(n, "text", "") or "").strip()
        desc = str(getattr(n, "content_desc", "") or "").strip()
        if rid:
            rid_counts[rid] = rid_counts.get(rid, 0) + 1
        if txt:
            txt_counts[txt] = txt_counts.get(txt, 0) + 1
        if desc:
            desc_counts[desc] = desc_counts.get(desc, 0) + 1

        b = n.bounds_tuple() if callable(getattr(n, "bounds_tuple", None)) else None
        if not b:
            continue
        x1, y1, x2, y2 = b
        if x1 <= cx <= x2 and y1 <= cy <= y2:
            area = max(1, (x2 - x1) * (y2 - y1))
            click_prio = 0 if getattr(n, "clickable", False) else 1
            candidates.append((click_prio, area, n))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))

    for _prio, _area, nd in candidates:
        rid = str(getattr(nd, "resource_id", "") or "").strip()
        txt = str(getattr(nd, "text", "") or "").strip()
        desc = str(getattr(nd, "content_desc", "") or "").strip()
        b = list(nd.bounds_tuple()) if callable(getattr(nd, "bounds_tuple", None)) and nd.bounds_tuple() else None
        if rid and rid_counts.get(rid) == 1:
            return {
                "strategy": "resource_id",
                "value": rid,
                "bounds": b,
                "zero_llm_replay": {"tool": "phone_find_element", "resource_id": rid},
            }
        if txt and txt_counts.get(txt) == 1:
            return {
                "strategy": "text",
                "value": txt,
                "bounds": b,
                "zero_llm_replay": {"tool": "phone_tap_text", "text": txt, "match_mode": "exact"},
            }
        if desc and desc_counts.get(desc) == 1:
            return {
                "strategy": "content_desc",
                "value": desc,
                "bounds": b,
                "zero_llm_replay": {"tool": "phone_tap_text", "text": desc, "match_mode": "exact"},
            }
    return None


def _prepare_image_for_vlm(
    image_bytes: bytes,
    *,
    max_side: int = 1080,
    jpeg_quality: int = 85,
) -> tuple[bytes, str]:
    """Resize oversized screenshots and compress to JPEG to cut VLM latency & token cost.

    Normalized [0, 1000] coordinates returned by the VLM are scale-invariant, so downscaling
    preserves full-screen physical pixel mapping accuracy. Falls back to raw PNG bytes if
    decoding fails (e.g. synthetic dummy bytes in unit tests).
    """
    if not image_bytes or len(image_bytes) < 16:
        return image_bytes, "image/png"
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(image_bytes, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return image_bytes, "image/png"
        h, w = img.shape[:2]
        if max_side > 0 and max(h, w) > max_side:
            scale = max_side / float(max(h, w))
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
        q = max(40, min(95, int(jpeg_quality)))
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        if ok and len(buf) > 0:
            return buf.tobytes(), "image/jpeg"
    except Exception:
        pass
    return image_bytes, "image/png"


def build_grounding_prompt(target_prompt: str, *, context_hint: str = "") -> str:
    """Build standardized multilingual (EN/ZH/JA) prompt for multimodal GUI element detection."""
    hint_block = f"Context: {context_hint.strip()}\n" if context_hint and context_hint.strip() else ""
    return (
        f"You are a mobile GUI element detector supporting English, Chinese, and Japanese "
        f"(including Hiragana/Katakana 12-key flick keyboards, icons, emojis, dialogs, and overlays). "
        f"Locate the element described as: '{target_prompt}'.\n"
        f"{hint_block}"
        "Return a JSON object in this exact format:\n"
        "{\n"
        '  "found": true,\n'
        '  "box": {"ymin": int, "xmin": int, "ymax": int, "xmax": int},\n'
        '  "confidence": 0.95,\n'
        '  "description": "short description of located element"\n'
        "}\n"
        "Where coordinates are normalized integers on a 0 to 1000 scale relative to image height and width.\n"
        "If the target element is NOT visible on the screen or cannot be identified, return:\n"
        '{"found": false, "box": null, "confidence": 0.0, "description": "not found"}\n'
        "Do not include any extra text outside the JSON block."
    )


def build_batch_grounding_prompt(
    target_prompts: Sequence[str], *, context_hint: str = ""
) -> str:
    """Build prompt to locate multiple UI targets in a single VLM call."""
    hint_block = f"Context: {context_hint.strip()}\n" if context_hint and context_hint.strip() else ""
    items_str = "\n".join(f"- {p}" for p in target_prompts)
    return (
        "You are a mobile GUI element detector supporting English, Chinese, and Japanese "
        "(including 12-key Japanese flick keyboards, icons, emojis, dialogs, and overlays).\n"
        f"Locate ALL of the following targets in this image:\n{items_str}\n"
        f"{hint_block}"
        "Return a JSON object in this exact format:\n"
        "{\n"
        '  "results": {\n'
        '    "<exact target string>": {"found": true, "box": {"ymin": int, "xmin": int, "ymax": int, "xmax": int}, "confidence": 0.95, "description": "..."},\n'
        '    "<missing target>": {"found": false, "box": null, "confidence": 0.0, "description": "not found"}\n'
        "  }\n"
        "}\n"
        "Coordinates MUST be normalized integers on a 0 to 1000 scale relative to image height and width.\n"
        "Do not include any extra text outside the JSON block."
    )


def build_scan_elements_prompt(
    *, max_elements: int = 30, context_hint: str = ""
) -> str:
    """Build prompt to enumerate all interactive elements in the image/ROI in one VLM call."""
    hint_block = f"Context: {context_hint.strip()}\n" if context_hint and context_hint.strip() else ""
    return (
        "You are a mobile GUI element scanner supporting English, Chinese, and Japanese "
        "(including custom keyboards, Hiragana/Katakana keys, toolbars, tabs, icons, emojis, dialogs, and overlays).\n"
        f"List up to {max(1, int(max_elements))} distinct interactive UI elements visible in this image "
        "(buttons, keys, icons, tabs, inputs, close buttons, toggles).\n"
        f"{hint_block}"
        "Return a JSON object in this exact format:\n"
        "{\n"
        '  "elements": [\n'
        '    {"label": "concise label or key text", "type": "button|key|icon|tab|input|toggle|close|emoji", "box": {"ymin": int, "xmin": int, "ymax": int, "xmax": int}, "confidence": 0.9}\n'
        "  ]\n"
        "}\n"
        "Coordinates MUST be normalized integers on a 0 to 1000 scale relative to image height and width.\n"
        "Do not include any extra text outside the JSON block."
    )


class VisionGroundingClient:
    """Client for multimodal visual grounding with graceful bypass support."""

    def __init__(
        self,
        config: VisionGroundingConfig | None = None,
        http_transport: Callable[[str, dict[str, str], bytes, float], bytes] | None = None,
    ) -> None:
        self.config = config or VisionGroundingConfig.from_env()
        self._http_transport = http_transport or self._default_urllib_transport

    def is_available(self) -> bool:
        """Check whether vision grounding is configured and enabled."""
        if self.config.enabled is False:
            return False
        if not self.config.api_key:
            return False
        return True

    @staticmethod
    def _default_urllib_transport(
        url: str,
        headers: dict[str, str],
        data: bytes,
        timeout: float,
    ) -> bytes:
        """Default HTTP POST transport using standard library urllib."""
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def ground(
        self,
        image_bytes: bytes,
        target_prompt: str,
        screen_size: tuple[int, int],
        *,
        roi: Sequence[int | float] | None = None,
        roi_padding: int = 0,
        context_hint: str = "",
    ) -> GroundingResult:
        """Locate element on screen via VLM grounding (full-screen or cropped ROI).

        If ``roi`` ``[x1, y1, x2, y2]`` is provided, crops the screenshot to that region
        before sending to the VLM (dramatically improving accuracy for small IME keys,
        toolbar icons, emojis, and ads) and maps the returned coordinates back to full
        screen physical pixels.

        If API key is not configured, returns GroundingResult(ok=False, reason="vision_api_not_configured")
        without throwing an error or attempting network calls.
        """
        if not self.is_available():
            logger.debug(
                "Vision grounding skipped: API not configured or disabled (PHONE_PILOT_VISION_API_KEY is empty)"
            )
            return GroundingResult(
                ok=False,
                label=target_prompt,
                reason="vision_api_not_configured",
            )

        if not image_bytes or len(image_bytes) < 16:
            return GroundingResult(
                ok=False,
                label=target_prompt,
                reason="invalid_image_data",
            )

        width, height = screen_size
        if width <= 0 or height <= 0:
            return GroundingResult(
                ok=False,
                label=target_prompt,
                reason="invalid_screen_size",
            )

        active_roi: tuple[int, int, int, int] | None = None
        send_bytes = image_bytes
        target_w, target_h = width, height
        offset_x, offset_y = 0, 0

        if roi is not None:
            try:
                rx1, ry1, rx2, ry2 = clamp_roi(roi, width, height, padding=roi_padding)
                from phone_pilot.extensions.vision.crop import crop_image_bytes

                cropped = crop_image_bytes(image_bytes, bounds=(rx1, ry1, rx2, ry2))
                if cropped and len(cropped) >= 16:
                    send_bytes = cropped
                    active_roi = (rx1, ry1, rx2, ry2)
                    offset_x, offset_y = rx1, ry1
                    target_w = max(1, rx2 - rx1)
                    target_h = max(1, ry2 - ry1)
            except Exception as exc:
                logger.debug("ROI crop failed (%s), falling back to full-screen grounding", exc)

        prompt = build_grounding_prompt(target_prompt, context_hint=context_hint)
        prepared_bytes, mime_type = _prepare_image_for_vlm(
            send_bytes,
            max_side=self.config.max_image_side,
            jpeg_quality=self.config.jpeg_quality,
        )
        b64_image = base64.b64encode(prepared_bytes).decode("ascii")

        payload = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Always use 0..1000 normalized grid coordinates (norm1000: top-left is 0,0 and "
                        "bottom-right is 1000,1000). Never output raw screen pixel coordinates."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{b64_image}",
                            },
                        },
                    ],
                }
            ],
            "temperature": 0.1,
            "max_tokens": 512,
        }

        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "curl/8.4.0",
        }
        data = json.dumps(payload).encode("utf-8")

        attempts = max(1, 1 + int(getattr(self.config, "max_retries", 0) or 0))
        last_error_result: GroundingResult | None = None

        for attempt in range(attempts):
            try:
                resp_bytes = self._http_transport(
                    url, headers, data, self.config.timeout
                )
                resp_dict = json.loads(resp_bytes.decode("utf-8"))
                choices = resp_dict.get("choices", [])
                if not choices:
                    last_error_result = GroundingResult(
                        ok=False,
                        label=target_prompt,
                        reason="empty_vlm_response",
                        raw_response=resp_dict,
                    )
                    continue

                content = choices[0].get("message", {}).get("content", "")
                parsed = parse_vlm_grounding_response(content)
                if not parsed or not parsed.get("found"):
                    desc = parsed.get("description") if parsed else "parse_failure"
                    return GroundingResult(
                        ok=False,
                        label=target_prompt,
                        reason=f"element_not_found: {desc}",
                        raw_response=resp_dict,
                    )

                raw_box = parsed.get("box")
                if not raw_box:
                    last_error_result = GroundingResult(
                        ok=False,
                        label=target_prompt,
                        reason="invalid_box_coordinates",
                        raw_response=resp_dict,
                    )
                    continue

                x1, y1, x2, y2, _ = denormalize_box(
                    raw_box, target_w, target_h, scale=1000.0
                )
                abs_x1 = max(0, min(width - 1, x1 + offset_x))
                abs_y1 = max(0, min(height - 1, y1 + offset_y))
                abs_x2 = max(abs_x1 + 1, min(width, x2 + offset_x))
                abs_y2 = max(abs_y1 + 1, min(height, y2 + offset_y))
                center = ((abs_x1 + abs_x2) // 2, (abs_y1 + abs_y2) // 2)
                confidence = float(parsed.get("confidence", 0.9))

                if isinstance(raw_box, dict):
                    norm_box_int = [
                        int(round(float(raw_box.get(k, 0))))
                        for k in ("ymin", "xmin", "ymax", "xmax")
                    ]
                else:
                    norm_box_int = [int(round(float(v))) for v in raw_box]

                return GroundingResult(
                    ok=True,
                    center=center,
                    bounds=(abs_x1, abs_y1, abs_x2, abs_y2),
                    normalized_box=norm_box_int,
                    confidence=confidence,
                    label=parsed.get("description", target_prompt),
                    raw_response=resp_dict,
                    roi=active_roi,
                )

            except urllib.error.HTTPError as e:
                logger.warning("Vision grounding HTTP error (attempt %d/%d): %s %s", attempt + 1, attempts, e.code, e.reason)
                last_error_result = GroundingResult(
                    ok=False,
                    label=target_prompt,
                    reason=f"http_error_{e.code}: {e.reason}",
                )
                if 400 <= e.code < 500 and e.code != 429:
                    return last_error_result
            except Exception as e:
                logger.warning("Vision grounding request failed (attempt %d/%d): %s", attempt + 1, attempts, e)
                last_error_result = GroundingResult(
                    ok=False,
                    label=target_prompt,
                    reason=f"request_failed: {str(e)}",
                )

        return last_error_result or GroundingResult(
            ok=False,
            label=target_prompt,
            reason="request_failed: unknown",
        )

    def _prepare_roi_payload(
        self,
        image_bytes: bytes,
        screen_size: tuple[int, int],
        roi: Sequence[int | float] | None,
        roi_padding: int,
    ) -> tuple[bytes, str, tuple[int, int, int, int] | None, int, int, int, int]:
        """Crop ROI (if provided) and compress image for VLM transport."""
        width, height = screen_size
        active_roi: tuple[int, int, int, int] | None = None
        send_bytes = image_bytes
        target_w, target_h = width, height
        offset_x, offset_y = 0, 0
        if roi is not None:
            try:
                rx1, ry1, rx2, ry2 = clamp_roi(roi, width, height, padding=roi_padding)
                from phone_pilot.extensions.vision.crop import crop_image_bytes

                cropped = crop_image_bytes(image_bytes, bounds=(rx1, ry1, rx2, ry2))
                if cropped and len(cropped) >= 16:
                    send_bytes = cropped
                    active_roi = (rx1, ry1, rx2, ry2)
                    offset_x, offset_y = rx1, ry1
                    target_w = max(1, rx2 - rx1)
                    target_h = max(1, ry2 - ry1)
            except Exception as exc:
                logger.debug("ROI crop failed (%s), falling back to full-screen", exc)

        prepared_bytes, mime_type = _prepare_image_for_vlm(
            send_bytes,
            max_side=self.config.max_image_side,
            jpeg_quality=self.config.jpeg_quality,
        )
        return prepared_bytes, mime_type, active_roi, offset_x, offset_y, target_w, target_h

    def _call_vlm_json(
        self,
        prepared_bytes: bytes,
        mime_type: str,
        prompt: str,
        *,
        max_tokens: int = 1024,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Send multimodal prompt to VLM with retry and parse JSON dict response."""
        b64_image = base64.b64encode(prepared_bytes).decode("ascii")
        payload = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Always use 0..1000 normalized grid coordinates (norm1000: top-left is 0,0 and "
                        "bottom-right is 1000,1000). Never output raw screen pixel coordinates."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{b64_image}"},
                        },
                    ],
                }
            ],
            "temperature": 0.1,
            "max_tokens": max_tokens,
        }
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "curl/8.4.0",
        }
        data = json.dumps(payload).encode("utf-8")
        attempts = max(1, 1 + int(getattr(self.config, "max_retries", 0) or 0))
        last_err: str | None = None
        for attempt in range(attempts):
            try:
                resp_bytes = self._http_transport(url, headers, data, self.config.timeout)
                resp_dict = json.loads(resp_bytes.decode("utf-8"))
                choices = resp_dict.get("choices", [])
                if not choices:
                    last_err = "empty_vlm_response"
                    continue
                content = choices[0].get("message", {}).get("content", "")
                parsed = parse_vlm_grounding_response(content)
                if parsed is not None:
                    return parsed, None
                last_err = "parse_failure"
            except urllib.error.HTTPError as e:
                last_err = f"http_error_{e.code}: {e.reason}"
                if 400 <= e.code < 500 and e.code != 429:
                    return None, last_err
            except Exception as e:
                last_err = f"request_failed: {str(e)}"
        return None, last_err

    def ground_batch(
        self,
        image_bytes: bytes,
        target_prompts: Sequence[str],
        screen_size: tuple[int, int],
        *,
        roi: Sequence[int | float] | None = None,
        roi_padding: int = 0,
        context_hint: str = "",
    ) -> dict[str, GroundingResult]:
        """Locate multiple target prompts in a single VLM call."""
        prompts = [str(p).strip() for p in target_prompts if str(p).strip()]
        if not prompts:
            return {}
        if not self.is_available():
            return {
                p: GroundingResult(ok=False, label=p, reason="vision_api_not_configured")
                for p in prompts
            }
        width, height = screen_size
        if not image_bytes or len(image_bytes) < 16 or width <= 0 or height <= 0:
            return {
                p: GroundingResult(ok=False, label=p, reason="invalid_image_or_size")
                for p in prompts
            }

        prepared, mime, active_roi, ox, oy, tw, th = self._prepare_roi_payload(
            image_bytes, screen_size, roi, roi_padding
        )
        prompt_text = build_batch_grounding_prompt(prompts, context_hint=context_hint)
        parsed, err = self._call_vlm_json(
            prepared, mime, prompt_text, max_tokens=min(2048, 256 * len(prompts) + 256)
        )
        if not parsed:
            return {
                p: GroundingResult(ok=False, label=p, reason=err or "batch_failed", roi=active_roi)
                for p in prompts
            }

        raw_map = parsed.get("results") if isinstance(parsed.get("results"), dict) else parsed
        out: dict[str, GroundingResult] = {}
        for p in prompts:
            item = raw_map.get(p) if isinstance(raw_map, dict) else None
            if not isinstance(item, dict) or not item.get("found") or not item.get("box"):
                out[p] = GroundingResult(
                    ok=False,
                    label=p,
                    reason="element_not_found",
                    roi=active_roi,
                )
                continue
            try:
                x1, y1, x2, y2, _ = denormalize_box(item["box"], tw, th, scale=1000.0)
                ax1 = max(0, min(width - 1, x1 + ox))
                ay1 = max(0, min(height - 1, y1 + oy))
                ax2 = max(ax1 + 1, min(width, x2 + ox))
                ay2 = max(ay1 + 1, min(height, y2 + oy))
                out[p] = GroundingResult(
                    ok=True,
                    center=((ax1 + ax2) // 2, (ay1 + ay2) // 2),
                    bounds=(ax1, ay1, ax2, ay2),
                    confidence=float(item.get("confidence", 0.9)),
                    label=str(item.get("description") or p),
                    roi=active_roi,
                )
            except Exception as exc:
                out[p] = GroundingResult(
                    ok=False, label=p, reason=f"invalid_box: {exc}", roi=active_roi
                )
        return out

    def scan_elements(
        self,
        image_bytes: bytes,
        screen_size: tuple[int, int],
        *,
        roi: Sequence[int | float] | None = None,
        roi_padding: int = 0,
        max_elements: int = 30,
        context_hint: str = "",
    ) -> dict[str, Any]:
        """Enumerate all interactive elements inside the full screen or ROI in one VLM call."""
        if not self.is_available():
            return {"ok": False, "error": "vision_api_not_configured", "elements": []}
        width, height = screen_size
        if not image_bytes or len(image_bytes) < 16 or width <= 0 or height <= 0:
            return {"ok": False, "error": "invalid_image_or_size", "elements": []}

        prepared, mime, active_roi, ox, oy, tw, th = self._prepare_roi_payload(
            image_bytes, screen_size, roi, roi_padding
        )
        prompt_text = build_scan_elements_prompt(
            max_elements=max_elements, context_hint=context_hint
        )
        parsed, err = self._call_vlm_json(prepared, mime, prompt_text, max_tokens=2048)
        if not parsed:
            return {
                "ok": False,
                "error": err or "scan_failed",
                "roi": list(active_roi) if active_roi else None,
                "elements": [],
            }

        raw_elems = parsed.get("elements")
        if not isinstance(raw_elems, list):
            return {
                "ok": False,
                "error": "invalid_scan_response",
                "roi": list(active_roi) if active_roi else None,
                "elements": [],
            }

        elements: list[dict[str, Any]] = []
        for item in raw_elems[: max(1, int(max_elements))]:
            if not isinstance(item, dict) or not item.get("box"):
                continue
            try:
                x1, y1, x2, y2, _ = denormalize_box(item["box"], tw, th, scale=1000.0)
                ax1 = max(0, min(width - 1, x1 + ox))
                ay1 = max(0, min(height - 1, y1 + oy))
                ax2 = max(ax1 + 1, min(width, x2 + ox))
                ay2 = max(ay1 + 1, min(height, y2 + oy))
                elements.append(
                    {
                        "index": len(elements),
                        "label": str(item.get("label") or "").strip(),
                        "type": str(item.get("type") or "button").strip().lower(),
                        "center": [(ax1 + ax2) // 2, (ay1 + ay2) // 2],
                        "bounds": [ax1, ay1, ax2, ay2],
                        "confidence": float(item.get("confidence", 0.9)),
                    }
                )
            except Exception:
                continue

        # Sort top-to-bottom, left-to-right and re-index
        elements.sort(key=lambda e: (e["center"][1], e["center"][0]))
        for idx, elem in enumerate(elements):
            elem["index"] = idx

        return {
            "ok": True,
            "elements": elements,
            "element_count": len(elements),
            "roi": list(active_roi) if active_roi else None,
        }
