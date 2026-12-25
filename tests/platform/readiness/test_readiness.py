"""Agent readiness check: fake shops over httpx.MockTransport, robots.txt rules, politeness, and the CLI."""

from __future__ import annotations

import json

import httpx
import pytest

from ashre.cli import _batch_urls, build_parser, run_check
from ashre.readiness import check_shop
from ashre.readiness.check import ASSISTANTS, Robots
from ashre.readiness.report import render_text, summary_markdown
from ashre.registry.verify import url_policy

HTML = "text/html; charset=utf-8"


def jsonld(obj) -> str:
    return f'<script type="application/ld+json">{json.dumps(obj)}</script>'


PRODUCT = {"@context": "https://schema.org", "@type": "Product", "name": "Aurora crew-neck sweater", "image": "/a.jpg",
           "gtin13": "6400000000017", "brand": {"@type": "Brand", "name": "Kuura"},
           "offers": {"@type": "Offer", "price": "149.00", "priceCurrency": "EUR", "availability": "https://schema.org/InStock"}}
UCP = {"ucp": {"version": "2026-08-25",
               "services": {"dev.ucp.shopping": [{"version": "2026-08-25", "transport": "mcp", "endpoint": "https://ready.test/ucp/mcp"}]},
               "capabilities": {"dev.ucp.shopping.checkout": [{"version": "2026-08-25", "spec": "s", "schema": "x"}]},
               "payment_handlers": {}}}

SHOPS: dict[str, tuple[int, str, str] | tuple[int, str, str, dict]] = {
    # a shop that's ready, and an early adopter
    "https://ready.test/robots.txt": (200, "text/plain", "User-agent: GPTBot\nDisallow: /\n\nUser-agent: CCBot\nDisallow: /\n\n"
                                                         "User-agent: *\nDisallow: /cart\n\nSitemap: https://ready.test/sitemap.xml\n"),
    "https://ready.test/": (200, HTML, '<html><script src="https://cdn.shopify.com/s/x.js"></script>'
                                       + jsonld({"@context": "https://schema.org", "@type": "Organization", "name": "Kuura"})
                                       + '<a href="/products/aurora-sweater">Aurora</a></html>'),
    "https://ready.test/sitemap.xml": (200, "application/xml", "<sitemapindex><sitemap><loc>https://ready.test/sitemap_pages_1.xml</loc></sitemap>"
                                                               "<sitemap><loc>https://ready.test/sitemap_products_1.xml</loc></sitemap></sitemapindex>"),
    "https://ready.test/sitemap_products_1.xml": (200, "application/xml", "<urlset><url><loc>https://ready.test/products/aurora-sweater</loc></url></urlset>"),
    "https://ready.test/products/aurora-sweater": (200, HTML, "<html>" + jsonld({"@graph": [PRODUCT]}) + "</html>"),
    "https://ready.test/products.json?limit=1": (200, "application/json", json.dumps({"products": [{"id": 1}]})),
    "https://ready.test/.well-known/ucp": (200, "application/json", json.dumps(UCP)),
    "https://ready.test/.well-known/ai-catalog.json": (200, "application/json", json.dumps(
        {"entries": [{"type": "application/mcp-server-card+json", "url": "https://ready.test/ucp/mcp/server-card"}]})),
    "https://ready.test/llms.txt": (200, "text/plain", "# Kuura Knitwear\n> Merino knitwear from Finland.\n"),
    # a WooCommerce shop that blocks two assistants from its product pages, with old-style product data
    "https://partly.test/robots.txt": (200, "text/plain", "User-agent: *\nAllow: /\n\nUser-agent: OAI-SearchBot\nUser-agent: PerplexityBot\n"
                                                          "Disallow: /product/\n"),
    "https://partly.test/": (200, HTML, '<html><link href="/wp-content/plugins/woocommerce/x.css"><a href="/product/wool-socks/">Socks</a></html>'),
    "https://partly.test/product/wool-socks/": (200, HTML, '<div itemscope itemtype="https://schema.org/Product"><span itemprop="name">Socks</span></div>'),
    "https://partly.test/wp-json/wc/store/v1/products?per_page=1": (200, "application/json", "[]"),
    # a bare shop: no robots.txt, no sitemap, no product data
    "https://bare.test/": (200, HTML, '<html><a href="https://bare.test/tuote/villasukat">Villasukat</a><a href="https://elsewhere.test/products/x">x</a></html>'),
    "https://bare.test/tuote/villasukat": (200, HTML, "<html><h1>Villasukat</h1><p>19,00 €</p></html>"),
    # redirects to www, whose robots.txt is different
    "https://redirect.test/robots.txt": (200, "text/plain", "User-agent: *\nDisallow:\n"),
    "https://redirect.test/": (301, HTML, "", {"location": "https://www.redirect.test/"}),
    "https://www.redirect.test/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /p/\n"),
    "https://www.redirect.test/": (200, HTML, '<a href="/p/hat">Hat</a>'),
    # bot protection: a challenge page served with 200 OK instead of the product
    "https://walled.test/robots.txt": (200, "text/plain", "User-agent: *\nAllow: /\n"),
    "https://walled.test/": (200, HTML, '<html><a href="/products/boots">Boots</a></html>'),
    "https://walled.test/products/boots": (200, HTML, "<html><!-- botfailover --><p>Request unsuccessful.</p></html>"),
    "https://walled-home.test/robots.txt": (403, "text/plain", "forbidden"),
    "https://walled-home.test/": (403, HTML, "Access denied"),
    # a server that errors on robots.txt
    "https://broken.test/robots.txt": (503, "text/plain", "down"),
}


