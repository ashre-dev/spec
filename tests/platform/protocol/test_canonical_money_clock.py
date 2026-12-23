from datetime import timedelta
from decimal import Decimal

import pytest

from ashre.protocol import money
from ashre.protocol.canonical import canonical_json, catalog_digest, digest
from ashre.protocol.clock import FrozenClock, is_past, parse_iso, plus_seconds_iso, utc_iso


def test_canonical_json_is_key_order_independent():
    assert canonical_json({"b": 1, "a": {"y": 2, "x": 1}}) == canonical_json({"a": {"x": 1, "y": 2}, "b": 1})


def test_canonical_json_is_compact_utf8():
    assert canonical_json({"name": "Pöllö", "n": [1, 2]}) == '{"n":[1,2],"name":"Pöllö"}'.encode()


def test_canonical_json_serializes_decimal_as_plain_string():
    assert canonical_json({"p": Decimal("18.00")}) == b'{"p":"18.00"}'


def test_catalog_digest_ignores_input_order_but_tracks_versions():
    a = catalog_digest([("B-1", 1), ("A-1", 2)])
    assert a == catalog_digest({"A-1": 2, "B-1": 1})
    assert a != catalog_digest({"A-1": 3, "B-1": 1})
    assert a.startswith("sha256:") and len(a) == 7 + 64
    assert digest([["A-1", 2], ["B-1", 1]]) == a


def test_money_normalizes_and_adds_exactly():
    assert money.normalize("18") == "18.00"
    assert money.normalize(5) == "5.00"
    assert money.parse_amount("0.10") + money.parse_amount("0.20") == money.parse_amount("0.30")


@pytest.mark.parametrize("bad", [0.1, True, "-1.00", "1.234", "abc", "NaN", "Infinity"])
def test_money_rejects_floats_negatives_and_extra_precision(bad):
    with pytest.raises(ValueError):
        money.parse_amount(bad)


def test_money_minor_units_round_trip():
    assert money.to_minor("18.05", "EUR") == 1805
    assert money.from_minor(1805, "eur") == Decimal("18.05")
    assert money.to_minor("0.05", "EUR") == 5


def test_money_rejects_unsupported_currency():
    with pytest.raises(ValueError):
        money.to_minor("1.00", "XYZ")


def test_money_quantize_rounds_half_up_for_computed_values():
    assert money.format_amount(Decimal("10.005")) == "10.01"
    assert money.format_amount(Decimal("1.994")) == "1.99"


def test_frozen_clock_advances_and_formats_utc():
    c = FrozenClock("2027-01-15T10:00:00Z")
    assert utc_iso(c.now()) == "2027-01-15T10:00:00.000Z"
    expires = plus_seconds_iso(c, 900)
    assert not is_past(expires, c)
    c.advance(minutes=15)
    assert is_past(expires, c)
    assert parse_iso("2027-01-15T10:15:00+00:00") == c.now()


def test_parse_iso_rejects_naive_timestamps():
    with pytest.raises(ValueError):
        parse_iso("2027-01-15T10:00:00")


def test_frozen_clock_set_and_timedelta_kwargs():
    c = FrozenClock()
    c.advance(days=1, seconds=30)
    assert c.now() - parse_iso("2027-01-15T10:00:00Z") == timedelta(days=1, seconds=30)
    c.set("2030-01-01T00:00:00Z")
    assert c.now().year == 2030
