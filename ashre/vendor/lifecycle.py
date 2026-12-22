"""Product lifecycle rules (PLAN §4.8), as pure functions over product rows.

States: ``active`` → ``deprecated`` (still purchasable until ``sunset_at``) → ``discontinued``
(terminal tombstone). ``deprecated`` may be reactivated. A deprecated product past its
``sunset_at`` is evaluated lazily as not purchasable; maintenance later converts it to
``discontinued``.

``replaced_by`` must name an existing, non-discontinued SKU other than the product itself and
must not create a cycle. Successor resolution follows ``replaced_by`` up to
``MAX_SUCCESSOR_HOPS`` hops to the first purchasable product.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..protocol.clock import parse_iso
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import ProductStatus

MAX_SUCCESSOR_HOPS = 5

Row = dict[str, Any]
Lookup = Callable[[str], Row | None]

ACTIVE = ProductStatus.ACTIVE.value
DEPRECATED = ProductStatus.DEPRECATED.value
DISCONTINUED = ProductStatus.DISCONTINUED.value


def is_past_sunset(row: Row, now: datetime) -> bool:
    """A deprecated product whose ``sunset_at`` is at or before ``now``."""
    return row["status"] == DEPRECATED and bool(row.get("sunset_at")) and parse_iso(row["sunset_at"]) <= now


def is_purchasable(row: Row, now: datetime) -> bool:
    """Lifecycle permits selling it now (stock and shipping are checked separately)."""
    if row["status"] == ACTIVE:
        return True
    if row["status"] == DEPRECATED:
        return not is_past_sunset(row, now)
    return False


def validate_replaced_by(sku: str, replaced_by: str, get: Lookup) -> None:
    """Raise unless ``replaced_by`` is a valid successor for ``sku``.

    ``invalid_request`` for a self-reference or an unknown SKU; ``conflict`` for lifecycle
    violations (a discontinued successor, or a replacement cycle), as the admin API reports them.
    """
    if replaced_by == sku:
        raise AshreError(ErrorCode.INVALID_REQUEST, f"{sku} cannot replace itself",
                         {"sku": sku, "replaced_by": replaced_by})
    target = get(replaced_by)
    if target is None:
        raise AshreError(ErrorCode.INVALID_REQUEST, f"replaced_by {replaced_by} does not exist",
                         {"sku": sku, "replaced_by": replaced_by})
    if target["status"] == DISCONTINUED:
        raise AshreError(ErrorCode.CONFLICT, f"replaced_by {replaced_by} is discontinued",
                         {"sku": sku, "replaced_by": replaced_by})
    seen: set[str] = set()
    cur: str | None = replaced_by
    while cur is not None and cur not in seen:
        if cur == sku:
            raise AshreError(ErrorCode.CONFLICT,
                             f"replacing {sku} with {replaced_by} would create a replacement cycle",
                             {"sku": sku, "replaced_by": replaced_by})
        seen.add(cur)
        row = get(cur)
        cur = row.get("replaced_by") if row else None


def resolve_successor(sku: str, get: Lookup, now: datetime, max_hops: int = MAX_SUCCESSOR_HOPS) -> str | None:
    """First purchasable product reached by following ``replaced_by`` from ``sku`` (≤ ``max_hops``)."""
    row = get(sku)
    cur = row.get("replaced_by") if row else None
    seen = {sku}
    hops = 0
    while cur and hops < max_hops and cur not in seen:
        hops += 1
        seen.add(cur)
        nxt = get(cur)
        if nxt is None:
            return None
        if is_purchasable(nxt, now):
            return cur
        cur = nxt.get("replaced_by")
    return None


def deprecation_notice(row: Row) -> str:
    """Human notice for a deprecated line, e.g. ``Deprecated; replaced by X; available until 2027-02-14``."""
    parts = ["Deprecated"]
    if row.get("replaced_by"):
        parts.append(f"replaced by {row['replaced_by']}")
    if row.get("sunset_at"):
        parts.append(f"available until {row['sunset_at'][:10]}")
    return "; ".join(parts)


def unavailable_reason(row: Row, now: datetime) -> str:
    """Why a non-purchasable product cannot be sold (for error messages)."""
    if row["status"] == DISCONTINUED:
        return f"{row['sku']} is discontinued"
    if is_past_sunset(row, now):
        return f"{row['sku']} passed its sunset date ({row['sunset_at']})"
    return f"{row['sku']} is not purchasable"
