"""Credential scrubber and frame window-isolation privacy guard.

Inspired by Freefall's ``redact.py`` and ``privacy.py``:
- Linear-time URL credential scrubbing (avoids catastrophic regex backtracking).
- 64 KiB scan cap so huge error/log payloads never stall the event loop.
- Scrubs ``Authorization`` headers (Bearer, Basic, Token, ApiKey, OAuth, SigV4),
  signed query parameters (``key``, ``token``, ``sig``, ``api_key``, ``ugate``),
  common API key prefixes (``sk-*``, ``AIza*``, ``eyJ*`` JWTs), and configured
  secret environment variables.
- Optional Pillow-based ``FramePrivacyGuard`` checking lit pixels outside target
  application window rectangles.
"""

from __future__ import annotations

import io
import os
import re
import time
from typing import Any, Sequence

MARK = "[redacted]"
MAX_SCAN_CHARS = 64 * 1024
_MIN_SECRET_LEN = 8
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD")

_AUTH_SCHEMES = (
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA"
    r"|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"
)

_TOKEN_CHUNK_RE = re.compile(r"\S+")

_EXTRA_SECRET_ENVS: set[str] = {
    "UGATE_TOKEN",
    "BAIDU_UGATE_TOKEN",
    "FREEFALL_MCP_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
}


def register_secret_env(name: str) -> None:
    """Register an environment variable name whose value must always be scrubbed."""
    if name and name.strip():
        _EXTRA_SECRET_ENVS.add(name.strip())


def _scrub_url_credentials(match: re.Match[str]) -> str:
    """Scrub ``user:password@`` inside a whitespace-free URL token in O(N) time."""
    token = match.group(0)
    start = token.find("://")
    if start < 0:
        return token
    at = token.rfind("@")
    if at <= start + 3:
        return token
    cred_part = token[start + 3 : at]
    if not cred_part or "/" in cred_part.split(":", 1)[0]:
        return token
    return token[:start] + "://" + MARK + token[at:]


