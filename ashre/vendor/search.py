"""Catalog full-text search: tokenization, a per-product token index, and relevance scoring.

Tokenization (index and query sides use the same rules, so they always meet)
---------------------------------------------------------------------------
* Text is lower-cased and ASCII-folded (``Fjällräven`` → ``fjallraven``, ``µ`` → ``u``,
  ``Ω`` → ``ohm``), then split into tokens. Decimal numbers stay whole (``4.7k``, ``0.25w``,
  ``2.54mm``) and model numbers stay whole (``1n4148``).
* **Compounds** joined by ``-``, ``/`` or ``'`` are indexed as their parts *and* joined
  (``usb-c`` → ``usb``, ``c``, ``usbc``). A query compound matches the joined form, or every part.
* **Units**: a number followed by a unit word becomes one token on both sides
  (``20000 mAh`` → ``20000mah``, ``100 uF`` → ``100uf``, ``2 m`` → ``2m``, ``400 lumen`` →
  ``400lm``), and unit spellings are canonicalized (``400lumens`` → ``400lm``, ``25volt`` → ``25v``).
  The index also stores digit/letter runs (``20000mah`` → ``20000``, ``mah``) for recall.
* A lone letter after a word in a query joins it (``usb c`` → ``usb-c``, ``type c`` → ``type-c``).
* Light plural folding (``jackets`` → ``jacket``, ``batteries`` → ``battery``); stand-alone
  stopwords are dropped from queries.
* The SKU is indexed as one joined term (``VLT-PB-20000-PD45`` → ``vltpb20000pd45``), so an exact
  or prefix SKU query finds the product.

Scoring
-------
* Field weights: SKU 6, name 3, tags/category/brand 2, description/attribute values 1. A term
  found in several fields sums those weights; a term repeated within a field (``USB-C to USB-C``)
  earns ``REPEAT_BONUS`` extra for that field.
* An exact term scores its full weight; a prefix match (query ``jack`` → ``jacket``) scores
  ``PREFIX_FACTOR`` of it (alphabetic terms of 3+ characters and joined compounds of 6+);
  a synonym (``esp32`` → ``wifi``/``ble``) scores ``SYNONYM_FACTOR`` of it.
* Every query term contributes: the summed score is multiplied by the **square** of the fraction
  of query terms the product matched, so products matching all terms rank above partial matches.

The index is an inverted map ``term → {sku: weight}`` plus a sorted vocabulary for prefix lookups
(``bisect``), so a query over ~600 products touches only the postings it needs.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Mapping

FIELD_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("name", 3.0),
    ("tags", 2.0),
    ("category", 2.0),
    ("brand", 2.0),
    ("description", 1.0),
    ("attributes", 1.0),
)
SKU_WEIGHT = 6.0
REPEAT_BONUS = 0.25
PREFIX_FACTOR = 0.5
SYNONYM_FACTOR = 0.5
MIN_PREFIX_LEN = 3
MIN_COMPOUND_PREFIX_LEN = 6
STOPWORDS = frozenset(
    "a an and are as at be by for from in into is it of on or the to under over with without".split()
)

UNITS: dict[str, str] = {
    # electrical
    "ohm": "ohm", "ohms": "ohm", "kohm": "kohm", "kohms": "kohm", "mohm": "mohm", "k": "k",
    "v": "v", "volt": "v", "volts": "v", "mv": "mv", "kv": "kv", "vac": "vac", "vdc": "vdc",
    "a": "a", "amp": "a", "amps": "a", "ma": "ma",
    "w": "w", "watt": "w", "watts": "w", "kw": "kw", "mw": "mw",
    "mah": "mah", "wh": "wh",
    "f": "f", "uf": "uf", "nf": "nf", "pf": "pf",
    "hz": "hz", "khz": "khz", "mhz": "mhz", "ghz": "ghz",
    # size, weight, volume
    "m": "m", "meter": "m", "meters": "m", "metre": "m", "metres": "m", "mm": "mm", "cm": "cm", "km": "km",
    "g": "g", "gram": "g", "grams": "g", "kg": "kg", "l": "l", "litre": "l", "liter": "l", "litres": "l",
    "liters": "l", "ml": "ml",
    # data, light, misc
    "kb": "kb", "mb": "mb", "gb": "gb", "tb": "tb", "mp": "mp",
    "lm": "lm", "lumen": "lm", "lumens": "lm",
    "awg": "awg", "pin": "pin", "pins": "pin", "way": "way",
}
"""Unit spellings → canonical unit, used when a unit follows (or is attached to) a number."""

DEFAULT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "esp32": ("wifi", "ble"),
    "esp8266": ("wifi",),
    "arduino": ("microcontroller",),
    "raspberry": ("sbc",),
    "rpi": ("sbc",),
    "dmm": ("multimeter",),
    "flashlight": ("torch",),
    "torch": ("flashlight",),
    "lipo": ("lithium",),
    "anorak": ("jacket",),
}
"""Common shopper words a catalog may not use, mapped to terms it does (weighted lower)."""

_TRANSLIT = str.maketrans({"ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "ß": "ss", "ð": "d", "þ": "th", "ł": "l", "Ł": "l",
                           "œ": "oe", "Œ": "oe", "µ": "u", "μ": "u", "Ω": "ohm", "Ω": "ohm"})
_TOKEN = r"[a-z0-9]+(?:(?<=[0-9])\.[0-9]+[a-z0-9]*)*"
_COMPOUND = re.compile(rf"{_TOKEN}(?:['/-]{_TOKEN})*")
_PARTS = re.compile(_TOKEN)
_RUNS = re.compile(r"[0-9]+(?:\.[0-9]+)?|[a-z]+")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_NUM_UNIT = re.compile(r"([0-9]+(?:\.[0-9]+)?)([a-z]+)")


def fold(text: str) -> str:
    """Lower-case and ASCII-fold ``text`` (strip accents, transliterate Nordic letters and unit signs)."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_TRANSLIT))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def normalize_term(term: str) -> str:
    """Canonical unit spelling for number+unit tokens, else light plural folding."""
    m = _NUM_UNIT.fullmatch(term)
    if m and m.group(2) in UNITS:
        return m.group(1) + UNITS[m.group(2)]
    if not term.isalpha() or len(term) <= 3:
        return term
    if term.endswith("ies") and len(term) > 4:
        return term[:-3] + "y"
    if term.endswith(("ss", "us", "is")):
        return term
    if term.endswith("s"):
        return term[:-1]
    return term


