import pytest

from ashre.protocol.crypto import KeyPair, b64url_decode, kid_for, public_key_from_jwk, verify, verify_or_raise
from ashre.protocol.errors import SignatureInvalid
from ashre.protocol.models import Quote
from ashre.testing import test_keypair

QUOTE = {
    "quote_id": "qt_1", "vendor_id": "kestrel-outdoor", "catalog_version": 7, "currency": "EUR", "ships_to": "FI",
    "lines": [{"sku": "KST-JKT-1", "name": "Shell", "quantity": 1, "unit_price": "189.00", "line_total": "189.00",
               "product_version": 3, "status": "active", "notice": None}],
    "subtotal": "189.00", "discount": "0.00", "shipping": "0.00", "total": "189.00",
    "created_at": "2027-01-15T10:00:00.000Z", "expires_at": "2027-01-15T10:15:00.000Z",
    "pay_to": {"provider": "ashre-pay-sim", "account_id": "acct_kestrel", "psp_url": None}, "buyer_ref": None,
}


@pytest.fixture
def kp():
    return test_keypair("kestrel-outdoor")


def test_sign_then_verify_round_trip(kp):
    signed = kp.sign(QUOTE)
    assert signed["signature"]["alg"] == "Ed25519"
    assert signed["signature"]["kid"] == kp.kid
    assert verify(signed, kp.public_jwk())
    assert verify_or_raise(signed, [kp.public_jwk()], expected_owner="kestrel-outdoor") == kp.kid


def test_signing_does_not_mutate_input(kp):
    original = dict(QUOTE)
    kp.sign(QUOTE)
    assert QUOTE == original


@pytest.mark.parametrize("path,value", [
    (("total",), "1.00"),
    (("pay_to", "account_id"), "acct_attacker"),
    (("lines", 0, "unit_price"), "1.00"),
    (("expires_at",), "2099-01-01T00:00:00.000Z"),
])
def test_any_tampered_field_fails_verification(kp, path, value):
    import copy
    signed = copy.deepcopy(kp.sign(QUOTE))
    target = signed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert not verify(signed, kp.public_jwk())


def test_added_field_fails_verification(kp):
    signed = kp.sign(QUOTE)
    signed["discount"] = "50.00"
    signed["extra"] = "x"
    assert not verify(signed, kp.public_jwk())


def test_wrong_key_fails(kp):
    other = test_keypair("kestrel-outdoor", "other")
    signed = other.sign(QUOTE)
    assert not verify(signed, kp.public_jwk())  # kid mismatch → no trusted key


def test_expected_owner_is_enforced(kp):
    signed = kp.sign(QUOTE)
    assert not verify(signed, kp.public_jwk(), expected_owner="voltline-components")


def test_jwk_with_spoofed_kid_is_rejected(kp):
    attacker = test_keypair("evil")
    jwk = attacker.public_jwk()
    jwk["kid"] = kp.kid  # claim the vendor's kid with the attacker's key material
    with pytest.raises(SignatureInvalid):
        public_key_from_jwk(jwk)
    forged = attacker.sign(QUOTE)
    forged["signature"]["kid"] = kp.kid
    assert not verify(forged, [jwk])


def test_missing_or_malformed_signature_is_not_verified(kp):
    assert not verify(QUOTE, kp.public_jwk())
    bad = kp.sign(QUOTE)
    bad["signature"]["value"] = "!!!"
    assert not verify(bad, kp.public_jwk())
    bad2 = kp.sign(QUOTE)
    bad2["signature"]["alg"] = "HS256"
    assert not verify(bad2, kp.public_jwk())


def test_model_produced_quote_survives_round_trip(kp):
    produced = Quote.model_validate(QUOTE).model_dump(mode="json")  # how vendors build quotes
    signed = kp.sign(produced)
    round_tripped = Quote.model_validate(signed).model_dump(mode="json")
    assert round_tripped == signed
    assert verify(round_tripped, kp.public_jwk())


def test_verify_signed_checks_raw_bytes_even_when_model_adds_defaults(kp):
    from ashre.protocol.crypto import verify_signed
    raw = kp.sign(QUOTE)  # raw wire object lacks defaulted fields such as line_discount
    quote = verify_signed(raw, Quote, kp.public_jwk())
    assert quote.lines[0].line_discount == "0.00"
    assert not verify(quote.model_dump(mode="json"), kp.public_jwk())  # why you must verify raw


def test_deterministic_keys_and_seed_round_trip():
    a = KeyPair.deterministic("v", "x")
    assert a.kid == KeyPair.deterministic("v", "x").kid
    assert a.kid != KeyPair.deterministic("v", "y").kid
    b = KeyPair.from_seed_b64(a.seed_b64, "v")
    assert b.public_jwk() == a.public_jwk()
    assert a.kid == kid_for("v", b64url_decode(a.public_jwk()["x"]))
    assert a.kid.startswith("v#") and len(a.kid.split("#")[1]) == 16


def test_generated_keys_are_unique():
    assert KeyPair.generate("v").kid != KeyPair.generate("v").kid
