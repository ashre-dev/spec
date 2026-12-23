"""Deterministic, explainable ranking of search hits across vendors.

Each ``Candidate`` (one vendor's search hit) gets a score in ``[0, 1]`` built from four weighted
parts, all reported in ``ScoreBreakdown`` so the console can show *why* an offer ranks where it
does:

======================  ======  ==============================================================
part                    weight  how
======================  ======  ==============================================================
relevance               0.45    vendor's own search score (normalised per vendor), keyword
                                overlap with name/summary/tags, and attribute matches
price_fit               0.25    cheaper within budget is better; **over budget is filtered out**
stock                   0.15    enough available for the requested quantity
verified                0.15    the vendor is registry-verified
======================  ======  ==============================================================

Ties break by unit price, then vendor id, then SKU, so the same inputs always produce the same
order.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from pydantic import BaseModel, Field, field_validator

from ..protocol import money
from ..protocol.models import AttributeValue
from .intent import ShoppingIntent, stem

WEIGHTS = {"relevance": 0.45, "price_fit": 0.25, "stock": 0.15, "verified": 0.15}
AT_LEAST_ATTRIBUTES = frozenset({"capacity_mah", "lumens", "capacity_persons", "power_w", "length_m"})
"""Attributes where more than requested still fits (a 26 800 mAh bank satisfies "20000mAh")."""


class Candidate(BaseModel):
    """One vendor's search hit for the intent (``product`` is a ``ProductSummary`` as a dict)."""

    vendor_id: str
    vendor_name: str
    verified: bool
    product: dict[str, Any]
    quantity: int = Field(default=1, ge=1)

    @field_validator("product", mode="before")
    @classmethod
    def _product(cls, v: Any) -> Any:
        return v.model_dump(mode="json") if isinstance(v, BaseModel) else v

    @property
    def sku(self) -> str:
        return str(self.product.get("sku", ""))

    @property
    def name(self) -> str:
        return str(self.product.get("name", ""))

    @property
    def currency(self) -> str:
        return str(self.product.get("currency", ""))

    @property
    def unit_price(self) -> Decimal:
        try:
            return money.parse_amount(str(self.product.get("price", "0")))
        except ValueError:
            return Decimal("0.00")

    @property
    def line_total(self) -> str:
        return money.format_amount(self.unit_price * self.quantity)

    @property
    def available(self) -> int:
        try:
            return int(self.product.get("available", 0) or 0)
        except (TypeError, ValueError):
            return 0


class ScoreBreakdown(BaseModel):
    """Why a candidate scored what it did. Every part is in ``[0, 1]``; ``total`` is weighted."""

    relevance: float
    vendor_score: float | None
    keyword_overlap: float
    attribute_match: float
    category_match: bool
    price_fit: float
    stock: float
    verified: float
    total: float
    reasons: list[str] = Field(default_factory=list)


class ScoredCandidate(BaseModel):
    """A ranked offer."""

    rank: int
    score: float
    candidate: Candidate
    breakdown: ScoreBreakdown

    @property
    def vendor_id(self) -> str:
        return self.candidate.vendor_id

    @property
    def sku(self) -> str:
        return self.candidate.sku


# --------------------------------------------------------------------------- scoring parts


def _text_stems(product: dict[str, Any]) -> set[str]:
    parts: list[str] = [str(product.get(k) or "") for k in ("name", "summary", "category", "brand", "description")]
    parts.extend(str(t) for t in product.get("tags") or [])
    for key, value in (product.get("attributes") or {}).items():
        parts.append(str(key))
        if isinstance(value, str):
            parts.append(value)
    text = " ".join(parts).lower().replace("_", " ")
    words = "".join(c if c.isalnum() or c == "-" else " " for c in text).split()
    out: set[str] = set()
    for w in words:
        out.add(stem(w))
        if "-" in w:  # "usb-c" also counts as "usb" + "c"; "rain-jacket" as "rain" + "jacket"
            out.update(stem(p) for p in w.split("-") if p)
    return out


