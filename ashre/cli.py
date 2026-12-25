"""``ashre`` command line.

    ashre up [--reset]                         start the dev stack (PSP, registry, Kestrel, Voltline, console)
    ashre shop "<request>" [--ships-to FI] [--budget 0.50] [--yes]
                                               a headless buyer agent against the running stack: prints the
                                               agent-to-agent timeline, asks before it buys (unless --yes)
    ashre reset                                wipe ./var
    ashre conformance <mcp_url> [kit flags]    run the vendor conformance kit (e.g. --pay --psp-url URL)
    ashre check <shop-url>… [--batch FILE] [--out DIR] [--json]
                                               how ready is a webshop for AI shopping assistants? (public pages only)

Run it as ``uv run ashre …`` (console script) or ``uv run python -m ashre.cli …``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import os
import re
from pathlib import Path
import sys
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Sequence

import httpx

from . import devstack

TERMINAL_TYPES = {"session.completed", "session.failed", "session.cancelled"}
LANES = {"shopper": "SHOPPER", "buyer-agent": "BUYER AGENT", "registry": "REGISTRY", "psp": "PSP"}
TARGETS = {
    "session.started": "buyer-agent", "registry.discovered": "buyer-agent", "vendor.connected": "buyer-agent",
    "vendor.payment_required": "buyer-agent", "payment.access_paid": "buyer-agent", "vendor.access_granted": "buyer-agent",
    "vendor.search_results": "buyer-agent", "quote.received": "buyer-agent", "approval.required": "shopper",
    "approval.granted": "buyer-agent", "approval.declined": "buyer-agent", "reservation.held": "buyer-agent",
    "order.placed": "buyer-agent", "session.completed": "shopper", "session.failed": "shopper",
    "session.cancelled": "shopper",
}
SHIPPING = {"name": "Aino Virtanen", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100"}


# --------------------------------------------------------------------------- timeline printing


class TimelinePrinter:
    """Prints agent events as a readable A2A timeline (wire exchanges indented under their actor)."""

    def __init__(self, out: Callable[[str], None] = print, *, wire: bool = True, color: bool = False) -> None:
        self.out = out
        self.wire = wire
        self.color = color
        self.last_seq = 0

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def lane(self, actor: str) -> str:
        return LANES.get(actor, actor.upper())

    def event(self, ev: dict[str, Any]) -> None:
        self.last_seq = max(self.last_seq, int(ev.get("seq", 0)))
        etype = ev.get("type", "")
        if etype == "wire":
            if not self.wire:
                return
            w = ev.get("wire") or {}
            d = ev.get("data") or {}
            status = w.get("http_status", d.get("http_status"))
            chip = "no response" if status is None else ("402 Payment Required" if status == 402 else str(status))
            what = f"{w.get('method') or d.get('method') or ''} {w.get('tool') or d.get('tool') or ''}".strip()
            tone = "33" if status == 402 else ("31" if status is None or status >= 400 else "2")
            self.out(self._c(tone, f"        ↳ {self.lane(ev.get('actor', ''))} · {what} · {chip}"))
            return
        actor = ev.get("actor", "")
        target = TARGETS.get(etype)
        if etype in ("vendor.skipped", "payment.order_paid"):
            target = (ev.get("data") or {}).get("vendor_id")
        arrow = f" → {self.lane(target)}" if target and target != actor else ""
        ts = str(ev.get("ts", ""))[11:19]
        tone = "31" if etype in ("session.failed", "vendor.skipped", "quote.rejected") else (
            "32" if etype in ("quote.verified", "receipt.verified", "session.completed") else "1")
        self.out(f"[{ev.get('seq'):>3}] {ts}  {self._c(tone, self.lane(actor) + arrow)}  {ev.get('summary', '')}")


def _money(v: Any, currency: str = "EUR") -> str:
    return f"{v} {currency}" if v is not None else "—"


def print_offers(offers: list[dict[str, Any]], out: Callable[[str], None] = print) -> None:
    out("")
    out("Offers (nothing is bought until you approve one):")
    for i, o in enumerate(offers, start=1):
        sig = o.get("signature") or {}
        verified = "✓ signature verified" if sig.get("verified", o.get("signature_verified")) else "✕ signature NOT verified"
        badge = " ★ best match" if o.get("recommended") else ""
        out(f"  {i}. {o.get('vendor_name')} — {o.get('title')}{badge}")
        out(f"     total {_money(o.get('total'), o.get('currency', 'EUR'))} (shipping {o.get('shipping')}) · {verified}"
            f" · expires {str(o.get('expires_at', ''))[11:19]} UTC")
        for sub in o.get("substitutions") or []:
            if sub.get("kind") and sub["kind"] != "same":
                rep = sub.get("replacement") or {}
                out(f"     ⚠ {sub.get('sku')} → {rep.get('sku')} ({sub['kind']}): {sub.get('notice') or ''}")


async def ask(prompt: str, input_fn: Callable[[str], str] = input) -> str:
    return (await asyncio.to_thread(input_fn, prompt)).strip()


# --------------------------------------------------------------------------- shop (headless agent)


async def run_shop(text: str, *, registry_url: str, psp_url: str, ships_to: str = "FI", budget: str = "0.50",
                   yes: bool = False, http: httpx.AsyncClient | None = None, payer_id: str = "buyer-cli",
                   out: Callable[[str], None] = print, input_fn: Callable[[str], str] = input,
                   wire: bool = True, color: bool = False, order_db: str = ":memory:", clock: Any = None
                   ) -> dict[str, Any]:
    """Run one shopping session with a local ``BuyerAgent`` and print its timeline. Returns the snapshot."""
    from .buyer.agent import BuyerAgent, OfferExpired, ShoppingRequest
    from .buyer.orders import OrderBook
    from .payments.psp import PspWallet

    owns = http is None
    http = http or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
    book = OrderBook(order_db, clock=clock)
    agent = BuyerAgent(registry_url=registry_url, http=http, payment_wallet=PspWallet(psp_url, http), payer_id=payer_id,
                       order_book=book, clock=clock)
    printer = TimelinePrinter(out, wire=wire, color=color)
    try:
        session = await agent.start(ShoppingRequest(text=text, shipping={**SHIPPING, "country": ships_to},
                                                    query_budget=budget, ships_to=ships_to))
        out(f"Session {session.id}: “{text}” → {ships_to} · query budget {budget} EUR (approved)\n")

        async def pump() -> None:
            async for ev in session.bus.subscribe():
                printer.event(ev.model_dump(mode="json"))

        pumping = asyncio.create_task(pump())

        async def settle() -> None:  # let the printer catch up before prompting
            while printer.last_seq < session.bus.last_seq and not pumping.done():
                await asyncio.sleep(0)

        while True:
            await agent.wait(session.id)
            await settle()
            snap = session.snapshot()
            if snap["state"] != "awaiting_approval":
                break
            offers = snap["offers"]
            print_offers(offers, out)
            for link in snap.get("shop_links") or []:
                out(f"  · also on {link['vendor_name']}'s own webshop: {link['name']} — {link['price']} {link['currency']} "
                    f"(indicative) → {link['url']}")
            if yes:
                choice = offers[0]
                out(f"\n--yes: approving offer 1 ({choice['vendor_name']}, {choice['total']} {choice['currency']})\n")
            else:
                answer = await ask(f"\nApprove which offer? [1-{len(offers)}, d = decline]: ", input_fn)
                if answer.lower() in ("d", "n", "no", "decline", ""):
                    await agent.decide(session.id, approve=False)
                    continue
                try:
                    choice = offers[int(answer) - 1]
                except (ValueError, IndexError):
                    out("Not a valid choice; nothing was approved.")
                    continue
            try:
                await agent.decide(session.id, approve=True, offer_id=choice["offer_id"])
            except OfferExpired:
                out("That offer expired; the agent is fetching a fresh quote…")
        await pumping
        snap = session.snapshot()
        out("")
        if snap["state"] == "completed" and snap.get("order"):
            order = snap["order"]
            o = order["order"]
            verified = "✓ receipt signature verified" if order.get("receipt_verified") else "✕ receipt NOT verified"
            out(f"Order {o['order_id']} placed with {o['vendor_id']}: {o['total']} {o['currency']} · {order['status']} · {verified}")
        elif snap["state"] == "failed":
            err = snap.get("error") or {}
            out(f"The agent could not finish: {err.get('code')}: {err.get('message')}")
        else:
            out("Session cancelled. Nothing was bought.")
        out(f"Spent on catalog access: {snap['spent']['access']} of {snap['query_budget']['limit']} EUR")
        return snap
    finally:
        await agent.aclose()
        book.close()
        if owns:
            await http.aclose()


# --------------------------------------------------------------------------- conformance


def run_conformance(mcp_url: str, out: Callable[[str], None] = print, extra: Sequence[str] = ()) -> int:
    """Run ``ashre.conformance`` against ``mcp_url`` if it is installed; ``extra`` are the kit's own flags
    (``--pay``, ``--psp-url``, ``--json``, ...), passed through unchanged."""
    try:
        module = importlib.import_module("ashre.conformance")
    except ImportError:
        out("The conformance kit (ashre.conformance) is not available in this installation.")
        return 2
    for name in ("main", "cli", "run_cli"):
        fn = getattr(module, name, None)
        if callable(fn):
            result = fn([mcp_url, *extra])
            if inspect.isawaitable(result):
                result = asyncio.run(result)
            return int(result or 0) if not isinstance(result, bool) else (0 if result else 1)
    for name in ("run", "run_conformance", "check"):
        fn = getattr(module, name, None)
        if callable(fn):
            result = fn(mcp_url)
            if inspect.isawaitable(result):
                result = asyncio.run(result)
            out(str(getattr(result, "summary", result)))
            ok = getattr(result, "ok", getattr(result, "passed", True))
            return 0 if ok else 1
    out("ashre.conformance has no runnable entry point (main/run).")
    return 2


# --------------------------------------------------------------------------- argument parsing


def _budget(value: str) -> str:
    if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?", value):
        raise argparse.ArgumentTypeError("budget must look like 0.50")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("budget must look like 0.50") from exc
    if not Decimal("0.01") <= amount <= Decimal("5.00"):
        raise argparse.ArgumentTypeError("budget must be between 0.01 and 5.00")
    return f"{amount:.2f}"


def _country(value: str) -> str:
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise argparse.ArgumentTypeError("ships-to must be an ISO country code such as FI")
    return code


def _countries(value: str) -> list[str]:
    codes = [_country(v) for v in value.split(",") if v.strip()]
    if not codes:
        raise argparse.ArgumentTypeError("give at least one ISO country code, e.g. FI,SE")
    return codes


async def run_onboard(shop_url: str, *, operator: str, ships_to: list[str], feed_url: str | None = None,
                      currency: str | None = None, vendor_id: str | None = None, wait: float = 0.0,
                      out: Callable[[str], None] = print, http: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Onboard a webshop through the hosted operator (v0.3 draft, listing level 1) and report the outcome."""
    own = http is None
    client = http or httpx.AsyncClient(timeout=60.0)
    try:
        out(f"Onboarding {shop_url} through the ASHRE operator at {operator} …")
        body: dict[str, Any] = {"shop_url": shop_url, "ships_to": ships_to}
        for key, val in (("feed_url", feed_url), ("currency", currency), ("vendor_id", vendor_id)):
            if val:
                body[key] = val
        resp = await client.post(f"{operator}/v1/shops", json=body)
        if resp.status_code == 409:  # already hosted: re-check its proof instead
            shops = (await client.get(f"{operator}/v1/shops")).json()["shops"]
            origin = re.sub(r"^(https?://[^/]+).*$", r"\1", shop_url)
            existing = next((x for x in shops if x["homepage"].rstrip("/") == origin.rstrip("/")), None)
            if existing is None:
                raise RuntimeError(resp.json()["error"]["message"])
            out(f"  Already hosted as {existing['vendor_id']}; re-checking the ownership proof.")
            result = {**existing, **(await client.post(f"{operator}/v1/shops/{existing['vendor_id']}/verify")).json()}
        elif resp.status_code >= 400:
            raise RuntimeError(resp.json().get("error", {}).get("message", resp.text))
        else:
            result = resp.json()
            pv = result["preview"]
            out(f"  Read the {pv['platform']} catalog of {pv['name']}: {pv['product_count']} products in "
                f"{len(pv['categories'])} categories" + (f" ({pv['skipped_count']} skipped)" if pv["skipped_count"] else ""))
            for item in pv["skipped"][:5]:
                out(f"    skipped {item['id']}: {item['reason']}")
            out(f"  Hosted catalog endpoint: {result['mcp_endpoint']}")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while result["status"] == "awaiting_proof" and loop.time() < deadline:
            await asyncio.sleep(2.0)
            result = {**result, **(await client.post(f"{operator}/v1/shops/{result['vendor_id']}/verify")).json()}
        if result["status"] == "live":
            took = result.get("timings", {}).get("total_s")
            out(f"  ✓ Live{f' in {took} s' if took is not None else ''}: shopping agents can find "
                f"{result.get('preview', {}).get('name') or result.get('name') or result['vendor_id']} through the registry now.")
        elif result["status"] == "awaiting_proof":
            proof = result["proof"]
            out("  … Waiting for proof that the shop is yours. Add one of these to the shop, then run this again "
                "(or pass --wait 60):")
            out(f"      {proof['meta_tag']}      (in the homepage <head>)")
            out(f"      DNS TXT {proof['dns_name']}  →  {proof['dns_value']}")
        else:
            out(f"  ✗ {result['status']}: {result.get('verification_error')}")
        return result
    finally:
        if own:
            await client.aclose()


