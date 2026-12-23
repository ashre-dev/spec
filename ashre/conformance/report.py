"""Conformance results: one ``CheckResult`` per spec requirement, collected in a ``ConformanceReport``."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from .requirements import BY_ID, REQUIREMENTS

Status = Literal["pass", "fail", "skip"]


@dataclass
class CheckResult:
    """The outcome for one conformance requirement."""

    id: str
    title: str
    status: Status
    detail: str = ""
    mode: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConformanceReport:
    """Every requirement of spec §14 with its status, in spec order."""

    mcp_url: str
    vendor_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    results: list[CheckResult] = field(default_factory=list)
    side_effects: list[str] = field(default_factory=list)
    """What an active run left behind (payments, orders, reservations)."""

    def by_id(self, requirement_id: str) -> CheckResult:
        for r in self.results:
            if r.id == requirement_id:
                return r
        raise KeyError(requirement_id)

    def status(self, requirement_id: str) -> Status:
        return self.by_id(requirement_id).status

    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == "fail"]

    @property
    def ok(self) -> bool:
        """True when no check failed (skips are allowed)."""
        return not self.failures()

    def summary(self) -> dict[str, int]:
        counts = {"pass": 0, "fail": 0, "skip": 0}
        for r in self.results:
            counts[r.status] += 1
        return {**counts, "total": len(self.results)}

    def to_dict(self) -> dict[str, Any]:
        return {"mcp_url": self.mcp_url, "vendor_id": self.vendor_id, "started_at": self.started_at,
                "finished_at": self.finished_at, "summary": self.summary(), "ok": self.ok,
                "side_effects": list(self.side_effects),
                "results": [r.to_dict() for r in self.results]}

    def to_markdown(self) -> str:
        """A human-readable report: summary, failures first, then the full table."""
        s = self.summary()
        lines = [f"# ASHRE conformance report — {self.vendor_id or 'unknown vendor'}", "",
                 f"- Endpoint: `{self.mcp_url}`",
                 f"- Run: {self.started_at or '?'} → {self.finished_at or '?'}",
                 f"- Result: **{'PASS' if self.ok else 'FAIL'}** — {s['pass']} pass, {s['fail']} fail, "
                 f"{s['skip']} skip ({s['total']} requirements)", ""]
        if self.side_effects:
            lines += ["## Side effects of this run", ""] + [f"- {e}" for e in self.side_effects] + [""]
        if self.failures():
            lines += ["## Failures", ""]
            lines += [f"- **{r.id}** {r.title} — {r.detail}" for r in self.failures()]
            lines.append("")
        lines += ["## All requirements", "", "| ID | Status | Mode | Requirement | Detail |", "|---|---|---|---|---|"]
        for r in self.results:
            detail = r.detail.replace("|", "\\|").replace("\n", " ")
            title = r.title.replace("|", "\\|")
            lines.append(f"| {r.id} | {r.status.upper()} | {r.mode} | {title} | {detail} |")
        return "\n".join(lines) + "\n"


def blank_results() -> dict[str, CheckResult]:
    """One placeholder per requirement (filled in by the kit), keyed by id, in spec order."""
    return {rid: CheckResult(rid, title, "skip", "", mode) for rid, _level, _role, title, mode in REQUIREMENTS}


def requirement_title(requirement_id: str) -> str:
    return BY_ID[requirement_id][3]
