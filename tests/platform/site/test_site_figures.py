"""The public site (docs/) states figures about the protocol, never about the demo vendors' data.

These tests tie each published figure to its source of truth (the tool set, the conformance
requirements, the payment methods) and keep demo-catalog measures off the pages, so ashre.dev stays
right when the code or the seed data changes. The recorded exchanges are checked against the code too. They read the HTML and the generated ``docs/assets/exchanges.js``; they do
not render the pages.
"""

from __future__ import annotations

import json
import re
import typing
from collections import Counter
from pathlib import Path

import pytest

from ashre.conformance.requirements import REQUIREMENTS
from ashre.protocol.models import PaymentMethod
from ashre.protocol.tools import TOOL_NAMES, TOOLS
from ashre.seed import load_catalog
from ashre.seed.scenarios import refresh_plan

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
LANDING = (DOCS / "index.html").read_text(encoding="utf-8")
DOCS_PAGE = (DOCS / "docs" / "index.html").read_text(encoding="utf-8")


def _exchanges() -> dict:
    text = (DOCS / "assets" / "exchanges.js").read_text(encoding="utf-8")
    body = text[text.index("export default") + len("export default"):].strip().rstrip(";")
    return json.loads(body)


@pytest.fixture(scope="module")
def exchanges() -> dict:
    return _exchanges()


@pytest.fixture(scope="module")
def counts() -> dict[str, int]:
    return {v: len(load_catalog(v).products) for v in ("kestrel-outdoor", "voltline-components")}


PAGES = {"landing": LANDING, "docs": DOCS_PAGE, "contact": (DOCS / "contact.html").read_text(encoding="utf-8")}


DEMO_UNITS = r"SKUs?|products?|famil(?:y|ies)|countries|deprecated|discontinued|added|price changes"


def _catalog_sizes(counts: dict[str, int]) -> set[int]:
    voltline = load_catalog("voltline-components")
    plan = refresh_plan("voltline-components", voltline.products)
    return {*counts.values(), sum(counts.values()), counts["voltline-components"] + len(plan.additions)}


@pytest.mark.parametrize("page", sorted(PAGES))
def test_pages_state_no_demo_measures(page, counts):
    """The demo vendors are examples, not the network: no page quotes a measure of their data."""
    text = re.sub(r"<(script|style)\b.*?</\1>", "", PAGES[page], flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)  # visible text only (ignores SVG coordinates and attributes)
    assert not re.search(rf"(?<![\w-])\d[\d,.]*\s*(?:·\s*)?(?:{DEMO_UNITS})\b", text), page
    assert not re.search(r"\bv\d{3,}\b", text), page  # catalog versions such as v606
    sizes = {n for n in _catalog_sizes(counts) if re.search(rf"(?<![\w.,€-]){n}(?![\w.,%])", text)}
    assert not sizes, f"{page} quotes demo catalog sizes: {sorted(sizes)}"


def test_headline_numbers_are_protocol_facts():
    values = set(re.findall(r'data-count="(\d+)"', LANDING))
    methods = typing.get_args(PaymentMethod)
    assert values == {"0", str(len(TOOL_NAMES)), str(len(REQUIREMENTS)), str(len(methods))}
    assert set(methods) == {"card", "upi", "bank_transfer"} and "card, UPI and bank transfer" in LANDING
    assert "Two demo vendors ship with the spec" in LANDING and "not a live network" in LANDING


def test_requirement_counts_match_the_conformance_catalog():
    levels = Counter(r[1] for r in REQUIREMENTS)
    assert f'data-count="{len(REQUIREMENTS)}"' in LANDING
    assert f"<b>{len(REQUIREMENTS)}</b> in v0.2, {levels['MUST']} MUST and {levels['SHOULD']} SHOULD" in DOCS_PAGE
    assert set(levels) == {"MUST", "SHOULD"}


def test_every_tool_is_on_both_pages_with_the_right_gating():
    assert len(TOOL_NAMES) == 10
    assert f'data-count="{len(TOOL_NAMES)}"' in LANDING
    for name in TOOL_NAMES:
        assert f"<span>{name}</span>" in LANDING, name
        badge = "gated" if TOOLS[name].gated else "free"
        assert re.search(rf"<code>{name}</code><span class=\"badge[^\"]*\">{badge}</span>", DOCS_PAGE), name


def test_recorded_exchanges_only_call_real_tools(exchanges):
    called = set()
    for tab in exchanges["tabs"]:
        for step in tab["steps"]:
            req = step["request"]
            if isinstance(req, dict) and req.get("method") == "tools/call":
                called.add(req["params"]["name"])
    assert called and called <= set(TOOL_NAMES)


def test_recorded_402_matches_the_voltline_profile(exchanges):
    profile = load_catalog("voltline-components").profile
    access = next(t for t in exchanges["tabs"] if t["id"] == "access")
    challenge = access["steps"][0]["response"]["error"]["data"]
    assert access["steps"][0]["status"] == 402
    assert challenge["price"] == profile.access_price
    assert challenge["pay_to"]["account_id"] == profile.account_id


def test_lifecycle_demo_matches_the_seasonal_refresh_plan(exchanges, counts):
    demo = exchanges["lifecycle_demo"]
    voltline = load_catalog("voltline-components")
    plan = refresh_plan("voltline-components", voltline.products)
    assert demo["counts"] == {
        "additions": len(plan.additions),
        "price_changes": len(plan.price_changes),
        "deprecations": len(plan.deprecations),
        "discontinuations": len(plan.discontinuations),
    }
    assert demo["before"]["product_count"] == counts["voltline-components"]
    assert demo["after"]["product_count"] == counts["voltline-components"] + len(plan.additions)
    assert demo["after"]["deprecated"] == len(plan.deprecations)
    assert demo["after"]["discontinued"] == len(plan.discontinuations)
    op = next(d for d in plan.deprecations if d.sku == demo["product"]["sku"])
    assert op.replaced_by == demo["successor"]["sku"]
    # the static fallback in the HTML shows the same product before the refresh
    assert demo["product"]["sku"] in LANDING
