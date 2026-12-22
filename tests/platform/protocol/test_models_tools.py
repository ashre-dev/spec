import json

import pytest
from pydantic import ValidationError

from ashre.protocol import models as m
from ashre.protocol import tools
from ashre.testing import test_keypair


def manifest_dict(**overrides):
    kp = test_keypair("kestrel-outdoor")
    d = {
        "vendor_id": "kestrel-outdoor", "name": "Kestrel Outdoor Co.", "categories": ["jackets"],
        "ships_to": ["FI", "SE"], "currency": "EUR", "mcp_endpoint": "http://kestrel.test/mcp",
        "access": {"price": "0.05", "currency": "EUR"}, "payment": {"account_id": "acct_kestrel"},
        "public_key": kp.public_jwk(),
    }
    d.update(overrides)
    return d


def test_manifest_valid_and_derived_urls():
    man = m.VendorManifest.model_validate(manifest_dict())
    assert man.schema_version == "0.2.0"
    assert man.origin == "http://kestrel.test"
    assert man.well_known_url == "http://kestrel.test/.well-known/ashre.json"
    assert man.challenge_url == "http://kestrel.test/.well-known/ashre/challenge"
    assert man.policies.quote_ttl_seconds == 900


@pytest.mark.parametrize("overrides", [
    {"vendor_id": "Kestrel_Outdoor"},
    {"public_key": test_keypair("someone-else").public_jwk()},
    {"access": {"price": "0.05", "currency": "USD"}},
    {"ships_to": ["Finland"]},
    {"mcp_endpoint": "ftp://kestrel.test/mcp"},
    {"categories": []},
    {"schema_version": "0.1.0"},
])
def test_manifest_rejects_invalid(overrides):
    with pytest.raises(ValidationError):
        m.VendorManifest.model_validate(manifest_dict(**overrides))


def test_product_input_normalizes_fields():
    p = m.ProductInput(sku="kst-jkt-001", name="Shell", category="rain-jackets", price="189",
                       currency="eur", tags=[" Waterproof ", "GORE"], ships_to=["fi"])
    assert (p.sku, p.price, p.currency, p.tags, p.ships_to) == ("KST-JKT-001", "189.00", "EUR", ["waterproof", "gore"], ["FI"])


@pytest.mark.parametrize("field,value", [("sku", "x"), ("sku", "has space"), ("category", "Rain Jackets"),
                                         ("price", "-1"), ("price", "1.999"), ("stock", -1)])
def test_product_input_rejects_invalid(field, value):
    base = dict(sku="KST-1", name="n", category="c", price="1.00", currency="EUR")
    base[field] = value
    with pytest.raises(ValidationError):
        m.ProductInput(**base)


def test_params_reject_unknown_fields_and_enforce_bounds():
    with pytest.raises(ValidationError):
        m.SearchParams(query="x", surprise=True)
    with pytest.raises(ValidationError):
        m.SearchParams(page_size=51)
    with pytest.raises(ValidationError):
        m.CreateQuoteParams(items=[], ships_to="FI")
    with pytest.raises(ValidationError):
        m.CheckoutParams(quote_id="q", payment_reference="p", idempotency_key="short",
                         shipping={"name": "a", "line1": "b", "city": "c", "postal_code": "1", "country": "FI"})


def test_output_models_keep_unknown_fields():
    s = m.ProductSummary.model_validate({"sku": "A-1", "name": "n", "category": "c", "price": "1.00", "currency": "EUR",
                                         "status": "active", "in_stock": True, "available": 3, "future_field": 1})
    assert s.model_dump()["future_field"] == 1


def test_payment_intent_amount_helper():
    pi = m.PaymentIntent(id="pi_1", amount_minor=1805, currency="EUR", destination="acct", method="card", payer_id="b",
                         status="succeeded", created_at="2027-01-15T10:00:00Z", updated_at="2027-01-15T10:00:00Z")
    assert str(pi.amount()) == "18.05"


def test_tool_catalog_is_complete_and_schemas_are_json():
    assert tools.TOOL_NAMES == ("catalog_info", "redeem_access", "search_products", "get_product", "list_products",
                                "catalog_changes", "create_quote", "reserve", "checkout", "order_status")
    assert tools.GATED_TOOLS == {"search_products", "get_product", "list_products", "catalog_changes",
                                 "create_quote", "reserve", "checkout", "order_status"}
    for spec in tools.TOOLS.values():
        schema = spec.input_schema()
        json.dumps(schema)
        json.dumps(spec.output_schema())
        assert schema["type"] == "object"
        assert spec.description
