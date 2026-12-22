"""Regression tests for the R0 review findings applied to the protocol core."""

from datetime import datetime

import pytest
from pydantic import ValidationError

from ashre.protocol import models as m
from ashre.protocol.canonical import canonical_json
from ashre.protocol.clock import FrozenClock
from ashre.protocol.crypto import b64url_decode, verify, verify_or_raise, verify_signed
from ashre.protocol.errors import AshreError, SignatureInvalid
from ashre.testing import test_keypair

KEST = test_keypair("kestrel-outdoor")
VOLT = test_keypair("voltline-components")


def test_golden_vector_signature_is_stable():
    """Fixed key + fixed object → fixed signature (catches canonicalization drift across releases)."""
    signed = KEST.sign({"vendor_id": "kestrel-outdoor", "n": 1, "s": "Pöllö"})
    assert signed["signature"]["kid"] == KEST.kid
    assert canonical_json({k: v for k, v in signed.items() if k != "signature"}) == '{"n":1,"s":"Pöllö","vendor_id":"kestrel-outdoor"}'.encode()
    assert signed["signature"]["value"] == KEST.sign({"s": "Pöllö", "n": 1, "vendor_id": "kestrel-outdoor"})["signature"]["value"]


def test_r0_04_key_owner_must_match_object_vendor_id():
    forged = VOLT.sign({"vendor_id": "kestrel-outdoor", "total": "1.00"})
    keys = [KEST.public_jwk(), VOLT.public_jwk()]  # a merged key cache
    assert not verify(forged, keys)
    assert verify(VOLT.sign({"vendor_id": "voltline-components"}), keys)


def test_r0_05_accepts_jwk_models_and_keysets():
    signed = KEST.sign({"vendor_id": "kestrel-outdoor"})
    jwk = m.Jwk.model_validate(KEST.public_jwk())
    assert verify(signed, jwk)
    assert verify(signed, m.KeySet(vendor_id="kestrel-outdoor", keys=[jwk]))
    with pytest.raises(SignatureInvalid):
        verify_or_raise(signed, 42)


def test_r0_15_non_canonical_base64_is_rejected():
    signed = KEST.sign({"vendor_id": "kestrel-outdoor"})
    padded = dict(signed, signature=dict(signed["signature"], value=signed["signature"]["value"] + "=="))
    assert not verify(padded, KEST.public_jwk())
    with pytest.raises(ValueError):
        b64url_decode("abc*")
    with pytest.raises(ValueError):
        b64url_decode("a")


def test_r0_16_private_keys_and_inconsistent_jwks_are_rejected():
    jwk = dict(KEST.public_jwk(), d=KEST.seed_b64)
    with pytest.raises(ValidationError):
        m.Jwk.model_validate(jwk)
    with pytest.raises(ValidationError):
        m.Jwk.model_validate(dict(KEST.public_jwk(), kid="kestrel-outdoor#0000000000000000"))
    with pytest.raises(ValidationError):
        m.PaymentTerms(account_id="acct", psp_url="http://user:pw@psp.test")


def test_r0_17_floats_cannot_be_signed_and_nan_never_serializes():
    with pytest.raises(ValueError):
        KEST.sign({"vendor_id": "kestrel-outdoor", "price": 1.5})
    with pytest.raises(ValueError):
        canonical_json({"x": float("nan")})
    assert canonical_json({"w": 1.5}) == b'{"w":1.5}'  # non-strict digests still allow floats


def test_r0_17_signed_objects_carry_type_tags():
    assert m.Quote.model_fields["object"].default == "quote"
    assert m.Receipt.model_fields["object"].default == "receipt"
    assert m.OrderCallback.model_fields["object"].default == "order_callback"
    assert m.ChallengeResponse.model_fields["object"].default == "challenge_response"


def test_r0_01_challenge_response_binds_endpoint_and_audience():
    resp = KEST.sign(m.ChallengeResponse(vendor_id="kestrel-outdoor", nonce="n" * 16, mcp_endpoint="http://kestrel.test/mcp",
                                         audience="http://registry.test", signed_at="2027-01-15T10:00:00.000Z").model_dump(mode="json"))
    parsed = verify_signed(resp, m.ChallengeResponse, KEST.public_jwk())
    assert parsed.mcp_endpoint == "http://kestrel.test/mcp" and parsed.audience == "http://registry.test"
    with pytest.raises(ValidationError):
        m.ChallengeResponse(vendor_id="v", nonce="n" * 16, signed_at="2027-01-15T10:00:00Z")  # endpoint required


