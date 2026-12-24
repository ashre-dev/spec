"""Seed datasets: Kestrel Outdoor Co. (static JSON) and Voltline Components (generator)."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from decimal import Decimal

import pytest

from ashre.protocol import money
from ashre.protocol.canonical import digest
from ashre.protocol.models import SKU_RE
from ashre.seed import DATA_DIR, SeedCatalog, available_vendors, load_catalog
from ashre.seed.voltline_components import build_catalog

# Snapshot of the Voltline generator output. If you change the generator on purpose, update both
# constants (and say so in the commit message): mirrors and e2e fixtures depend on this catalog.
VOLTLINE_SKU_COUNT = 606
VOLTLINE_DIGEST = "sha256:5d0d4ccc6551bd18c1804dc46ddb082351b82aac7f35846719d429cfe4bb94ef"

VENDORS = ("kestrel-outdoor", "voltline-components")


@pytest.fixture(scope="module")
def kestrel() -> SeedCatalog:
    return load_catalog("kestrel-outdoor")


@pytest.fixture(scope="module")
def voltline() -> SeedCatalog:
    return load_catalog("voltline-components")


def _catalog(vendor_id: str) -> SeedCatalog:
    return load_catalog(vendor_id)


# --------------------------------------------------------------------------- shared invariants


def test_available_vendors_lists_both_reference_vendors():
    assert set(VENDORS) <= set(available_vendors())


def test_load_catalog_returns_an_independent_copy_each_time():
    first = load_catalog("kestrel-outdoor")
    first.products.clear()
    first.profile.categories.append("mutated")
    second = load_catalog("kestrel-outdoor")
    assert len(second.products) > 100
    assert "mutated" not in second.profile.categories


def test_load_catalog_unknown_vendor_raises_key_error():
    with pytest.raises(KeyError):
        load_catalog("no-such-vendor")


@pytest.mark.parametrize("vendor_id,methods", [("kestrel-outdoor", ["card", "upi", "bank_transfer"]),
                                               ("voltline-components", ["card", "bank_transfer"])])
def test_profiles_declare_payment_methods_and_typed_policy_overrides(vendor_id, methods):
    profile = _catalog(vendor_id).profile
    assert profile.payment_methods == methods
    assert profile.policies.returns
    assert set(profile.policies.as_dict()) == {"returns"}, "seeds keep protocol default TTLs"
    for country in profile.shipping.per_country:
        assert country in profile.ships_to


def test_kestrel_json_validates_as_seed_catalog_without_the_loader():
    raw = json.loads((DATA_DIR / "kestrel-outdoor.json").read_text(encoding="utf-8"))
    catalog = SeedCatalog.model_validate(raw)
    assert catalog.profile.vendor_id == "kestrel-outdoor"


@pytest.mark.parametrize("vendor_id", VENDORS)
def test_skus_are_unique_well_formed_and_vendor_prefixed(vendor_id):
    catalog = _catalog(vendor_id)
    skus = [p.sku for p in catalog.products]
    assert len(skus) == len(set(skus))
    prefix = {"kestrel-outdoor": "KST-", "voltline-components": "VLT-"}[vendor_id]
    for sku in skus:
        assert SKU_RE.fullmatch(sku), sku
        assert sku.startswith(prefix), sku


@pytest.mark.parametrize("vendor_id", VENDORS)
def test_prices_are_positive_two_decimal_eur(vendor_id):
    catalog = _catalog(vendor_id)
    assert catalog.profile.currency == "EUR"
    for p in catalog.products:
        assert p.currency == "EUR"
        assert re.fullmatch(r"\d+\.\d{2}", p.price), p.price
        assert money.parse_amount(p.price) > 0, p.sku


@pytest.mark.parametrize("vendor_id", VENDORS)
def test_every_product_category_is_declared_in_the_profile_and_used(vendor_id):
    catalog = _catalog(vendor_id)
    used = {p.category for p in catalog.products}
    declared = set(catalog.profile.categories)
    assert used <= declared
    assert declared <= used, f"declared but empty categories: {declared - used}"


@pytest.mark.parametrize("vendor_id", VENDORS)
def test_products_have_names_descriptions_lowercase_tags_and_families(vendor_id):
    catalog = _catalog(vendor_id)
    for p in catalog.products:
        assert p.name and p.description, p.sku
        assert p.tags and all(t == t.lower() for t in p.tags), p.sku
        assert p.family, p.sku
        assert p.attributes, p.sku
        if p.ships_to is not None:
            assert set(p.ships_to) <= set(catalog.profile.ships_to), p.sku


@pytest.mark.parametrize("vendor_id", VENDORS)
def test_mostly_own_brand_plus_three_or_four_partner_brands(vendor_id):
    catalog = _catalog(vendor_id)
    own = {"kestrel-outdoor": "Kestrel", "voltline-components": "Voltline"}[vendor_id]
    brands = Counter(p.brand for p in catalog.products)
    assert brands[own] > len(catalog.products) / 2
    assert 3 <= len(set(brands) - {own}) <= 4


# --------------------------------------------------------------------------- Kestrel


def test_kestrel_profile_matches_the_brief(kestrel):
    prof = kestrel.profile
    assert prof.vendor_id == "kestrel-outdoor"
    assert prof.name == "Kestrel Outdoor Co."
    assert prof.account_id == "acct_kestrel"
    assert prof.access_price == "0.05"
    assert prof.ships_to == ["FI", "SE", "NO", "DK", "EE", "LV", "LT", "DE", "NL", "PL"]
    assert (prof.shipping.flat, prof.shipping.free_over, prof.shipping.per_country) == ("6.90", "150.00",
                                                                                         {"NO": "14.90"})
    assert prof.contact_email == "ops@kestrel-outdoor.example"
    assert prof.homepage == "https://kestrel-outdoor.example"
    assert prof.categories == ["rain-jackets", "insulated-jackets", "fleece", "base-layers", "trousers",
                               "hiking-boots", "trail-shoes", "backpacks", "tents", "sleeping-bags",
                               "sleeping-mats", "cookware", "headlamps", "power-banks", "multitools",
                               "accessories"]


def test_kestrel_size_and_variant_structure(kestrel):
    assert 110 <= len(kestrel.products) <= 140
    families: dict[str, list] = defaultdict(list)
    for p in kestrel.products:
        families[p.family].append(p)
    assert 35 <= len(families) <= 45
    multi = [f for f, items in families.items() if len(items) >= 2]
    assert len(multi) >= 25, "most families should have size/colour variants"
    for fam, items in families.items():
        assert len({p.category for p in items}) == 1, fam
        assert all(p.sku.startswith(fam) for p in items), fam
        assert len({p.name.split(" (")[0] for p in items}) == 1, fam


def test_kestrel_stock_levels_and_out_of_stock_share(kestrel):
    stocks = [p.stock for p in kestrel.products]
    assert all(0 <= s <= 150 for s in stocks)
    zero_share = sum(1 for s in stocks if s == 0) / len(stocks)
    assert 0.05 <= zero_share <= 0.11


def test_kestrel_rain_jackets_cover_the_s1_budget_split(kestrel):
    waterproof = [p for p in kestrel.products
                  if p.category == "rain-jackets" and int(p.attributes.get("waterproof_mm", 0)) >= 10000
                  and "waterproof" in p.tags]
    under = {p.family for p in waterproof if Decimal(p.price) < 200}
    over = {p.family for p in waterproof if Decimal(p.price) > 200}
    assert len(under) >= 3
    assert len(over) >= 2
    assert any(p.stock > 0 and p.sku == "KST-RJ-FJELL-M-BLK" for p in waterproof)


def test_kestrel_carries_power_bank_headlamps_and_multitools(kestrel):
    banks = [p for p in kestrel.products if p.category == "power-banks" and p.attributes.get("capacity_mah") == 20000
             and p.attributes.get("usb_c") is True]
    assert banks
    assert len({p.family for p in kestrel.products if p.category == "headlamps"}) >= 2
    assert len({p.family for p in kestrel.products if p.category == "multitools"}) >= 2


def test_kestrel_structured_attributes_are_typed(kestrel):
    numeric = ("weight_g", "waterproof_mm", "fill_power", "capacity_l", "temp_rating_c", "lumens", "capacity_mah")
    seen = set()
    for p in kestrel.products:
        for key in numeric:
            if key in p.attributes:
                seen.add(key)
                assert isinstance(p.attributes[key], (int, float)) and not isinstance(p.attributes[key], bool)
    assert seen == set(numeric)


# --------------------------------------------------------------------------- Voltline


def test_voltline_profile_matches_the_brief(voltline):
    prof = voltline.profile
    assert prof.vendor_id == "voltline-components"
    assert prof.account_id == "acct_voltline"
    assert prof.access_price == "0.02"
    assert prof.ships_to == ["DE", "AT", "CH", "NL", "BE", "FR", "PL", "CZ", "DK", "SE", "FI", "NO", "GB", "IT", "ES"]
    assert (prof.shipping.flat, prof.shipping.free_over) == ("4.90", "50.00")
    assert [(t.min_quantity, t.percent) for t in prof.volume_discounts] == [(10, 5), (100, 12)]


def test_voltline_size_and_stock(voltline):
    assert 560 <= len(voltline.products) <= 680
    assert all(p.stock >= 0 for p in voltline.products)
    assert sum(p.stock for p in voltline.products) / len(voltline.products) > 100


def test_voltline_generator_is_deterministic():
    first = [p.model_dump(mode="json") for p in build_catalog().products]
    second = [p.model_dump(mode="json") for p in build_catalog().products]
    assert first == second


def test_voltline_generator_snapshot_count_and_digest():
    products = build_catalog().products
    assert len(products) == VOLTLINE_SKU_COUNT
    # ``url`` (v0.3, product links for the catalog profile) is unset in the seed data and not part of the snapshot.
    assert digest([p.model_dump(mode="json", exclude={"url"}) for p in products]) == VOLTLINE_DIGEST


def test_voltline_covers_full_e12_resistor_range_at_two_power_ratings(voltline):
    resistors = [p for p in voltline.products if p.category == "resistors" and "resistance_ohm" in p.attributes]
    for watts in (0.25, 0.5):
        values = {p.attributes["resistance_ohm"] for p in resistors
                  if p.attributes["power_w"] == watts and p.attributes["pack_size"] == 10}
        assert min(values) == 10 and max(values) == 1_000_000
        assert len(values) == 61


def test_voltline_10k_ohm_resistor_is_findable_with_plain_ascii(voltline):
    tokens = {"10k", "ohm", "resistor"}

    def words(p):
        return set(re.findall(r"[a-z0-9.]+", p.name.lower())) | set(p.tags)

    hits = [p for p in voltline.products if tokens <= words(p)]
    assert hits and all(p.attributes.get("resistance_ohm") == 10000 for p in hits)
    assert {"VLT-RES-025W-10K-P10", "VLT-RES-025W-10K-P100"} <= {p.sku for p in hits}


def test_voltline_unicode_units_always_have_an_ascii_spelling(voltline):
    for p in voltline.products:
        if "Ω" in p.name:
            assert "ohm" in p.name, p.name
        if "µF" in p.name:
            assert "uF" in p.name, p.name
        assert all(t.isascii() for t in p.tags), p.sku


def test_voltline_capacitors_and_leds_have_structured_attributes(voltline):
    caps = [p for p in voltline.products if p.category == "capacitors"]
    assert all("capacitance_uf" in p.attributes and "voltage_v" in p.attributes for p in caps)
    leds = [p for p in voltline.products if p.category == "leds" and "diameter_mm" in p.attributes]
    assert {p.attributes["diameter_mm"] for p in leds} == {3, 5, 10}


# --------------------------------------------------------------------------- cross-vendor overlap


def _usb_c_20000(catalog):
    return [p for p in catalog.products if p.category == "power-banks" and p.attributes.get("capacity_mah") == 20000
            and p.attributes.get("usb_c") is True and p.attributes.get("usb_pd") is True and "usb-c" in p.tags]


def test_both_vendors_sell_comparable_20000mah_usb_c_pd_power_banks_at_different_prices(kestrel, voltline):
    k, v = _usb_c_20000(kestrel), _usb_c_20000(voltline)
    assert k and v
    assert {p.price for p in k}.isdisjoint({p.price for p in v})
    assert any(p.attributes["output_w"] == 45 for p in k) and any(p.attributes["output_w"] == 45 for p in v)


@pytest.mark.parametrize("category,attribute", [("headlamps", "lumens"), ("multitools", "tools_count")])
def test_both_vendors_sell_comparable_headlamps_and_multitools_at_different_prices(kestrel, voltline, category,
                                                                                   attribute):
    k = [p for p in kestrel.products if p.category == category]
    v = [p for p in voltline.products if p.category == category]
    assert len({p.family for p in k}) >= 2 and len(v) >= 2
    assert all(attribute in p.attributes for p in k + v)
    assert {p.price for p in k}.isdisjoint({p.price for p in v})
    for shared in ("headlamp", "multitool"):
        if shared in category:
            assert all(shared in p.tags for p in k + v)
