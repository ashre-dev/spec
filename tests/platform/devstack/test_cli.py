"""``ashre`` CLI: argument parsing, ``reset``, ``conformance`` (optional kit) and the headless ``shop``
flow with the real ``BuyerAgent`` against the in-process network (timeline printed, approval asked)."""

from __future__ import annotations

import sys
import types

import pytest

from ashre import cli
from ashre.stack import InProcessStack


@pytest.fixture
async def stack(clock):
    s = await InProcessStack.start(clock=clock)
    yield s
    await s.aclose()


def test_parser_shop_options():
    args = cli.build_parser().parse_args(["shop", "waterproof jacket", "--ships-to", "se", "--budget", "0.2", "--yes"])
    assert args.request == "waterproof jacket" and args.ships_to == "SE" and args.budget == "0.20" and args.yes
    args = cli.build_parser().parse_args(["up", "--reset"])
    assert args.reset is True and args.var == "var"


@pytest.mark.parametrize("argv", [["shop", "x", "--budget", "9"], ["shop", "x", "--budget", "abc"],
                                  ["shop", "x", "--ships-to", "Finland"], []])
def test_parser_rejects_bad_input(argv, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_reset_command(tmp_path, capsys):
    var = tmp_path / "var"
    var.mkdir()
    (var / "psp.db").write_text("x")
    assert cli.main(["reset", "--var", str(var)]) == 0 and not var.exists()
    assert "Removed" in capsys.readouterr().out
    assert cli.main(["reset", "--var", str(var)]) == 0
    assert "Nothing to remove" in capsys.readouterr().out


def test_conformance_reports_when_the_kit_is_missing(monkeypatch, capsys):
    real_import = cli.importlib.import_module

    def fake_import(name, *a, **kw):
        if name == "ashre.conformance":
            raise ImportError(name)
        return real_import(name, *a, **kw)

    monkeypatch.setattr(cli.importlib, "import_module", fake_import)
    assert cli.main(["conformance", "http://localhost:8202/mcp"]) == 2
    assert "not available" in capsys.readouterr().out


def test_conformance_runs_the_kit_when_present(monkeypatch):
    seen = []
    kit = types.ModuleType("ashre.conformance")
    kit.main = lambda argv: seen.append(argv) or 0
    monkeypatch.setitem(sys.modules, "ashre.conformance", kit)
    assert cli.main(["conformance", "http://localhost:8202/mcp"]) == 0
    assert seen == [["http://localhost:8202/mcp"]]


def test_conformance_passes_the_kits_own_flags_through(monkeypatch):
    seen = []
    kit = types.ModuleType("ashre.conformance")
    kit.main = lambda argv: seen.append(argv) or 0
    monkeypatch.setitem(sys.modules, "ashre.conformance", kit)
    argv = ["conformance", "http://127.0.0.1:8202/mcp", "--pay", "--psp-url", "http://127.0.0.1:8101", "--json"]
    assert cli.main(argv) == 0
    assert seen == [["http://127.0.0.1:8202/mcp", "--pay", "--psp-url", "http://127.0.0.1:8101", "--json"]]


async def test_shop_with_yes_prints_the_timeline_and_places_an_order(stack):
    lines: list[str] = []
    snap = await cli.run_shop("USB-C power bank 20000mAh", registry_url=stack.registry_url, psp_url=stack.psp_url,
                              yes=True, http=stack.http, clock=stack.clock, out=lines.append)
    text = "\n".join(lines)
    assert snap["state"] == "completed" and snap["order"]["receipt_verified"] is True
    assert "402 Payment Required" in text  # the paid-access exchange is visible
    assert "REGISTRY → BUYER AGENT" in text and "Offers (nothing is bought until you approve one)" in text
    assert "--yes: approving offer 1" in text and "receipt signature verified" in text
    assert "at_" not in text.replace("at_…", "")  # no access token in the printed wire log


async def test_shop_asks_and_declines_on_d(stack):
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "d"

    lines: list[str] = []
    snap = await cli.run_shop("waterproof jacket under 200 EUR", registry_url=stack.registry_url, psp_url=stack.psp_url,
                              http=stack.http, clock=stack.clock, out=lines.append, input_fn=answer, wire=False)
    assert prompts and "Approve which offer?" in prompts[0]
    assert snap["state"] == "cancelled" and "Nothing was bought" in "\n".join(lines)
    assert not any("↳" in line for line in lines)  # --no-wire hides raw exchanges


async def test_shop_approves_the_chosen_offer(stack):
    snap = await cli.run_shop("USB-C power bank 20000mAh", registry_url=stack.registry_url, psp_url=stack.psp_url,
                              http=stack.http, clock=stack.clock, out=lambda _: None, input_fn=lambda _: "2")
    assert snap["state"] == "completed"
    assert snap["order"]["order"]["vendor_id"] == "kestrel-outdoor"  # offer 2 is the Kestrel power bank


def test_timeline_printer_formats_wire_and_semantic_events():
    out: list[str] = []
    printer = cli.TimelinePrinter(out.append)
    printer.event({"seq": 4, "type": "wire", "actor": "kestrel-outdoor", "data": {},
                   "wire": {"method": "tools/call", "tool": "search_products", "http_status": 402}})
    printer.event({"seq": 5, "ts": "2027-01-15T10:00:02.113Z", "type": "vendor.payment_required",
                   "actor": "kestrel-outdoor", "summary": "Kestrel asks 0.05 EUR.", "data": {}})
    assert out[0].strip() == "↳ KESTREL-OUTDOOR · tools/call search_products · 402 Payment Required"
    assert out[1] == "[  5] 10:00:02  KESTREL-OUTDOOR → BUYER AGENT  Kestrel asks 0.05 EUR."
    assert printer.last_seq == 5
