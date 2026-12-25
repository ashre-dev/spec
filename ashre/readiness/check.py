"""How ready is a webshop for AI shopping assistants?

Reads a shop's public pages the way an assistant would and answers four questions for the shop owner:

1. Can AI assistants visit the shop? robots.txt, with shopping and search assistants kept apart from
   AI-training crawlers (blocking training is a legitimate choice and does not hide products).
2. Can they understand the products? schema.org Product data on a real product page, and who the business is.
3. Can they read the whole catalog? A sitemap listing product pages, or the platform's public product feed.
4. Does the shop speak the new agent standards? A UCP profile at ``/.well-known/ucp`` (version, services and
   payment_handlers are required), MCP server cards listed in ``/.well-known/ai-catalog.json``, ``/llms.txt``.

Polite by design: public pages only; robots.txt (RFC 9309) is honoured for every request it covers; at most
``budget`` requests per shop with a pause between them; bodies are capped; ``url_check`` refuses private addresses.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

import httpx

USER_AGENT = "AgenticRegistry-ReadinessCheck/0.1 (agent-readiness check; honours robots.txt)"
ROBOTS_TOKEN = "agenticregistry-readinesscheck"
BUDGET = 12
MAX_BYTES = 2_000_000
TIMEOUT = httpx.Timeout(10.0, connect=5.0)

GOOD, WARN, BAD, INFO, SKIP = "good", "warn", "bad", "info", "skipped"
AREAS = {
    "visit": "Can AI assistants visit your shop?",
    "understand": "Can they understand your products?",
    "catalog": "Can they read your whole catalog?",
    "standards": "Do you speak the new agent standards?",
}

# robots.txt tokens. Assistants find and show products to shoppers; training crawlers collect text for AI models.
ASSISTANTS = {
    "OAI-SearchBot": "ChatGPT search",
    "ChatGPT-User": "ChatGPT (when a shopper asks it to open a page)",
    "Claude-SearchBot": "Claude search",
    "Claude-User": "Claude (when a shopper asks it to open a page)",
    "PerplexityBot": "Perplexity",
    "Perplexity-User": "Perplexity (when a shopper asks it to open a page)",
    "Googlebot": "Google Search, including its AI answers",
    "Bingbot": "Bing, including Copilot answers",
}
TRAINING = {
    "GPTBot": "OpenAI", "ClaudeBot": "Anthropic", "Google-Extended": "Google", "CCBot": "Common Crawl",
    "Applebot-Extended": "Apple", "Meta-ExternalAgent": "Meta",
}
PRODUCT_PATH = re.compile(r"/(products?|tuote|tuotteet|p)/[^/?#]+", re.I)
UrlCheck = Callable[[str], Awaitable[Any]]


@dataclass
class Finding:
    area: str
    status: str
    message: str
    fix: str | None = None


@dataclass
class Report:
    shop: str
    origin: str | None = None
    platform: str | None = None
    product_url: str | None = None
    findings: list[Finding] = field(default_factory=list)
    signals: dict[str, Any] = field(default_factory=dict)
    requests: int = 0
    error: str | None = None

    def add(self, area: str, status: str, message: str, fix: str | None = None) -> None:
        self.findings.append(Finding(area, status, message, fix))

    @property
    def verdict(self) -> str:
        if self.error:
            return "Could not check"
        s = self.signals
        blocked = s.get("assistants_blocked", [])
        if len(blocked) == len(ASSISTANTS) or s.get("product_data") == "none":
            return "Not ready"
        if not blocked and s.get("product_data") == "complete" and s.get("catalog") in ("feed", "sitemap"):
            return "Ready"
        return "Partly ready"

    @property
    def early_adopter(self) -> bool:
        return bool(self.signals.get("ucp") == "valid" or self.signals.get("mcp_servers"))

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["verdict"] = self.verdict
        out["early_adopter"] = self.early_adopter
        return out


# ---------- robots.txt (RFC 9309: exact product-token groups, longest match wins, allow wins a tie) ---------------------
class Robots:
    def __init__(self, text: str = "", *, disallow_all: bool = False) -> None:
        self.groups: list[tuple[set[str], list[tuple[bool, str]]]] = []
        self.sitemaps: list[str] = []
        self.disallow_all = disallow_all
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        in_rules = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if in_rules:
                    self.groups.append((set(agents), rules))
                    agents, rules, in_rules = [], [], False
                agents.append(value.lower())
            elif key == "sitemap":
                self.sitemaps.append(value)
            elif agents:
                in_rules = True
                if key in ("allow", "disallow") and value:
                    rules.append((key == "allow", value))
        if agents:
            self.groups.append((set(agents), rules))

    def allowed(self, token: str, url: str) -> bool:
        if self.disallow_all:
            return False
        token = token.lower()
        mine = [rule for agents, rules in self.groups if token in agents for rule in rules]
        if not any(token in agents for agents, _ in self.groups):
            mine = [rule for agents, rules in self.groups if "*" in agents for rule in rules]
        u = urlparse(url)
        target = (u.path or "/") + (f"?{u.query}" if u.query else "")
        best: tuple[int, bool] | None = None
        for allow, pattern in mine:
            if _robots_match(pattern, target) and (best is None or (len(pattern), allow) > best):
                best = (len(pattern), allow)
        return True if best is None else best[1]


def _robots_match(pattern: str, target: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body) + ("$" if anchored else "")
    return re.match(regex, target) is not None


# ---------- polite fetching --------------------------------------------------------------------------------------------
@dataclass
class Page:
    url: str
    status: int
    headers: httpx.Headers
    text: str

    def json(self) -> Any:
        return json.loads(self.text)


class Fetcher:
    def __init__(self, http: httpx.AsyncClient, *, url_check: UrlCheck | None, delay: float, budget: int,
                 user_agent: str = USER_AGENT) -> None:
        self.http, self.url_check, self.delay, self.budget, self.user_agent = http, url_check, delay, budget, user_agent
        self.count = 0
        self.robots: Robots | None = None

    async def get(self, url: str, *, accept: str = "*/*", obey_robots: bool = True, max_redirects: int = 4) -> Page | str:
        """The page, or why it was not fetched: ``robots``, ``budget``, ``unsafe: …`` or ``error: …``."""
        for _ in range(max_redirects + 1):
            if obey_robots and self.robots is not None and not self.robots.allowed(ROBOTS_TOKEN, url):
                return "robots"
            if self.count >= self.budget:
                return "budget"
            if self.url_check is not None:
                try:
                    await self.url_check(url)
                except Exception as exc:  # the policy's own error type varies by caller
                    return f"unsafe: {exc}"
            if self.count and self.delay:
                await asyncio.sleep(self.delay)
            self.count += 1
            try:
                async with self.http.stream("GET", url, headers={"User-Agent": self.user_agent, "Accept": accept},
                                            timeout=TIMEOUT, follow_redirects=False) as resp:
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            break
                    status, headers = resp.status_code, resp.headers
            except httpx.HTTPError as exc:
                return f"error: {type(exc).__name__}"
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            return Page(url, status, headers, bytes(body[:MAX_BYTES]).decode(_charset(headers), errors="replace"))
        return "error: too many redirects"


BOT_WALL = re.compile(r"captcha|cf-chl|challenge-platform|just a moment\.\.\.|access denied|botfailover|px-captcha|datadome|"
                      r"incapsula|are you a robot|verify you are human|request unsuccessful", re.I)


def _bot_wall(page: Page) -> bool:
    """A bot-protection or challenge page instead of the real one (often served with 200 OK)."""
    if page.status in (401, 403, 429, 503):
        return True
    return len(page.text) < 60_000 and bool(BOT_WALL.search(page.text)) and "ld+json" not in page.text


def _charset(headers: httpx.Headers) -> str:
    m = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I)
    return m.group(1) if m else "utf-8"


def _origin(url: str) -> str:
    u = urlparse(url if "://" in url else f"https://{url}")
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError(f"not a web address: {url}")
    return f"{u.scheme}://{u.netloc}".lower()


def _robots_from(page: Page | str) -> tuple[Robots, str]:
    if isinstance(page, Page) and page.status == 200:
        return Robots(page.text), "found"
    if isinstance(page, Page) and 400 <= page.status < 500:
        return Robots(), "none"  # RFC 9309: unavailable means no restrictions
    return Robots(disallow_all=True), "unreachable"  # RFC 9309: unreachable means assume complete disallow


# ---------- reading pages ----------------------------------------------------------------------------------------------
def _jsonld(html: str) -> list[Any]:
    blocks = re.findall(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", html, re.S | re.I)
    out = []
    for block in blocks:
        block = block.strip().removeprefix("<!--").removesuffix("-->").strip()
        try:
            out.append(json.loads(block))
        except ValueError:
            continue
    return out


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _types(node: dict) -> set[str]:
    t = node.get("@type")
    return {str(x).rsplit("/", 1)[-1] for x in (t if isinstance(t, list) else [t]) if x}


def _product_fields(p: dict) -> dict[str, bool]:
    offers = [o for o in _walk(p.get("offers")) if isinstance(o, dict)]
    specs = [s for o in offers for s in _walk(o.get("priceSpecification")) if isinstance(s, dict)]
    has = lambda key: any(o.get(key) not in (None, "") for o in offers + specs)  # noqa: E731
    return {
        "name": bool(p.get("name")),
        "price": has("price") or has("lowPrice"),
        "currency": has("priceCurrency"),
        "availability": has("availability"),
        "image": bool(p.get("image")),
        "code": any(p.get(k) for k in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "sku", "mpn")),
        "brand": bool(p.get("brand")),
    }


def _best_product(blocks: list[Any]) -> dict[str, bool] | None:
    found = [_product_fields(n) for n in _walk(blocks) if _types(n) & {"Product", "ProductGroup", "IndividualProduct"}]
    return max(found, key=lambda f: sum(f.values())) if found else None


def _platform(page: Page) -> str | None:
    html, h = page.text.lower(), page.headers
    if "x-shopid" in h or "shopify" in h.get("powered-by", "").lower() or "cdn.shopify.com" in html:
        return "Shopify"
    signatures = [("WooCommerce", "woocommerce"), ("MyCashflow", "mycashflow"), ("Vilkas", "vilkas"),
                  ("Magento", "mage/cookies"), ("PrestaShop", "prestashop"), ("BigCommerce", "bigcommerce"),
                  ("Wix", "wixstatic.com"), ("Squarespace", "squarespace")]
    return next((name for name, sig in signatures if sig in html), None)


def _locs(xml: str) -> list[str]:
    return [m.strip() for m in re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.S | re.I)]


def _links(html: str, base: str) -> list[str]:
    host = urlparse(base).netloc
    out = []
    for href in re.findall(r"href=[\"']([^\"'#]+)[\"']", html, re.I):
        url = urljoin(base, href)
        if urlparse(url).netloc == host:
            out.append(url)
    return out


def _names(tokens: list[str], table: dict[str, str]) -> str:
    names = list(dict.fromkeys(table[t] for t in tokens))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# ---------- the check --------------------------------------------------------------------------------------------------
async def check_shop(shop_url: str, *, http: httpx.AsyncClient, url_check: UrlCheck | None = None,
                     delay: float = 0.5, budget: int = BUDGET, user_agent: str = USER_AGENT) -> Report:
    """Check one shop. Never raises for the shop's own problems; they become findings or ``Report.error``."""
    rep = Report(shop=shop_url)
    try:
        origin = _origin(shop_url)
    except ValueError as exc:
        rep.error = str(exc)
        return rep
    f = Fetcher(http, url_check=url_check, delay=delay, budget=budget, user_agent=user_agent)
    try:
        await _run(rep, f, origin)
    finally:
        rep.requests = f.count
    return rep


