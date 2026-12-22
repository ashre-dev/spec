"""The committed JSON Schemas in spec/schemas/ must match the wire models in ashre.protocol.models."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "export_schemas.py"


def _load_exporter():
    spec = importlib.util.spec_from_file_location("ashre_export_schemas", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


exporter = _load_exporter()


def test_committed_schemas_match_the_models():
    problems = exporter.stale_files()
    assert not problems, (
        "spec/schemas is out of date with ashre/protocol/models.py: "
        f"{problems}. Regenerate with `uv run python scripts/export_schemas.py` and commit the result."
    )


def test_every_wire_model_and_tool_is_exported():
    files = exporter.build_files()
    index = json.loads(files["index.json"])
    names = {s["name"] for s in index["schemas"]}
    required = {"VendorManifest", "Product", "ProductInput", "CatalogEvent", "ChangeFeed", "Quote", "Receipt",
                "Order", "OrderCallback", "ChallengeRequest", "ChallengeResponse", "VendorRecord", "DiscoverResult",
                "KeySet", "HealthReport", "PaymentIntent", "PaymentIntentCreate", "PaymentChallenge",
                "QuoteRejection", "QuoteLineIssue", "QuoteIssueReason", "ProductStatus", "EventType", "OrderStatus"}
    assert required <= names
    from ashre.protocol.tools import TOOLS

    for tool in TOOLS.values():
        assert index["tools"][tool.name]["params"] in names
        assert index["tools"][tool.name]["result"] in names
        assert index["tools"][tool.name]["gated"] is tool.gated
    assert {s["name"] for s in index["schemas"] if s["signed"]} == {"Quote", "Receipt", "OrderCallback",
                                                                     "ChallengeResponse"}
    enum = json.loads(files["QuoteIssueReason.schema.json"])
    assert enum["x-ashre-kind"] == "enum"
    assert set(enum["enum"]) == {"not_found", "not_purchasable", "insufficient_stock", "ships_to_unsupported",
                                 "quantity_limit"}


@pytest.mark.parametrize("fname", sorted(exporter.build_files()))
def test_each_exported_schema_is_a_valid_json_schema(fname):
    doc = json.loads(exporter.build_files()[fname])
    if fname == "index.json":
        assert doc["protocol_version"] == "0.2.0"
        return
    jsonschema.Draft202012Validator.check_schema(doc)
    assert doc["$id"].endswith(f"/{fname}")


def test_input_schemas_reject_unknown_fields_and_outputs_allow_them():
    from ashre.protocol import models as m

    files = exporter.build_files()
    search = json.loads(files["SearchParams.schema.json"])
    quote = json.loads(files["Quote.schema.json"])
    assert search["additionalProperties"] is False and search["x-ashre-kind"] == "input"
    assert quote.get("additionalProperties", True) is not False and quote["x-ashre-kind"] == "output"
    # A real quote validates against its exported schema.
    jsonschema.validate(m.Quote(
        quote_id="qt_" + "0" * 24, vendor_id="kestrel-outdoor", catalog_version=1, currency="EUR", ships_to="FI",
        lines=[], subtotal="0.00", discount="0.00", shipping="0.00", total="0.00", created_at="2027-01-15T10:00:00Z",
        expires_at="2027-01-15T10:15:00Z", pay_to=m.PayTo(provider="ashre-pay-sim", account_id="acct_kestrel"),
        signature=m.Signature(kid="kestrel-outdoor#0123456789abcdef", value="AAAA"),
    ).model_dump(mode="json"), quote)