def _is_number(token: str) -> bool:
    return _NUMBER.fullmatch(token) is not None


def _compounds(text: str) -> list[list[str]]:
    """Folded text as a list of compounds, each a list of raw parts."""
    return [_PARTS.findall(m.group(0)) for m in _COMPOUND.finditer(fold(text))]


def _join(parts: list[str]) -> str:
    return normalize_term("".join(parts))


def index_terms(text: str) -> list[str]:
    """Terms stored for a field: parts, joined compounds (``usb-c`` → ``usbc``), digit/letter runs
    (``20000mah`` → ``20000``, ``mah``) and number+unit joins (``45 W`` → ``45w``)."""
    out: list[str] = []
    compounds = _compounds(text)
    for i, parts in enumerate(compounds):
        for part in parts:
            out.append(normalize_term(part))
            if not part.isdigit() and not part.isalpha():
                out.extend(normalize_term(run) for run in _RUNS.findall(part))
        if len(parts) > 1:
            out.append(_join(parts))
        if i + 1 < len(compounds) and len(parts) == 1 and _is_number(parts[0]):
            nxt = compounds[i + 1]
            if len(nxt) == 1 and nxt[0] in UNITS:
                out.append(parts[0] + UNITS[nxt[0]])
    return out


@dataclass(frozen=True)
class QueryTerm:
    """One query term: its primary form, the parts that may match instead (compounds) and synonyms."""

    term: str
    parts: tuple[str, ...] = ()
    synonyms: tuple[str, ...] = ()


def parse_query(text: str, synonyms: Mapping[str, tuple[str, ...]] | None = None) -> list[QueryTerm]:
    """Distinct ``QueryTerm`` s in order. Stand-alone stopwords are dropped."""
    syn = DEFAULT_SYNONYMS if synonyms is None else synonyms
    compounds = _compounds(text or "")
    merged: list[list[str]] = []
    i = 0
    while i < len(compounds):
        parts = list(compounds[i])
        nxt = compounds[i + 1] if i + 1 < len(compounds) else None
        if nxt is not None and len(parts) == 1 and len(nxt) == 1:
            a, b = parts[0], nxt[0]
            if _is_number(a) and b in UNITS:  # "100 uf" → "100uf"
                merged.append([a + UNITS[b]])
                i += 2
                continue
            if a.isalpha() and len(a) >= 2 and a not in STOPWORDS and len(b) == 1 and b.isalpha():
                merged.append([a, b])  # "usb c" → usb-c
                i += 2
                continue
        merged.append(parts)
        i += 1
    terms: list[QueryTerm] = []
    seen: set[str] = set()
    for parts in merged:
        if len(parts) == 1 and parts[0] in STOPWORDS:
            continue
        if len(parts) == 1:
            qt = QueryTerm(normalize_term(parts[0]))
        else:
            qt = QueryTerm(_join(parts), tuple(dict.fromkeys(normalize_term(p) for p in parts)))
        if qt.term in seen:
            continue
        seen.add(qt.term)
        alt = tuple(normalize_term(s) for s in syn.get(qt.term, ()))
        terms.append(QueryTerm(qt.term, qt.parts, alt) if alt else qt)
    return terms


def query_terms(text: str) -> list[str]:
    """Distinct primary query terms in order (``usb-c`` → ``usbc``); stand-alone stopwords are dropped."""
    return [qt.term for qt in parse_query(text)]


def sku_term(sku: str) -> str:
    """The single index term for a SKU (``VLT-PB-20000-PD45`` → ``vltpb20000pd45``)."""
    return "".join(_PARTS.findall(fold(sku)))