def keyword_overlap(intent: ShoppingIntent, product: dict[str, Any]) -> float:
    """Fraction of the intent's keywords found in the product text (plural-insensitive)."""
    if not intent.keywords:
        return 0.0
    stems = _text_stems(product)
    hits = sum(1 for k in intent.keywords if stem(k) in stems)
    return hits / len(intent.keywords)


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _attribute_score(key: str, wanted: AttributeValue, product: dict[str, Any], stems: set[str]) -> float:
    attrs = product.get("attributes") or {}
    have = attrs.get(key)
    if isinstance(wanted, bool):
        if isinstance(have, bool):
            return 1.0 if have == wanted else 0.0
        if have is None:  # fall back to the text: "waterproof" in name/tags
            return 1.0 if stem(key.replace("_", "-")) in stems or stem(key.split("_")[0]) in stems else 0.0
        return 1.0 if str(have).lower() in ("true", "yes", "1") else 0.0
    if isinstance(wanted, (int, float)):
        w, h = _as_decimal(wanted), _as_decimal(have)
        if w is None or h is None:
            return 0.0
        if w == 0:
            return 1.0 if h == 0 else 0.0
        if abs(h - w) <= abs(w) * Decimal("0.01"):
            return 1.0
        if key in AT_LEAST_ATTRIBUTES and h > w:
            return 0.6
        return 0.0
    wanted_s = str(wanted).strip().lower()
    if have is None:
        have = attrs.get(f"{key}s")  # "size" may be published as "sizes": "S,M,L"
    if have is None:
        return 1.0 if wanted_s in stems else 0.0
    options = {o.strip().lower() for o in str(have).replace("/", ",").replace(";", ",").split(",")}
    return 1.0 if wanted_s in options else 0.0


def attribute_match(intent: ShoppingIntent, product: dict[str, Any]) -> float:
    """Mean match over the intent's attributes (``1.0`` when the intent has none)."""
    if not intent.attributes:
        return 1.0
    stems = _text_stems(product)
    scores = [_attribute_score(k, v, product, stems) for k, v in intent.attributes.items()]
    return sum(scores) / len(scores)


def category_matches(intent: ShoppingIntent, product: dict[str, Any]) -> bool:
    if not intent.category_hint:
        return False
    hint = {stem(p) for p in intent.category_hint.split("-")}
    cat = {stem(p) for p in str(product.get("category") or "").lower().split("-") if p}
    return bool(hint & cat)


def filter_reason(intent: ShoppingIntent, candidate: Candidate) -> str | None:
    """Why ``candidate`` must not be offered at all, or None if it may be ranked.

    Budget compares the **unit** price with ``max_price``/``min_price`` (the same semantics as
    the vendor-side ``search_products`` price filters). v0.2 does no currency conversion, so when
    the shopper set a budget, prices in another currency are filtered out (R1-24); without a budget
    they are ranked and marked "not comparable".
    """
    status = str(candidate.product.get("status", "active"))
    if status == "discontinued":
        return "discontinued"
    if candidate.currency != intent.currency and (intent.max_price is not None or intent.min_price is not None):
        return f"priced in {candidate.currency}; the budget is in {intent.currency}"
    if candidate.currency == intent.currency:
        price = candidate.unit_price
        if intent.max_price is not None and price > Decimal(intent.max_price):
            return f"over budget ({price} > {intent.max_price} {intent.currency})"
        if intent.min_price is not None and price < Decimal(intent.min_price):
            return f"under minimum price ({price} < {intent.min_price} {intent.currency})"
    return None


# --------------------------------------------------------------------------- ranking


