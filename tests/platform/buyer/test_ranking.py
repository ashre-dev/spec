"""Ranking: determinism, budget filter, verified preference, explainable breakdown."""

import random

from ashre.buyer.intent import parse_intent
from ashre.buyer.ranking import Candidate, attribute_match, filter_reason, keyword_overlap, rank_candidates
from ashre.protocol.models import ProductSummary


def hit(vendor_id, sku, name, price, *, verified=True, score=1.0, available=10, tags=(), attributes=None,
        category="jackets", currency="EUR", status="active", quantity=1):
    product = ProductSummary(sku=sku, name=name, category=category, price=price, currency=currency, status=status,
                             in_stock=available > 0, available=available, tags=list(tags), attributes=attributes or {},
                             score=score)
    return Candidate(vendor_id=vendor_id, vendor_name=vendor_id.title(), verified=verified, product=product,
                     quantity=quantity)


JACKETS = [
    hit("kestrel-outdoor", "KST-JKT-001", "Storm Shell Waterproof Jacket", "189.00", score=9.0,
        tags=["waterproof"], attributes={"waterproof": True}),
    hit("kestrel-outdoor", "KST-JKT-002", "Fjell Insulated Jacket", "149.00", score=4.0),
    hit("kestrel-outdoor", "KST-JKT-003", "Summit Pro Waterproof Jacket", "249.00", score=9.0,
        attributes={"waterproof": True}),
    hit("nordic-gear", "NG-RAIN-7", "Rain Jacket Waterproof", "159.00", score=0.8, attributes={"waterproof": True}),
    hit("nordic-gear", "NG-PONCHO", "Waterproof Poncho", "39.00", score=0.5, category="rainwear"),
]


def test_over_budget_offers_are_filtered_out():
    intent = parse_intent("waterproof jacket under €200")
    ranked = rank_candidates(intent, JACKETS)
    assert "KST-JKT-003" not in [r.sku for r in ranked]
    assert filter_reason(intent, JACKETS[2]) == "over budget (249.00 > 200.00 EUR)"
    assert all(r.candidate.unit_price <= 200 for r in ranked)


def test_min_price_and_discontinued_are_filtered():
    intent = parse_intent("jacket between 100 and 300 eur")
    assert filter_reason(intent, JACKETS[4]).startswith("under minimum price")
    gone = hit("kestrel-outdoor", "KST-OLD", "Old Jacket", "120.00", status="discontinued")
    assert filter_reason(intent, gone) == "discontinued"


def test_ranking_is_deterministic_regardless_of_input_order():
    intent = parse_intent("waterproof jacket under €200")
    expected = [(r.vendor_id, r.sku) for r in rank_candidates(intent, JACKETS)]
    for seed in range(10):
        shuffled = JACKETS[:]
        random.Random(seed).shuffle(shuffled)
        assert [(r.vendor_id, r.sku) for r in rank_candidates(intent, shuffled)] == expected


def test_relevant_waterproof_jacket_ranks_first_with_explainable_breakdown():
    intent = parse_intent("waterproof jacket under €200")
    top = rank_candidates(intent, JACKETS)[0]
    assert top.rank == 1 and top.sku in ("KST-JKT-001", "NG-RAIN-7")
    b = top.breakdown
    assert b.keyword_overlap == 1.0 and b.attribute_match == 1.0 and b.category_match
    assert b.total == top.score
    assert any("within the 200.00 budget" in r for r in b.reasons)
    assert "registry-verified vendor" in b.reasons


def test_verified_vendor_is_preferred_over_identical_unverified_offer():
    intent = parse_intent("headlamp")
    a = hit("alpha-shop", "HL-1", "Headlamp", "30.00", verified=False, category="headlamps")
    b = hit("beta-shop", "HL-1", "Headlamp", "30.00", verified=True, category="headlamps")
    ranked = rank_candidates(intent, [a, b])
    assert [r.vendor_id for r in ranked] == ["beta-shop", "alpha-shop"]
    assert ranked[0].breakdown.verified == 1.0 and ranked[1].breakdown.verified == 0.0


