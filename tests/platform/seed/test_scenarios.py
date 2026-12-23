"""Lifecycle refresh plans: validity rules, deterministic output, and simulated application."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from ashre.protocol.models import Product
from ashre.seed import RefreshPlan, load_catalog
from ashre.seed.scenarios import SCENARIO_NAMES, refresh_plan

VENDORS = ("voltline-components", "kestrel-outdoor")
EXPECTED = {
    # vendor: (additions, price_changes, deprecations, discontinuations) as inclusive ranges
    "voltline-components": ((35, 45), (55, 65), (25, 35), (8, 12)),
    "kestrel-outdoor": ((8, 12), (12, 18), (6, 10), (2, 4)),
}


def _rows(products) -> list[dict[str, Any]]:
    """Seed products as plain dicts with lifecycle fields, like a vendor store would hold them."""
    return [{**p.model_dump(mode="json"), "status": "active", "replaced_by": None} for p in products]


def assert_plan_valid(plan: RefreshPlan, rows: list[dict[str, Any]]) -> None:
    """Every rule a vendor relies on when it applies a plan."""
    by_sku = {r["sku"]: r for r in rows}
    added = [a.sku for a in plan.additions]
    assert len(added) == len(set(added)), "duplicate additions"
    assert not set(added) & set(by_sku), "additions collide with existing SKUs"
    known = set(by_sku) | set(added)

    priced = [c.sku for c in plan.price_changes]
    deprecated = [op.sku for op in plan.deprecations]
    discontinued = [op.sku for op in plan.discontinuations]
    for group in (priced, deprecated, discontinued):
        assert len(group) == len(set(group)), "SKU listed twice in one operation list"
        assert set(group) <= set(by_sku), "operation on an unknown SKU (or on an addition)"
    assert not set(priced) & set(deprecated)
    assert not set(priced) & set(discontinued)
    assert not set(deprecated) & set(discontinued)

    retired = set(deprecated) | set(discontinued)
    successors = {op.replaced_by for op in [*plan.deprecations, *plan.discontinuations] if op.replaced_by}
    assert successors <= known, "replaced_by names a SKU that will not exist"
    assert not successors & retired, "a successor is retired in the same plan"
    for target in successors - set(added):
        assert by_sku[target]["status"] == "active", f"successor {target} is not active"
    for op in plan.deprecations:
        assert op.replaced_by, f"deprecation of {op.sku} has no successor"
        assert op.replaced_by != op.sku
        assert by_sku[op.sku]["status"] == "active"
    for op in plan.discontinuations:
        assert op.replaced_by != op.sku
        assert by_sku[op.sku]["status"] in ("active", "deprecated")
    for change in plan.price_changes:
        assert Decimal(change.price) > 0
        assert Decimal(change.price) != Decimal(by_sku[change.sku]["price"]), "no-op price change"


def apply_plan(plan: RefreshPlan, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Apply a plan to an in-memory catalog the way a vendor would, enforcing lifecycle rules."""
    state = {r["sku"]: dict(r) for r in rows}
    for item in plan.additions:
        assert item.sku not in state
        state[item.sku] = {**item.model_dump(mode="json"), "status": "active", "replaced_by": None}
    for change in plan.price_changes:
        assert state[change.sku]["status"] != "discontinued"
        state[change.sku]["price"] = change.price
    for op in plan.deprecations:
        assert state[op.sku]["status"] == "active"
        assert state[op.replaced_by]["status"] != "discontinued"
        state[op.sku].update(status="deprecated", replaced_by=op.replaced_by)
    for op in plan.discontinuations:
        assert state[op.sku]["status"] in ("active", "deprecated")
        if op.replaced_by:
            assert state[op.replaced_by]["status"] != "discontinued"
        state[op.sku].update(status="discontinued", replaced_by=op.replaced_by or state[op.sku]["replaced_by"])
    return state


def resolve(state: dict[str, dict[str, Any]], sku: str, hops: int = 5) -> str | None:
    """Follow replaced_by to the first active product (PLAN §4.8: up to 5 hops)."""
    seen = set()
    current = sku
    for _ in range(hops + 1):
        if state[current]["status"] == "active":
            return current
        seen.add(current)
        nxt = state[current]["replaced_by"]
        if not nxt or nxt in seen:
            return None
        current = nxt
    return None


@pytest.fixture(scope="module", params=VENDORS)
def case(request):
    vendor_id = request.param
    catalog = load_catalog(vendor_id)
    rows = _rows(catalog.products)
    return vendor_id, catalog, rows, refresh_plan(vendor_id, catalog.products)


# --------------------------------------------------------------------------- shape


def test_plan_names_and_operation_counts(case):
    vendor_id, _, _, plan = case
    assert plan.vendor_id == vendor_id
    assert plan.name == SCENARIO_NAMES[vendor_id]
    counts = (len(plan.additions), len(plan.price_changes), len(plan.deprecations), len(plan.discontinuations))
    for n, (lo, hi) in zip(counts, EXPECTED[vendor_id]):
        assert lo <= n <= hi, counts


