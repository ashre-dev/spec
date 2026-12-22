"""Claude advisor: off without configuration, structured intent parsing, None on every failure.

The Anthropic client is always mocked here; no real API calls are made.
"""

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from ashre.buyer.intent import parse_intent
from ashre.buyer.llm import DEFAULT_MODEL, FALLBACK_BETA, INTENT_SCHEMA, ClaudeAdvisor
from ashre.buyer.ranking import Candidate, rank_candidates

API_URL = "https://api.anthropic.com/v1/messages"

GOOD = {
    "query": "waterproof jacket", "keywords": ["waterproof", "jacket"], "category_hint": "jackets",
    "max_price": "200", "min_price": None, "currency": "EUR", "quantity": 1, "ships_to": "fi",
    "attributes": [{"name": "waterproof", "value": "true"}, {"name": "size", "value": "M"},
                   {"name": "capacity_mah", "value": "20000"}],
}


def response(text=None, *, stop_reason="end_turn", category=None):
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    details = SimpleNamespace(type="refusal", category=category, explanation="declined") if stop_reason == "refusal" else None
    return SimpleNamespace(stop_reason=stop_reason, stop_details=details, content=content)


class FakeMessages:
    def __init__(self, result=None, exc=None, sync=False):
        self.result, self.exc, self.sync, self.calls = result, exc, sync, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.sync:
            if self.exc:
                raise self.exc
            return self.result

        async def run():
            if self.exc:
                raise self.exc
            return self.result
        return run()


def client(result=None, exc=None, sync=False):
    return SimpleNamespace(messages=FakeMessages(result, exc, sync))


def ranked_offers():
    intent = parse_intent("waterproof jacket under €200")
    cands = [Candidate(vendor_id="kestrel-outdoor", vendor_name="Kestrel Outdoor Co.", verified=True,
                       product={"sku": "KST-JKT-001", "name": "Storm Shell Waterproof Jacket", "category": "jackets",
                                "price": "189.00", "currency": "EUR", "status": "active", "available": 5,
                                "in_stock": True, "attributes": {"waterproof": True}, "score": 9.0})]
    return intent, rank_candidates(intent, cands)


async def test_disabled_without_client_or_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    advisor = ClaudeAdvisor()
    assert not advisor.enabled and ClaudeAdvisor.from_env() is None
    assert await advisor.parse_intent("a jacket") is None
    intent, ranked = ranked_offers()
    assert await advisor.explain(intent, ranked) is None
    fallback, source = await advisor.parse_intent_or_rules("jacket under 100 eur")
    assert source == "rules" and fallback.max_price == "100.00"


def test_enabled_from_environment_without_calling_the_api(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    advisor = ClaudeAdvisor.from_env()
    assert advisor is not None and advisor.enabled
    assert isinstance(advisor.client, anthropic.AsyncAnthropic)


async def test_parses_a_mocked_structured_response_into_an_intent():
    c = client(response(json.dumps(GOOD)))
    advisor = ClaudeAdvisor(c)
    intent = await advisor.parse_intent("I want a waterproof jacket, max 200 euros, delivered to Finland")
    assert intent is not None
    assert (intent.query, intent.max_price, intent.currency, intent.ships_to, intent.category_hint) == (
        "waterproof jacket", "200.00", "EUR", "FI", "jackets")
    assert intent.attributes == {"waterproof": True, "size": "M", "capacity_mah": 20000}
    assert intent.raw.startswith("I want a waterproof jacket")

    kwargs = c.messages.calls[0]
    assert kwargs["model"] == DEFAULT_MODEL == "claude-opus-5-5"
    assert kwargs["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": INTENT_SCHEMA}}
    assert kwargs["extra_body"] == {"fallbacks": "default"}
    assert kwargs["extra_headers"] == {"anthropic-beta": FALLBACK_BETA}
    assert kwargs["messages"] == [{"role": "user", "content": intent.raw}]
    assert kwargs["max_tokens"] == 16000
    for removed in ("thinking", "temperature", "top_p", "top_k"):
        assert removed not in kwargs  # Opus 5.5: thinking is always on, sampling params are rejected


def test_intent_schema_is_strict_compatible():
    assert INTENT_SCHEMA["additionalProperties"] is False
    assert set(INTENT_SCHEMA["required"]) == set(INTENT_SCHEMA["properties"])
    attr = INTENT_SCHEMA["properties"]["attributes"]["items"]
    assert attr["additionalProperties"] is False and attr["required"] == ["name", "value"]


