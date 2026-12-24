"""JSON views the console API serves (console-ux §12): ``Session``, ``Offer``, ``Substitution``,
``ConsoleOrder``.

The buyer agent is the source of truth; these functions only *read* it. They accept both the
agent's objects (attributes, pydantic models, dataclasses) and plain dicts, and fill gaps from the
session's event history (which follows the event contract of §10 exactly). Nothing here returns a
secret: callers still pass every response through ``redaction.scrub``.
"""

from __future__ import annotations

import dataclasses
from enum import Enum
from typing import Any, Iterable, Mapping

from ..buyer.events import AgentEvent

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
TERMINAL_TYPES = frozenset({"session.completed", "session.failed", "session.cancelled"})
STATE_ORDER = ["discovering", "connecting", "paying_access", "searching", "quoting", "awaiting_approval",
               "purchasing", "completed", "failed", "cancelled"]

_STATE_AFTER: dict[str, str] = {
    "session.started": "discovering",
    "registry.discovered": "connecting",
    "vendor.connected": "connecting",
    "vendor.payment_required": "paying_access",
    "payment.access_paid": "paying_access",
    "vendor.access_granted": "paying_access",
    "vendor.search_results": "searching",
    "vendor.skipped": "searching",
    "quote.received": "quoting",
    "quote.verified": "quoting",
    "quote.rejected": "quoting",
    "approval.required": "awaiting_approval",
    "approval.granted": "purchasing",
    "reservation.held": "purchasing",
    "payment.order_paid": "purchasing",
    "order.placed": "purchasing",
    "receipt.verified": "purchasing",
    "session.completed": "completed",
    "session.failed": "failed",
    "session.cancelled": "cancelled",
}


# --------------------------------------------------------------------------- generic access