async def run_check(urls: Sequence[str], *, out_dir: str | None = None, as_json: bool = False, delay: float = 0.5,
                    out: Callable[[str], None] = print, http: httpx.AsyncClient | None = None,
                    url_check: Callable[[str], Any] | None = None, concurrency: int = 4,
                    user_agent: str | None = None) -> list[Any]:
    """Check shops for agent readiness. One to three shops print a full report each; more print a summary table.
    ``out_dir`` also gets one JSON and one text report per shop, plus summary.md and summary.csv."""
    from .readiness import check_shop
    from .readiness.check import USER_AGENT, _origin
    from .readiness.report import render_text, summary_csv, summary_markdown
    from .registry.verify import url_policy

    unique: dict[str, str] = {}
    for url in urls:
        try:
            unique.setdefault(_origin(url), url)
        except ValueError:
            unique.setdefault(url, url)
    if url_check is None:
        url_check = url_policy(allow_private=os.environ.get("ASHRE_ALLOW_PRIVATE_URLS") == "1")
    client = http or httpx.AsyncClient()
    gate = asyncio.Semaphore(concurrency)

    async def one(url: str) -> Any:
        async with gate:
            return await check_shop(url, http=client, url_check=url_check, delay=delay, user_agent=user_agent or USER_AGENT)

    try:
        reports = list(await asyncio.gather(*(one(u) for u in unique.values())))
    finally:
        if http is None:
            await client.aclose()
    if as_json:
        data = [r.to_dict() for r in reports]
        out(json.dumps(data[0] if len(data) == 1 else data, indent=2, ensure_ascii=False))
    elif len(reports) <= 3:
        out("\n\n".join(render_text(r) for r in reports))
    else:
        out(summary_markdown(reports))
    if out_dir:
        folder = Path(out_dir)
        folder.mkdir(parents=True, exist_ok=True)
        for r in reports:
            slug = re.sub(r"[^a-z0-9.-]+", "-", (r.origin or r.shop).split("://", 1)[-1].lower()).strip("-") or "shop"
            (folder / f"{slug}.json").write_text(json.dumps(r.to_dict(), indent=2, ensure_ascii=False) + "\n")
            (folder / f"{slug}.txt").write_text(render_text(r) + "\n")
        (folder / "summary.md").write_text(summary_markdown(reports))
        (folder / "summary.csv").write_text(summary_csv(reports))
        out(f"Reports written to {folder}/ (one per shop, plus summary.md and summary.csv).")
    return reports


