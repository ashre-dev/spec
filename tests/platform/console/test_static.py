"""The GUI is served as static files (no build step, no CDN): correct content types, security headers,
every element id of console-ux §14 present in ``index.html`` or the JS templates, and no unsafe DOM
APIs on vendor-controlled strings."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[3] / "ashre" / "console" / "static"

SECTION_14_IDS = """
app-header tabs tab-shop tab-orders tab-merchants tab-registry stack-status theme-toggle global-banner view toasts
shop-form intent ships-to query-budget budget-approve start-session intent-error query-budget-error
budget-approve-error resume-session
session-header session-state budget-meter cancel-session cancel-confirm wire-toggle timeline stream-status
session-error restart-session session-cancelled countdown-announcer
wire-drawer wire-filter-actor wire-filter-errors wire-close
approval-panel approval-title approval-expiry decline-offers decline-confirm approval-empty
receipt-panel receipt-verified order-token-hint view-order new-search
orders-table orders-filter orders-refresh-all order-refresh order-reorder order-timeline order-items order-receipt
receipt-raw-toggle
reorder-dialog reorder-continue reorder-cancel
merchant-switcher merchant-stats run-seasonal-refresh refresh-confirm refresh-cancel refresh-apply product-search
product-status-filter product-category product-count product-table product-pagination change-feed feed-older
merchant-orders tracking-number
deprecate-dialog successor-search successor-options successor-chip sunset-date deprecate-note deprecate-submit
deprecate-error discontinue-dialog discontinue-successor-search discontinue-note discontinue-ack discontinue-submit
registry-vendors
""".split()

SECTION_14_CLASSES_AND_DATA = [
    "toast", "intent-example", "lane-header", "event-card", "wire-expander", "wire-exchange", "json-pane",
    "http-chip", "actor-chip", "wire-row", "offer-card", "badge", "offer-line", "amount", "sig-status",
    "quote-countdown", "offer-why", "substitution", "notice", "order-row", "order-status", "receipt-warning",
    "status-entry", "vendor-notice", "stat-tile", "product-row", "cell-edit", "cell-error", "row-actions",
    "feed-event", "merchant-order", "vendor-card", "vendor-status", "vendor-health", "vendor-catalog",
    "vendor-freshness", "vendor-key",
]
DATA_ATTRS = ["eventType", "eventSeq", "lane", "seq", "part", "httpStatus", "actor", "offerId", "vendorId", "badge",
              "sku", "field", "verified", "expiresAt", "status", "filter", "source", "applied", "kind", "altSku",
              "stat", "version", "type", "freshness", "health", "action", "orderId"]
ACTIONS = ["copy", "approve", "deprecate", "discontinue", "reactivate", "mark-packed", "mark-shipped",
           "mark-delivered", "verify", "refresh"]


def _all_sources() -> str:
    parts = [(STATIC / "index.html").read_text(encoding="utf-8")]
    parts += [p.read_text(encoding="utf-8") for p in sorted((STATIC / "js").rglob("*.js"))]
    return "\n".join(parts)


@pytest.mark.parametrize("path,ctype", [
    ("/", "text/html"), ("/app.css", "text/css"), ("/js/main.js", "text/javascript"),
    ("/js/views/shop.js", "text/javascript"), ("/js/views/merchants.js", "text/javascript"),
    ("/js/ui/json.js", "text/javascript"), ("/favicon.svg", "image/svg+xml"),
])
async def test_static_files_are_served_with_correct_content_types(api, path, ctype):
    resp = await api.get(path)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(ctype)
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in resp.headers["content-security-policy"]


async def test_static_traversal_and_unknown_files_are_404(api):
    assert (await api.get("/nope.js")).status_code == 404
    assert (await api.get("/js/../../app.py")).status_code == 404
    assert (await api.get("/%2e%2e/app.py")).status_code == 404
    resp = await api.get("/api/does-not-exist")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"


async def test_index_loads_only_local_assets(api):
    html = (await api.get("/")).text
    assert '<script type="module" src="/js/main.js">' in html and 'href="/app.css"' in html
    assert not re.search(r"""(src|href)=["']https?://""", html)  # no CDN, no web fonts
    for js in (STATIC / "js").rglob("*.js"):
        text = js.read_text(encoding="utf-8")
        for spec in re.findall(r"""from\s+["']([^"']+)["']""", text):
            assert spec.startswith("."), f"{js.name} imports {spec} (only relative ES modules)"


def test_every_section_14_element_id_is_present():
    sources = _all_sources()
    missing = [i for i in SECTION_14_IDS if not re.search(rf"""(id=["']{re.escape(i)}["']|id:\s*["']{re.escape(i)}["']|\(["']{re.escape(i)}["']|#{re.escape(i)}\b)""", sources)]
    assert not missing, f"missing element ids: {missing}"


def test_every_section_14_class_data_attribute_and_action_is_used():
    sources = _all_sources()
    for cls in SECTION_14_CLASSES_AND_DATA:
        assert re.search(rf"""["' ]{re.escape(cls)}["' ]""", sources), f"class {cls}"
    for attr in DATA_ATTRS:
        assert attr in sources, f"data attribute {attr}"
    for action in ACTIONS:
        assert re.search(rf"""(action:\s*["']{re.escape(action)}["']|\(\s*["']{re.escape(action)}["'])""", sources), f"data-action {action}"


def test_no_innerhtml_or_eval_anywhere_in_the_gui():
    for js in (STATIC / "js").rglob("*.js"):
        text = js.read_text(encoding="utf-8")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            assert bad not in text, f"{js.name} uses {bad}"


def test_tokens_define_light_and_dark_themes_and_reduced_motion():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert ":root[data-theme=\"dark\"]" in css and "prefers-color-scheme: dark" in css
    assert "prefers-reduced-motion: reduce" in css and "max-width: 719px" in css
    for token in ("--bg", "--surface", "--text", "--text-lo", "--accent", "--ok", "--warn", "--danger", "--info",
                  "--focus-ring", "--font-mono", "--radius-md", "--shadow-2"):
        assert f"{token}:" in css
    assert "@import" not in css and "url(http" not in css


def test_every_named_es_module_import_exists_in_its_module():
    """A missing export breaks module linking (and so the whole GUI); check every named import."""
    export_re = re.compile(r"export\s+(?:async\s+)?(?:function\s*\*?|class|const|let|var)\s+([A-Za-z_$][\w$]*)")
    export_list_re = re.compile(r"export\s*\{([^}]*)\}")
    import_re = re.compile(r"import\s*\{([^}]*)\}\s*from\s*[\"']([^\"']+)[\"']")
    star_re = re.compile(r"import\s*\*\s*as\s+\w+\s+from\s*[\"']([^\"']+)[\"']")
    files = {p.resolve(): p.read_text(encoding="utf-8") for p in (STATIC / "js").rglob("*.js")}

    def exports(path):
        text = files[path]
        names = set(export_re.findall(text))
        for group in export_list_re.findall(text):
            names.update(part.split(" as ")[-1].strip() for part in group.split(",") if part.strip())
        return names

    for path, text in files.items():
        for spec in star_re.findall(text):
            assert (path.parent / spec).resolve() in files, f"{path.name}: missing module {spec}"
        for names, spec in import_re.findall(text):
            target = (path.parent / spec).resolve()
            assert target in files, f"{path.name}: missing module {spec}"
            available = exports(target)
            for name in (n.split(" as ")[0].strip() for n in names.split(",") if n.strip()):
                assert name in available, f"{path.name} imports {name!r} which {spec} does not export"