def plain(value: Any) -> Any:
    """Turn models, dataclasses and enums into JSON-like Python values (best effort)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return plain(dump(mode="json"))
        except TypeError:
            return plain(dump())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return plain(to_dict())
    return str(value)


def pick(obj: Any, *names: str, default: Any = None) -> Any:
    """The first present, non-None attribute or key among ``names``."""
    if obj is None:
        return default
    for name in names:
        if isinstance(obj, Mapping):
            value = obj.get(name)
        else:
            value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def state_value(state: Any) -> str | None:
    if state is None:
        return None
    return str(state.value if isinstance(state, Enum) else state)


def derive_state(events: Iterable[AgentEvent | Mapping[str, Any]]) -> str:
    """Session state from the event history (console-ux §10.4)."""
    state = "discovering"
    for ev in events:
        etype = _etype(ev)
        data = _edata(ev)
        if isinstance(data.get("state"), str) and data["state"] in STATE_ORDER:
            state = data["state"]
            continue
        nxt = _STATE_AFTER.get(etype)
        if nxt is None:
            continue
        if etype in ("vendor.search_results", "vendor.skipped") and STATE_ORDER.index(state) > STATE_ORDER.index(nxt):
            continue  # "searching (unless already later)"
        if nxt == "quoting" and state == "purchasing":
            continue
        state = nxt
    return state


def _etype(ev: Any) -> str:
    t = pick(ev, "type")
    return str(t.value if isinstance(t, Enum) else t)


def _edata(ev: Any) -> dict[str, Any]:
    d = pick(ev, "data", default={})
    return d if isinstance(d, dict) else {}


def _eseq(ev: Any) -> int:
    return int(pick(ev, "seq", default=0))


# --------------------------------------------------------------------------- offers


def kid_of(raw_quote: Mapping[str, Any] | None) -> str | None:
    sig = (raw_quote or {}).get("signature")
    return sig.get("kid") if isinstance(sig, Mapping) else None


def _raw_quote(obj: Any) -> dict[str, Any] | None:
    for name in ("raw_quote", "quote_raw", "raw", "quote"):
        value = pick(obj, name)
        if value is None:
            continue
        value = plain(value)
        if isinstance(value, dict) and ("quote_id" in value or value.get("object") == "quote"):
            return value
        if isinstance(value, dict) and isinstance(value.get("raw"), dict):  # SignedQuote-like
            return value["raw"]
    return None


def _line(raw_line: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "sku": raw_line.get("sku"),
        "name": raw_line.get("name"),
        "quantity": raw_line.get("quantity"),
        "unit_price": raw_line.get("unit_price"),
        "line_discount": raw_line.get("line_discount", "0.00"),
        "line_total": raw_line.get("line_total"),
        "status": plain(raw_line.get("status")) or "active",
        "replaced_by": raw_line.get("replaced_by"),
        "sunset_at": raw_line.get("sunset_at"),
        "notice": raw_line.get("notice"),
    }


def _signature(obj: Any, raw_quote: Mapping[str, Any] | None) -> dict[str, Any]:
    sig = pick(obj, "signature")
    sig = plain(sig) if sig is not None else None
    if isinstance(sig, dict) and "verified" in sig:
        return {"verified": bool(sig.get("verified")), "kid": sig.get("kid") or kid_of(raw_quote),
                "reason": sig.get("reason")}
    verified = pick(obj, "signature_verified", "verified_signature")
    if isinstance(verified, Mapping) or hasattr(verified, "ok"):
        return {"verified": bool(pick(verified, "ok", default=False)), "kid": pick(verified, "kid") or kid_of(raw_quote),
                "reason": pick(verified, "reason")}
    reason = pick(obj, "signature_reason", "verification_reason")
    return {"verified": bool(verified), "kid": pick(obj, "kid") or kid_of(raw_quote),
            "reason": None if verified else (reason or ("signature not verified" if verified is not None else "not checked"))}


def _score(obj: Any) -> dict[str, Any]:
    score = pick(obj, "score", "breakdown", "rank_breakdown", "scored")
    score_p = plain(score)
    reasons: list[str] = []
    total: Any = None
    if isinstance(score_p, dict):
        if isinstance(score_p.get("breakdown"), dict):  # ScoredCandidate-like
            score_p = {**score_p["breakdown"], "total": score_p.get("score", score_p["breakdown"].get("total"))}
        total = score_p.get("total", score_p.get("score"))
        reasons = [str(r) for r in score_p.get("reasons") or []]
    elif isinstance(score_p, (int, float)):
        total = score_p
    explanation = pick(obj, "explanation", "reasons", "why")
    explanation = plain(explanation)
    if not reasons and explanation:
        reasons = [str(r) for r in explanation] if isinstance(explanation, list) else [str(explanation)]
    return {"total": total, "reasons": reasons}


def normalize_substitution(sub: Any) -> dict[str, Any]:
    """A substitution plan row (console-ux §12.5) from the agent's substitution object or dict."""
    s = plain(sub) if not isinstance(sub, dict) else dict(sub)
    if not isinstance(s, dict):
        return {"sku": None, "kind": "same"}
    kind = str(s.get("kind") or s.get("type") or "same").lower()
    kind = {"alternative": "alternatives", "replaced": "successor", "replacement": "successor",
            "unchanged": "same", "none": "unavailable", "discontinued": "alternatives"}.get(kind, kind)
    if kind not in ("same", "successor", "alternatives", "unavailable"):
        kind = "same"
    replacement = s.get("replacement")
    if replacement is None and (s.get("replacement_sku") or s.get("to_sku") or s.get("new_sku")):
        replacement = {"sku": s.get("replacement_sku") or s.get("to_sku") or s.get("new_sku"),
                       "name": s.get("replacement_name") or s.get("new_name"),
                       "unit_price": s.get("replacement_unit_price") or s.get("new_unit_price") or s.get("unit_price")}
    elif isinstance(replacement, str):
        replacement = {"sku": replacement, "name": s.get("replacement_name"), "unit_price": s.get("replacement_unit_price")}
    alternatives = []
    for alt in s.get("alternatives") or []:
        alt = plain(alt)
        if isinstance(alt, str):
            alternatives.append({"sku": alt, "name": None, "unit_price": None})
        elif isinstance(alt, dict):
            alternatives.append({"sku": alt.get("sku"), "name": alt.get("name"),
                                 "unit_price": alt.get("unit_price", alt.get("price"))})
    return {
        "sku": s.get("sku") or s.get("original_sku") or s.get("from_sku"),
        "name": s.get("name") or s.get("original_name"),
        "quantity": s.get("quantity", 1),
        "kind": kind,
        "status": plain(s.get("status")) or ("active" if kind == "same" else None),
        "previous_unit_price": s.get("previous_unit_price") or s.get("original_unit_price"),
        "replacement": replacement,
        "notice": s.get("notice") or s.get("lifecycle_note") or s.get("vendor_notice"),
        "sunset_at": s.get("sunset_at"),
        "alternatives": alternatives,
    }