async def _run(rep: Report, f: Fetcher, origin: str) -> None:
    first = await f.get(f"{origin}/robots.txt", accept="text/plain", obey_robots=False)
    if isinstance(first, str) and first.startswith("unsafe"):
        rep.error = f"Refused to check this address ({first.removeprefix('unsafe: ')})."
        return
    robots, state = _robots_from(first)
    if state == "unreachable":
        rep.error = "Couldn't read robots.txt (the server didn't answer properly), so the check stopped to be polite."
        return
    f.robots = robots
    home = await f.get(f"{origin}/", accept="text/html")
    if isinstance(home, Page) and _bot_wall(home):
        rep.signals["bot_wall"] = True
        rep.error = ("The shop showed a bot-protection page instead of its homepage, so it couldn't be checked. "
                     "Make sure your protection lets AI assistants through; they visit from published addresses.")
        return
    if isinstance(home, str) or home.status >= 400:
        rep.error = ("robots.txt asks automated tools not to read the homepage, so it wasn't checked."
                     if home == "robots" else f"Couldn't open the homepage ({home if isinstance(home, str) else home.status}).")
        return
    if _origin(home.url) != origin:  # e.g. redirected to https or www: that host's robots.txt applies from here on
        origin = _origin(home.url)
        robots, state = _robots_from(await f.get(f"{origin}/robots.txt", accept="text/plain", obey_robots=False))
        f.robots = robots
    rep.origin, rep.platform = origin, _platform(home)
    rep.signals.update(platform=rep.platform, robots=state)

    # find one product page: the sitemap first, then links on the homepage
    product_url, sitemap_products = None, False
    for sitemap in (robots.sitemaps or [f"{origin}/sitemap.xml"])[:1]:
        page = await f.get(sitemap, accept="application/xml")
        if not isinstance(page, Page) or page.status != 200:
            continue
        locs, from_products = _locs(page.text), False
        if "<sitemapindex" in page.text.lower() and locs:
            child = next((u for u in locs if re.search(r"product|tuote", u, re.I)), locs[0])
            from_products = bool(re.search(r"product|tuote", child, re.I))
            page = await f.get(child, accept="application/xml")
            locs = _locs(page.text) if isinstance(page, Page) and page.status == 200 else []
        candidates = [u for u in locs if PRODUCT_PATH.search(urlparse(u).path)] or (locs if from_products else [])
        if candidates:
            product_url, sitemap_products = candidates[0], True
    if product_url is None:
        product_url = next((u for u in _links(home.text, home.url) if PRODUCT_PATH.search(urlparse(u).path)), None)
    rep.product_url = product_url

    _visit(rep, robots, state, product_url or f"{origin}/")
    await _understand(rep, f, home, product_url)
    await _catalog(rep, f, origin, sitemap_products)
    await _standards(rep, f, origin)


