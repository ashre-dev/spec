"""The kit's requirement catalog is exactly spec/ashre-v0.2.md §14 (ids, levels, roles, test modes)."""

from __future__ import annotations

import re
from pathlib import Path

from ashre.conformance import REQUIREMENTS, ConformanceReport
from ashre.conformance.report import blank_results

SPEC = Path(__file__).resolve().parents[3] / "spec" / "ashre-v0.2.md"
ROW = re.compile(r"^\| (ASHRE-[A-Z0-9]+-\d{3}) \| (MUST|SHOULD|MAY) \| ([^|]+) \| (.+?) \| (.+) \|$", re.MULTILINE)


def spec_rows() -> list[tuple[str, str, str, str]]:
    section = SPEC.read_text(encoding="utf-8").partition("## 14. Conformance requirements")[2]
    section = section.split("## Appendix A.")[0]
    rows = []
    for m in ROW.finditer(section):
        mode = re.search(r"\(([^()]*)\)\s*$", m.group(5).strip())
        rows.append((m.group(1), m.group(2), m.group(3).strip(), mode.group(1).strip() if mode else ""))
    return rows


def test_catalog_matches_section_14_exactly():
    assert [(r[0], r[1], r[2], r[4]) for r in REQUIREMENTS] == spec_rows()
    assert len(REQUIREMENTS) == 146


def test_every_requirement_gets_exactly_one_result_slot():
    slots = blank_results()
    assert list(slots) == [r[0] for r in REQUIREMENTS]
    report = ConformanceReport("http://x.test/mcp", results=list(slots.values()))
    assert report.summary() == {"pass": 0, "fail": 0, "skip": 146, "total": 146} and report.ok
