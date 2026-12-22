"""Catalog full-text search: tokenization, a per-product token index, and relevance scoring.

Scoring
-------
* Text is lower-cased and ASCII-folded (``Fjällräven`` → ``fjallraven``), split into terms, and
  light plural folding is applied (``jackets`` → ``jacket``, ``batteries`` → ``battery``).
* Field weights: name 3, tags/category/brand 2, description/attribute values 1. A term found in
  several fields of one product sums those field weights.
* An exact term match scores the full weight; a prefix match (query ``jack`` → ``jacket``) scores
  ``PREFIX_FACTOR`` of it. Prefix matching applies to alphabetic query terms of 3+ characters.
* Every query term contributes: the summed score is multiplied by the fraction of query terms a
  product matched, so products matching all terms rank above partial matches.

The index is an inverted map ``term → {sku: weight}`` plus a sorted vocabulary for prefix lookups
(``bisect``), so a query over ~600 products touches only the postings it needs.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections import defaultdict
from typing import Any, Mapping

FIELD_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("name", 3.0),
    ("tags", 2.0),
    ("category", 2.0),
    ("brand", 2.0),
    ("description", 1.0),
    ("attributes", 1.0),
)
PREFIX_FACTOR = 0.5
MIN_PREFIX_LEN = 3
STOPWORDS = frozenset(
    "a an and are as at be by for from in into is it of on or the to under over with without".split()
)

_TRANSLIT = str.maketrans({"ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "ß": "ss", "ð": "d", "þ": "th", "ł": "l", "Ł": "l",
                           "œ": "oe", "Œ": "oe"})
_COMPOUND = re.compile(r"[a-z0-9]+(?:['/-][a-z0-9]+)*")
_PARTS = re.compile(r"[a-z0-9]+")
_RUNS = re.compile(r"[0-9]+|[a-z]+")


def fold(text: str) -> str:
    """Lower-case and ASCII-fold ``text`` (strip accents, transliterate Nordic letters)."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_TRANSLIT))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def normalize_term(term: str) -> str:
    """Light plural folding so singular and plural forms meet."""
    if term.isdigit() or len(term) <= 3:
        return term
    if term.endswith("ies") and len(term) > 4:
        return term[:-3] + "y"
    if term.endswith(("ss", "us", "is")):
        return term
    if term.endswith("s"):
        return term[:-1]
    return term


def index_terms(text: str) -> list[str]:
    """Terms stored for a field. Adds joined compounds (``usb-c`` → ``usbc``) and digit/letter
    splits (``20000mah`` → ``20000``, ``mah``) next to the plain parts."""
    out: list[str] = []
    for m in _COMPOUND.finditer(fold(text)):
        parts = _PARTS.findall(m.group(0))
        for part in parts:
            out.append(normalize_term(part))
            if not part.isdigit() and not part.isalpha():
                out.extend(normalize_term(run) for run in _RUNS.findall(part))
        if len(parts) > 1:
            out.append(normalize_term("".join(parts)))
    return out


def query_terms(text: str) -> list[str]:
    """Distinct query terms in order; stand-alone stopwords are dropped."""
    terms: list[str] = []
    for m in _COMPOUND.finditer(fold(text or "")):
        parts = _PARTS.findall(m.group(0))
        if len(parts) == 1 and parts[0] in STOPWORDS:
            continue
        for part in parts:
            term = normalize_term(part)
            if term not in terms:
                terms.append(term)
    return terms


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
        for term in set(index_terms(_field_text(doc.get(field)))):
            weights[term] = weights.get(term, 0.0) + weight
    return weights


class SearchIndex:
    """Inverted index over products, updated one product at a time."""

    def __init__(self) -> None:
        self._postings: dict[str, dict[str, float]] = {}
        self._docs: dict[str, dict[str, float]] = {}
        self._vocab: list[str] | None = []

    def __len__(self) -> int:
        return len(self._docs)

    def upsert(self, sku: str, doc: Mapping[str, Any]) -> None:
        """(Re)index ``sku`` from its content fields."""
        self.remove(sku)
        terms = document_terms(doc)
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

    def score(self, query: str | None) -> dict[str, float] | None:
        """Relevance per matching SKU, or ``None`` when the query has no usable terms."""
        terms = query_terms(query or "")
        if not terms:
            return None
        vocab = self._sorted_vocab()
        totals: dict[str, float] = defaultdict(float)
        matched: dict[str, int] = defaultdict(int)
        for term in terms:
            best: dict[str, float] = dict(self._postings.get(term, {}))
            if len(term) >= MIN_PREFIX_LEN and term.isalpha():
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
            for sku, weight in best.items():
                totals[sku] += weight
                matched[sku] += 1
        n = len(terms)
        return {sku: round(totals[sku] * matched[sku] / n, 6) for sku in totals}