def _visit(rep: Report, robots: Robots, state: str, url: str) -> None:
    blocked = [t for t in ASSISTANTS if not robots.allowed(t, url)]
    trained = [t for t in TRAINING if not robots.allowed(t, url)]
    rep.signals.update(assistants_blocked=blocked, training_blocked=trained)
    where = "your product pages" if rep.product_url else "your shop"
    if state == "none":
        rep.add("visit", GOOD, "There's no robots.txt, so every assistant may visit your shop.")
    elif not blocked:
        rep.add("visit", GOOD, f"ChatGPT, Claude, Perplexity, Google and Bing may all visit {where}.")
    else:
        rep.add("visit", BAD if len(blocked) == len(ASSISTANTS) else WARN,
                f"{_names(blocked, ASSISTANTS)} can't open {where}, so they can't show your products to shoppers.",
                f"In robots.txt, allow {', '.join(blocked)}. You can keep blocking AI training "
                f"({', '.join(list(TRAINING)[:4])}) at the same time.")
    if trained:
        rep.add("visit", INFO, f"You block AI training by {_names(trained, TRAINING)}. That's your choice, and it "
                               "doesn't stop assistants from finding your products.")


async def _understand(rep: Report, f: Fetcher, home: Page, product_url: str | None) -> None:
    org = any(_types(n) & {"Organization", "OnlineStore", "Store", "LocalBusiness"} for n in _walk(_jsonld(home.text)))
    rep.signals["organization"] = org
    if not product_url:
        rep.signals["product_data"] = "unknown"
        rep.add("understand", WARN, "Couldn't find a product page to check: no sitemap listing products, and no "
                                    "product links on the homepage.",
                "Publish a sitemap that lists your product pages, and link to products from the homepage.")
    else:
        page = await f.get(product_url, accept="text/html")
        if page == "robots":
            rep.signals["product_data"] = "unknown"
            rep.add("understand", SKIP, "robots.txt asks automated tools not to read product pages, so they weren't checked.")
        elif isinstance(page, Page) and _bot_wall(page):
            rep.signals.update(product_data="blocked", bot_wall=True)
            rep.add("understand", WARN, "Your shop showed a bot-protection page instead of the product page, so the "
                                        "product data couldn't be checked. Assistants may hit the same wall.",
                    "Check that your bot protection lets AI assistants through (OAI-SearchBot, Claude-SearchBot, "
                    "PerplexityBot, Googlebot, Bingbot); they visit from published addresses.")
        elif not isinstance(page, Page) or page.status >= 400:
            rep.signals["product_data"] = "unknown"
            rep.add("understand", WARN, f"Couldn't open the product page {product_url}.")
        else:
            _product_findings(rep, page)
    if org:
        rep.add("understand", GOOD, "Your homepage says who the business is (schema.org Organization data).")
    else:
        rep.add("understand", INFO, "Your homepage doesn't say who the business is in a machine-readable way.",
                "Add schema.org Organization data (name, logo, contact, address) to the homepage. It helps "
                "assistants tell a real shop from a copy.")