def normalize_offer(obj: Any, *, recommended_offer_id: str | None = None, rank: int | None = None) -> dict[str, Any]:
    """An ``Offer`` exactly as console-ux §12.3 describes it, from an agent offer object or dict."""
    raw = _raw_quote(obj)
    q = raw or {}
    offer_id = pick(obj, "offer_id", "quote_id") or q.get("quote_id")
    lines = [_line(ln) for ln in (q.get("lines") or [])] or [
        _line(plain(ln)) for ln in (pick(obj, "lines", default=[]) or [])]
    title = pick(obj, "title")
    if not title:
        product = plain(pick(obj, "product", "product_summary", "summary"))
        title = product.get("name") if isinstance(product, dict) else None
    if not title and lines:
        title = lines[0]["name"] + (f" + {len(lines) - 1} more" if len(lines) > 1 else "")
    the_rank = pick(obj, "rank", default=rank)
    recommended = pick(obj, "recommended")
    if recommended is None:
        recommended = (offer_id == recommended_offer_id) if recommended_offer_id else the_rank == 1
    subs_raw = pick(obj, "substitutions")
    if subs_raw is None:
        single = pick(obj, "substitution")
        subs_raw = [single] if single is not None else []
    vendor_verified = pick(obj, "vendor_verified", "verified")
    return {
        "offer_id": offer_id,
        "vendor_id": pick(obj, "vendor_id") or q.get("vendor_id"),
        "vendor_name": pick(obj, "vendor_name") or pick(obj, "vendor_id") or q.get("vendor_id"),
        "vendor_verified": bool(vendor_verified),
        "signature": _signature(obj, raw),
        "quote": raw,
        "title": title,
        "lines": lines,
        "subtotal": pick(obj, "subtotal") or q.get("subtotal"),
        "discount": pick(obj, "discount") or q.get("discount", "0.00"),
        "shipping": pick(obj, "shipping") or q.get("shipping"),
        "total": pick(obj, "total") or q.get("total"),
        "currency": pick(obj, "currency") or q.get("currency", "EUR"),
        "expires_at": pick(obj, "expires_at") or q.get("expires_at"),
        "rank": the_rank,
        "recommended": bool(recommended),
        "score": _score(obj),
        "substitutions": [normalize_substitution(s) for s in subs_raw if s is not None],
    }


# --------------------------------------------------------------------------- sessions


def _vendor_rows(events: list[Any]) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}

    def row(vid: str, name: str | None = None, verified: bool | None = None) -> dict[str, Any]:
        r = rows.setdefault(vid, {"vendor_id": vid, "name": name or vid, "verified": bool(verified),
                                  "status": "discovered", "access_paid": None, "results": None, "skip_reason": None})
        if name:
            r["name"] = name
        if verified is not None:
            r["verified"] = bool(verified)
        return r

    for ev in events:
        etype, data = _etype(ev), _edata(ev)
        vid = data.get("vendor_id")
        if etype == "registry.discovered":
            for v in data.get("vendors") or []:
                if isinstance(v, dict) and v.get("vendor_id"):
                    row(v["vendor_id"], v.get("name"), v.get("verified"))
            continue
        if not isinstance(vid, str):
            continue
        r = row(vid, data.get("name"))
        if etype == "vendor.connected":
            r["status"] = "connected"
        elif etype == "vendor.payment_required":
            r["status"] = "paying"
        elif etype == "payment.access_paid":
            r["access_paid"] = data.get("amount")
        elif etype in ("vendor.access_granted", "vendor.search_results"):
            r["status"] = "searching"
            if etype == "vendor.search_results":
                r["results"] = data.get("total")
        elif etype in ("quote.received", "quote.verified"):
            r["status"] = "quoted"
        elif etype == "quote.rejected" and r["status"] != "quoted":
            r["status"] = "failed"
        elif etype == "vendor.skipped":
            r["status"] = "skipped"
            r["skip_reason"] = data.get("reason")
    return list(rows.values())


def _money_sum(values: Iterable[Any]) -> str:
    from decimal import Decimal, InvalidOperation

    total = Decimal("0")
    for v in values:
        try:
            total += Decimal(str(v))
        except (InvalidOperation, ValueError):
            continue
    return f"{total.quantize(Decimal('0.01'))}"


