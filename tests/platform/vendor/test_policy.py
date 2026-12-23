"""Commercial policy units: volume tiers and shipping rules."""

from __future__ import annotations

from decimal import Decimal

from ashre.seed.models import ShippingPolicy, VolumeTier
from ashre.vendor import policy

TIERS = [VolumeTier(min_quantity=10, percent=5), VolumeTier(min_quantity=100, percent=12),
         VolumeTier(min_quantity=50, percent=8)]


def test_best_matching_tier_wins_regardless_of_order():
    assert [policy.tier_percent(q, TIERS) for q in (1, 9, 10, 49, 50, 99, 100, 5000)] == [0, 0, 5, 5, 8, 8, 12, 12]
    assert policy.tier_percent(500, []) == 0


def test_line_discount_rounds_half_up_to_cents():
    assert policy.line_discount(Decimal("163.90"), 11, TIERS) == Decimal("8.20")  # 8.195
    assert policy.line_discount(Decimal("0.10"), 10, TIERS) == Decimal("0.01")  # 0.005
    assert policy.line_discount(Decimal("10.00"), 100, TIERS) == Decimal("1.20")
    assert policy.line_discount(Decimal("99.00"), 9, TIERS) == Decimal("0.00")


def test_shipping_flat_override_and_free_threshold():
    rule = ShippingPolicy(flat="6.90", free_over="150.00", per_country={"NO": "19.90"})
    assert policy.shipping_cost(rule, "FI", Decimal("10.00")) == Decimal("6.90")
    assert policy.shipping_cost(rule, "no", Decimal("10.00")) == Decimal("19.90")
    assert policy.shipping_cost(rule, "NO", Decimal("150.00")) == Decimal("0.00")
    assert policy.shipping_cost(rule, "FI", Decimal("149.99")) == Decimal("6.90")
    assert policy.shipping_cost(ShippingPolicy(flat="4.00"), "FI", Decimal("10000")) == Decimal("4.00")