def _product_findings(rep: Report, page: Page) -> None:
    fields = _best_product(_jsonld(page.text))
    if fields is None:
        if re.search(r"itemtype=[\"']https?://schema\.org/Product[\"']", page.text, re.I):
            rep.signals["product_data"] = "microdata"
            rep.add("understand", WARN, "Your product pages describe products in an older format (microdata).",
                    "Assistants read it, but schema.org JSON-LD is the safer choice; most platforms have a setting or plugin.")
        else:
            rep.signals["product_data"] = "none"
            rep.add("understand", BAD, "Your product pages don't describe the product for machines, so an assistant "
                                       "has to guess the name, price and stock from the page.",
                    "Add schema.org Product data (JSON-LD) with name, price, currency and availability. Most shop "
                    "platforms have a setting or plugin for it.")
        return
    required = {"name": "name", "price": "price", "currency": "currency", "availability": "stock"}
    missing = [label for key, label in required.items() if not fields[key]]
    rep.signals["product_data"] = "partial" if missing else "complete"
    rep.signals["product_fields"] = fields
    if missing:
        rep.add("understand", BAD, f"Your product data is missing: {', '.join(missing)}.",
                "Complete the schema.org Product data: name, offers.price, offers.priceCurrency and offers.availability.")
    else:
        rep.add("understand", GOOD, "Your product pages describe products for machines: name, price, currency and stock.")
    if not fields["code"]:
        rep.add("understand", INFO, "No product code (GTIN, SKU or MPN) in the product data.",
                "Add the GTIN (the barcode number) where you have one. It helps assistants match your product to "
                "what the shopper asked for.")