def _field_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        return " ".join(str(v) for v in value.values() if not isinstance(v, bool))
    if isinstance(value, (list, tuple, set)):
        return " ".join(str(v) for v in value)
    return str(value)


def document_terms(doc: Mapping[str, Any]) -> dict[str, float]:
    """``term → weight`` for one product (sum of the weights of the fields containing the term)."""
    weights: dict[str, float] = {}
    for field, weight in FIELD_WEIGHTS:
        counts: dict[str, int] = defaultdict(int)
        for term in index_terms(_field_text(doc.get(field))):
            counts[term] += 1
        for term, n in counts.items():
            weights[term] = weights.get(term, 0.0) + weight * (1.0 + (REPEAT_BONUS if n > 1 else 0.0))
    sku = doc.get("sku")
    if sku:
        term = sku_term(str(sku))
        weights[term] = weights.get(term, 0.0) + SKU_WEIGHT
    return weights


class SearchIndex:
    """Inverted index over products, updated one product at a time."""

    def __init__(self, synonyms: Mapping[str, tuple[str, ...]] | None = None) -> None:
        self._postings: dict[str, dict[str, float]] = {}
        self._docs: dict[str, dict[str, float]] = {}
        self._vocab: list[str] | None = []
        self.synonyms = DEFAULT_SYNONYMS if synonyms is None else dict(synonyms)

    def __len__(self) -> int:
        return len(self._docs)

    def upsert(self, sku: str, doc: Mapping[str, Any]) -> None:
        """(Re)index ``sku`` from its content fields (and its SKU)."""
        self.remove(sku)
        terms = document_terms({"sku": sku, **doc})
        self._docs[sku] = terms
        for term, weight in terms.items():
            posting = self._postings.get(term)
            if posting is None:
                self._postings[term] = posting = {}
                self._vocab = None
            posting[sku] = weight

    def remove(self, sku: str) -> None:
        old = self._docs.pop(sku, None)
        if not old:
            return
        for term in old:
            posting = self._postings.get(term)
            if posting is None:
                continue
            posting.pop(sku, None)
            if not posting:
                del self._postings[term]
                self._vocab = None

    def _sorted_vocab(self) -> list[str]:
        if self._vocab is None:
            self._vocab = sorted(self._postings)
        return self._vocab

    def _term_weights(self, term: str, *, allow_prefix: bool) -> dict[str, float]:
        """Exact postings for ``term``, plus discounted prefix matches when allowed."""
        best: dict[str, float] = dict(self._postings.get(term, {}))
        if not allow_prefix:
            return best
        vocab = self._sorted_vocab()
        i = bisect_left(vocab, term)
        while i < len(vocab) and vocab[i].startswith(term):
            candidate = vocab[i]
            i += 1
            if candidate == term:
                continue
            for sku, weight in self._postings[candidate].items():
                partial = weight * PREFIX_FACTOR
                if partial > best.get(sku, 0.0):
                    best[sku] = partial
        return best

    def _match(self, qt: QueryTerm) -> dict[str, float]:
        """Per-SKU weight for one query term: best of exact/prefix, all-parts (compounds) and synonyms."""
        prefix = (qt.term.isalpha() and len(qt.term) >= MIN_PREFIX_LEN) or (
            bool(qt.parts) and len(qt.term) >= MIN_COMPOUND_PREFIX_LEN)
        best = self._term_weights(qt.term, allow_prefix=prefix)
        if qt.parts:
            per_part = [self._postings.get(p, {}) for p in qt.parts]
            common = set(per_part[0]).intersection(*per_part[1:]) if per_part else set()
            for sku in common:
                weight = min(p[sku] for p in per_part)
                if weight > best.get(sku, 0.0):
                    best[sku] = weight
        for alt in qt.synonyms:
            for sku, weight in self._postings.get(alt, {}).items():
                partial = weight * SYNONYM_FACTOR
                if partial > best.get(sku, 0.0):
                    best[sku] = partial
        return best

    def score(self, query: str | None) -> dict[str, float] | None:
        """Relevance per matching SKU, or ``None`` when the query has no usable terms."""
        terms = parse_query(query or "", self.synonyms)
        if not terms:
            return None
        totals: dict[str, float] = defaultdict(float)
        matched: dict[str, int] = defaultdict(int)
        for qt in terms:
            for sku, weight in self._match(qt).items():
                totals[sku] += weight
                matched[sku] += 1
        n = len(terms)
        return {sku: round(totals[sku] * (matched[sku] / n) ** 2, 6) for sku in totals}

    def matches_all(self, query: str | None) -> set[str] | None:
        """SKUs matching **every** query term (``None`` when the query has no usable terms)."""
        terms = parse_query(query or "", self.synonyms)
        if not terms:
            return None
        found: set[str] | None = None
        for qt in terms:
            skus = set(self._match(qt))
            found = skus if found is None else found & skus
            if not found:
                return set()
        return found or set()