def test_exact_ties_break_by_price_then_vendor_then_sku():
    intent = parse_intent("widget")
    same = dict(category="tools", score=None)
    c1 = hit("b-vendor", "W-2", "Widget", "10.00", **same)
    c2 = hit("a-vendor", "W-9", "Widget", "10.00", **same)
    c3 = hit("a-vendor", "W-1", "Widget", "10.00", **same)
    ranked = rank_candidates(intent, [c1, c2, c3])
    assert [(r.vendor_id, r.sku) for r in ranked] == [("a-vendor", "W-1"), ("a-vendor", "W-9"), ("b-vendor", "W-2")]
    assert len({r.score for r in ranked}) == 1


def test_stock_shortfall_for_requested_quantity_lowers_the_score():
    intent = parse_intent("100 x 10k ohm resistors")
    plenty = hit("voltline", "RES-A", "Resistor 10k Ohm", "0.05", category="resistors", available=5000,
                 attributes={"resistance_ohm": 10000}, quantity=100)
    short = hit("other", "RES-B", "Resistor 10k Ohm", "0.05", category="resistors", available=40,
                attributes={"resistance_ohm": 10000}, quantity=100)
    ranked = rank_candidates(intent, [short, plenty])
    assert ranked[0].sku == "RES-A"
    assert ranked[1].breakdown.stock == 0.3 and "only 40 in stock for 100 requested" in ranked[1].breakdown.reasons
    assert ranked[0].candidate.line_total == "5.00"


def test_attribute_matching_exact_at_least_and_text_fallback():
    intent = parse_intent("power bank 20000mAh")
    exact = {"name": "Power Bank", "attributes": {"capacity_mah": 20000}}
    bigger = {"name": "Power Bank", "attributes": {"capacity_mah": 26800}}
    smaller = {"name": "Power Bank", "attributes": {"capacity_mah": 10000}}
    assert attribute_match(intent, exact) == 1.0
    assert attribute_match(intent, bigger) == 0.6
    assert attribute_match(intent, smaller) == 0.0
    flag = parse_intent("waterproof jacket")
    assert attribute_match(flag, {"name": "Shell", "tags": ["waterproof"]}) == 1.0
    sized = parse_intent("jacket size M")
    assert attribute_match(sized, {"name": "Shell", "attributes": {"sizes": "S, M, L"}}) == 1.0


def test_keyword_overlap_is_plural_insensitive():
    intent = parse_intent("hiking boots")
    assert keyword_overlap(intent, {"name": "Trail Hiking Boot"}) == 1.0
    assert keyword_overlap(intent, {"name": "Rain Jacket"}) == 0.0


def test_limit_per_vendor_and_dedupe():
    intent = parse_intent("jacket")
    dup = JACKETS + [JACKETS[0]]
    ranked = rank_candidates(intent, dup, limit=10)
    assert len(ranked) == len(JACKETS)
    capped = rank_candidates(intent, JACKETS, limit=10, per_vendor=1)
    assert sorted(r.vendor_id for r in capped) == ["kestrel-outdoor", "nordic-gear"]
    assert [r.rank for r in rank_candidates(intent, JACKETS, limit=2)] == [1, 2]


def test_other_currency_without_a_budget_is_ranked_but_marked_not_comparable():
    intent = parse_intent("jacket")
    usd = hit("us-shop", "US-1", "Jacket", "150.00", currency="USD")
    ranked = rank_candidates(intent, [usd])
    assert ranked and ranked[0].breakdown.price_fit == 0.5
    assert any("not comparable" in r for r in ranked[0].breakdown.reasons)


def test_with_a_budget_other_currencies_are_filtered_out():
    """R1-24: no currency conversion in v0.2, so a USD price can never satisfy a EUR budget."""
    from ashre.buyer.ranking import filter_reason

    usd = hit("us-shop", "US-1", "Jacket", "5000.00", currency="USD")
    eur = hit("kestrel-outdoor", "KST-1", "Jacket", "90.00")
    for text in ("jacket under 100 eur", "jacket over 50 eur"):
        intent = parse_intent(text)
        assert [r.sku for r in rank_candidates(intent, [usd, eur])] == ["KST-1"]
        assert filter_reason(intent, usd) == "priced in USD; the budget is in EUR"


def test_without_budget_cheapest_gets_full_price_fit():
    intent = parse_intent("jacket")
    ranked = rank_candidates(intent, JACKETS, limit=10)
    by_sku = {r.sku: r.breakdown for r in ranked}
    assert by_sku["NG-PONCHO"].price_fit == 1.0
    assert by_sku["KST-JKT-003"].price_fit < by_sku["KST-JKT-002"].price_fit