def _batch_urls(path: str) -> list[str]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ashre", description="ASHRE — Agent Shopping Registry (v0.2 platform)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("up", help="start the dev stack (PSP, registry, Kestrel, Voltline, console)")
    p_up.add_argument("--reset", action="store_true", help="wipe ./var first")
    p_up.add_argument("--var", default="var", help="data directory (default ./var)")
    p_up.add_argument("--host", default="127.0.0.1", help="interface to bind (default 127.0.0.1)")

    p_shop = sub.add_parser("shop", help="shop headlessly against the running stack")
    p_shop.add_argument("request", help='what to buy, e.g. "waterproof jacket under 200 EUR"')
    p_shop.add_argument("--ships-to", type=_country, default="FI")
    p_shop.add_argument("--budget", type=_budget, default="0.50", help="query budget for paid catalog access (EUR)")
    p_shop.add_argument("--yes", action="store_true", help="approve the recommended offer without asking")
    p_shop.add_argument("--registry", default="http://127.0.0.1:8100")
    p_shop.add_argument("--psp", default="http://127.0.0.1:8101")
    p_shop.add_argument("--no-wire", action="store_true", help="hide the raw wire exchanges")

    p_reset = sub.add_parser("reset", help="wipe ./var (databases, logs and dev keys)")
    p_reset.add_argument("--var", default="var")

    p_onb = sub.add_parser("onboard", help="list a webshop in seconds through the hosted operator (v0.3 draft)")
    p_onb.add_argument("shop_url", help="the webshop's address, e.g. http://127.0.0.1:8400")
    p_onb.add_argument("--ships-to", type=_countries, default=["FI"], help="delivery countries, e.g. FI,SE,EE")
    p_onb.add_argument("--feed", help="product feed URL (Google Merchant Center format) if the shop has no public catalog")
    p_onb.add_argument("--currency", help="the shop's currency, when it cannot be detected")
    p_onb.add_argument("--vendor-id", help="the listing id (default: from the shop name)")
    p_onb.add_argument("--wait", type=float, default=0.0, help="seconds to keep re-checking the ownership proof")
    p_onb.add_argument("--operator", default="http://127.0.0.1:8300")

    p_chk = sub.add_parser("check", help="how ready is a webshop for AI shopping assistants? (reads public pages only)")
    p_chk.add_argument("urls", nargs="*", help="shop addresses, e.g. shop.example or https://shop.example")
    p_chk.add_argument("--batch", help="a text file with one shop address per line (# starts a comment)")
    p_chk.add_argument("--out", help="write a report per shop and a summary here, e.g. var/readiness")
    p_chk.add_argument("--json", action="store_true", help="print JSON instead of text")
    p_chk.add_argument("--delay", type=float, default=0.5, help="seconds between requests to the same shop (default 0.5)")
    p_chk.add_argument("--user-agent", help="how the check introduces itself to shops (default: AgenticRegistry-ReadinessCheck, a neutral name)")

    p_conf = sub.add_parser("conformance", help="run the vendor MCP conformance kit")
    p_conf.add_argument("mcp_url")
    p_conf.add_argument("kit_args", nargs=argparse.REMAINDER,
                        help="flags passed to the kit, e.g. --pay --psp-url http://127.0.0.1:8101 --json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``ashre`` console script."""
    args = build_parser().parse_args(argv)
    if args.command == "up":
        try:
            devstack.up(args.var, do_reset=args.reset, host=args.host)
        except devstack.StackError as exc:
            print(f"ashre up failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "reset":
        removed = devstack.reset(args.var)
        print(f"Removed {args.var}/" if removed else f"Nothing to remove ({args.var}/ does not exist).")
        return 0
    if args.command == "conformance":
        return run_conformance(args.mcp_url, extra=args.kit_args)
    if args.command == "check":
        urls = list(args.urls) + (_batch_urls(args.batch) if args.batch else [])
        if not urls:
            print("Give at least one shop address, or --batch FILE.", file=sys.stderr)
            return 2
        reports = asyncio.run(run_check(urls, out_dir=args.out, as_json=args.json, delay=args.delay, user_agent=args.user_agent))
        return 1 if all(r.error for r in reports) else 0
    if args.command == "onboard":
        try:
            result = asyncio.run(run_onboard(args.shop_url, operator=args.operator, ships_to=args.ships_to,
                                             feed_url=args.feed, currency=args.currency, vendor_id=args.vendor_id,
                                             wait=args.wait))
        except httpx.HTTPError as exc:
            print(f"Could not reach the operator ({exc}). Is `ashre up` running?", file=sys.stderr)
            return 1
        except RuntimeError as exc:
            print(f"Onboarding failed: {exc}", file=sys.stderr)
            return 1
        return 0 if result["status"] in ("live", "awaiting_proof") else 1
    if args.command == "shop":
        try:
            snap = asyncio.run(run_shop(args.request, registry_url=args.registry, psp_url=args.psp,
                                        ships_to=args.ships_to, budget=args.budget, yes=args.yes,
                                        wire=not args.no_wire, color=sys.stdout.isatty()))
        except httpx.HTTPError as exc:
            print(f"Could not reach the stack ({exc}). Is `ashre up` running?", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
        return 0 if snap["state"] in ("completed", "cancelled") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
