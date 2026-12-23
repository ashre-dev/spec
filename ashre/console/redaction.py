"""The console's secrets rule (console-ux §12.1, ``ASHRE-SEC-004``).

No ``/api`` response or SSE frame may contain a full ``access_token``, ``order_token``, admin key or
``Authorization`` header value. Tokens appear only as hints (``at_…9fQx``); in SSE frames
``payment_reference`` values are masked too (``pi_…3f2a``). ``scrub`` applies all of that to any
JSON-like value; ``scrub_text`` is the last line of defence on serialized bodies.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

TOKEN_KEYS = frozenset({"access_token", "order_token", "token", "admin_key", "x-admin-key", "x_admin_key"})
"""Keys whose string values are bearer secrets: always replaced by a hint."""

HEADER_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
"""Header-like keys whose values are dropped entirely."""

REFERENCE_KEYS = frozenset({"payment_reference"})
"""Keys masked in SSE frames (order records keep the full reference)."""

_ACCESS_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-])at_[A-Za-z0-9_\-]{40,}")
"""A full access token (``at_`` + 43 urlsafe chars) standing on its own inside a string."""
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-.~+/=]{8,}")
_PAYMENT_REF_RE = re.compile(r"(?<![A-Za-z0-9_\-])pi_[0-9A-Za-z]{12,}")
"""A payment intent id inside free text (e.g. JSON in an MCP ``text`` content block)."""


def hint(value: str) -> str:
    """``at_…9fQx`` style hint for a secret (``…`` alone for short values)."""
    if not isinstance(value, str) or not value:
        return value
    if "…" in value and len(value) <= 16:
        return value  # already a hint
    return f"{value[:3]}…{value[-4:]}" if len(value) > 10 else "…"


def mask_reference(value: str) -> str:
    """``pi_5f0c…3f2a`` → ``pi_…3f2a``."""
    if not isinstance(value, str) or not value or "…" in value:
        return value
    prefix = value.split("_", 1)[0] + "_" if "_" in value[:6] else ""
    return f"{prefix}…{value[-4:]}" if len(value) > 8 else "…"


def scrub(obj: Any, *, mask_references: bool = False, secrets: Iterable[str] = ()) -> Any:
    """A copy of ``obj`` that obeys the secrets rule.

    * ``access_token`` / ``order_token`` (and other token keys) → hint;
    * ``Authorization``/cookie header values → ``"[redacted]"``;
    * ``payment_reference`` → ``pi_…3f2a`` when ``mask_references``;
    * any string containing a full ``at_…`` token, a ``Bearer`` credential or one of ``secrets``
      (e.g. admin keys) has it masked.
    """
    secret_list = [s for s in secrets if s and len(s) >= 6]
    return _scrub(obj, mask_references, secret_list)


def _scrub(obj: Any, mask_references: bool, secrets: list[str]) -> Any:
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            key = k.lower() if isinstance(k, str) else k
            if key in TOKEN_KEYS and isinstance(v, str):
                out[k] = hint(v)
            elif key in HEADER_KEYS and v is not None:
                out[k] = "[redacted]"
            elif mask_references and key in REFERENCE_KEYS and isinstance(v, str):
                out[k] = mask_reference(v)
            else:
                out[k] = _scrub(v, mask_references, secrets)
        return out
    if isinstance(obj, (list, tuple)):
        return [_scrub(v, mask_references, secrets) for v in obj]
    if isinstance(obj, str):
        out = scrub_text(obj, secrets)
        if mask_references and "pi_" in out:
            out = _PAYMENT_REF_RE.sub(lambda m: mask_reference(m.group(0)), out)
        return out
    return obj


def scrub_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask full access tokens, ``Bearer`` credentials and the given secret strings inside ``text``."""
    if not text:
        return text
    out = _ACCESS_TOKEN_RE.sub(lambda m: hint(m.group(0)), text)
    out = _BEARER_RE.sub("Bearer [redacted]", out)
    for s in secrets:
        if s and len(s) >= 6 and s in out:
            out = out.replace(s, "[redacted]")
    return out


def payer_hint(payer_id: str) -> str:
    """``buyer-console`` → ``buy…sole`` (the payer id is not secret, but the GUI only needs a hint)."""
    return hint(payer_id) if len(payer_id) > 10 else payer_id