async def test_parse_intent_or_rules_prefers_claude_when_it_answers():
    advisor = ClaudeAdvisor(client(response(json.dumps(GOOD))))
    intent, source = await advisor.parse_intent_or_rules("waterproof jacket")
    assert source == "claude" and intent.ships_to == "FI"


@pytest.mark.parametrize("make", [
    lambda: client(response(None, stop_reason="refusal", category="cyber")),
    lambda: client(response('{"query": "jack', stop_reason="max_tokens")),
    lambda: client(response("this is not json")),
    lambda: client(response(json.dumps([1, 2, 3]))),
    lambda: client(response(json.dumps(dict(GOOD, ships_to="Finland")))),
    lambda: client(response(json.dumps(dict(GOOD, currency="XYZ")))),
    lambda: client(response(json.dumps(dict(GOOD, max_price="1.234")))),
    lambda: client(response(None)),
    lambda: client(exc=anthropic.APIConnectionError(request=httpx.Request("POST", API_URL))),
    lambda: client(exc=anthropic.APITimeoutError(request=httpx.Request("POST", API_URL))),
    lambda: client(exc=anthropic.InternalServerError(
        "overloaded", response=httpx.Response(529, request=httpx.Request("POST", API_URL)), body=None)),
    lambda: client(exc=anthropic.BadRequestError(
        "bad", response=httpx.Response(400, request=httpx.Request("POST", API_URL)), body=None)),
    lambda: client(exc=RuntimeError("unexpected")),
], ids=["refusal", "max_tokens", "bad-json", "not-object", "bad-country", "bad-currency", "bad-money", "no-text",
        "connection", "timeout", "server-error", "bad-request", "unexpected"])
async def test_every_intent_failure_returns_none(make):
    advisor = ClaudeAdvisor(make())
    assert await advisor.parse_intent("waterproof jacket") is None


@pytest.mark.parametrize("make", [
    lambda: client(response(None, stop_reason="refusal", category="frontier_llm")),
    lambda: client(response("Partial explanation that got cut", stop_reason="max_tokens")),
    lambda: client(response(None)),
    lambda: client(response("   ")),
    lambda: client(exc=anthropic.APIConnectionError(request=httpx.Request("POST", API_URL))),
    lambda: client(exc=anthropic.RateLimitError(
        "slow down", response=httpx.Response(429, request=httpx.Request("POST", API_URL)), body=None)),
    lambda: client(exc=ValueError("boom")),
], ids=["refusal", "max_tokens", "no-text", "blank-text", "connection", "rate-limited", "unexpected"])
async def test_every_explain_failure_returns_none(make):
    advisor = ClaudeAdvisor(make())
    intent, ranked = ranked_offers()
    assert await advisor.explain(intent, ranked) is None


async def test_failure_falls_back_to_rules():
    advisor = ClaudeAdvisor(client(response(None, stop_reason="refusal")), default_country="FI")
    intent, source = await advisor.parse_intent_or_rules("headlamp under 40 eur")
    assert source == "rules" and intent.ships_to == "FI" and intent.max_price == "40.00"


async def test_explain_returns_text_built_only_from_the_ranking():
    c = client(response("The Storm Shell from Kestrel ranks first: it is waterproof and within budget."))
    advisor = ClaudeAdvisor(c)
    intent, ranked = ranked_offers()
    text = await advisor.explain(intent, ranked)
    assert text.startswith("The Storm Shell")
    kwargs = c.messages.calls[0]
    payload = json.loads(kwargs["messages"][0]["content"])
    assert payload["offers"][0]["sku"] == "KST-JKT-001" and payload["offers"][0]["unit_price"] == "189.00"
    assert payload["offers"][0]["verified_vendor"] is True and payload["offers"][0]["reasons"]
    assert "output_config" in kwargs and "format" not in kwargs["output_config"]
    assert await advisor.explain(intent, []) is None
    assert len(c.messages.calls) == 1  # no request for an empty ranking


async def test_refusal_fallback_can_be_disabled_and_sync_clients_work():
    c = client(response(json.dumps(GOOD)), sync=True)
    advisor = ClaudeAdvisor(c, refusal_fallback=False)
    assert (await advisor.parse_intent("jacket")).query == "waterproof jacket"
    assert "extra_body" not in c.messages.calls[0] and "extra_headers" not in c.messages.calls[0]
