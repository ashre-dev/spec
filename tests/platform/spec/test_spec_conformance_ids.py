"""spec/ashre-v0.2.md: conformance requirement IDs are stable, unique and all listed in Section 14."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = ROOT / "spec" / "ashre-v0.2.md"
ID_RE = re.compile(r"ASHRE-[A-Z0-9]+-\d{3}")
ROW_RE = re.compile(r"^\| (ASHRE-[A-Z0-9]+-\d{3}) \| (MUST|SHOULD|MAY) \|", re.MULTILINE)


def _sections() -> tuple[str, str]:
    text = SPEC.read_text(encoding="utf-8")
    body, _, conformance = text.partition("## 14. Conformance requirements")
    assert conformance, "Section 14 missing"
    conformance = conformance.split("## Appendix A.")[0]
    return body, conformance


def test_every_requirement_cited_in_the_text_is_listed_in_section_14():
    body, conformance = _sections()
    listed = {m.group(1) for m in ROW_RE.finditer(conformance)}
    cited = set(re.findall(r"\[(ASHRE-[A-Z0-9]+-\d{3})\]", body))
    assert cited, "no requirement IDs cited in the normative text"
    assert cited - listed == set(), f"cited but not in Section 14: {sorted(cited - listed)}"


def test_section_14_ids_are_unique_and_well_formed():
    _, conformance = _sections()
    rows = [m.group(1) for m in ROW_RE.finditer(conformance)]
    dupes = [i for i, n in Counter(rows).items() if n > 1]
    assert not dupes, f"duplicate IDs: {dupes}"
    assert len(rows) >= 100
    assert all(ID_RE.fullmatch(i) for i in rows)


def test_section_14_ids_are_contiguous_per_series():
    _, conformance = _sections()
    series: dict[str, list[int]] = {}
    for m in ROW_RE.finditer(conformance):
        prefix, _, num = m.group(1).rpartition("-")
        series.setdefault(prefix, []).append(int(num))
    for prefix, nums in series.items():
        assert sorted(nums) == list(range(1, max(nums) + 1)), f"{prefix} has gaps: {sorted(nums)}"