def _score(intent: ShoppingIntent, c: Candidate, vendor_norm: float | None, cheapest: Decimal | None) -> ScoreBreakdown:
    reasons: list[str] = []
    kw = keyword_overlap(intent, c.product)
    attr = attribute_match(intent, c.product)
    cat = category_matches(intent, c.product)

    if vendor_norm is None:
        relevance = 0.7 * kw + 0.3 * attr if intent.attributes else kw
    elif intent.attributes:
        relevance = 0.4 * vendor_norm + 0.4 * kw + 0.2 * attr
    else:
        relevance = 0.5 * vendor_norm + 0.5 * kw
    if cat:
        relevance = min(1.0, relevance + 0.05)
    if intent.keywords:
        reasons.append(f"matches {round(kw * len(intent.keywords))}/{len(intent.keywords)} keywords")
    if intent.attributes:
        reasons.append(f"attributes match {attr:.0%}")

    price = c.unit_price
    if c.currency != intent.currency:
        price_fit = 0.5
        reasons.append(f"priced in {c.currency}, not comparable with a {intent.currency} budget")
    elif intent.max_price is not None and Decimal(intent.max_price) > 0:
        price_fit = 1.0 - 0.5 * float(price / Decimal(intent.max_price))
        reasons.append(f"{price} {c.currency} is within the {intent.max_price} budget")
    elif cheapest is not None and price > 0:
        price_fit = float(cheapest / price)
        reasons.append(f"{price} {c.currency}" + (" is the lowest price" if price == cheapest else ""))
    else:
        price_fit = 1.0
    price_fit = max(0.0, min(1.0, price_fit))

    available = c.available
    if available >= c.quantity:
        stock = 1.0
        reasons.append(f"{available} in stock")
    elif available > 0:
        stock = 0.3
        reasons.append(f"only {available} in stock for {c.quantity} requested")
    else:
        stock = 0.0
        reasons.append("out of stock")

    verified = 1.0 if c.verified else 0.0
    reasons.append("registry-verified vendor" if c.verified else "vendor not verified")

    total = (WEIGHTS["relevance"] * relevance + WEIGHTS["price_fit"] * price_fit
             + WEIGHTS["stock"] * stock + WEIGHTS["verified"] * verified)
    return ScoreBreakdown(
        relevance=round(relevance, 6), vendor_score=None if vendor_norm is None else round(vendor_norm, 6),
        keyword_overlap=round(kw, 6), attribute_match=round(attr, 6), category_match=cat,
        price_fit=round(price_fit, 6), stock=stock, verified=verified, total=round(total, 6), reasons=reasons,
    )


def rank_candidates(
    intent: ShoppingIntent,
    candidates: Iterable[Candidate],
    *,
    limit: int = 5,
    per_vendor: int | None = None,
) -> list[ScoredCandidate]:
    """Rank ``candidates`` for ``intent``: filter (budget, discontinued), score, sort, cut.

    Duplicate ``(vendor_id, sku)`` hits keep the first. ``per_vendor`` caps offers per vendor so
    a cross-vendor comparison is not crowded out by one large catalog.
    """
    seen: set[tuple[str, str]] = set()
    kept: list[Candidate] = []
    for c in candidates:
        key = (c.vendor_id, c.sku)
        if key in seen or filter_reason(intent, c) is not None:
            continue
        seen.add(key)
        kept.append(c)

    # Vendor scores are not comparable across vendors: normalise by each vendor's best score.
    best: dict[str, float] = {}
    for c in kept:
        s = c.product.get("score")
        if isinstance(s, (int, float)) and not isinstance(s, bool) and s > 0:
            best[c.vendor_id] = max(best.get(c.vendor_id, 0.0), float(s))
    same_currency = [c.unit_price for c in kept if c.currency == intent.currency and c.unit_price > 0]
    cheapest = min(same_currency) if same_currency else None

    scored: list[tuple[ScoreBreakdown, Candidate]] = []
    for c in kept:
        s = c.product.get("score")
        norm = None
        if c.vendor_id in best and isinstance(s, (int, float)) and not isinstance(s, bool):
            norm = max(0.0, min(1.0, float(s) / best[c.vendor_id]))
        scored.append((_score(intent, c, norm, cheapest), c))

    scored.sort(key=lambda t: (-t[0].total, t[1].unit_price, t[1].vendor_id, t[1].sku))

    out: list[ScoredCandidate] = []
    per: dict[str, int] = {}
    for breakdown, c in scored:
        if per_vendor is not None and per.get(c.vendor_id, 0) >= per_vendor:
            continue
        per[c.vendor_id] = per.get(c.vendor_id, 0) + 1
        out.append(ScoredCandidate(rank=len(out) + 1, score=breakdown.total, candidate=c, breakdown=breakdown))
        if len(out) >= limit:
            break
    return out
