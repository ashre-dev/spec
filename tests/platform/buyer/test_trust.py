"""Trust store: discovery, registry-anchored keys (cached), quote/receipt/callback verification."""

import copy

import pytest

from ashre.buyer.trust import RegistryUnavailable, TrustStore, UntrustedVendor
from ashre.protocol import models as m
from ashre.protocol.crypto import KeyPair
from ashre.testing import routed_client, test_keypair

from .conftest import REGISTRY_URL


def quote_for(vendor_id="kestrel-outdoor", key=None, **overrides):
    body = {
        "quote_id": "qt_1", "vendor_id": vendor_id, "catalog_version": 7, "currency": "EUR", "ships_to": "FI",
        "lines": [{"sku": "KST-JKT-001", "name": "Storm Shell", "quantity": 1, "unit_price": "189.00",
                   "line_total": "189.00", "product_version": 1, "status": "active", "notice": None}],
        "subtotal": "189.00", "discount": "0.00", "shipping": "4.90", "total": "193.90",
        "created_at": "2027-01-15T10:00:00.000Z", "expires_at": "2027-01-15T10:15:00.000Z",
        "pay_to": {"provider": "ashre-pay-sim", "account_id": "acct_kestrel", "psp_url": None}, "buyer_ref": None,
    }
    body.update(overrides)
    return (key or test_keypair(vendor_id)).sign(body)


@pytest.fixture
def trust(net, clock):
    return TrustStore(REGISTRY_URL, net.http, clock=clock, ttl_seconds=300)


async def test_discover_returns_verified_vendor_records(trust, registry, kestrel, voltline):
    vendors = await trust.discover(q="outdoor jackets", ships_to="FI")
    assert {v.vendor_id for v in vendors} == {"kestrel-outdoor", "voltline-components"}
    assert vendors[0].vendor_id == "kestrel-outdoor"  # text relevance
    assert all(v.verified for v in vendors)
    only = await trust.discover(category=["power-banks"])
    assert [v.vendor_id for v in only] == ["voltline-components"]
    assert only[0].manifest.mcp_endpoint == voltline.mcp_endpoint


async def test_discover_excludes_unverified_by_default(trust, registry, clock, ledger):
    from .fakes import FakeVendor
    registry.add(FakeVendor("shady-shop", clock=clock, ledger=ledger), verified=False)
    assert "shady-shop" not in {v.vendor_id for v in await trust.discover()}
    assert "shady-shop" in {v.vendor_id for v in await trust.discover(verified=None)}


async def test_verifies_a_genuine_quote_with_the_registry_key(trust):
    result = await trust.verify(quote_for(), "kestrel-outdoor")
    assert result.ok and result.code == "ok" and result.kid == test_keypair("kestrel-outdoor").kid


@pytest.mark.parametrize("path,value", [
    (("total",), "1.00"),
    (("pay_to", "account_id"), "acct_attacker"),
    (("lines", 0, "unit_price"), "0.01"),
    (("expires_at",), "2099-01-01T00:00:00.000Z"),
])
async def test_rejects_tampered_quotes(trust, path, value):
    q = copy.deepcopy(quote_for())
    target = q
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    result = await trust.verify(q, "kestrel-outdoor")
    assert not result.ok and result.code == "bad_signature"


async def test_rejects_signatures_from_unverified_or_unknown_vendors(trust, registry, clock, ledger):
    from .fakes import FakeVendor
    registry.add(FakeVendor("shady-shop", clock=clock, ledger=ledger), verified=False)
    result = await trust.verify(quote_for("shady-shop"), "shady-shop")
    assert not result.ok and result.code == "untrusted_vendor"
    result = await trust.verify(quote_for("nobody-shop"), "nobody-shop")
    assert not result.ok and result.code == "untrusted_vendor"
    with pytest.raises(UntrustedVendor):
        await trust.keys_for("shady-shop")
    assert not await trust.is_trusted("shady-shop") and await trust.is_trusted("kestrel-outdoor")


async def test_rejects_a_vendor_signing_for_another_vendor(trust):
    # Voltline (verified) signs an object that claims to come from Kestrel.
    forged = quote_for("kestrel-outdoor", key=test_keypair("voltline-components"))
    result = await trust.verify(forged, "kestrel-outdoor")
    assert not result.ok and result.code == "bad_signature" and "not owned" in result.reason
    # ...and Voltline's own signature cannot be passed off under Kestrel's id either.
    result = await trust.verify(quote_for("voltline-components"), "kestrel-outdoor")
    assert not result.ok and result.code == "vendor_mismatch"


async def test_rejects_a_self_signed_key_the_registry_does_not_serve(trust):
    rogue = KeyPair.deterministic("kestrel-outdoor", "rogue")
    result = await trust.verify(quote_for(key=rogue), "kestrel-outdoor")
    assert not result.ok and result.code == "bad_signature"


async def test_malformed_and_unsigned_objects_fail_closed(trust):
    unsigned = quote_for()
    unsigned.pop("signature")
    assert (await trust.verify(unsigned, "kestrel-outdoor")).code == "bad_signature"
    assert (await trust.verify(dict(quote_for(), signature="garbage"), "kestrel-outdoor")).ok is False
    assert (await trust.verify(["not", "a", "dict"], "kestrel-outdoor")).code == "malformed"


