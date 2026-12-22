"""Rule-based intent parsing: budgets, quantities, destinations, attributes, keywords, categories."""

import pytest

from ashre.buyer.intent import ShoppingIntent, intent_to_search_args, parse_intent, stem
from ashre.protocol.models import SearchParams

# (text, expected fields) — only the listed fields are asserted.
TABLE = [
    ("waterproof jacket under €200, ship to Finland",
     dict(query="waterproof jacket", max_price="200.00", currency="EUR", ships_to="FI", category_hint="jackets",
          attributes={"waterproof": True})),
    ("waterproof jacket under 200 EUR to FI", dict(max_price="200.00", ships_to="FI", query="waterproof jacket")),
    ("below 200 EUR hiking boots", dict(max_price="200.00", query="hiking boots", category_hint="boots")),
    ("headlamp max 50", dict(max_price="50.00", query="headlamp", category_hint="headlamps")),
    ("headlamp ≤ 30", dict(max_price="30.00", query="headlamp")),
    ("tent between 20 and 40", dict(min_price="20.00", max_price="40.00", category_hint="tents")),
    ("red men's jacket from 100 to 150 eur",
     dict(min_price="100.00", max_price="150.00", attributes={"gender": "men", "color": "red"})),
    ("I need a multitool for less than 80 euros", dict(max_price="80.00", query="multitool", category_hint="multitools")),
    ("find me a 65W usb-c charger under $40",
     dict(max_price="40.00", currency="USD", attributes={"power_w": 65, "usb_c": True}, category_hint="chargers")),
    ("power bank 20,000 mAh under 49.90 eur shipped to the UK",
     dict(max_price="49.90", ships_to="GB", attributes={"capacity_mah": 20000}, category_hint="power-banks")),
    ("sleeping bag over 100 eur in Norway", dict(min_price="100.00", max_price=None, ships_to="NO",
                                                 category_hint="sleeping-bags")),
    ("headlamp 300 lumens under 40€", dict(max_price="40.00", attributes={"lumens": 300})),
    ("jacket 150 EUR", dict(max_price="150.00", query="jacket")),
    ("1,299.99 eur tent", dict(max_price="1299.99")),
    ("100 x 10k ohm resistors",
     dict(quantity=100, attributes={"resistance_ohm": 10000}, query="resistors", category_hint="resistors")),
    ("10 k ohm resistor x 100", dict(quantity=100, attributes={"resistance_ohm": 10000})),
    ("10kΩ resistor", dict(quantity=1, attributes={"resistance_ohm": 10000})),
    ("2 pairs of wool socks size 42", dict(quantity=2, attributes={"size": "42"}, query="wool socks",
                                           category_hint="socks")),
    ("three headlamps", dict(quantity=3, query="headlamps")),
    ("headlamp x2", dict(quantity=2, query="headlamp")),
    ("capacitors 100nF, 50 pcs", dict(quantity=50, attributes={"capacitance_uf": 0.1}, category_hint="capacitors")),
    ("qty: 5 usb cables 2m", dict(quantity=5, attributes={"length_m": 2}, category_hint="cables")),
    ("quantity 12 AA batteries rechargeable", dict(quantity=12, attributes={"rechargeable": True},
                                                   category_hint="batteries")),
    ("a pair of trekking boots EU 43 to DE", dict(quantity=1, ships_to="DE", attributes={"size": "43"})),
    ("USB-C power bank 20000mAh",
     dict(query="usb-c power bank", attributes={"capacity_mah": 20000, "usb_c": True}, category_hint="power-banks")),
    ("deliver to Germany a 2-person tent", dict(ships_to="DE", quantity=1, attributes={"capacity_persons": 2})),
    ("rain jacket size M ship to Sweden", dict(ships_to="SE", attributes={"size": "M"}, query="rain jacket")),
    ("ship it to denmark: insulated gloves", dict(ships_to="DK", attributes={"insulated": True}, category_hint="gloves")),
    ("hiking boots under 200 to FI", dict(ships_to="FI", max_price="200.00")),
    ("cheap tent", dict(query="tent", max_price=None, quantity=1)),
    ("Please find a waterproof shell jacket for Estonia", dict(ships_to="EE", query="waterproof shell jacket")),
]


