"""Rule-based shopping intent parser (offline, deterministic, no LLM).

Turns a shopper's sentence into a structured ``ShoppingIntent``::

    >>> i = parse_intent("waterproof jacket under €200, ship to Finland")
    >>> (i.query, i.max_price, i.currency, i.ships_to, i.attributes)
    ('waterproof jacket', '200.00', 'EUR', 'FI', {'waterproof': True})

Extraction order matters and is fixed: normalise text → price constraints → ship-to country →
attributes (units such as ``mAh``/``Ω``/``lm``) → quantity → keywords (stopwords removed) →
category hint. Each step removes the span it consumed so later steps do not re-read it (``10k
ohm`` is an attribute, never a quantity; ``under 200`` is a price, never a quantity).

``ClaudeAdvisor.parse_intent`` (``ashre.buyer.llm``) is an optional enhancement; this parser is
always the fallback.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..protocol import money
from ..protocol.models import AttributeValue, SearchParams

# --------------------------------------------------------------------------- vocabulary

COUNTRIES: dict[str, str] = {
    # Nordics and Baltics
    "finland": "FI", "suomi": "FI", "sweden": "SE", "sverige": "SE", "norway": "NO", "norge": "NO",
    "denmark": "DK", "danmark": "DK", "iceland": "IS", "estonia": "EE", "eesti": "EE", "latvia": "LV",
    "lithuania": "LT",
    # Rest of the EU / Europe
    "germany": "DE", "deutschland": "DE", "france": "FR", "netherlands": "NL", "the netherlands": "NL",
    "holland": "NL", "belgium": "BE", "luxembourg": "LU", "austria": "AT", "switzerland": "CH",
    "poland": "PL", "czechia": "CZ", "czech republic": "CZ", "slovakia": "SK", "slovenia": "SI",
    "hungary": "HU", "croatia": "HR", "romania": "RO", "bulgaria": "BG", "greece": "GR", "spain": "ES",
    "portugal": "PT", "italy": "IT", "ireland": "IE",
    # UK
    "united kingdom": "GB", "the united kingdom": "GB", "the uk": "GB", "uk": "GB", "great britain": "GB",
    "britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB",
}
ISO_CODES: frozenset[str] = frozenset(COUNTRIES.values())
CODE_ALIASES = {"UK": "GB"}

CURRENCY_TOKENS: dict[str, str] = {
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "$": "USD", "usd": "USD", "dollar": "USD", "dollars": "USD",
    "£": "GBP", "gbp": "GBP", "pound": "GBP", "pounds": "GBP",
    "₹": "INR", "inr": "INR", "rupee": "INR", "rupees": "INR", "rs": "INR",
}

NUMBER_WORDS: dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "fifty": 50, "hundred": 100,
    "a dozen": 12, "dozen": 12, "a couple of": 2, "a couple": 2, "a pair of": 1, "a few": 3,
}

STOPWORDS: frozenset[str] = frozenset("""
    a an the i me my we our us you your it its this that these those some any and or but of for with
    without in on at by from to into need needs want wants wanted would like looking look find search
    searching get buy buying order purchase purchasing show give please can could should will shall
    must may might do does just also really very something anything which what who whom where when
    how is are am be been being have has had new good best great nice decent cheap cheapest affordable
    quality item items product products thing things one ones pair pairs piece pieces pcs unit units
    pack packs set sets qty quantity price priced cost costs costing budget total max maximum min minimum
    around about approx approximately than less more most up under below over above within between
    least ship ships shipped shipping deliver delivered delivery send sent sending country there here
    eur euro euros usd dollar dollars gbp pound pounds inr rupee rupees rs x size sized
