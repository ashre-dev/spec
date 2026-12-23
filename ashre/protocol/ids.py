"""Identifier and token generation."""

from __future__ import annotations

import secrets

PREFIXES = {
    "quote": "qt",
    "reservation": "rsv",
    "order": "ord",
    "receipt": "rcpt",
    "payment_intent": "pi",
    "session": "ses",
    "event": "evt",
}


def new_id(prefix: str) -> str:
    """``<prefix>_<24 hex chars>`` — e.g. ``new_id("qt")``."""
    return f"{prefix}_{secrets.token_hex(12)}"


def new_token(prefix: str = "at") -> str:
    """Unguessable bearer token, e.g. ``at_<43 urlsafe chars>``."""
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def new_nonce() -> str:
    """Random nonce for challenges (32 urlsafe chars)."""
    return secrets.token_urlsafe(24)