async def _catalog(rep: Report, f: Fetcher, origin: str, sitemap_products: bool) -> None:
    feed = {"Shopify": f"{origin}/products.json?limit=1",
            "WooCommerce": f"{origin}/wp-json/wc/store/v1/products?per_page=1"}.get(rep.platform or "")
    feed_ok = False
    if feed:
        page = await f.get(feed, accept="application/json")
        if isinstance(page, Page) and page.status == 200:
            try:
                data = page.json()
                feed_ok = isinstance(data, list) or isinstance(data, dict) and isinstance(data.get("products"), list)
            except ValueError:
                feed_ok = False
    rep.signals["catalog"] = "feed" if feed_ok else "sitemap" if sitemap_products else "none"
    if feed_ok:
        rep.add("catalog", GOOD, f"Your whole catalog can be read in one go ({rep.platform}'s public product feed).")
    if sitemap_products:
        rep.add("catalog", GOOD, "Your sitemap lists your product pages, so an assistant can find all of them.")
    if not feed_ok and not sitemap_products:
        rep.add("catalog", WARN, "There's no easy way for an assistant to see your whole catalog.",
                "Publish a sitemap that lists every product page, and a product feed in the Google Merchant Center "
                "format if your platform can make one.")


async def _standards(rep: Report, f: Fetcher, origin: str) -> None:
    ucp = await f.get(f"{origin}/.well-known/ucp", accept="application/json")
    _ucp_findings(rep, ucp)
    catalog = await f.get(f"{origin}/.well-known/ai-catalog.json", accept="application/ai-catalog+json, application/json")
    cards: list[str] = []
    if isinstance(catalog, Page) and catalog.status == 200:
        try:
            cards = [str(n.get("url") or "inline") for n in _walk(catalog.json())
                     if n.get("type") == "application/mcp-server-card+json"]
        except ValueError:
            cards = []
    rep.signals["mcp_servers"] = len(cards)
    if cards:
        rep.add("standards", GOOD, f"You list {len(cards)} MCP server{'s' if len(cards) > 1 else ''} for AI agents "
                                   "in /.well-known/ai-catalog.json.")
    else:
        rep.add("standards", INFO, "No MCP server listed for AI agents (/.well-known/ai-catalog.json). Few shops have one yet.")
    llms = await f.get(f"{origin}/llms.txt", accept="text/plain, text/markdown")
    has_llms = isinstance(llms, Page) and llms.status == 200 and llms.text.lstrip("﻿ \n").startswith("# ")
    rep.signals["llms_txt"] = has_llms
    rep.add("standards", GOOD if has_llms else INFO,
            "You publish /llms.txt, a short guide to your site for AI tools." if has_llms
            else "No /llms.txt (an optional, informal guide to your site for AI tools).")


