"""Discovery: filtering, text relevance and ranking for ``GET /v2/vendors``.

Text relevance (case-insensitive, any query token may match): per token +3 if it occurs in the
name, +2 in any category, +1 in the description; +2 if the whole query occurs in the name. Tokens
are alphanumeric runs of length ≥ 2; a trailing plural ``s`` is dropped (``jackets`` → ``jacket``).

Ranking: verified first, then healthy, then text score (desc), then name, then vendor id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..protocol.models import VendorRecord, VendorStatus

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokens(query: str) -> list[str]:
    out = []
    for t in _TOKEN_RE.findall(query.lower()):
        if len(t) < 2:
            continue
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        if t not in out:
            out.append(t)
    return out


def text_score(record: VendorRecord, query: str) -> float:
    """Relevance of ``record`` for ``query`` (0 when nothing matches)."""
    toks = tokens(query)
    if not toks:
        return 0.0
    m = record.manifest
    name = m.name.lower()
    description = (m.description or "").lower()
    categories = [c.lower() for c in m.categories]
    score = 0.0
    for t in toks:
        if t in name:
            score += 3
        if any(t in c for c in categories):
            score += 2
        if t in description:
            score += 1
    phrase = " ".join(_TOKEN_RE.findall(query.lower()))
    if score and phrase and phrase in name:
        score += 2
    return score


@dataclass
class DiscoverQuery:
    """Parsed discovery filters. Empty values mean "no filter"."""

    q: str | None = None
    categories: list[str] = field(default_factory=list)
    ships_to: str | None = None
    currency: str | None = None
    verified: bool | None = None
    profile: str | None = None
    """``checkout`` or ``catalog`` (v0.3 draft); ``None`` matches both."""
    status: VendorStatus | None = None
    limit: int = 20


def discover(records: list[VendorRecord], query: DiscoverQuery) -> tuple[list[VendorRecord], int]:
    """Filter, score and rank. Returns ``(top records with score set, total matches)``."""
    wanted_categories = {c.lower() for c in query.categories if c}
    ships_to = query.ships_to.upper() if query.ships_to else None
    currency = query.currency.upper() if query.currency else None
    has_text = bool(query.q and tokens(query.q))

    matches: list[VendorRecord] = []
    for rec in records:
        m = rec.manifest
        if query.status is not None:
            if rec.status != query.status:
                continue
        elif rec.status == VendorStatus.SUSPENDED:
            continue  # suspended vendors are only listed when asked for explicitly
        if query.profile is not None and rec.manifest.profile != query.profile:
            continue
        if query.verified is not None and rec.verified != query.verified:
            continue
        if wanted_categories and not wanted_categories.intersection(c.lower() for c in m.categories):
            continue
        if ships_to and ships_to not in m.ships_to:
            continue
        if currency and m.currency != currency:
            continue
        score = text_score(rec, query.q) if has_text else 0.0
        if has_text and score <= 0:
            continue
        matches.append(rec.model_copy(update={"score": score}))

    def rank(r: VendorRecord) -> tuple:
        healthy = r.health is not None and r.health.status == "healthy"
        return (not r.verified, not healthy, -(r.score or 0.0), r.manifest.name.lower(), r.vendor_id)

    matches.sort(key=rank)
    return matches[: query.limit], len(matches)