def session_view(session: Any, *, events_url_prefix: str = "/api/sessions") -> dict[str, Any]:
    """The ``Session`` object of console-ux §12.3 for a ``BuyerSession``-like object."""
    bus = pick(session, "bus")
    events: list[Any] = list(bus.history) if bus is not None else []
    session_id = str(pick(session, "id", "session_id"))
    request = pick(session, "request")
    started = next((_edata(e) for e in events if _etype(e) == "session.started"), {})

    agent_state = state_value(pick(session, "state"))
    state = agent_state if agent_state in STATE_ORDER else derive_state(events)
    if any(_etype(e) in TERMINAL_TYPES for e in events):
        state = derive_state(e for e in events if _etype(e) in TERMINAL_TYPES)

    intent_text = pick(request, "text", "intent", "query")
    if intent_text is None:
        it = started.get("intent")
        intent_text = it.get("raw") if isinstance(it, dict) else it
    if not isinstance(intent_text, str):
        intent_text = str(pick(intent_text, "raw", default="")) if intent_text is not None else ""

    ships_to = pick(request, "ships_to") or started.get("ships_to")
    budget = plain(pick(request, "query_budget")) or started.get("query_budget") or {}
    if isinstance(budget, (str, int, float)):
        budget = {"limit": str(budget), "currency": "EUR"}
    query_budget = {"limit": str(budget.get("limit", "0.00")), "currency": budget.get("currency", "EUR")}

    spent = None
    for ev in events:
        data = _edata(ev)
        if _etype(ev) == "payment.access_paid" and data.get("budget_spent") is not None:
            spent = data["budget_spent"]
        if _etype(ev) in TERMINAL_TYPES and data.get("access_spent") is not None:
            spent = data["access_spent"]
    if spent is None:
        spent = _money_sum(_edata(e).get("amount") for e in events if _etype(e) == "payment.access_paid")

    offers: list[dict[str, Any]] = []
    approval_events = [e for e in events if _etype(e) == "approval.required"]
    if approval_events:
        data = _edata(approval_events[-1])
        rec = data.get("recommended_offer_id")
        offers = [normalize_offer(o, recommended_offer_id=rec, rank=i + 1) for i, o in enumerate(data.get("offers") or [])]
    else:
        agent_offers = pick(session, "offers") or []
        offers = [normalize_offer(o, rank=i + 1) for i, o in enumerate(agent_offers)]
    offers.sort(key=lambda o: (o["rank"] if isinstance(o["rank"], int) else 999))

    decision = None
    for ev in events:
        data = _edata(ev)
        if _etype(ev) == "approval.granted":
            decision = {"approve": True, "offer_id": data.get("offer_id"), "vendor_id": data.get("vendor_id"),
                        "total": data.get("total"), "currency": data.get("currency"), "at": pick(ev, "ts")}
        elif _etype(ev) == "approval.declined":
            decision = {"approve": False, "offer_id": data.get("offer_id"), "reason": data.get("reason"),
                        "at": pick(ev, "ts")}

    order_id = None
    for ev in events:
        if _etype(ev) in ("order.placed", "session.completed") and _edata(ev).get("order_id"):
            order_id = _edata(ev)["order_id"]
    if order_id is None:
        order_id = pick(pick(session, "order"), "order_id")

    error = None
    failed = [e for e in events if _etype(e) == "session.failed"]
    if failed:
        err = _edata(failed[-1]).get("error")
        error = err if isinstance(err, dict) else {"code": "error", "message": str(err)}
    elif state == "failed":
        err = plain(pick(session, "error"))
        error = err if isinstance(err, dict) else {"code": "error", "message": str(err or "the agent failed")}

    mode = started.get("mode") or ("reorder" if pick(request, "reorder_of") else "shop")
    substitutions: list[dict[str, Any]] = []
    for offer in offers:
        for sub in offer["substitutions"]:
            if sub not in substitutions:
                substitutions.append(sub)

    def ts(name: str, fallback: Any) -> Any:
        value = pick(session, name)
        if value is None:
            return fallback
        return value if isinstance(value, str) else plain(value)

    first_ts = pick(events[0], "ts") if events else None
    last_ts = pick(events[-1], "ts") if events else None
    view = {
        "session_id": session_id,
        "state": state,
        "mode": mode,
        "reorder_of": started.get("reorder_of") or pick(request, "reorder_of"),
        "intent": intent_text,
        "ships_to": ships_to,
        "query_budget": query_budget,
        "spent": {"access": str(spent), "currency": query_budget["currency"]},
        "created_at": ts("created_at", first_ts),
        "updated_at": last_ts or ts("updated_at", first_ts),
        "last_seq": events[-1].seq if events and hasattr(events[-1], "seq") else (_eseq(events[-1]) if events else 0),
        "vendors": _vendor_rows(events),
        "offers": offers,
        "shop_links": _shop_links_from_events(events),
        "decision": decision,
        "order_id": order_id,
        "error": error,
        "substitutions": substitutions,
        "events_url": f"{events_url_prefix}/{session_id}/events",
    }
    snap = _snapshot(session)
    if snap is not None:
        _merge_snapshot(view, snap, terminal_seen=any(_etype(e) in TERMINAL_TYPES for e in events))
    return view


