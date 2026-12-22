"""Canonical JSON and digests.

Canonical form: ``json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)``
encoded as UTF-8. Signatures and catalog digests are computed over this form, so two parties
that hold the same JSON object always derive the same bytes regardless of key order.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel


def _default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"Object of type {type(value).__name__} is not canonical-JSON serializable")


def canonical_json(obj: Any) -> bytes:
    """Return the canonical UTF-8 JSON encoding of ``obj``."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    """Hex SHA-256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def digest(obj: Any) -> str:
    """``"sha256:" + hex`` digest of the canonical JSON of ``obj``."""
    return "sha256:" + sha256_hex(canonical_json(obj))


def catalog_digest(versions: list[tuple[str, int]] | dict[str, int]) -> str:
    """Digest of a catalog's ``(sku, version)`` pairs.

    The pairs are sorted by SKU, so any holder of the same set of products at the same versions
    (a vendor, a registry snapshot, a buyer's mirror) computes the same value.
    """
    items = versions.items() if isinstance(versions, dict) else versions
    pairs = sorted([[sku, int(ver)] for sku, ver in items])
    return digest(pairs)
