"""Conformance for catalog-profile vendors (listing level 1, v0.3 draft: spec/ashre-v0.3-catalog-profile.md).

A catalog-profile vendor serves five free catalog tools and links its products to the merchant's own
webshop; it takes no payments. The kit therefore:

* marks every v0.2 requirement about paid access, quotes, reservations, checkout, payments, callbacks and
  orders as *not applicable* (skipped with that reason, never passed);
* runs the remaining v0.2 checks (manifest, key challenge, MCP transport, catalog, search, change feed)
  without an access token;
* adds the catalog-profile requirements ``ASHRE-CAT-001`` … ``ASHRE-CAT-006``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from ..protocol.tools import CATALOG_PROFILE_TOOLS, TOOLS
from ..registry.verify import SHOP_META, declared_vendor_ids
from .report import CheckResult

if TYPE_CHECKING:  # pragma: no cover
    from .kit import Kit

CATALOG_REQUIREMENTS: tuple[tuple[str, str, str, str, str], ...] = (
    ("ASHRE-CAT-001", "MUST", "Vendor", "tools/list lists exactly the five catalog tools.", "P"),
    ("ASHRE-CAT-002", "MUST", "Vendor", "Every tool answers without an access token and none is marked gated.", "P"),
    ("ASHRE-CAT-003", "MUST", "Vendor", "Tools that take money do not exist (-32602 unknown tool).", "P"),
    ("ASHRE-CAT-004", "MUST", "Vendor", "The homepage declares the listing (meta ashre-vendor, or DNS TXT).", "P"),
    ("ASHRE-CAT-005", "MUST", "Vendor", "Every product links to its page on the webshop (absolute http(s) url).", "P"),
    ("ASHRE-CAT-006", "MUST", "Vendor", "The manifest has no access or payment terms and names its homepage.", "P"),
)
"""``(id, level, role, requirement, mode)``, like ``requirements.REQUIREMENTS``."""

NA_REASON = "not applicable to the catalog profile (listing level 1: free catalog tools, no payments)"
_NA_PREFIXES = ("ASHRE-ACC-", "ASHRE-QT-", "ASHRE-RES-", "ASHRE-CHK-", "ASHRE-PAY-", "ASHRE-CB-")
_NA_IDS = frozenset({
    "ASHRE-TOOL-004", "ASHRE-TOOL-005", "ASHRE-TOOL-006",                       # redeem_access
    "ASHRE-TOOL-016", "ASHRE-TOOL-017", "ASHRE-TOOL-018", "ASHRE-TOOL-019",     # orders
    "ASHRE-CONV-005",                                                          # quote/order ids and tokens
    "ASHRE-MCP-013",                                                           # there is no access check
})
_REPLACED = {
    "ASHRE-MCP-010": "replaced by ASHRE-CAT-001 in the catalog profile (five tools, not ten)",
    "ASHRE-MCP-012": "replaced by ASHRE-CAT-002 in the catalog profile (no tool is gated)",
}
MONEY_TOOLS = tuple(name for name in TOOLS if name not in CATALOG_PROFILE_TOOLS)
_EXAMPLE_ARGS = {
    "catalog_info": {}, "search_products": {"query": "a"}, "list_products": {"limit": 1},
    "catalog_changes": {"since_version": 0, "limit": 1},
}


def not_applicable(requirement_id: str) -> str | None:
    """The skip reason for a v0.2 requirement under the catalog profile, or ``None`` if it applies."""
    if requirement_id in _REPLACED:
        return _REPLACED[requirement_id]
    if requirement_id in _NA_IDS or requirement_id.startswith(_NA_PREFIXES):
        return NA_REASON
    return None


def _fail(msg: str) -> None:
    from .kit import Fail

    raise Fail(msg)


def _expect(cond: Any, msg: str) -> None:
    if not cond:
        _fail(msg)


async def run_catalog_profile(kit: "Kit") -> None:
    """Run the catalog-profile conformance pass on ``kit`` (after its discovery phase)."""
    for rid in list(kit.results):
        reason = not_applicable(rid)
        if reason:
            kit.set(rid, "skip", reason)
    for rid, _level, _role, title, mode in CATALOG_REQUIREMENTS:
        kit.results[rid] = CheckResult(rid, title, "skip", "", mode)

    await kit.phase_transport()
    await kit.phase_access_passive()  # TOOL-001/002 and MAN-007 still apply; the 402 checks are skipped above
    await kit.phase_catalog()         # listing, get_product, search, digest, counts — all without a token
    await kit.phase_feed()

    m = kit.manifest

    async def cat_001() -> str:
        reply = await kit.mcp.rpc("tools/list", {})
        tools = ((reply.result or {}).get("tools")) or []
        names = [t.get("name") for t in tools]
        _expect(sorted(names) == sorted(CATALOG_PROFILE_TOOLS), f"tools/list lists {names}")
        return ", ".join(names)

    async def cat_002() -> str:
        reply = await kit.mcp.rpc("tools/list", {})
        gated = [t.get("name") for t in (reply.result or {}).get("tools", []) if (t.get("_meta") or {}).get("ashre/gated")]
        _expect(not gated, f"marked gated: {gated}")
        problems = []
        sku = next(iter(kit.by_sku), None)
        examples = dict(_EXAMPLE_ARGS)
        if sku:
            examples["get_product"] = {"sku": sku}
        for tool, args in examples.items():
            tr = await kit.call(tool, args, token=None)
            if not tr.ok:
                problems.append(f"{tool}: {tr.describe()}")
        _expect(not problems, "; ".join(problems))
        return f"{len(examples)} tools answered without a token"

    async def cat_003() -> str:
        problems = []
        for tool in MONEY_TOOLS:
            tr = await kit.call(tool, {})
            if (tr.rpc_error or {}).get("code") != -32602:
                problems.append(f"{tool}: {tr.describe()}")
        _expect(not problems, "; ".join(problems))
        return f"{len(MONEY_TOOLS)} tools absent"

    async def cat_004() -> str:
        homepage = m.get("homepage") or ""
        _expect(homepage, "no homepage in the manifest")
        resp = await kit.http.get(homepage, follow_redirects=False, timeout=30.0, headers={"Accept": "text/html"})
        if resp.status_code in (301, 302, 303, 307, 308):
            from .kit import Skip

            raise Skip(f"{homepage} redirects (HTTP {resp.status_code}); the registry follows same-site redirects")
        _expect(resp.status_code == 200, f"GET {homepage} answered HTTP {resp.status_code}")
        if kit.vendor_id not in declared_vendor_ids(resp.text[:512 * 1024]):
            from .kit import Skip

            raise Skip(f'no <meta name="{SHOP_META}" content="{kit.vendor_id}"> on the homepage; the proof may be a '
                       f"DNS TXT record, which the kit does not check — the registry does")
        return "meta tag"

    async def cat_005() -> str:
        _expect(kit.listing, "no products listed")
        bad = []
        for p in kit.listing:
            u = urlparse(str(p.get("url") or ""))
            if p.get("status") != "discontinued" and (u.scheme not in ("http", "https") or not u.hostname):
                bad.append(p.get("sku"))
        _expect(not bad, f"{len(bad)} products without a webshop url, e.g. {bad[:5]}")
        return f"{len(kit.listing)} products"

    async def cat_006() -> str:
        _expect(m.get("profile") == "catalog", f"profile {m.get('profile')!r}")
        _expect(m.get("access") is None and m.get("payment") is None, "access or payment terms present")
        u = urlparse(str(m.get("homepage") or ""))
        _expect(u.scheme in ("http", "https") and u.hostname, f"homepage {m.get('homepage')!r}")
        return ""

    for rid, fn in (("CAT-001", cat_001), ("CAT-002", cat_002), ("CAT-003", cat_003), ("CAT-004", cat_004),
                    ("CAT-005", cat_005), ("CAT-006", cat_006)):
        await kit.check(rid, fn)