_LINK_KEYS = ("vendor_id", "vendor_name", "operator", "homepage", "sku", "name", "price", "currency", "in_stock",
              "url", "rank", "kind", "price_is_indicative")


def clean_shop_links(links: Any) -> list[dict[str, Any]]:
    """Catalog-profile results (v0.3 draft): buy on the merchant's webshop. Vendor data: known keys only, and only
    http(s) links reach the browser."""
    out = []
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict) and str(link.get("url", "")).lower().startswith(("http://", "https://")):
            out.append({k: link.get(k) for k in _LINK_KEYS})
    return out


def _shop_links_from_events(events: list[Any]) -> list[dict[str, Any]]:
    for ev in reversed(events):
        links = _edata(ev).get("shop_links")
        if links:
            return clean_shop_links(links)
    return []


def _snapshot(session: Any) -> dict[str, Any] | None:
    """``BuyerSession.snapshot()`` (JSON-safe, no tokens) when the agent provides the §12.3 shape."""
    fn = getattr(session, "snapshot", None)
    if not callable(fn):
        return None
    try:
        snap = plain(fn())
    except Exception:  # noqa: BLE001 — a broken snapshot must not break the console
        return None
    return snap if isinstance(snap, dict) and "session_id" in snap else None


def _merge_snapshot(view: dict[str, Any], snap: dict[str, Any], *, terminal_seen: bool) -> None:
    """Prefer the agent's own snapshot for every field it provides; the event-derived values fill gaps."""
    state = snap.get("state")
    if isinstance(state, str) and state in STATE_ORDER and not terminal_seen:
        view["state"] = state
    for key in ("intent", "ships_to", "mode", "reorder_of", "created_at", "updated_at", "order_id"):
        if snap.get(key) is not None:
            view[key] = snap[key]
    if isinstance(snap.get("last_seq"), int):
        view["last_seq"] = max(view["last_seq"], snap["last_seq"])
    budget = snap.get("query_budget")
    if isinstance(budget, dict) and budget.get("limit") is not None:
        view["query_budget"] = {"limit": str(budget["limit"]), "currency": budget.get("currency", "EUR")}
    spent = snap.get("spent")
    if isinstance(spent, dict) and spent.get("access") is not None:
        view["spent"] = {"access": str(spent["access"]), "currency": spent.get("currency", view["query_budget"]["currency"])}
    if isinstance(snap.get("vendors"), list) and snap["vendors"]:
        view["vendors"] = [{k: v.get(k) for k in ("vendor_id", "name", "verified", "status", "access_paid", "results",
                                                   "skip_reason")} for v in snap["vendors"] if isinstance(v, dict)]
    if isinstance(snap.get("offers"), list) and (snap["offers"] or view["state"] != "awaiting_approval"):
        rec = snap.get("recommended_offer_id")
        offers = [normalize_offer(o, recommended_offer_id=rec, rank=i + 1) for i, o in enumerate(snap["offers"])]
        offers.sort(key=lambda o: (o["rank"] if isinstance(o["rank"], int) else 999))
        view["offers"] = offers
    if isinstance(snap.get("shop_links"), list) and snap["shop_links"]:
        view["shop_links"] = clean_shop_links(snap["shop_links"])
    if isinstance(snap.get("decision"), dict):
        view["decision"] = {**snap["decision"], **(view["decision"] or {})}
    if isinstance(snap.get("error"), dict) and snap["error"].get("message"):
        view["error"] = {"code": snap["error"].get("code") or "error", "message": snap["error"]["message"]}
    plan = snap.get("plan")
    if isinstance(plan, list) and plan:
        view["substitutions"] = [normalize_substitution(s) for s in plan]


# --------------------------------------------------------------------------- orders


def console_order(record: Any, *, vendor_name: str | None = None) -> dict[str, Any]:
    """``ConsoleOrder`` (console-ux §12.4): ``OrderRecord.public_dict()`` + ``vendor_name``, no token."""
    data = record.public_dict() if hasattr(record, "public_dict") else dict(record)
    data = plain(data)
    order = dict(data.get("order") or {})
    order.pop("order_token", None)
    data["order"] = order
    data["order_id"] = order.get("order_id")
    data["vendor_id"] = order.get("vendor_id")
    data["vendor_name"] = vendor_name or order.get("vendor_id")
    return data
