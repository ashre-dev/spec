"""Commercial policy: volume discounts and shipping (pure functions, ``Decimal`` money)."""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable

from ..protocol import money
from ..seed.models import ShippingPolicy, VolumeTier


def tier_percent(quantity: int, tiers: Iterable[VolumeTier]) -> int:
    """Best (highest) percent among tiers whose ``min_quantity`` the quantity reaches; 0 if none."""
    return max((t.percent for t in tiers if quantity >= t.min_quantity), default=0)


def line_discount(line_total: Decimal, quantity: int, tiers: Iterable[VolumeTier]) -> Decimal:
    """Discount for one quote line: best tier percent × line total, rounded half-up to cents."""
    pct = tier_percent(quantity, tiers)
    if not pct:
        return money.ZERO
    return money.quantize(line_total * Decimal(pct) / Decimal(100))


def shipping_cost(policy: ShippingPolicy, country: str, net_subtotal: Decimal) -> Decimal:
    """Shipping for an order to ``country``.

    Free when ``free_over`` is set and the subtotal after discounts reaches it; otherwise the
    per-country override, else the flat rate.
    """
    if policy.free_over is not None and net_subtotal >= Decimal(policy.free_over):
        return money.ZERO
    overrides = {k.upper(): v for k, v in policy.per_country.items()}
    return Decimal(overrides.get(country.upper(), policy.flat))
