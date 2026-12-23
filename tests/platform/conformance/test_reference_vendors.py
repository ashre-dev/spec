"""The conformance kit passes every applicable check against Kestrel and Voltline, in-process with the real PSP."""

from __future__ import annotations

import asyncio
import json

import httpx

from ashre.conformance import REQUIREMENTS, main, run_conformance
from ashre.stack import InProcessStack

from .conftest import KESTREL, VOLTLINE, production_config

VENDOR_MODES = ("P", "A", "P/A", "A/P", "P/M", "A/B", "P/B", "A, skipped if none",
                "A, simulator; skipped if all methods accepted")
DATA_DEPENDENT = {"ASHRE-TOOL-008", "ASHRE-TOOL-009", "ASHRE-QT-002", "ASHRE-QT-003", "ASHRE-QT-013",
                  "ASHRE-CHK-011", "ASHRE-RES-001", "ASHRE-RES-002"}
"""Checks that need a particular catalog state (retired products, an unaccepted method, a low-stock item)."""
PARTIAL = {"ASHRE-CONV-006", "ASHRE-ACC-003", "ASHRE-QT-004", "ASHRE-CHK-014", "ASHRE-SIG-006"}
"""Checks the kit can only run in part against a vendor: reported as ``skip`` with a ``partial:`` detail."""
OPT_IN = {"ASHRE-CHK-006"}
"""Leaves a pending bank-transfer order behind, so it only runs with ``pending_orders=True``."""


def vendor_checks() -> list[str]:
    return [r[0] for r in REQUIREMENTS if r[4] in VENDOR_MODES]


def assert_applicable_checks_pass(report, *, conditional: set[str]) -> None:
    assert report.ok, report.to_markdown()
    for rid in vendor_checks():
        status = report.status(rid)
        if rid in PARTIAL:
            assert status == "skip" and report.by_id(rid).detail.startswith("partial:"), (rid, status)
        elif rid in OPT_IN:
            assert status == "skip" and "pending_orders" in report.by_id(rid).detail
        elif rid in conditional:
            assert status in ("pass", "skip"), (rid, report.by_id(rid).detail)
        else:
            assert status == "pass", (rid, status, report.by_id(rid).detail)
    assert all(r.detail for r in report.results if r.status == "skip")


async def test_kestrel_passes_every_applicable_check(network):
    report = await network.conformance(KESTREL)
    assert report.vendor_id == KESTREL
    assert_applicable_checks_pass(report, conditional=DATA_DEPENDENT)
    summary = report.summary()
    assert summary["fail"] == 0 and summary["pass"] >= 90 and summary["total"] == len(REQUIREMENTS)
    assert report.status("ASHRE-REG-003") == "skip" and "registry" in report.by_id("ASHRE-REG-003").detail
    assert report.status("ASHRE-CB-001") == "skip" and "merchant" in report.by_id("ASHRE-CB-001").detail


async def test_voltline_passes_every_applicable_check(network):
    report = await network.conformance(VOLTLINE)
    assert_applicable_checks_pass(report, conditional=DATA_DEPENDENT - {"ASHRE-CHK-011"})
    assert report.status("ASHRE-CHK-011") == "pass"  # Voltline does not accept UPI: the method check runs


async def test_after_a_refresh_with_pruned_history_the_lifecycle_checks_run_and_pass(network):
    await network.admin(VOLTLINE, "PATCH", "/admin/policies", json={"feed_retention_events": 50})
    resp = await network.admin(VOLTLINE, "POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": False})
    assert resp.status_code == 200
    report = await network.conformance(VOLTLINE)
    assert report.ok, report.to_markdown()
    for rid in ("ASHRE-TOOL-008", "ASHRE-TOOL-009", "ASHRE-QT-002", "ASHRE-QT-003", "ASHRE-QT-013", "ASHRE-LC-010",
                "ASHRE-LC-014", "ASHRE-LC-007"):
        assert report.status(rid) == "pass", (rid, report.by_id(rid).detail)
    assert report.by_id("ASHRE-QT-002").detail == ""  # all three issue kinds were exercised


async def test_without_a_wallet_passive_checks_pass_and_active_ones_skip(network):
    report = await run_conformance(network.vendors[KESTREL].mcp_endpoint, network.http, clock=network.clock)
    assert report.ok
    passive = [r[0] for r in REQUIREMENTS if r[4] == "P" and r[0] != "ASHRE-CONV-006"]  # listing SKUs is gated
    assert report.status("ASHRE-CONV-006") == "skip" and "paid access" in report.by_id("ASHRE-CONV-006").detail
    assert all(report.status(rid) == "pass" for rid in passive), [
        (rid, report.by_id(rid).detail) for rid in passive if report.status(rid) != "pass"]
    assert report.status("ASHRE-QT-004") == "skip" and "PaymentWallet" in report.by_id("ASHRE-QT-004").detail
    assert report.status("ASHRE-CONV-002") == "pass"  # P/A: the passive part ran


async def test_report_renders_markdown_and_json(network):
    report = await network.conformance(KESTREL, max_get_product=10)
    md = report.to_markdown()
    assert md.startswith("# ASHRE conformance report — kestrel-outdoor") and "**PASS**" in md
    assert md.count("\n| ASHRE-") == len(REQUIREMENTS)
    data = json.loads(json.dumps(report.to_dict()))
    assert data["ok"] is True and data["summary"] == report.summary() and len(data["results"]) == len(REQUIREMENTS)
    assert {"id", "title", "status", "detail", "mode"} <= set(data["results"][0])


def test_main_runs_the_kit_and_returns_an_exit_code(monkeypatch, capsys):
    """``ashre conformance <mcp_url> --pay`` (wired by the CLI) over the in-process network."""
    stack = asyncio.run(InProcessStack.start(vendors=[production_config(KESTREL)]))  # real clock: the kit's default
    real_client = httpx.AsyncClient
    monkeypatch.setattr("ashre.conformance.kit.httpx.AsyncClient",
                        lambda **kw: real_client(transport=stack.transport, **kw))
    try:
        code = main([stack.vendors[KESTREL].mcp_endpoint, "--pay", "--max-get-product", "5"])
        out = capsys.readouterr().out
        assert code == 0, out
        assert "**PASS**" in out and "ASHRE-QT-014 | PASS" in out and "## Side effects of this run" in out
        code = main([stack.vendors[KESTREL].mcp_endpoint, "--json"])
        data = json.loads(capsys.readouterr().out)
        assert code == 0 and data["vendor_id"] == KESTREL and data["summary"]["fail"] == 0
    finally:
        asyncio.run(stack.aclose())
