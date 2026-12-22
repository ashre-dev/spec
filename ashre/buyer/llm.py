"""Optional Claude advisor: richer intent parsing and a plain-language explanation of offers.

Off unless configured: ``ClaudeAdvisor(client=...)`` with an explicit Anthropic client, or
``ClaudeAdvisor()`` / ``ClaudeAdvisor.from_env()`` when ``ANTHROPIC_API_KEY`` is set. Every
failure (no key, API or network error, refusal, truncated output, bad JSON, invalid values)
returns ``None`` so callers fall back to the deterministic rule-based path (``parse_intent``,
``rank_candidates`` reasons). The advisor never decides anything that moves money: it only
proposes an intent and explains a ranking the deterministic code already produced.

Requests use ``claude-opus-5-5`` with structured outputs (``output_config.format``) for intent
parsing, low effort (simple extraction), and server-side refusal fallbacks enabled by default
(``refusal_fallback=False`` turns them off).
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from typing import Any, Sequence

import anthropic
from pydantic import ValidationError

from .intent import ShoppingIntent, parse_intent
from .ranking import ScoredCandidate

log = logging.getLogger("ashre.buyer.llm")

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

INTENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Short product search query, e.g. 'waterproof jacket'."},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "category_hint": {"anyOf": [{"type": "string"}, {"type": "null"}],
                          "description": "Plural lowercase slug such as 'jackets', 'power-banks', 'resistors'."},
        "max_price": {"anyOf": [{"type": "string"}, {"type": "null"}],
                      "description": "Maximum unit price as a decimal string, e.g. '200.00'."},
        "min_price": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "currency": {"anyOf": [{"type": "string", "enum": ["EUR", "USD", "GBP", "INR"]}, {"type": "null"}]},
        "quantity": {"type": "integer"},
        "ships_to": {"anyOf": [{"type": "string"}, {"type": "null"}],
                     "description": "ISO 3166-1 alpha-2 destination country, e.g. 'FI'."},
        "attributes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "value": {"type": "string"}},
                "required": ["name", "value"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["query", "keywords", "category_hint", "max_price", "min_price", "currency", "quantity",
                 "ships_to", "attributes"],
    "additionalProperties": False,
}

INTENT_SYSTEM = """You turn a shopper's request into a structured product search for an agent that \
buys from online vendors. Extract only what the shopper said; never invent constraints.
- max_price/min_price: unit price limits as decimal strings ("200.00"); null if not stated.
- currency: the currency the shopper used; null if none was stated.
- quantity: how many units (a pair of boots is 1); 1 if not stated.
- ships_to: ISO 3166-1 alpha-2 code of the delivery country; null if not stated.
- attributes: technical or fit requirements as name/value pairs using snake_case names with units, \
e.g. capacity_mah=20000, resistance_ohm=10000, waterproof=true, size=M, lumens=300.
- query and keywords: the product words a vendor search engine should match, without prices, \
countries, quantities or filler words."""

EXPLAIN_SYSTEM = """You explain to a shopper, in two or three short sentences, why the offers \
below are ranked as they are. Use only the facts given (names, vendors, prices, scores, reasons). \
Do not invent features, prices or availability. Do not recommend paying; the shopper decides."""


def _attr_value(value: str) -> str | int | float | bool:
    v = value.strip()
    if v.lower() in ("true", "yes"):
        return True
    if v.lower() in ("false", "no"):
        return False
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


class ClaudeAdvisor:
    """Claude-backed helpers that degrade to ``None`` on any failure."""

    def __init__(
        self,
        client: Any = None,
        *,
        model: str = DEFAULT_MODEL,
        default_currency: str = "EUR",
        default_country: str | None = None,
        timeout: float = 30.0,
        effort: str = "low",
        refusal_fallback: bool = True,
    ) -> None:
        if client is None and os.environ.get("ANTHROPIC_API_KEY"):
            client = anthropic.AsyncAnthropic()
        self.client = client
        self.model = model
        self.default_currency = default_currency
        self.default_country = default_country
        self.timeout = timeout
        self.effort = effort
        self.refusal_fallback = refusal_fallback

    @classmethod
    def from_env(cls, **kwargs: Any) -> "ClaudeAdvisor | None":
        """An advisor if ``ANTHROPIC_API_KEY`` is set, else ``None``."""
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        return cls(**kwargs)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    # ----------------------------------------------------------------- transport

    async def _create(self, **kwargs: Any) -> Any:
        params: dict[str, Any] = {"model": self.model, "timeout": self.timeout, **kwargs}
        if self.refusal_fallback:
            params["extra_headers"] = {"anthropic-beta": FALLBACK_BETA}
            params["extra_body"] = {"fallbacks": "default"}
        out = self.client.messages.create(**params)
        return await out if inspect.isawaitable(out) else out

    async def _text(self, purpose: str, **kwargs: Any) -> str | None:
        """Run one request and return its text, or None on any failure (logged)."""
        if self.client is None:
            return None
        try:
            response = await self._create(**kwargs)
        except anthropic.APIStatusError as exc:
            log.warning("claude %s failed: HTTP %s %s", purpose, exc.status_code, exc.message)
            return None
        except anthropic.APIConnectionError as exc:  # includes timeouts
            log.warning("claude %s failed: connection error %s", purpose, exc)
            return None
        except Exception as exc:  # the advisor must never break the deterministic path
            log.warning("claude %s failed: %s: %s", purpose, type(exc).__name__, exc)
            return None
        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":
            details = getattr(response, "stop_details", None)
            log.info("claude %s refused (%s)", purpose, getattr(details, "category", None))
            return None
        if stop == "max_tokens":
            log.warning("claude %s was truncated at max_tokens", purpose)
            return None
        texts = [getattr(b, "text", "") for b in getattr(response, "content", None) or [] if getattr(b, "type", None) == "text"]
        text = "".join(texts).strip()
        return text or None

    # ----------------------------------------------------------------- intent

    async def parse_intent(self, text: str) -> ShoppingIntent | None:
        """Claude's reading of ``text`` as a ``ShoppingIntent``, or None (use ``parse_intent``)."""
        out = await self._text(
            "intent",
            max_tokens=16000,
            system=INTENT_SYSTEM,
            messages=[{"role": "user", "content": text}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": INTENT_SCHEMA}},
        )
        if out is None:
            return None
        try:
            data = json.loads(out)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            keywords = [str(k).strip().lower() for k in data.get("keywords") or [] if str(k).strip()]
            query = str(data.get("query") or " ".join(keywords)).strip()[:200]
            attrs = {str(a["name"]).strip(): _attr_value(str(a["value"]))
                     for a in data.get("attributes") or [] if isinstance(a, dict) and a.get("name")}
            return ShoppingIntent(
                raw=text,
                query=query,
                keywords=keywords or query.lower().split(),
                category_hint=(data.get("category_hint") or None),
                max_price=data.get("max_price"),
                min_price=data.get("min_price"),
                currency=data.get("currency") or self.default_currency,
                quantity=max(1, int(data.get("quantity") or 1)),
                ships_to=data.get("ships_to") or self.default_country,
                attributes=attrs,
            )
        except (ValueError, TypeError, KeyError, ValidationError) as exc:
            log.warning("claude intent output rejected: %s", exc)
            return None

    async def parse_intent_or_rules(self, text: str) -> tuple[ShoppingIntent, str]:
        """Claude's intent when available, else the rule-based one. Returns ``(intent, source)``."""
        intent = await self.parse_intent(text)
        if intent is not None:
            return intent, "claude"
        return parse_intent(text, default_country=self.default_country, default_currency=self.default_currency), "rules"

    # ----------------------------------------------------------------- explanation

    async def explain(self, intent: ShoppingIntent, ranked: Sequence[ScoredCandidate]) -> str | None:
        """Two or three sentences on why the offers rank as they do, or None."""
        if not ranked:
            return None
        offers = [
            {
                "rank": s.rank,
                "vendor": s.candidate.vendor_name,
                "verified_vendor": s.candidate.verified,
                "product": s.candidate.name,
                "sku": s.candidate.sku,
                "unit_price": str(s.candidate.product.get("price")),
                "currency": s.candidate.currency,
                "score": s.score,
                "reasons": s.breakdown.reasons,
            }
            for s in ranked
        ]
        request = {"shopper_request": intent.raw, "parsed": intent.describe(), "offers": offers}
        return await self._text(
            "explain",
            max_tokens=16000,
            system=EXPLAIN_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(request, ensure_ascii=False)}],
            output_config={"effort": self.effort},
        )