def test_r0_08_order_status_requires_order_token_and_is_free():
    from ashre.protocol.tools import TOOLS
    assert TOOLS["order_status"].gated is False
    with pytest.raises(ValidationError):
        m.OrderStatusParams(order_id="ord_1")
    m.OrderStatusParams(order_id="ord_1", order_token="x" * 32)


def test_r0_11_callbacks_need_event_id_and_sequence():
    with pytest.raises(ValidationError):
        m.OrderCallback(order_id="o", vendor_id="v", status="shipped", at="2027-01-15T10:00:00Z")
    cb = m.OrderCallback(event_id="evt_1", sequence=2, order_id="o", vendor_id="v", status="shipped", at="2027-01-15T10:00:00Z")
    assert cb.object == "order_callback"


def test_r0_13_quote_rejection_schema():
    rej = m.QuoteRejection.model_validate({"lines": [{"sku": "A-1", "reason": "not_purchasable", "message": "discontinued",
                                                       "replaced_by": "A-2", "alternatives": ["A-3"]}]})
    assert rej.lines[0].reason == m.QuoteIssueReason.NOT_PURCHASABLE
    with pytest.raises(ValidationError):
        m.QuoteLineIssue(sku="A-1", reason="because", message="x")


def test_r0_25_timestamps_must_be_utc_z():
    with pytest.raises(ValidationError):
        m.HealthReport(status="healthy", checked_at="2027-01-15T12:00:00+02:00")
    m.HealthReport(status="healthy", checked_at="2027-01-15T10:00:00.000Z")
    with pytest.raises(ValueError):
        FrozenClock(datetime(2027, 1, 15, 10, 0, 0))


@pytest.mark.parametrize("bad", ["1E2", "-0.00", "١٢", " 1.0.0", "+5", "1_000"])
def test_r0_26_money_accepts_only_plain_ascii_decimals(bad):
    with pytest.raises(ValidationError):
        m.ProductInput(sku="A-1", name="n", category="c", price=bad, currency="EUR")


def test_r0_26_search_filters_accept_json_numbers():
    p = m.SearchParams(max_price=199.99, min_price=10)
    assert (p.max_price, p.min_price) == ("199.99", "10.00")
    with pytest.raises(ValidationError):
        m.SearchParams(max_price=1e30)


def test_r0_27_unknown_error_codes_are_kept():
    e = AshreError("vendor_specific_thing", "x")
    assert e.code == "vendor_specific_thing" and e.http_status == 400 and e.to_dict()["code"] == "vendor_specific_thing"
    assert AshreError("payment_failed", "x").http_status == 422


def test_r0_12_change_feed_reports_oldest_retained_version():
    feed = m.ChangeFeed(from_version=5, to_version=5, current_version=9, oldest_retained_version=7, events=[],
                        has_more=False, resync_required=True)
    assert feed.oldest_retained_version == 7


def test_r0_29_r0_30_quote_lines_carry_discount_and_lifecycle_hints():
    line = m.QuoteLine(sku="A-1", name="n", quantity=10, unit_price="1.00", line_total="10.00", line_discount="0.50",
                       product_version=1, status="deprecated", replaced_by="A-2", sunset_at="2027-02-15T00:00:00.000Z")
    assert line.line_discount == "0.50" and line.replaced_by == "A-2"


def test_verify_signed_refuses_type_confusion_and_can_require_tags():
    receipt_like = KEST.sign({"object": "receipt", "vendor_id": "kestrel-outdoor"})
    with pytest.raises(SignatureInvalid):
        verify_signed(receipt_like, m.Quote, KEST.public_jwk())
    untagged = KEST.sign({"vendor_id": "kestrel-outdoor", "event_id": "e", "sequence": 2, "order_id": "o",
                          "status": "shipped", "at": "2027-01-15T10:00:00.000Z"})
    assert verify_signed(untagged, m.OrderCallback, KEST.public_jwk()).sequence == 2
    with pytest.raises(SignatureInvalid):
        verify_signed(untagged, m.OrderCallback, KEST.public_jwk(), require_object_tag=True)


def test_exported_json_schemas_carry_wire_patterns():
    schema = m.Quote.model_json_schema()
    assert schema["properties"]["total"]["pattern"] == m.MONEY_PATTERN
    assert schema["properties"]["expires_at"]["format"] == "date-time"
    assert m.ProductInput.model_json_schema()["properties"]["sku"]["pattern"].startswith("^[A-Z0-9]")