_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <token> / Basic <token>
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}", re.I), r"\1 " + MARK),
    # Authorization: <known scheme> <token>
    (
        re.compile(
            r'(authorization"?\s*[:=]\s*"?' + _AUTH_SCHEMES + r"\s+)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Query parameters: ?key=... &access_token=... &sig=... &ugate_token=...
    (
        re.compile(
            r"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|ugate[_-]?token"
            r"|token|secret|sig|signature|x-amz-signature|x-amz-security-token"
            r"|x-amz-credential|x-goog-signature|x-goog-credential)=)[^&\s\"'<>]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Header / JSON key-value secrets: x-api-key: ..., "api_key": "...", "ugate_token": "..."
    (
        re.compile(
            r'((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|ugate[_-]?token|authorization)"?\s*[:=]\s*"?)'
            r"(?!Bearer\b|Basic\b|" + _AUTH_SCHEMES + r"\b)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Cloud signatures & shared keys
    (
        re.compile(
            r'(\b(?:signature|accountkey|sharedaccesskey|sharedaccesssignature)"?\s*=\s*"?)'
            r"[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Well-known token shapes (sk-*, xoxb-*, AIza*, JWT eyJ*.*.*)
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), MARK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{8,}"), MARK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MARK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), MARK),
)


def configured_secret_values() -> list[str]:
    """Return non-trivial secret values from known and suffix-matched env vars (longest first)."""
    names = set(_EXTRA_SECRET_ENVS)
    names.update(
        k for k in os.environ if k.upper().endswith(_SECRET_ENV_SUFFIXES)
    )
    vals = {os.environ.get(n, "") for n in names}
    return sorted((v for v in vals if len(v) >= _MIN_SECRET_LEN), key=len, reverse=True)


def redact_secrets(text: str, extra: Sequence[str] = ()) -> str:
    """Scrub credentials, signed URLs, JWTs, API keys, and configured env secrets from ``text``."""
    if not text:
        return text
    truncated = len(text) > MAX_SCAN_CHARS
    out = text[:MAX_SCAN_CHARS]

    literals = sorted(
        {v for v in (*configured_secret_values(), *extra) if isinstance(v, str) and len(v) >= _MIN_SECRET_LEN},
        key=len,
        reverse=True,
    )
    for secret in literals:
        if secret in out:
            out = out.replace(secret, MARK)

    if "://" in out and "@" in out:
        out = _TOKEN_CHUNK_RE.sub(_scrub_url_credentials, out)

    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)

    if truncated:
        out += f"... [truncated_after_{MAX_SCAN_CHARS}_chars]"
    return out


LIT_PIXEL_THRESHOLD = 24
DEFAULT_MAX_LIT_OUTSIDE = 0.02


def check_frame_privacy_outside_rects(
    image_bytes: bytes,
    rects: Sequence[Sequence[int]],
    *,
    pad: int = 6,
    limit: float = DEFAULT_MAX_LIT_OUTSIDE,
) -> dict[str, Any]:
    """Verify that a captured frame has <= ``limit`` lit pixels outside ``rects`` ([x, y, w, h]).

    Fails closed when ``rects`` is empty or ``image_bytes`` cannot be decoded.
    """
    valid_rects = [
        [int(r[0]), int(r[1]), int(r[2]), int(r[3])]
        for r in (rects or [])
        if isinstance(r, (list, tuple)) and len(r) == 4 and int(r[2]) > 0 and int(r[3]) > 0
    ]
    if not valid_rects:
        return {"ok": False, "lit_outside_ratio": 1.0, "limit": limit, "reason": "missing_target_rects"}

    try:
        from PIL import Image, ImageChops, ImageDraw

        with Image.open(io.BytesIO(image_bytes)) as im:
            gray = im.convert("L")
            w, h = gray.size
        keep_mask = Image.new("L", (w, h), 255)
        draw = ImageDraw.Draw(keep_mask)
        for rx, ry, rw, rh in valid_rects:
            draw.rectangle((rx - pad, ry - pad, rx + rw + pad, ry + rh + pad), fill=0)
        outside_px = keep_mask.histogram()[255]
        if outside_px <= 0:
            return {"ok": True, "lit_outside_ratio": 0.0, "limit": limit, "reason": "full_frame_covered"}
        lit_mask = gray.point(lambda v: 255 if v > LIT_PIXEL_THRESHOLD else 0)
        lit_outside_px = ImageChops.multiply(lit_mask, keep_mask).histogram()[255]
        ratio = lit_outside_px / float(max(1, outside_px))
        ok = ratio <= limit
        return {
            "ok": ok,
            "lit_outside_ratio": round(ratio, 4),
            "limit": limit,
            "reason": "ok" if ok else f"lit_outside_exceeded:{ratio:.2%}>{limit:.2%}",
        }
    except Exception as exc:
        return {"ok": False, "lit_outside_ratio": 1.0, "limit": limit, "reason": f"decode_error:{exc}"}


class FramePrivacyGuard:
    """Stateful per-session window isolation guard (port of Freefall ``privacy.FrameGuard``)."""

    def __init__(self, *, limit: float = 0.005, max_held_s: float = 2.0) -> None:
        self.by_size: dict[tuple[int, int], list[list[int]]] = {}
        self.limit = limit
        self.max_held_s = max_held_s
        self.passed = 0
        self.blocked = 0
        self.held = 0
        self.held_since: float | None = None
        self.tripped: str | None = None
        self.worst = 0.0

    def learn(self, size: tuple[int, int], rects: Sequence[Sequence[int]]) -> None:
        valid = [
            [int(r[0]), int(r[1]), int(r[2]), int(r[3])]
            for r in (rects or [])
            if isinstance(r, (list, tuple)) and len(r) == 4 and int(r[2]) > 0 and int(r[3]) > 0
        ]
        if valid and len(size) == 2 and int(size[0]) > 0 and int(size[1]) > 0:
            self.by_size[(int(size[0]), int(size[1]))] = valid
            self.held_since = None

    def inspect(self, image_bytes: bytes) -> bool:
        if self.tripped:
            self.blocked += 1
            return False
        try:
            from PIL import Image

            with Image.open(io.BytesIO(image_bytes)) as im:
                size = (int(im.size[0]), int(im.size[1]))
        except Exception as exc:
            self.blocked += 1
            self.tripped = f"invalid_frame:{exc}"
            return False

        rects = self.by_size.get(size)
        now = time.monotonic()
        if not rects:
            self.held += 1
            if self.held_since is None:
                self.held_since = now
            elif (now - self.held_since) > self.max_held_s:
                self.tripped = f"frames_held_unknown_size_{size[0]}x{size[1]}_over_{self.max_held_s:g}s"
            return False

        self.held_since = None
        res = check_frame_privacy_outside_rects(image_bytes, rects, limit=self.limit)
        ratio = float(res.get("lit_outside_ratio") or 0.0)
        self.worst = max(self.worst, ratio)
        if res.get("ok"):
            self.passed += 1
            return True
        self.blocked += 1
        self.tripped = f"{size[0]}x{size[1]}_lit_outside_{ratio:.2%}"
        return False