def test_plan_is_valid_against_the_seed_catalog(case):
    _, _, rows, plan = case
    assert_plan_valid(plan, rows)


def test_plan_is_deterministic_and_accepts_any_product_shape(case):
    vendor_id, catalog, rows, plan = case
    assert refresh_plan(vendor_id, catalog.products) == plan
    assert refresh_plan(vendor_id, rows) == plan
    published = [Product.model_validate({**r, "ships_to": r["ships_to"] or catalog.profile.ships_to,
                                         "created_at": "2027-01-15T10:00:00Z", "updated_at": "2027-01-15T10:00:00Z"})
                 for r in rows]
    assert refresh_plan(vendor_id, published) == plan


def test_price_changes_go_both_up_and_down(case):
    _, catalog, _, plan = case
    old = {p.sku: Decimal(p.price) for p in catalog.products}
    ups = sum(1 for c in plan.price_changes if Decimal(c.price) > old[c.sku])
    downs = sum(1 for c in plan.price_changes if Decimal(c.price) < old[c.sku])
    assert ups >= 3 and downs >= 3


def test_additions_fit_the_vendor_profile(case):
    _, catalog, _, plan = case
    for item in plan.additions:
        assert item.category in catalog.profile.categories
        assert item.currency == catalog.profile.currency
        assert item.sku[:4] == catalog.products[0].sku[:4]


def test_discontinuations_mostly_without_successor_for_voltline():
    catalog = load_catalog("voltline-components")
    plan = refresh_plan("voltline-components", catalog.products)
    with_successor = [op for op in plan.discontinuations if op.replaced_by]
    assert 1 <= len(with_successor) < len(plan.discontinuations) / 2


def test_unknown_vendor_raises_key_error():
    with pytest.raises(KeyError):
        refresh_plan("no-such-vendor", [])


# --------------------------------------------------------------------------- application


def test_applying_the_plan_leaves_every_successor_present_and_active(case):
    _, _, rows, plan = case
    state = apply_plan(plan, rows)
    for op in [*plan.deprecations, *plan.discontinuations]:
        if op.replaced_by:
            assert state[op.replaced_by]["status"] == "active"
    for sku, row in state.items():
        if row["status"] == "deprecated":
            assert resolve(state, sku) == row["replaced_by"]


def test_applying_the_plan_changes_prices_and_keeps_every_sku(case):
    _, _, rows, plan = case
    state = apply_plan(plan, rows)
    assert len(state) == len(rows) + len(plan.additions)
    for change in plan.price_changes:
        assert state[change.sku]["price"] == change.price


@pytest.mark.parametrize("vendor_id,bought,successor", [
    ("voltline-components", "VLT-PB-20000-PD45", "VLT-PB-20000-PD45-G2"),
    ("kestrel-outdoor", "KST-RJ-FJELL-M-BLK", "KST-RJ-FJELL27-M-BLK"),
])
def test_a_product_a_shopper_already_bought_is_deprecated_to_a_new_model(vendor_id, bought, successor):
    catalog = load_catalog(vendor_id)
    plan = refresh_plan(vendor_id, catalog.products)
    ops = {op.sku: op for op in plan.deprecations}
    assert ops[bought].replaced_by == successor
    assert ops[bought].reason
    assert successor in {a.sku for a in plan.additions}
    state = apply_plan(plan, _rows(catalog.products))
    assert resolve(state, bought) == successor


def test_replanning_on_the_refreshed_catalog_is_still_valid(case):
    vendor_id, _, rows, plan = case
    state = apply_plan(plan, rows)
    again = refresh_plan(vendor_id, list(state.values()))
    assert again.additions == []
    assert_plan_valid(again, list(state.values()))
    final = apply_plan(again, list(state.values()))
    for sku, row in final.items():
        if row["status"] == "deprecated":
            assert resolve(final, sku) is not None, f"{sku} lost its purchasable successor"


def test_plan_on_a_partial_catalog_only_references_what_exists(case):
    vendor_id, _, rows, _ = case
    subset = rows[::2]
    plan = refresh_plan(vendor_id, subset)
    assert_plan_valid(plan, subset)
    apply_plan(plan, subset)


def test_existing_successor_targets_are_never_retired():
    catalog = load_catalog("voltline-components")
    rows = _rows(catalog.products)
    # Pretend an earlier refresh made the 60 W cable point at VLT-PSU-PD-30W (a SKU the plan would retire).
    for r in rows:
        if r["sku"] == "VLT-CBL-C2C-60W-1M":
            r.update(status="deprecated", replaced_by="VLT-PSU-PD-30W")
    plan = refresh_plan("voltline-components", rows)
    retired = {op.sku for op in [*plan.deprecations, *plan.discontinuations]}
    assert "VLT-PSU-PD-30W" not in retired
    assert_plan_valid(plan, rows)