async def test_keys_are_cached_for_the_ttl(trust, registry, clock):
    for _ in range(3):
        assert (await trust.verify(quote_for(), "kestrel-outdoor")).ok
    assert registry.hits["keys"] == 1 and trust.key_fetches == 1
    clock.advance(301)
    assert (await trust.verify(quote_for(), "kestrel-outdoor")).ok
    assert registry.hits["keys"] == 2
    trust.invalidate("kestrel-outdoor")
    await trust.keys_for("kestrel-outdoor")
    assert registry.hits["keys"] == 3


async def test_unknown_kid_forces_one_refresh_for_key_rotation(trust, registry):
    assert (await trust.verify(quote_for(), "kestrel-outdoor")).ok
    rotated = KeyPair.deterministic("kestrel-outdoor", "2027-rotation")
    registry.keys["kestrel-outdoor"].append(rotated.public_jwk())
    result = await trust.verify(quote_for(key=rotated), "kestrel-outdoor")
    assert result.ok and result.kid == rotated.kid
    assert registry.hits["keys"] == 2


async def test_made_up_kids_cannot_hammer_the_registry(trust, registry, clock):
    assert (await trust.verify(quote_for(), "kestrel-outdoor")).ok
    for label in ("a", "b", "c"):
        forged = quote_for(key=KeyPair.deterministic("kestrel-outdoor", label))
        assert not (await trust.verify(forged, "kestrel-outdoor")).ok
    assert registry.hits["keys"] == 2  # initial fetch + one forced refresh within the cooldown
    clock.advance(31)
    await trust.verify(quote_for(key=KeyPair.deterministic("kestrel-outdoor", "d")), "kestrel-outdoor")
    assert registry.hits["keys"] == 3


async def test_vendor_losing_verification_is_untrusted_after_cache_expiry(trust, registry, clock):
    assert (await trust.verify(quote_for(), "kestrel-outdoor")).ok
    registry.records["kestrel-outdoor"] = registry.records["kestrel-outdoor"].model_copy(update={"verified": False})
    clock.advance(301)
    result = await trust.verify(quote_for(), "kestrel-outdoor")
    assert not result.ok and result.code == "untrusted_vendor"


async def test_unreachable_registry_fails_closed(clock):
    http, _ = routed_client({})
    trust = TrustStore(REGISTRY_URL, http, clock=clock)
    result = await trust.verify(quote_for(), "kestrel-outdoor")
    assert not result.ok and result.code == "registry_unavailable"
    with pytest.raises(RegistryUnavailable):
        await trust.discover()
    await http.aclose()


async def test_get_vendor_record_and_unknown_vendor(trust, kestrel):
    record = await trust.get_vendor("kestrel-outdoor")
    assert record.manifest.public_key.kid == kestrel.key.kid
    with pytest.raises(UntrustedVendor):
        await trust.get_vendor("nobody-shop")


async def test_verifies_receipts_and_callbacks_too(trust, kestrel):
    cb = kestrel.signed_callback("ord_1", "shipped", tracking_number="JJFI1")
    assert (await trust.verify(cb, "kestrel-outdoor")).ok
    cb["status"] = "delivered"
    assert not (await trust.verify(cb, "kestrel-outdoor")).ok


# ----------------------------------------------------------------------------- M1.1: verify raw, then parse


async def test_verify_quote_verifies_the_raw_dict_then_parses(trust):
    """M1.1 point 1: verify the raw wire dict; a re-dumped model is not what the vendor signed."""
    body = {k: v for k, v in quote_for().items() if k not in ("signature", "buyer_ref")}
    raw = test_keypair("kestrel-outdoor").sign(body)  # the vendor omitted optional fields
    checked = await trust.verify_quote(raw, "kestrel-outdoor")
    assert checked.ok and isinstance(checked.value, m.Quote) and checked.value.total == "193.90"
    redumped = m.Quote.model_validate(raw).model_dump(mode="json")  # adds object/buyer_ref defaults
    assert redumped != raw
    assert not (await trust.verify(redumped, "kestrel-outdoor")).ok


async def test_verify_as_refuses_type_confusion_and_reports_untrusted(trust, kestrel):
    cb = kestrel.signed_callback("ord_1", "shipped")
    as_quote = await trust.verify_quote(cb, "kestrel-outdoor")  # a genuine signature, but not a quote
    assert not as_quote.ok and as_quote.result.code == "malformed" and as_quote.value is None
    assert (await trust.verify_callback(cb, "kestrel-outdoor")).ok
    tampered = dict(quote_for(), total="1.00")
    bad = await trust.verify_quote(tampered, "kestrel-outdoor")
    assert not bad.ok and bad.result.code == "bad_signature" and bad.value is None
    unknown = await trust.verify_receipt(quote_for("nobody-shop"), "nobody-shop")
    assert unknown.result.code == "untrusted_vendor"


async def test_manifest_for_returns_registry_served_terms(trust, kestrel, registry):
    manifest = await trust.manifest_for("kestrel-outdoor")
    assert manifest.payment.account_id == kestrel.account_id and manifest.access.price == "0.05"
    registry.records["kestrel-outdoor"] = registry.records["kestrel-outdoor"].model_copy(update={"verified": False})
    with pytest.raises(UntrustedVendor):
        await trust.manifest_for("kestrel-outdoor")


async def test_keys_not_owned_by_the_vendor_are_never_used_for_it(trust, registry, voltline):
    registry.keys["kestrel-outdoor"] = [voltline.key.public_jwk()]  # misconfigured registry
    assert await trust.keys_for("kestrel-outdoor") == []
    assert not (await trust.verify(quote_for(), "kestrel-outdoor")).ok
