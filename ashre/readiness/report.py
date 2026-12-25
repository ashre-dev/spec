"""Readiness reports: plain text for a shop owner, and a summary of many shops (Markdown table and CSV)."""

from __future__ import annotations

import csv
import io
from collections import Counter

from .check import AREAS, ASSISTANTS, BAD, GOOD, INFO, SKIP, WARN, Report

MARK = {GOOD: "✓", WARN: "!", BAD: "✗", INFO: "·", SKIP: "-"}


def render_text(rep: Report) -> str:
    name = (rep.origin or rep.shop).split("://", 1)[-1]
    lines = [f"Agent readiness: {name}"]
    if rep.error:
        return "\n".join(lines + [f"  Could not check: {rep.error}"])
    meta = [f"platform: {rep.platform}" if rep.platform else None, "early adopter of agent standards" if rep.early_adopter else None]
    lines.append(f"Overall: {rep.verdict}" + (f"  ({'; '.join(m for m in meta if m)})" if any(meta) else ""))
    for n, (area, question) in enumerate(AREAS.items(), 1):
        found = [x for x in rep.findings if x.area == area]
        if not found:
            continue
        lines += ["", f"{n}. {question}"]
        lines += [f"   {MARK[x.status]} {x.message}" for x in found]
    fixes = [x.fix for x in sorted(rep.findings, key=lambda x: [BAD, WARN, INFO, SKIP, GOOD].index(x.status))
             if x.fix and x.status in (BAD, WARN)]
    if fixes:
        lines += ["", "What to do next:"] + [f"   {i}. {fix}" for i, fix in enumerate(fixes[:3], 1)]
    lines += ["", f"Checked with {rep.requests} requests, reading public pages only and following robots.txt."]
    return "\n".join(lines)


def _row(rep: Report) -> dict[str, str]:
    s = rep.signals
    blocked = s.get("assistants_blocked", [])
    return {
        "shop": (rep.origin or rep.shop).split("://", 1)[-1],
        "verdict": rep.verdict,
        "platform": rep.platform or "",
        "assistants can visit": "" if rep.error else ("all" if not blocked else "none" if len(blocked) == len(ASSISTANTS) else f"blocks {len(blocked)}"),
        "blocks AI training": "" if rep.error else ("yes" if s.get("training_blocked") else "no"),
        "product data": s.get("product_data", ""),
        "catalog": s.get("catalog", ""),
        "UCP profile": s.get("ucp", ""),
        "MCP servers": str(s.get("mcp_servers", "")),
        "llms.txt": "" if rep.error else ("yes" if s.get("llms_txt") else "no"),
    }


def summary_csv(reports: list[Report]) -> str:
    rows = [_row(r) for r in reports]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]) if rows else ["shop"])
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def summary_markdown(reports: list[Report]) -> str:
    rows = [_row(r) for r in reports]
    checked = [r for r in reports if not r.error]
    verdicts = Counter(r.verdict for r in reports)
    share = lambda pred: f"{sum(1 for r in checked if pred(r))} of {len(checked)}"  # noqa: E731
    head = [
        f"# Agent readiness of {len(reports)} webshops", "",
        "Verdicts: " + ", ".join(f"{v} {n}" for v, n in verdicts.most_common()), "",
        f"- Let every assistant visit their product pages: {share(lambda r: not r.signals.get('assistants_blocked'))}",
        f"- Describe products for machines (complete schema.org data): {share(lambda r: r.signals.get('product_data') == 'complete')}",
        f"- Offer a whole-catalog view (feed or product sitemap): {share(lambda r: r.signals.get('catalog') in ('feed', 'sitemap'))}",
        f"- Publish a UCP profile: {share(lambda r: r.signals.get('ucp') == 'valid')}",
        f"- List an MCP server for agents: {share(lambda r: r.signals.get('mcp_servers'))}",
        f"- Block AI training: {share(lambda r: r.signals.get('training_blocked'))}", "",
    ]
    if not rows:
        return "\n".join(head)
    cols = list(rows[0])
    table = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    table += ["| " + " | ".join(row[c] for c in cols) + " |" for row in rows]
    return "\n".join(head + table) + "\n"
