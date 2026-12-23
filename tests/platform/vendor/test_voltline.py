"""Voltline Components (M7): boot from the generator, commercial policy, and search quality at ~600 SKUs."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest

from ashre.protocol.models import SearchParams
from ashre.vendor import VendorConfig
from ashre.vendor.search import index_terms, query_terms


def search(h, query: str, **kw):
    return h.catalog.search(SearchParams(query=query, **kw))


def top(h, query: str, n: int = 4, **kw) -> list:
    return search(h, query, page_size=n, **kw).results


# ----------------------------------------------------------------- boot and policy


def test_voltline_config_comes_from_its_generator_with_tiers_shipping_and_methods():
    cfg = VendorConfig.from_seed("voltline-components", "http://voltline.test", admin_key="admin-key-123")
    assert cfg.vendor_id == "voltline-components" and cfg.currency == "EUR"
    assert len(cfg.seed_products) >= 550
    assert [(t.min_quantity, t.percent) for t in cfg.volume_discounts] == [(10, 5), (100, 12)]
    assert (cfg.shipping.flat, cfg.shipping.free_over) == ("4.90", "50.00")
    assert cfg.payment.methods == ["card", "bank_transfer"] and cfg.access_price == "0.02"


async def test_voltline_boots_with_more_than_550_skus_and_a_consistent_manifest(voltline):
    stats = voltline.catalog.stats()
    assert stats.product_count >= 550 and stats.active_count == stats.product_count
    assert stats.version == stats.product_count  # one product.added event per seeded SKU
    manifest = voltline.service.manifest()
    assert manifest.catalog.digest == voltline.catalog.digest() and manifest.catalog.product_count == stats.product_count
    info = voltline.service.catalog_info()
    assert sum(c.count for c in info.categories) == stats.active_count
    assert {c.name for c in info.categories} <= set(voltline.config.categories)


async def test_hundred_resistors_get_the_twelve_percent_volume_tier_and_free_shipping(voltline):
    sku = "VLT-RES-025W-10K-P10"
    unit = Decimal(voltline.catalog.get_product(sku).price)
    q100 = voltline.quote({sku: 100}, ships_to="DE")
    line = q100["lines"][0]
    assert line["line_total"] == f"{unit * 100:.2f}"
    assert Decimal(line["line_discount"]) == (unit * 100 * Decimal("0.12")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    assert q100["discount"] == line["line_discount"]
    net = Decimal(q100["subtotal"]) - Decimal(q100["discount"])
    assert q100["shipping"] == ("0.00" if net >= 50 else "4.90")
    q10 = voltline.quote({sku: 10}, ships_to="DE")
    assert Decimal(q10["discount"]) == (unit * 10 * Decimal("0.05")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    q9 = voltline.quote({sku: 9}, ships_to="DE")
    assert q9["discount"] == "0.00" and q9["shipping"] == "4.90"


# ----------------------------------------------------------------- tokenizer units


@pytest.mark.parametrize("query, terms", [
    ("10k ohm resistor", ["10k", "ohm", "resistor"]),
    ("100 uF 25 V capacitor", ["100uf", "25v", "capacitor"]),
    ("100uF capacitor 25V", ["100uf", "capacitor", "25v"]),
    ("usb c cable 2 m", ["usbc", "cable", "2m"]),
    ("USB-C cable 2m", ["usbc", "cable", "2m"]),
    ("headlamp 400 lumens", ["headlamp", "400lm"]),
    ("4.7k resistor", ["4.7k", "resistor"]),
    ("20000 mAh power bank", ["20000mah", "power", "bank"]),
    ("1N4148 diode", ["1n4148", "diode"]),
])
def test_query_terms_join_units_and_compounds(query, terms):
    assert query_terms(query) == terms


def test_index_terms_cover_unit_spellings_symbols_and_decimals():
    terms = set(index_terms("Resistor 4.7kΩ (4.7k ohm) 0.25W, 20000 mAh, 100µF, 400 lm, 2.54 mm"))
    assert {"4.7kohm", "4.7k", "0.25w", "20000mah", "20000", "mah", "100uf", "400lm", "2.54mm"} <= terms


# ----------------------------------------------------------------- search quality on realistic queries


async def test_search_10k_ohm_resistor_ranks_10k_resistors_first(voltline):
    results = top(voltline, "10k ohm resistor")
    assert all(r.category == "resistors" and r.attributes["resistance_ohm"] == 10000 for r in results)


async def test_search_capacitor_by_value_and_voltage_with_or_without_spaces(voltline):
    for query in ("100uF capacitor 25V", "100 uf 25 v capacitor", "capacitor 100uf 25v"):
        assert top(voltline, query, 1)[0].sku == "VLT-CAP-EL-100U-25V-P5", query
    # the runner-ups share the capacitance (other voltages) rather than unrelated 1 µF / 100 V parts
    assert all("100U" in r.sku for r in top(voltline, "100 uf 25 v capacitor", 4))


async def test_search_usb_c_cable_2m_prefers_usb_c_to_usb_c_and_the_right_length(voltline):
    for query in ("usb-c cable 2m", "usb c cable 2 m"):
        results = top(voltline, query)
        assert results[0].sku.startswith("VLT-CBL-C2C-"), query
        assert all(r.attributes["length_m"] == 2.0 for r in results), query
    # a bare "c" no longer matches capacitor text such as "105°C"
    assert all(r.category != "capacitors" for r in search(voltline, "usb-c", page_size=50).results)


async def test_search_esp32_dev_board_finds_the_wifi_ble_boards(voltline):
    results = top(voltline, "esp32 dev board", 2)
    assert all(r.category == "dev-boards" and r.attributes.get("wifi") and r.attributes.get("ble") for r in results)


async def test_search_power_bank_by_capacity(voltline):
    for query in ("20000mah power bank", "power bank 20000 mAh"):
        results = top(voltline, query, 2)
        assert all(r.category == "power-banks" and r.attributes["capacity_mah"] == 20000 for r in results), query


async def test_search_soldering_station_and_other_realistic_queries(voltline):
    assert top(voltline, "soldering station", 1)[0].sku == "VLT-SLD-LW-ST80"
    assert top(voltline, "headlamp 400 lumen", 1)[0].sku == "VLT-HL-STW-H400"
    assert top(voltline, "1N4148 diode", 1)[0].sku == "VLT-DIO-1N4148-P25"
    assert all(r.attributes["resistance_ohm"] == 4700 for r in top(voltline, "4.7k resistor"))
    assert [r.sku for r in top(voltline, "led red 5mm", 2)] == ["VLT-LED-5MM-RED-P100", "VLT-LED-5MM-RED-P25"]


async def test_search_by_exact_sku_and_sku_prefix(voltline):
    assert top(voltline, "VLT-PB-20000-PD45", 1)[0].sku == "VLT-PB-20000-PD45"
    results = search(voltline, "vlt-pb-20000", page_size=10).results
    assert {r.sku for r in results} == {"VLT-PB-20000-PD45", "VLT-PB-20000-PD65"}


async def test_search_results_are_deterministic_and_paging_is_stable(voltline):
    first = search(voltline, "resistor", page_size=50)
    second = search(voltline, "resistor", page_size=50, page=2)
    assert first.total > 100 and not {r.sku for r in first.results} & {r.sku for r in second.results}
    again = search(voltline, "resistor", page_size=50)
    assert [r.sku for r in again.results] == [r.sku for r in first.results]
