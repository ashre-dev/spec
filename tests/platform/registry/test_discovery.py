"""Registry v2 (M4): discovery filters, text relevance, ranking, limit; keys for verified only."""

import pytest

from ashre.protocol.models import VendorStatus
from ashre.registry.discovery import tokens

from .conftest import assert_error


@pytest.fixture
async def catalog(env, kestrel):
    """Four vendors: two verified (one healthy), one pending, one failed."""
    voltline = env.vendor("voltline-components", name="Voltline Components",
                          description="Resistors, capacitors, USB-C power banks and maker electronics.",
                          categories=["electronics", "power"], ships_to=["FI", "SE", "DE", "NL"])
    chennai = env.vendor("chennai-threads", name="Chennai Threads", description="Handloom cotton jackets and sarees.",
                         categories=["apparel", "jackets"], ships_to=["IN"], currency="INR")
    berlin = env.vendor("berlin-hacker-space", name="Berlin Hacker Space",
                        description="Soldering kits and power supplies.", categories=["electronics", "kits"],
                        ships_to=["DE"])
    await env.onboard(kestrel)
    await env.onboard(voltline)
    await env.register(chennai)
    await env.register(berlin)
    berlin.well_known_status = 500
    assert (await env.verify("berlin-hacker-space")).status_code == 422
    assert (await env.get("/v2/vendors/voltline-components/health")).json()["status"] == "healthy"
    return {"kestrel": kestrel, "voltline": voltline, "chennai": chennai, "berlin": berlin}


async def discover(env, **params):
    r = await env.get("/v2/vendors", params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == len(body["vendors"])
    return body


def ids(body):
    return [v["vendor_id"] for v in body["vendors"]]


async def test_discover_all_ranks_verified_then_healthy_then_name(env, catalog):
    body = await discover(env)
    # verified+healthy voltline, verified kestrel (health unknown), then unverified by name
    assert ids(body) == ["voltline-components", "kestrel-outdoor", "berlin-hacker-space", "chennai-threads"]
    assert body["total"] == 4


async def test_discover_text_query_is_case_insensitive_and_scored(env, catalog):
    body = await discover(env, q="JACKETS")
    assert ids(body) == ["kestrel-outdoor", "chennai-threads"]
    scores = {v["vendor_id"]: v["score"] for v in body["vendors"]}
    assert scores["kestrel-outdoor"] == 3.0  # category (+2) + description (+1)
    assert scores["chennai-threads"] == 3.0


async def test_discover_text_score_orders_within_same_trust_tier(env, catalog):
    body = await discover(env, q="power", verified="false")
    assert ids(body) == ["berlin-hacker-space"]
    body = await discover(env, q="electronics power")
    assert ids(body) == ["voltline-components", "berlin-hacker-space"]
    assert body["vendors"][0]["score"] > 0 and body["vendors"][1]["score"] > 0


async def test_discover_name_match_outranks_description_match_among_peers(env, catalog):
    body = await discover(env, q="threads cotton", status="pending")
    assert ids(body) == ["chennai-threads"] and body["vendors"][0]["score"] == 4.0  # name +3, description +1


async def test_discover_no_text_match_returns_empty(env, catalog):
    body = await discover(env, q="submarines")
    assert body == {"count": 0, "total": 0, "vendors": []}


async def test_discover_records_carry_score(env, catalog):
    for v in (await discover(env))["vendors"]:
        assert v["score"] == 0.0
    for v in (await discover(env, q="kits"))["vendors"]:
        assert v["score"] > 0


async def test_discover_category_filter_is_repeatable_match_any(env, catalog):
    assert ids(await discover(env, category="jackets")) == ["kestrel-outdoor", "chennai-threads"]
    r = await env.get("/v2/vendors", params=[("category", "camping"), ("category", "kits")])
    assert ids(r.json()) == ["kestrel-outdoor", "berlin-hacker-space"]


async def test_discover_ships_to_and_currency_filters(env, catalog):
    assert ids(await discover(env, ships_to="de")) == ["voltline-components", "kestrel-outdoor", "berlin-hacker-space"]
    assert ids(await discover(env, ships_to="IN")) == ["chennai-threads"]
    assert ids(await discover(env, currency="inr")) == ["chennai-threads"]
    assert ids(await discover(env, currency="EUR", ships_to="NL")) == ["voltline-components"]


async def test_discover_verified_and_status_filters(env, catalog):
    assert ids(await discover(env, verified="true")) == ["voltline-components", "kestrel-outdoor"]
    assert ids(await discover(env, verified="false")) == ["berlin-hacker-space", "chennai-threads"]
    assert ids(await discover(env, status="failed")) == ["berlin-hacker-space"]
    assert ids(await discover(env, status="pending")) == ["chennai-threads"]


async def test_discover_combined_query_like_buyer_agent(env, catalog):
    body = await discover(env, q="waterproof jacket", ships_to="FI", verified="true")
    assert ids(body) == ["kestrel-outdoor"]
    assert body["vendors"][0]["manifest"]["public_key"]["kid"].startswith("kestrel-outdoor#")


async def test_discover_limit(env, catalog):
    body = await discover(env, limit=2)
    assert body["count"] == 2 and body["total"] == 4
    assert ids(body) == ["voltline-components", "kestrel-outdoor"]
    assert (await discover(env, limit=100))["count"] == 4
    for bad in (0, 101, -1):
        assert_error(await env.get("/v2/vendors", params={"limit": bad}), 400, "invalid_request")


async def test_discover_rejects_bad_filters(env, catalog):
    assert_error(await env.get("/v2/vendors", params={"status": "shady"}), 400, "invalid_request")
    assert_error(await env.get("/v2/vendors", params={"verified": "maybe"}), 400, "invalid_request")
    assert_error(await env.get("/v2/vendors", params={"ships_to": "FIN"}), 400, "invalid_request")


async def test_suspended_vendors_hidden_unless_requested(env, catalog):
    env.app.state.store.update("chennai-threads", status=VendorStatus.SUSPENDED)
    assert "chennai-threads" not in ids(await discover(env))
    assert ids(await discover(env, status="suspended")) == ["chennai-threads"]


async def test_keys_only_for_verified_vendors(env, catalog):
    keys = (await env.get("/v2/vendors/kestrel-outdoor/keys")).json()
    assert keys == {"vendor_id": "kestrel-outdoor", "keys": [catalog["kestrel"].key.public_jwk()]}
    for vendor_id in ("chennai-threads", "berlin-hacker-space", "nobody"):  # pending, failed, unknown
        assert_error(await env.get(f"/v2/vendors/{vendor_id}/keys"), 404, "not_found")


def test_tokens_lowercase_dedupe_and_singularise():
    assert tokens("Waterproof JACKETS, jacket & a USB-C") == ["waterproof", "jacket", "usb"]
    assert tokens("glass boss") == ["glass", "boss"]