def _ucp_findings(rep: Report, page: Page | str) -> None:
    if page == "robots":
        rep.signals["ucp"] = "not checked"
        rep.add("standards", SKIP, "robots.txt asks automated tools not to read /.well-known/ucp, so it wasn't checked.")
        return
    if not isinstance(page, Page) or page.status != 200:
        rep.signals["ucp"] = "none"
        rep.add("standards", INFO, "No UCP profile (/.well-known/ucp). UCP is the open standard from Google and "
                                   "Shopify that lets AI agents shop with you.",
                "Ask your shop platform whether it can publish a UCP profile for you.")
        return
    try:
        doc = page.json()
    except ValueError:
        doc = None
    ucp = doc.get("ucp") if isinstance(doc, dict) else None
    if not isinstance(ucp, dict):
        rep.signals["ucp"] = "invalid"
        rep.add("standards", WARN, "/.well-known/ucp exists but isn't a UCP profile (it needs a JSON object with a \"ucp\" member).")
        return
    missing = [k for k, kind in (("version", str), ("services", dict), ("payment_handlers", dict)) if not isinstance(ucp.get(k), kind)]
    services = ucp.get("services") if isinstance(ucp.get("services"), dict) else {}
    transports = sorted({e.get("transport") for entries in services.values() if isinstance(entries, list)
                         for e in entries if isinstance(e, dict) and e.get("transport")})
    capabilities = sorted(ucp.get("capabilities") or {}) if isinstance(ucp.get("capabilities"), dict) else []
    rep.signals.update(ucp="invalid" if missing else "valid", ucp_transports=transports, ucp_capabilities=capabilities)
    if missing:
        rep.add("standards", WARN, f"Your UCP profile is missing required parts: {', '.join(missing)}.",
                "A UCP profile needs ucp.version, ucp.services and ucp.payment_handlers (they may be empty).")
    else:
        names = sorted({c.rsplit(".", 1)[-1] for c in capabilities})
        known = [n for n in ("catalog", "cart", "checkout", "order") if n in names]
        what = (f"{len(names)} capabilities" + (f", including {', '.join(known)}" if known else "")) if names else "no capabilities yet"
        rep.add("standards", GOOD, f"You publish a UCP profile, so agents built on UCP can work with you "
                                   f"(version {ucp['version']}, {what}).")