@pytest.fixture
def seen() -> list[str]:
    return []


@pytest.fixture
def http(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        assert request.headers["user-agent"].startswith("AgenticRegistry-ReadinessCheck/")
        status, ctype, body, *extra = SHOPS.get(url, (404, "text/plain", "not found"))
        return httpx.Response(status, headers={"content-type": ctype, **(extra[0] if extra else {})}, text=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def check(http, url, **kw):
    return await check_shop(url, http=http, delay=0, **kw)


async def test_a_ready_shop_that_also_speaks_the_agent_standards(http, seen):
    rep = await check(http, "ready.test")
    assert rep.verdict == "Ready" and rep.early_adopter and rep.platform == "Shopify"
    s = rep.signals
    assert s["assistants_blocked"] == [] and s["training_blocked"] == ["GPTBot", "CCBot"]
    assert s["product_data"] == "complete" and s["catalog"] == "feed" and s["organization"] is True
    assert s["ucp"] == "valid" and s["ucp_transports"] == ["mcp"] and s["ucp_capabilities"] == ["dev.ucp.shopping.checkout"]
    assert s["mcp_servers"] == 1 and s["llms_txt"] is True
    assert rep.product_url == "https://ready.test/products/aurora-sweater"  # from the product sitemap, not the page index
    assert "https://ready.test/sitemap_pages_1.xml" not in seen and rep.requests == len(seen) <= 12
    text = render_text(rep)
    assert "Overall: Ready" in text and "doesn't stop assistants from finding your products" in text
    assert "What to do next" not in text and "—" not in text  # nothing to fix; and no em dashes in what shop owners read


async def test_a_shop_that_blocks_some_assistants_is_partly_ready(http):
    rep = await check(http, "https://partly.test")
    assert rep.verdict == "Partly ready" and rep.platform == "WooCommerce"
    assert rep.signals["assistants_blocked"] == ["OAI-SearchBot", "PerplexityBot"]
    assert rep.signals["product_data"] == "microdata" and rep.signals["catalog"] == "feed"
    text = render_text(rep)
    assert "ChatGPT search and Perplexity can't open your product pages" in text
    assert "allow OAI-SearchBot, PerplexityBot" in text and "What to do next" in text


async def test_a_bare_shop_is_not_ready_and_gets_concrete_fixes(http, seen):
    rep = await check(http, "https://bare.test/some/page")
    assert rep.verdict == "Not ready" and rep.signals["robots"] == "none"
    assert rep.product_url == "https://bare.test/tuote/villasukat"  # same-site link only; Finnish product path understood
    assert rep.signals["product_data"] == "none" and rep.signals["catalog"] == "none" and rep.signals["ucp"] == "none"
    assert not any("elsewhere.test" in u for u in seen)
    assert "Add schema.org Product data (JSON-LD)" in render_text(rep)


async def test_robots_rules_follow_rfc_9309():
    r = Robots("User-agent: *\nDisallow: /\nAllow: /products/\nDisallow: /products/*.pdf$\n\nUser-agent: Bingbot\nUser-agent: GPTBot\nDisallow: /p\nAllow: /p\n")
    assert r.allowed("anyone", "https://s.test/products/x") and not r.allowed("anyone", "https://s.test/about")  # longest match
    assert not r.allowed("anyone", "https://s.test/products/manual.pdf") and r.allowed("anyone", "https://s.test/products/a.pdfx")
    assert r.allowed("bingbot", "https://s.test/p/1") and r.allowed("GPTBot", "https://s.test/about")  # own group, tie goes to allow
    assert Robots().allowed("x", "https://s.test/") and not Robots(disallow_all=True).allowed("x", "https://s.test/")
    assert Robots("Sitemap: https://s.test/a.xml\nUser-agent: *\nDisallow:\n").sitemaps == ["https://s.test/a.xml"]


async def test_it_follows_robots_for_itself_and_rereads_robots_after_a_host_redirect(http, seen):
    rep = await check(http, "https://redirect.test")
    assert rep.origin == "https://www.redirect.test"
    assert "https://www.redirect.test/robots.txt" in seen and "https://www.redirect.test/p/hat" not in seen
    assert rep.signals["product_data"] == "unknown"
    assert any(f.status == "skipped" and "weren't checked" in f.message for f in rep.findings)


async def test_it_stops_politely_and_refuses_private_addresses(http, seen):
    broken = await check(http, "https://broken.test")
    assert broken.verdict == "Could not check" and "stopped to be polite" in broken.error and seen == ["https://broken.test/robots.txt"]
    small = await check(http, "https://ready.test", budget=3)
    assert small.requests == 3
    private = await check_shop("http://127.0.0.1:8400", http=http, delay=0, url_check=url_policy(allow_private=False))
    assert private.error.startswith("Refused to check this address") and "127.0.0.1" not in "".join(seen)
    assert (await check(http, "ftp://nope")).error.startswith("not a web address")


async def test_cli_checks_a_batch_and_writes_reports(http, tmp_path):
    lines: list[str] = []
    shops = ["ready.test", "https://partly.test", "https://bare.test", "https://broken.test", "https://ready.test/again"]
    async def allow_test_hosts(url: str) -> None:
        return None

    reports = await run_check(shops, out_dir=str(tmp_path), out=lines.append, http=http, url_check=allow_test_hosts, delay=0)
    assert len(reports) == 4  # the same shop twice is checked once
    summary = (tmp_path / "summary.md").read_text()
    assert summary.startswith("# Agent readiness of 4 webshops") and "Publish a UCP profile: 1 of 3" in summary
    assert "| ready.test | Ready | Shopify | all |" in summary and summary == lines[0]
    assert json.loads((tmp_path / "partly.test.json").read_text())["verdict"] == "Partly ready"
    assert (tmp_path / "summary.csv").read_text().splitlines()[0].startswith("shop,verdict,platform")
    assert set(ASSISTANTS) >= {"OAI-SearchBot", "Claude-User", "Googlebot"}


def test_cli_parser_and_batch_file(tmp_path):
    batch = tmp_path / "shops.txt"
    batch.write_text("# Finnish shops\nshop-a.example\n\n  https://shop-b.example  \n")
    assert _batch_urls(str(batch)) == ["shop-a.example", "https://shop-b.example"]
    args = build_parser().parse_args(["check", "shop.example", "--out", "var/readiness", "--delay", "1"])
    assert args.urls == ["shop.example"] and args.out == "var/readiness" and args.delay == 1.0


async def test_a_bot_protection_page_is_reported_not_graded(http):
    rep = await check(http, "https://walled.test")
    assert rep.signals["product_data"] == "blocked" and rep.signals["bot_wall"] is True
    assert rep.verdict == "Partly ready"  # not "Not ready": the real product page was never seen
    assert "bot-protection page instead of the product page" in render_text(rep)
    home = await check(http, "https://walled-home.test")
    assert home.verdict == "Could not check" and "bot-protection page instead of its homepage" in home.error