""".split())

CATEGORY_HINTS: list[tuple[tuple[str, ...], str]] = [
    # multi-word phrases first (matched on stemmed tokens, so plurals work)
    (("power", "bank"), "power-banks"),
    (("powerbank",), "power-banks"),
    (("sleeping", "bag"), "sleeping-bags"),
    (("sleeping", "pad"), "sleeping-pads"),
    (("head", "lamp"), "headlamps"),
    (("rain", "jacket"), "jackets"),
    (("multi", "tool"), "multitools"),
    (("dev", "board"), "dev-boards"),
    (("development", "board"), "dev-boards"),
    # single words
    (("jacket",), "jackets"), (("parka",), "jackets"), (("anorak",), "jackets"), (("raincoat",), "jackets"),
    (("shell",), "jackets"), (("coat",), "jackets"),
    (("boot",), "boots"), (("shoe",), "footwear"), (("sneaker",), "footwear"), (("sandal",), "footwear"),
    (("tent",), "tents"), (("shelter",), "tents"), (("tarp",), "tents"),
    (("headlamp",), "headlamps"), (("headtorch",), "headlamps"), (("flashlight",), "lighting"),
    (("lantern",), "lighting"), (("torch",), "lighting"),
    (("backpack",), "backpacks"), (("rucksack",), "backpacks"), (("daypack",), "backpacks"),
    (("glove",), "gloves"), (("mitten",), "gloves"), (("sock",), "socks"), (("hat",), "headwear"),
    (("beanie",), "headwear"), (("stove",), "stoves"), (("multitool",), "multitools"), (("knife",), "knives"),
    (("knive",), "knives"),
    (("resistor",), "resistors"), (("capacitor",), "capacitors"), (("inductor",), "inductors"),
    (("diode",), "diodes"), (("transistor",), "transistors"), (("led",), "leds"),
    (("cable",), "cables"), (("charger",), "chargers"), (("adapter",), "adapters"),
    (("battery",), "batteries"), (("connector",), "connectors"), (("header",), "connectors"),
    (("microcontroller",), "microcontrollers"), (("arduino",), "dev-boards"), (("sensor",), "sensors"),
    (("breadboard",), "prototyping"), (("solder",), "tools"),
]

BOOLEAN_ATTRIBUTES: dict[str, str] = {
    "waterproof": "waterproof", "water-proof": "waterproof", "windproof": "windproof",
    "insulated": "insulated", "rechargeable": "rechargeable", "wireless": "wireless",
    "breathable": "breathable", "ultralight": "ultralight", "lightweight": "lightweight",
    "usb-c": "usb_c", "usbc": "usb_c",
}

COLORS = frozenset("black white red blue green yellow orange grey gray navy olive purple pink brown".split())

SIZE_LETTERS = ("xxxl", "xxl", "xl", "xxs", "xs", "s", "m", "l")

# --------------------------------------------------------------------------- model


class ShoppingIntent(BaseModel):
    """What the shopper wants, in a form the buyer agent can act on."""

    raw: str
    query: str = ""
    keywords: list[str] = Field(default_factory=list)
    category_hint: str | None = None
    max_price: str | None = None
    min_price: str | None = None
    currency: str = "EUR"
    quantity: int = Field(default=1, ge=1, le=100000)
    ships_to: str | None = None
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)

    @field_validator("max_price", "min_price", mode="before")
    @classmethod
    def _money(cls, v: Any) -> Any:
        return None if v is None else money.normalize(v)

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, v: Any) -> Any:
        return money.check_currency(v)

    @field_validator("ships_to", mode="before")
    @classmethod
    def _country(cls, v: Any) -> Any:
        if v is None:
            return None
        code = CODE_ALIASES.get(str(v).strip().upper(), str(v).strip().upper())
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise ValueError("ships_to must be an ISO 3166-1 alpha-2 code")
        return code

    @property
    def max_price_decimal(self) -> Decimal | None:
        return Decimal(self.max_price) if self.max_price is not None else None

    @property
    def min_price_decimal(self) -> Decimal | None:
        return Decimal(self.min_price) if self.min_price is not None else None

    def describe(self) -> str:
        """A short human sentence summarising the intent (for event summaries)."""
        parts = [f"{self.quantity} × " if self.quantity > 1 else "", self.query or "anything"]
        if self.min_price and self.max_price:
            parts.append(f" between {self.min_price} and {self.max_price} {self.currency}")
        elif self.max_price:
            parts.append(f" up to {self.max_price} {self.currency}")
        elif self.min_price:
            parts.append(f" from {self.min_price} {self.currency}")
        if self.ships_to:
            parts.append(f", shipped to {self.ships_to}")
        return "".join(parts)


# --------------------------------------------------------------------------- regex building blocks

_NUM = r"\d+(?:[.,]\d+)*"
_CUR = r"(?:€|\$|£|₹|eur|euros?|usd|dollars?|gbp|pounds?|inr|rupees?|rs\.?)"
# Units that mean a number is a quantity or an attribute, not money ("2 pairs", "20000mAh").
_UNIT_AFTER = (
    r"(?:x\b|pcs\b|pieces?\b|units?\b|pairs?\b|packs?\b|items?\b|sets?\b|mah\b|wh\b|w\b|v\b|a\b|l\b|"
    r"lm\b|lumens?\b|kg\b|g\b|mm\b|cm\b|m\b|k\b|ohms?\b|%|gb\b|tb\b|person\b|people\b|p\b|man\b)"
)
# Also refuse a partial number (backtracking "20000" to "2000").
_NOT_MONEY = rf"(?!\d|[.,]\d|\s*-?\s*{_UNIT_AFTER})"
_AMOUNT = rf"(?P<c1>{_CUR})?\s*(?P<n>{_NUM}){_NOT_MONEY}(?:\s*(?P<c2>{_CUR})(?![a-z]))?"

_RANGE_RE = re.compile(
    rf"\b(?:between|from)\s+(?P<a_c1>{_CUR})?\s*(?P<a>{_NUM})(?:\s*(?P<a_c2>{_CUR})(?![a-z]))?\s*(?:and|to|-)\s*"
    rf"(?P<b_c1>{_CUR})?\s*(?P<b>{_NUM}){_NOT_MONEY}(?:\s*(?P<b_c2>{_CUR})(?![a-z]))?"
)
_MAX_RE = re.compile(
    r"(?:\b(?:under|below|less than|cheaper than|no more than|not more than|at most|up to|max(?:imum)?|"
    r"within|budget(?: of)?|for less than)\b|<=|<)\s*:?\s*" + _AMOUNT
)
_MIN_RE = re.compile(
    r"(?:\b(?:over|above|more than|at least|min(?:imum)?|starting at)\b|>=|>)\s*:?\s*" + _AMOUNT
)
_BARE_MONEY_RE = re.compile(
    rf"(?<![a-z])(?P<c1>{_CUR})\s*(?P<n>{_NUM})(?![\d.,])|(?<![\w.,])(?P<n2>{_NUM})\s*(?P<c2>{_CUR})(?![a-z])"
)

_COUNTRY_NAMES = sorted(COUNTRIES, key=len, reverse=True)
_COUNTRY_NAME_ALT = "|".join(re.escape(n) for n in _COUNTRY_NAMES)
_SHIP_VERB = r"(?:ship(?:ped|ping|s)?|deliver(?:ed|y|s)?|send|sent|post(?:ed)?|dispatch(?:ed)?)"
_SHIP_VERB_RE = re.compile(
    rf"\b{_SHIP_VERB}\s+(?:it\s+|them\s+|this\s+)?(?:to|in(?:to)?)\s+(?P<dest>{_COUNTRY_NAME_ALT}|[a-z]{{2}})\b"
)
_TO_NAME_RE = re.compile(rf"\b(?:to|in|for)\s+(?P<dest>{_COUNTRY_NAME_ALT})\b")
_TO_CODE_RE = re.compile(r"\b(?:[Tt]o|[Ii]n)\s+(?P<dest>[A-Z]{2})\b")  # applied to the original-case text

_MAH_RE = re.compile(r"(?P<n>\d+(?:[.,]\d+)*)\s*(?P<k>k)?\s*mah\b")
_OHM_RE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*(?P<p>k|m|meg)?\s*ohms?\b")
_FARAD_RE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*(?P<p>p|n|u|µ|μ)f\b")
_VOLT_RE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*v(?:olts?)?\b")
_WATT_RE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*w(?:atts?)?\b")
_LUMEN_RE = re.compile(r"(?P<n>\d+)\s*(?:lm|lumens?)\b")
_PERSON_RE = re.compile(r"(?P<n>\d+|one|two|three|four|five|six)\s*-?\s*(?:person|people|p|man)\b(?!\s*'s)")
_LENGTH_RE = re.compile(r"(?P<n>\d+(?:\.\d+)?)\s*(?P<u>m|cm|mm)\b")
_SIZE_RE = re.compile(r"\bsize\s*:?\s*(?P<s>xxxl|xxl|xl|xxs|xs|s|m|l|\d{1,2}(?:[.,]5)?)\b")
_EU_SIZE_RE = re.compile(r"\beu\s*(?P<s>\d{2}(?:[.,]5)?)\b")
_GENDER_RE = re.compile(r"\b(?P<g>men'?s|mens|women'?s|womens|ladies|kids'?|children'?s|unisex)\b")

_QTY_X_BEFORE_RE = re.compile(r"(?<![\w.])(?P<n>\d+)\s*(?:x|×)(?=\s|$)")
_QTY_X_AFTER_RE = re.compile(r"(?:^|\s)(?:x|×)\s*(?P<n>\d+)\b")
_QTY_UNIT_RE = re.compile(
    r"(?<![\w.])(?P<n>\d+)\s*(?:pcs|pieces?|units?|pairs?|packs?|sets?|items?|of)\b"
)
_QTY_LABEL_RE = re.compile(r"\b(?:qty|quantity|count)\s*[:=]?\s*(?P<n>\d+)\b")
_QTY_WORD_RE = re.compile(
    r"\b(?P<w>" + "|".join(re.escape(w) for w in sorted(NUMBER_WORDS, key=len, reverse=True)) + r")\b"
)
_QTY_LEADING_RE = re.compile(r"(?:^|\s)(?P<n>\d{1,5})\s+(?=[a-z])")

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-+'][a-z0-9]+)*")


# --------------------------------------------------------------------------- helpers


def _parse_number(text: str) -> Decimal | None:
    """Parse ``200``, ``1,299.99``, ``1.299,99``, ``19,90``; None when not a number."""
    s = text.strip()
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _money_str(value: Decimal | None) -> str | None:
    if value is None or value < 0:
        return None
    return money.format_amount(value)


def _currency_of(*tokens: str | None) -> str | None:
    for t in tokens:
        if t:
            code = CURRENCY_TOKENS.get(t.rstrip(".").strip())
            if code:
                return code
    return None


def _blank(text: str, span: tuple[int, int]) -> str:
    """Replace ``span`` with spaces so later regexes cannot re-read it (offsets stay valid)."""
    start, end = span
    return text[:start] + " " * (end - start) + text[end:]


def stem(word: str) -> str:
    """Light English plural stemmer used for keyword matching (``batteries`` → ``battery``)."""
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("ches", "shes", "sses", "xes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _normalise(text: str) -> str:
    t = text.lower()
    for a, b in (("≤", " <= "), ("≥", " >= "), ("×", " x "), ("ω", " ohm "), ("Ω".lower(), " ohm "),
                 ("–", "-"), ("—", "-"), ("’", "'"), ("€", " € "), ("£", " £ "), ("₹", " ₹ ")):
        t = t.replace(a, b)
    t = t.replace("$", " $ ")
    t = re.sub(r"(?<=\d)\s*k\s*(?=ohm)", "k ", t)  # "10kohm" → "10k ohm"
    return re.sub(r"[ \t\r\n]+", " ", t).strip()


# --------------------------------------------------------------------------- extraction steps


def _extract_prices(work: str) -> tuple[str, Decimal | None, Decimal | None, str | None]:
    min_p = max_p = None
    currency = None
    m = _RANGE_RE.search(work)
    if m:
        a, b = _parse_number(m["a"]), _parse_number(m["b"])
        if a is not None and b is not None:
            min_p, max_p = min(a, b), max(a, b)
            currency = _currency_of(m["a_c1"], m["a_c2"], m["b_c1"], m["b_c2"])
            work = _blank(work, m.span())
    if max_p is None:
        m = _MAX_RE.search(work)
        if m and (v := _parse_number(m["n"])) is not None:
            max_p = v
            currency = currency or _currency_of(m["c1"], m["c2"])
            work = _blank(work, m.span())
    if min_p is None:
        m = _MIN_RE.search(work)
        if m and (v := _parse_number(m["n"])) is not None:
            min_p = v
            currency = currency or _currency_of(m["c1"], m["c2"])
            work = _blank(work, m.span())
    if max_p is None and min_p is None:
        m = _BARE_MONEY_RE.search(work)
        if m:
            v = _parse_number(m["n"] or m["n2"])
            if v is not None:
                max_p = v
                currency = _currency_of(m["c1"], m["c2"])
                work = _blank(work, m.span())
    if min_p is not None and max_p is not None and min_p > max_p:
        min_p, max_p = max_p, min_p
    return work, min_p, max_p, currency


def _extract_country(work: str, original_lower_aligned: str) -> tuple[str, str | None]:
    m = _SHIP_VERB_RE.search(work)
    if m:
        dest = m["dest"]
        code = COUNTRIES.get(dest) or CODE_ALIASES.get(dest.upper(), dest.upper())
        if code in ISO_CODES:
            return _blank(work, m.span()), code
    m = _TO_NAME_RE.search(work)
    if m:
        return _blank(work, m.span()), COUNTRIES[m["dest"]]
    m = _TO_CODE_RE.search(original_lower_aligned)
    if m:
        code = CODE_ALIASES.get(m["dest"], m["dest"])
        if code in ISO_CODES:
            return _blank(work, m.span()), code
    return work, None


def _extract_attributes(work: str) -> tuple[str, dict[str, AttributeValue]]:
    attrs: dict[str, AttributeValue] = {}

    def take(regex: re.Pattern[str], fn) -> None:
        nonlocal work
        m = regex.search(work)
        if m:
            value = fn(m)
            if value is not None:
                key, val = value
                attrs[key] = val
                work = _blank(work, m.span())

    def mah(m: re.Match[str]):
        n = _parse_number(m["n"])
        if n is None:
            return None
        return "capacity_mah", int(n * (1000 if m["k"] else 1))

    def ohm(m: re.Match[str]):
        mult = {"k": 1_000, "m": 1_000_000, "meg": 1_000_000}.get(m["p"] or "", 1)
        return "resistance_ohm", _number(Decimal(m["n"]) * mult)

    def farad(m: re.Match[str]):
        scale = {"p": Decimal("0.000001"), "n": Decimal("0.001"), "u": Decimal(1), "µ": Decimal(1), "μ": Decimal(1)}
        return "capacitance_uf", _number((Decimal(m["n"]) * scale[m["p"]]).normalize())

    def person(m: re.Match[str]):
        raw = m["n"]
        n = int(raw) if raw.isdigit() else NUMBER_WORDS[raw]
        return "capacity_persons", n

    def length(m: re.Match[str]):
        factor = {"m": Decimal(1), "cm": Decimal("0.01"), "mm": Decimal("0.001")}[m["u"]]
        return "length_m", _number((Decimal(m["n"]) * factor).normalize())

    take(_MAH_RE, mah)
    take(_OHM_RE, ohm)
    take(_FARAD_RE, farad)
    take(_LUMEN_RE, lambda m: ("lumens", int(m["n"])))
    take(_PERSON_RE, person)
    take(_VOLT_RE, lambda m: ("voltage_v", _number(Decimal(m["n"]))))
    take(_WATT_RE, lambda m: ("power_w", _number(Decimal(m["n"]))))
    take(_SIZE_RE, lambda m: ("size", m["s"].upper().replace(",", ".")))
    if "size" not in attrs:
        take(_EU_SIZE_RE, lambda m: ("size", m["s"].replace(",", ".")))
    take(_LENGTH_RE, length)
    m = _GENDER_RE.search(work)
    if m:
        g = m["g"].replace("'", "")
        attrs["gender"] = {"mens": "men", "womens": "women", "ladies": "women", "kids": "kids",
                           "childrens": "kids", "unisex": "unisex"}.get(g, g)
        work = _blank(work, m.span())
    for token in _TOKEN_RE.findall(work):
        if token in BOOLEAN_ATTRIBUTES:
            attrs[BOOLEAN_ATTRIBUTES[token]] = True  # flags stay in the text: they are good search terms
        elif token in COLORS:
            attrs.setdefault("color", "grey" if token == "gray" else token)
    return work, attrs


def _extract_quantity(work: str) -> tuple[str, int | None]:
    for regex in (_QTY_LABEL_RE, _QTY_X_BEFORE_RE, _QTY_X_AFTER_RE, _QTY_UNIT_RE):
        m = regex.search(work)
        if m:
            n = int(m["n"])
            if 1 <= n <= 100000:
                return _blank(work, m.span()), n
    m = _QTY_WORD_RE.search(work)
    if m:
        n = NUMBER_WORDS[m["w"]]
        work = _blank(work, m.span())
        # "two pairs" / "three packs": the unit word is dropped later as a stopword
        return work, n
    m = _QTY_LEADING_RE.search(work)
    if m:
        n = int(m["n"])
        if 1 <= n <= 10000:
            return _blank(work, m.span("n")), n
    return work, None


def _category_hint(stems: list[str]) -> str | None:
    for phrase, category in CATEGORY_HINTS:
        k = len(phrase)
        for i in range(len(stems) - k + 1):
            if tuple(stems[i:i + k]) == phrase:
                return category
    return None


# --------------------------------------------------------------------------- public API


def parse_intent(text: str, *, default_country: str | None = None, default_currency: str = "EUR") -> ShoppingIntent:
    """Parse a shopper's request into a ``ShoppingIntent`` (rule-based, never raises on wording).

    ``default_country`` applies when the text names no destination; ``default_currency`` when it
    names no currency.
    """
    raw = text or ""
    work = _normalise(raw)
    # A lower-cased copy with the same offsets but original letter case, for "to FI"-style codes.
    case_aligned = _normalise_keep_case(raw)

    work, min_p, max_p, currency = _extract_prices(work)
    work, ships_to = _extract_country(work, _blank_like(case_aligned, work))
    work, attrs = _extract_attributes(work)
    work, quantity = _extract_quantity(work)

    tokens = [t.strip("'") for t in _TOKEN_RE.findall(work)]
    keywords: list[str] = []
    for t in tokens:
        if t in STOPWORDS or t in CURRENCY_TOKENS or t.isdigit() or len(t) < 2 and not t.isdigit():
            continue
        if t.endswith("'s"):
            t = t[:-2]
        if t not in keywords:
            keywords.append(t)
    stems = [stem(t) for t in keywords]
    category = _category_hint(stems)
    query = " ".join(keywords)[:200].strip()

    return ShoppingIntent(
        raw=raw,
        query=query,
        keywords=keywords,
        category_hint=category,
        max_price=_money_str(max_p),
        min_price=_money_str(min_p),
        currency=currency or default_currency,
        quantity=quantity or 1,
        ships_to=ships_to or default_country,
        attributes=attrs,
    )


def _normalise_keep_case(text: str) -> str:
    """``_normalise`` without lower-casing (same replacements, so offsets line up)."""
    t = text
    for a, b in (("≤", " <= "), ("≥", " >= "), ("×", " x "), ("Ω", " ohm "), ("ω", " ohm "),
                 ("–", "-"), ("—", "-"), ("’", "'"), ("€", " € "), ("£", " £ "), ("₹", " ₹ ")):
        t = t.replace(a, b)
    t = t.replace("$", " $ ")
    t = re.sub(r"(?<=\d)\s*[kK]\s*(?=[oO][hH][mM])", "k ", t)
    return re.sub(r"[ \t\r\n]+", " ", t).strip()


def _blank_like(original: str, work: str) -> str:
    """Original-case text with the spans already blanked in ``work`` blanked too."""
    if len(original) != len(work):
        return work  # offsets diverged (unusual unicode); fall back to the lower-case text
    return "".join(" " if w == " " else o for o, w in zip(original, work))


def intent_to_search_args(
    intent: ShoppingIntent,
    *,
    page_size: int = 20,
    currency: str | None = None,
    in_stock: bool = True,
) -> dict[str, Any]:
    """``search_products`` arguments for ``intent`` (validated against ``SearchParams``).

    Price filters are dropped when ``currency`` (the vendor's currency) differs from the intent's,
    since v0.2 does no currency conversion. Category hints are deliberately **not** sent as a
    filter: vendor category slugs vary, and a wrong slug would hide every result. They are used
    for ranking instead.
    """
    args: dict[str, Any] = {"in_stock": in_stock, "page_size": max(1, min(page_size, 50))}
    if intent.query:
        args["query"] = intent.query[:200]
    same_currency = currency is None or currency.upper() == intent.currency
    if same_currency and intent.max_price is not None:
        args["max_price"] = intent.max_price
    if same_currency and intent.min_price is not None:
        args["min_price"] = intent.min_price
    if intent.ships_to:
        args["ships_to"] = intent.ships_to
    SearchParams.model_validate(args)
    return args