@pytest.mark.parametrize("text,expected", TABLE, ids=[t for t, _ in TABLE])
def test_parse_intent_table(text, expected):
    intent = parse_intent(text)
    assert intent.raw == text
    for field, value in expected.items():
        assert getattr(intent, field) == value, f"{field}: {getattr(intent, field)!r} != {value!r}"


def test_table_has_at_least_25_phrasings():
    assert len(TABLE) >= 25


def test_defaults_apply_when_text_names_no_country_or_currency():
    intent = parse_intent("headlamp under 30", default_country="FI", default_currency="GBP")
    assert intent.ships_to == "FI" and intent.currency == "GBP" and intent.max_price == "30.00"
    explicit = parse_intent("headlamp under 30 eur to SE", default_country="FI", default_currency="GBP")
    assert explicit.ships_to == "SE" and explicit.currency == "EUR"


def test_lowercase_two_letter_words_are_not_mistaken_for_countries():
    intent = parse_intent("a jacket to go in the rain")
    assert intent.ships_to is None
    assert parse_intent("send it to fi").ships_to == "FI"  # explicit shipping verb accepts lowercase codes


def test_numbers_with_units_are_never_read_as_prices():
    intent = parse_intent("power bank over 20000mAh")
    assert intent.min_price is None and intent.attributes["capacity_mah"] == 20000
    intent = parse_intent("tent for up to 3 people")
    assert intent.max_price is None and intent.attributes["capacity_persons"] == 3


def test_stopwords_removed_and_keywords_deduplicated():
    intent = parse_intent("I would like to buy a really good jacket, a jacket please")
    assert intent.keywords == ["jacket"]
    assert intent.query == "jacket"


def test_inverted_range_is_normalised():
    intent = parse_intent("between 40 and 20 eur gloves")
    assert (intent.min_price, intent.max_price) == ("20.00", "40.00")


def test_describe_is_a_human_sentence():
    text = parse_intent("2 headlamps under 40 eur to FI").describe()
    assert text == "2 × headlamps up to 40.00 EUR, shipped to FI"


def test_stem_handles_common_plurals():
    assert [stem(w) for w in ("batteries", "boxes", "boots", "glass", "bus")] == ["battery", "box", "boot", "glass", "bus"]


def test_intent_to_search_args_is_valid_search_params():
    intent = parse_intent("waterproof jacket under €200, ship to Finland")
    args = intent_to_search_args(intent)
    assert args == {"query": "waterproof jacket", "max_price": "200.00", "ships_to": "FI", "in_stock": True,
                    "page_size": 20}
    SearchParams.model_validate(args)


def test_intent_to_search_args_drops_price_filters_across_currencies_and_clamps_page_size():
    intent = parse_intent("usb-c charger under $40")
    args = intent_to_search_args(intent, currency="EUR", page_size=500)
    assert "max_price" not in args and args["page_size"] == 50
    assert "category" not in args  # category hints are for ranking, never a vendor filter


def test_intent_to_search_args_includes_min_price_and_omits_empty_query():
    intent = ShoppingIntent(raw="", min_price="10", currency="EUR")
    args = intent_to_search_args(intent)
    assert args == {"in_stock": True, "page_size": 20, "min_price": "10.00"}


def test_shopping_intent_validates_money_country_and_currency():
    intent = ShoppingIntent(raw="x", max_price="200", ships_to="uk", currency="eur")
    assert intent.max_price == "200.00" and intent.ships_to == "GB" and intent.currency == "EUR"
    with pytest.raises(ValueError):
        ShoppingIntent(raw="x", currency="XYZ")
    with pytest.raises(ValueError):
        ShoppingIntent(raw="x", ships_to="Finland")
