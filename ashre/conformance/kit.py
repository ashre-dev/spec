"""The ASHRE conformance kit: checks a live vendor agent against spec/ashre-v0.2.md §14.

    report = await run_conformance("http://localhost:8202/mcp", http, wallet=PspWallet(psp_url, http))
    print(report.to_markdown())

Every requirement of §14 gets a result. Passive (P) checks need nothing but the endpoint. Active (A)
checks need a ``PaymentWallet`` that can pay the vendor's declared PSP (a simulator or sandbox).

**Side effects of an active run** (listed in the report header): the kit pays several access fees and
order payments, places two small confirmed orders (1–2 units of the cheapest products), creates
reservations of a few units that lapse after ``reservation_ttl_seconds``, and makes deliberately
invalid payments that the vendor should refund. It never leaves a pending bank-transfer order unless
``pending_orders=True``. Point it at a simulator or sandbox, never at real money.

Requirements that need merchant cooperation (M), a registry (R) or a buyer agent (B), or simulator
controls (settle/fail), are reported as ``skip`` with the reason; so are checks the kit could only run
partly (detail ``partial: …``). Every successful tool result is validated against the published JSON
Schemas.

``main(argv)`` is the synchronous entry point behind ``ashre conformance <mcp_url>``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from ..protocol.canonical import catalog_digest
from ..protocol.clock import Clock, SystemClock, parse_iso, utc_iso
from ..protocol.crypto import b64url_decode, kid_for, verify_or_raise
from ..protocol.errors import ErrorCode, SignatureInvalid
from ..protocol.models import PayTo
from ..protocol.tools import GATED_TOOLS, TOOLS
from ..protocol.version import MCP_PROTOCOL_VERSION, PROTOCOL_VERSION
from .report import ConformanceReport, blank_results
from .schemas import Schemas
from .transport import RawMcp, ToolReply

MONEY_RE = re.compile(r"^[0-9]{1,12}\.[0-9]{2}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,47}$")
B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TOKEN_RE = re.compile(r"^at_[A-Za-z0-9_-]{43}$")
_PREFIX_RE = re.compile(r"^[a-z]+_")


def token_payload_length(token: str) -> int:
    """Length of a token's random payload, for "at least 43 URL-safe characters of payload".

    Order tokens have no prefix in the spec, and a random base64url token can itself start with
    lowercase letters and ``_``. So a leading ``abc_`` counts as a prefix only when a full 43-character
    payload remains after it; otherwise the whole token is the payload.
    """
    m = _PREFIX_RE.match(token)
    if m and len(token) - m.end() >= 43:
        return len(token) - m.end()
    return len(token)


MONEY_KEYS = frozenset({"price", "unit_price", "line_total", "line_discount", "subtotal", "discount", "shipping",
                        "total"})
KNOWN_CODES = frozenset(c.value for c in ErrorCode) | {"payment_required", "unauthorized", "conflict"}
LEAK_RE = re.compile(r"Traceback|File \"|\.py\b|line \d+, in|/home/|/Users/|site-packages|Exception:", re.I)
EVENT_TYPES = frozenset({"product.added", "product.updated", "product.price_changed", "product.deprecated",
                         "product.discontinued", "product.reactivated"})
LIFECYCLE_EVENTS = frozenset({"product.deprecated", "product.discontinued", "product.reactivated"})
INSTANT = ("card", "upi")
UNKNOWN_SKU = "ZZZ-CONFORMANCE-404"
ADDRESS = {"name": "ASHRE Conformance Kit", "line1": "Testkatu 1", "city": "Helsinki", "postal_code": "00100"}
SKIP_REASONS = {
    "M": "needs merchant cooperation (admin API or scheduled catalog change)",
    "A+M": "needs merchant cooperation (admin API, short TTLs or a scheduled catalog change)",
    "R": "registry requirement; not checked against a vendor",
    "B": "buyer-agent requirement; not checked against a vendor",
    "P/B": "buyer-agent part not checked against a vendor",
    "A/B": "buyer-agent part not checked against a vendor",
    "A": "not checked by the kit",
    "A, simulator": "needs the PSP simulator's settle/fail controls (admin key)",
}


class Fail(Exception):
    """The requirement is violated (message = detail)."""


class Skip(Exception):
    """The requirement cannot be checked here (message = reason)."""


class Partial(Skip):
    """Everything the kit could check passed, but part of the requirement was not exercised."""

    def __init__(self, ran: str, missing: str) -> None:
        super().__init__(f"partial: {ran}; not checked: {missing}" if ran else f"partial: not checked: {missing}")


def expect(condition: Any, message: str) -> None:
    if not condition:
        raise Fail(message)


def _money(v: Any) -> Decimal:
    return Decimal(str(v))


def _walk(obj: Any, visit: Callable[[str, Any], None], key: str = "") -> None:
    """Call ``visit(key, value)`` for every value in a JSON tree, skipping ``attributes`` subtrees."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "attributes":
                continue
            visit(k, v)
            _walk(v, visit, k)
    elif isinstance(obj, list):
        for v in obj:
            if not isinstance(v, (dict, list)):
                visit(key, v)
            else:
                _walk(v, visit, key)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


def _canonical_b64(value: Any) -> bool:
    if not isinstance(value, str) or not B64URL_RE.fullmatch(value):
        return False
    try:
        b64url_decode(value)
        return True
    except ValueError:
        return False


class Kit:
    """One conformance run against one vendor endpoint."""

    def __init__(self, mcp_url: str, http: httpx.AsyncClient, *, wallet: Any = None,
                 payer_id: str = "conformance-kit", clock: Clock | None = None, foreign_account: str | None = None,
                 allow_private_callbacks: bool = False, max_get_product: int | None = None,
                 allow_dev_keys: bool = False, pending_orders: bool = False) -> None:
        self.url = mcp_url
        self.allow_dev_keys = allow_dev_keys
        self.pending_orders = pending_orders
        self.payments: list[tuple[str, str, str]] = []
        self.orders_created: list[tuple[str, str, str]] = []
        self.reservations_created: list[tuple[str, str]] = []
        self.http = http
        self.wallet = wallet
        self.payer = payer_id
        self.clock = clock or SystemClock()
        self.foreign_account = foreign_account
        self.allow_private_callbacks = allow_private_callbacks
        self.max_get_product = max_get_product
        u = urlparse(mcp_url)
        self.origin = f"{u.scheme}://{u.netloc}"
        self.mcp = RawMcp(mcp_url, http)
        self.schemas = Schemas()
        self.results = blank_results()
        self.done: set[str] = set()
        self.observed: list[tuple[str, Any]] = []
        self.signed: list[tuple[str, dict[str, Any]]] = []
        self.issues: dict[str, list[str]] = {"MCP-014": [], "MCP-015": [], "MCP-016": []}
        self.manifest: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.challenge: dict[str, Any] = {}
        self.tokens: dict[str, str] = {}
        self.access_payment: str | None = None
        self.listing: list[dict[str, Any]] = []
        self.by_sku: dict[str, dict[str, Any]] = {}
        self.listing_version: int | None = None

    # ================================================================= plumbing

    @property
    def vendor_id(self) -> str:
        return str(self.manifest.get("vendor_id", ""))

    @property
    def currency(self) -> str:
        return str(self.manifest.get("currency", "EUR"))

    @property
    def policies(self) -> dict[str, Any]:
        return (self.info.get("policies") or self.manifest.get("policies") or {})

    @property
    def country(self) -> str:
        return (self.manifest.get("ships_to") or ["FI"])[0]

    @property
    def order_method(self) -> str:
        methods = (self.manifest.get("payment") or {}).get("methods") or []
        return next((m for m in methods if m in INSTANT), methods[0] if methods else "card")

    def set(self, rid: str, status: str, detail: str = "") -> None:
        key = rid if rid.startswith("ASHRE-") else f"ASHRE-{rid}"
        result = self.results[key]
        result.status = status  # type: ignore[assignment]
        result.detail = detail
        self.done.add(key)

    async def check(self, rid: str, fn: Callable[[], Awaitable[str | None]]) -> None:
        key = rid if rid.startswith("ASHRE-") else f"ASHRE-{rid}"
        if key in self.done:
            return
        try:
            detail = await fn()
            self.set(key, "pass", detail or "")
        except Skip as exc:
            self.set(key, "skip", str(exc))
        except Fail as exc:
            self.set(key, "fail", str(exc))
        except Exception as exc:  # the kit must report, never crash
            self.set(key, "fail", f"unexpected {type(exc).__name__}: {str(exc)[:300]}")

    def skip_all(self, ids: list[str], reason: str) -> None:
        for rid in ids:
            key = rid if rid.startswith("ASHRE-") else f"ASHRE-{rid}"
            if key not in self.done:
                self.set(key, "skip", reason)

    def schema_ok(self, name: str, instance: Any) -> None:
        problems = self.schemas.errors(name, instance)
        expect(not problems, "; ".join(problems))

    async def call(self, tool: str, args: dict[str, Any] | None = None, *, payer: str | None = None,
                   token: str | None = None) -> ToolReply:
        """``tools/call`` with the token of ``payer`` (or an explicit token); every reply is observed."""
        if token is None and payer is not None:
            token = self.tokens.get(payer)
        reply = await self.mcp.call(tool, args, token=token)
        self._observe(reply)
        if reply.ok and tool == "reserve" and reply.payload.get("status") == "held":
            entry = (reply.payload["reservation_id"], reply.payload["expires_at"])
            if entry not in self.reservations_created:
                self.reservations_created.append(entry)
        if reply.ok and tool == "checkout":
            entry = (reply.payload["order_id"], reply.payload["status"], reply.payload["total"])
            if entry not in self.orders_created:
                self.orders_created.append(entry)
        return reply

    def _observe(self, tr: ToolReply) -> None:
        if tr.ok:
            result = tr.reply.result or {}
            content = result.get("content")
            try:
                text = content[0]["text"] if isinstance(content, list) and content and content[0].get("type") == "text" \
                    else None
                if text is None or json.loads(text) != tr.payload:
                    self.issues["MCP-014"].append(f"{tool_label(tr)}: content[0].text does not equal structuredContent")
            except (ValueError, TypeError, KeyError):
                self.issues["MCP-014"].append(f"{tool_label(tr)}: content[0].text is not JSON")
            spec = TOOLS.get(tr.tool)
            if spec is not None:
                self.issues["MCP-014"].extend(f"{tool_label(tr)}: {p}"
                                              for p in self.schemas.errors(spec.result.__name__, tr.payload, 3))
            self.observed.append((tr.tool, tr.payload))
        elif tr.is_error:
            err = tr.error
            if not (isinstance(err.get("code"), str) and isinstance(err.get("message"), str)
                    and isinstance(err.get("details", {}), dict)):
                self.issues["MCP-015"].append(f"{tool_label(tr)}: error is not {{code, message, details}}: {err!r}"[:300])
            elif err["code"] not in KNOWN_CODES:
                self.issues["MCP-015"].append(f"{tool_label(tr)}: unknown error code {err['code']!r}")
            blob = f"{err.get('message', '')} {json.dumps(err.get('details', {}), default=str)}"
            if LEAK_RE.search(blob):
                self.issues["MCP-016"].append(f"{tool_label(tr)}: error text leaks internals: {blob[:200]!r}")
        elif tr.rpc_error is not None:
            if LEAK_RE.search(str(tr.rpc_error.get("message", ""))):
                self.issues["MCP-016"].append(f"{tool_label(tr)}: JSON-RPC message leaks internals")

    def note_signed(self, label: str, raw: Any) -> None:
        if isinstance(raw, dict):
            self.signed.append((label, raw))

    def verify(self, raw: dict[str, Any], what: str) -> None:
        try:
            verify_or_raise(raw, self.manifest.get("public_key", {}), expected_owner=self.vendor_id)
        except SignatureInvalid as exc:
            raise Fail(f"{what} signature does not verify with the manifest key: {exc}") from None

    def expect_code(self, tr: ToolReply, code: str, what: str) -> None:
        expect(tr.code == code, f"{what}: expected {code!r}, got {tr.describe()}")

    async def pay(self, amount: Any, *, payer: str, purpose: str, quote_id: str | None = None,
                  method: str | None = None, currency: str | None = None, destination: str | None = None,
                  vendor_id: str | None = None) -> Any:
        """A payment through the vendor's declared PSP with the given (possibly wrong) terms."""
        payment = self.manifest.get("payment") or {}
        pay_to = PayTo(provider=payment.get("provider", "ashre-pay-sim"),
                       account_id=destination or payment.get("account_id", ""), psp_url=payment.get("psp_url"))
        metadata = {"purpose": purpose, "vendor_id": vendor_id or self.vendor_id}
        if quote_id:
            metadata["quote_id"] = quote_id
        intent = await self.wallet.pay(amount=str(amount), currency=currency or self.currency, pay_to=pay_to,
                                       method=method or self.order_method, payer_id=payer, metadata=metadata,
                                       idempotency_key=f"kit-{secrets.token_hex(8)}")
        self.payments.append((purpose, f"{amount} {currency or self.currency}", intent.status.value))
        return intent

    async def psp_status(self, intent: Any, payer: str) -> str | None:
        """The intent's status as the payer sees it at the PSP, when the wallet can retrieve (else None)."""
        retrieve = getattr(self.wallet, "retrieve", None)
        if retrieve is None:
            return None
        try:
            return (await retrieve(intent.id, payer)).status.value
        except Exception:
            return None

    def side_effects(self) -> list[str]:
        """What the run left behind on the vendor and the PSP (for the report header)."""
        if not self.payments and not self.orders_created and not self.reservations_created:
            return []
        by_purpose: dict[str, int] = {}
        for purpose, _amount, _status in self.payments:
            by_purpose[purpose] = by_purpose.get(purpose, 0) + 1
        out = [f"{len(self.payments)} payments through the vendor's PSP ("
               + ", ".join(f"{n} {k}" for k, n in sorted(by_purpose.items())) + "); invalid ones should be refunded"]
        out += [f"order {oid} ({status}, total {total})" for oid, status, total in self.orders_created]
        if self.reservations_created:
            latest = max(exp for _, exp in self.reservations_created)
            out.append(f"{len(self.reservations_created)} reservations (they lapse by {latest})")
        return out

    async def acquire_extra(self, payer: str) -> str:
        """A second, separate access token for ``payer`` (not cached)."""
        ch = self.challenge
        method = next((m for m in ch.get("methods", []) if m in INSTANT), None) or (ch.get("methods") or ["card"])[0]
        intent = await self.pay(ch["price"], payer=payer, purpose="access", method=method)
        tr = await self.call("redeem_access", {"payment_reference": intent.id})
        expect(tr.ok, f"redeem_access for a second token of {payer} failed: {tr.describe()}")
        return tr.payload["access_token"]

    async def acquire(self, payer: str) -> str:
        """Pay the 402 challenge as ``payer`` and redeem it; returns the access token."""
        if payer in self.tokens:
            return self.tokens[payer]
        ch = self.challenge
        method = next((m for m in ch.get("methods", []) if m in INSTANT), None) or (ch.get("methods") or ["card"])[0]
        intent = await self.pay(ch["price"], payer=payer, purpose="access", method=method)
        tr = await self.call("redeem_access", {"payment_reference": intent.id})
        expect(tr.ok, f"redeem_access for {payer} failed: {tr.describe()}")
        self.tokens[payer] = tr.payload["access_token"]
        if payer == self.payer:
            self.access_payment = intent.id
            self.grant = tr.payload
        return self.tokens[payer]

    # ================================================================= run

    async def run(self) -> ConformanceReport:
        report = ConformanceReport(self.url, started_at=utc_iso(self.clock.now()))
        await self.phase_discovery()
        if self.manifest.get("profile") == "catalog":
            from .catalog_profile import run_catalog_profile  # listing level 1 (v0.3 draft)

            await run_catalog_profile(self)
            await self.phase_aggregate()
            return self._finish(report)
        await self.phase_transport()
        await self.phase_access_passive()
        if not self.manifest:
            self.skip_all(list(self.results), "vendor manifest unavailable; nothing else can be checked")
        elif self.wallet is None:
            self.skip_all([r for r, res in self.results.items() if res.mode.startswith("A")],
                          "no PaymentWallet supplied: active checks need paid access")
            self.skip_all(["CONV-006"], "listing SKUs needs paid access (list_products is gated); pass a wallet")
        else:
            await self.phase_paid()
        await self.phase_aggregate()
        return self._finish(report)

    def _finish(self, report: ConformanceReport) -> ConformanceReport:
        for rid, result in self.results.items():
            if rid not in self.done:
                mode = result.mode.split(",")[0].strip()
                self.set(rid, "skip", SKIP_REASONS.get(mode, f"not checked by the kit (mode {result.mode})"))
        report.vendor_id = self.vendor_id or None
        report.results = list(self.results.values())
        report.side_effects = self.side_effects()
        report.finished_at = utc_iso(self.clock.now())
        return report

    async def phase_paid(self) -> None:
        try:
            await self.acquire(self.payer)
        except Exception as exc:
            reason = f"paid access could not be obtained: {str(exc)[:200]}"
            await self.check("TOOL-004", lambda: _raise(Fail(reason)))
            active = [r for r, res in self.results.items() if res.mode.startswith("A")]
            self.skip_all(active, reason)
            return
        await self.phase_access_active()
        await self.phase_catalog()
        await self.phase_feed()
        await self.phase_quotes()
        await self.phase_orders()
        await self.phase_reservations()

    # ================================================================= discovery: manifest & challenge

    async def phase_discovery(self) -> None:
        resp_holder: dict[str, Any] = {}

        async def man_001() -> str:
            resp = await self.http.get(f"{self.origin}/.well-known/ashre.json", timeout=30.0)
            resp_holder["resp"] = resp
            expect(resp.status_code == 200, f"HTTP {resp.status_code}")
            expect(resp.headers.get("content-type", "").startswith("application/json"),
                   f"content-type {resp.headers.get('content-type')!r}")
            body = resp.json()
            expect(isinstance(body, dict), "body is not a JSON object")
            self.manifest = body
            return "200 application/json"

        await self.check("MAN-001", man_001)
        if not self.manifest:
            return
        m = self.manifest

        async def man_002() -> str:
            ep = urlparse(str(m.get("mcp_endpoint", "")))
            expect(f"{ep.scheme}://{ep.netloc}" == self.origin,
                   f"manifest mcp_endpoint {m.get('mcp_endpoint')!r} is not on {self.origin}")
            expect(m.get("mcp_endpoint") == self.url, f"mcp_endpoint {m.get('mcp_endpoint')!r} != {self.url!r}")
            return ""

        async def man_003() -> str:
            self.schema_ok("VendorManifest", m)
            expect(m.get("schema_version") == "0.2.0", f"schema_version {m.get('schema_version')!r}")
            return "valid VendorManifest"

        async def man_004() -> str:
            jwk = m.get("public_key") or {}
            expect(_canonical_b64(jwk.get("x")), "public_key.x is not canonical base64url")
            kid = kid_for(self.vendor_id, b64url_decode(jwk["x"]))
            expect(jwk.get("kid") == kid, f"kid {jwk.get('kid')!r} != {kid!r}")
            return ""

        async def man_005() -> str:
            expect(m.get("verified") in (None, False), f"verified={m.get('verified')!r}")
            return ""

        async def sig_010() -> str:
            expect("d" not in (m.get("public_key") or {}), "public_key contains private material 'd'")
            return ""

        async def sig_011() -> str:
            from ..protocol.crypto import KeyPair

            dev = KeyPair.deterministic(self.vendor_id).public_jwk()["x"]
            if (m.get("public_key") or {}).get("x") == dev:
                if self.allow_dev_keys:
                    raise Skip("the vendor publishes its development key (allowed by the kit's allow_dev_keys)")
                raise Fail("the manifest publishes the derivable development key (spec §4.2)")
            return ""

        for rid, fn in (("MAN-002", man_002), ("MAN-003", man_003), ("MAN-004", man_004), ("MAN-005", man_005),
                        ("SIG-010", sig_010), ("SIG-011", sig_011)):
            await self.check(rid, fn)
        self.observed.append(("manifest", m))
        await self.phase_challenge()

    async def _challenge(self, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        return await self.http.post(f"{self.origin}/.well-known/ashre/challenge", json=body, headers=headers or {},
                                    timeout=30.0)

    async def phase_challenge(self) -> None:
        nonce = secrets.token_urlsafe(24)[:32]
        audience = "https://kit.example/x"
        holder: dict[str, Any] = {}

        async def man_008() -> str:
            resp = await self._challenge({"nonce": nonce, "audience": audience})
            expect(resp.status_code == 200, f"HTTP {resp.status_code}")
            body = resp.json()
            holder["body"] = body
            self.note_signed("challenge_response", body)
            self.observed.append(("challenge_response", body))
            self.schema_ok("ChallengeResponse", body)
            expect(body.get("object") == "challenge_response", f"object {body.get('object')!r}")
            expect(body.get("vendor_id") == self.vendor_id, f"vendor_id {body.get('vendor_id')!r}")
            expect(body.get("nonce") == nonce, "nonce not echoed byte-identically")
            expect(body.get("purpose") == "ashre-registry-verification", f"purpose {body.get('purpose')!r}")
            return ""

        await self.check("MAN-008", man_008)
        body = holder.get("body") or {}

        async def man_009() -> str:
            expect(body, "no challenge response")
            self.verify(body, "challenge response")
            return ""

        async def man_010() -> str:
            expect(body, "no challenge response")
            skew = abs((parse_iso(body["signed_at"]) - self.clock.now()).total_seconds())
            expect(skew <= 300, f"signed_at is {skew:.0f} s away from the kit clock")
            return f"skew {skew:.0f} s"

        async def man_011() -> str:
            bad = [{}, {"nonce": "short"}, {"nonce": "n" * 32, "audience": "a" * 201}, {"nonce": "n" * 32, "x": 1}]
            codes = [(await self._challenge(b)).status_code for b in bad]
            expect(all(400 <= c < 500 for c in codes), f"statuses {codes} (all must be 4xx)")
            return f"statuses {codes}"

        async def man_012() -> str:
            allowed = {"object", "vendor_id", "nonce", "purpose", "mcp_endpoint", "audience", "signed_at", "signature"}
            extra = set(body) - allowed
            expect(body and not extra, f"unexpected signed fields {sorted(extra)}")
            return ""

        async def man_013() -> str:
            resp = await self._challenge({"nonce": secrets.token_urlsafe(24)[:32]},
                                         {"X-Forwarded-Host": "evil.example", "Origin": "https://evil.example",
                                          "X-Forwarded-Proto": "https"})
            expect(resp.status_code == 200, f"HTTP {resp.status_code}")
            got = resp.json().get("mcp_endpoint")
            expect(got == self.manifest.get("mcp_endpoint"), f"mcp_endpoint {got!r} follows the request headers")
            return ""

        async def man_014() -> str:
            expect(body.get("audience") == audience, f"audience {body.get('audience')!r} != {audience!r}")
            resp = await self._challenge({"nonce": secrets.token_urlsafe(24)[:32]})
            expect(resp.json().get("audience") is None, "audience must be null when the request had none")
            return ""

        for rid, fn in (("MAN-009", man_009), ("MAN-010", man_010), ("MAN-011", man_011), ("MAN-012", man_012),
                        ("MAN-013", man_013), ("MAN-014", man_014)):
            await self.check(rid, fn)

    # ================================================================= MCP transport

    async def phase_transport(self) -> None:
        if not self.manifest:
            return
        init: dict[str, Any] = {}

        async def mcp_003() -> str:
            reply = await self.mcp.initialize(MCP_PROTOCOL_VERSION)
            expect(reply.status == 200 and reply.result, f"initialize failed: HTTP {reply.status}")
            expect(reply.headers.get("Mcp-Session-Id"), "no Mcp-Session-Id header")
            expect(reply.result.get("protocolVersion") == MCP_PROTOCOL_VERSION,
                   f"protocolVersion {reply.result.get('protocolVersion')!r} not echoed")
            init.update(reply.result)
            other = RawMcp(self.url, self.http)
            odd = await other.initialize("1999-01-01")
            expect(odd.result and odd.result.get("protocolVersion") == MCP_PROTOCOL_VERSION,
                   "an unsupported protocolVersion must be answered with 2025-06-18")
            return ""

        async def mcp_004() -> str:
            caps = init.get("capabilities") or {}
            expect(caps.get("tools", {}).get("listChanged") is False, "capabilities.tools.listChanged must be false")
            ashre = (caps.get("experimental") or {}).get("ashre") or {}
            expect(ashre.get("version") == PROTOCOL_VERSION, f"experimental.ashre.version {ashre.get('version')!r}")
            expect(ashre.get("vendor_id") == self.vendor_id, f"experimental.ashre.vendor_id {ashre.get('vendor_id')!r}")
            return ""

        async def mcp_001() -> str:
            reply = await self.mcp.get()
            expect(reply.status == 405, f"GET → HTTP {reply.status}")
            expect("POST" in reply.headers.get("allow", ""), f"Allow header {reply.headers.get('allow')!r}")
            return ""

        async def mcp_002() -> str:
            reply = await self.mcp.rpc("resources/list", {})
            expect(reply.error and reply.error.get("code") == -32601, f"got HTTP {reply.status} {reply.text[:120]!r}")
            return ""

        async def mcp_005() -> str:
            reply = await self.mcp.rpc("ping", {}, session=False, headers={"Mcp-Session-Id": "bogus-session"})
            expect(reply.status == 404 and reply.error and reply.error.get("code") == -32001,
                   f"HTTP {reply.status} {reply.text[:120]!r}")
            return ""

        async def mcp_006() -> str:
            reply = await self.mcp.post(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            expect(reply.status == 202 and not reply.text, f"HTTP {reply.status} body {reply.text[:80]!r}")
            return ""

        async def mcp_007() -> str:
            reply = await self.mcp.post("{not json")
            expect(reply.status == 400 and reply.error and reply.error.get("code") == -32700,
                   f"HTTP {reply.status} {reply.text[:120]!r}")
            expect(reply.body.get("id") is None, "parse errors must carry id null")
            return ""

        async def mcp_008() -> str:
            batch = await self.mcp.post(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]))
            old = await self.mcp.post(json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}))
            for name, reply in (("batch", batch), ("jsonrpc 1.0", old)):
                expect(reply.status == 400 and reply.error and reply.error.get("code") == -32600,
                       f"{name}: HTTP {reply.status} {reply.text[:120]!r}")
            return ""

        tools_holder: dict[str, Any] = {}

        async def mcp_010() -> str:
            reply = await self.mcp.rpc("tools/list", {})
            tools = (reply.result or {}).get("tools") or []
            tools_holder["tools"] = {t.get("name"): t for t in tools}
            expect(set(tools_holder["tools"]) == set(TOOLS), f"tools {sorted(tools_holder['tools'])}")
            return "ten tools"

        async def mcp_011() -> str:
            problems = []
            if not tools_holder.get("tools"):  # MCP-010 did not run (e.g. replaced by CAT-001 in the catalog profile)
                reply = await self.mcp.rpc("tools/list", {})
                tools_holder["tools"] = {t.get("name"): t for t in (reply.result or {}).get("tools") or []}
            for name, tool in (tools_holder.get("tools") or {}).items():
                spec = TOOLS.get(name)
                if spec is None:
                    continue
                if tool.get("inputSchema") != self.schemas.tool_schema(spec.params.__name__):
                    problems.append(f"{name}.inputSchema")
                if tool.get("outputSchema") != self.schemas.tool_schema(spec.result.__name__):
                    problems.append(f"{name}.outputSchema")
                for key in ("title", "description", "annotations"):
                    if key not in tool:
                        problems.append(f"{name} lacks {key}")
            expect(tools_holder.get("tools") and not problems, f"differ from spec/schemas: {problems}")
            return f"compared with {self.schemas.source}"

        async def mcp_012() -> str:
            wrong = [n for n, t in (tools_holder.get("tools") or {}).items()
                     if (t.get("_meta") or {}).get("ashre/gated") is not (n in GATED_TOOLS)]
            expect(tools_holder.get("tools") and not wrong, f"wrong _meta['ashre/gated'] for {wrong}")
            return ""

        async def mcp_013() -> str:
            tr = await self.call("search_products", {"page_size": 999})
            expect(tr.status == 200 and tr.rpc_error and tr.rpc_error.get("code") == -32602,
                   f"expected -32602 before the access check, got {tr.describe()}")
            return ""

        async def mcp_017() -> str:
            reply = await self.mcp.post('{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}')
            expect(reply.error and reply.error.get("code") == -32700, f"HTTP {reply.status} {reply.text[:120]!r}")
            return ""

        async def mcp_018() -> str:
            bad = []
            for id_ in ("null", "true", "{}"):
                reply = await self.mcp.post('{"jsonrpc":"2.0","id":%s,"method":"ping"}' % id_)
                if not (reply.status == 400 and reply.error and reply.error.get("code") == -32600):
                    bad.append(f"id {id_} → HTTP {reply.status}")
            expect(not bad, "; ".join(bad))
            return ""

        async def mcp_019() -> str:
            reply = await self.mcp.rpc("ping", {}, headers={"MCP-Protocol-Version": "1999-01-01"})
            expect(reply.status == 400 and reply.error and reply.error.get("code") == -32600,
                   f"HTTP {reply.status} {reply.text[:120]!r}")
            return ""

        async def mcp_020() -> str:
            pad = "x" * (2 * 1024 * 1024)
            reply = await self.mcp.post(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"p": pad}}))
            expect(reply.status == 413, f"HTTP {reply.status}")
            return ""

        async def conv_007() -> str:
            tr = await self.call("search_products", {"surprise": 1})
            expect(tr.rpc_error and tr.rpc_error.get("code") == -32602, f"got {tr.describe()}")
            return ""

        for rid, fn in (("MCP-003", mcp_003), ("MCP-004", mcp_004), ("MCP-001", mcp_001), ("MCP-002", mcp_002),
                        ("MCP-005", mcp_005), ("MCP-006", mcp_006), ("MCP-007", mcp_007), ("MCP-008", mcp_008),
                        ("MCP-010", mcp_010), ("MCP-011", mcp_011), ("MCP-012", mcp_012), ("MCP-013", mcp_013),
                        ("MCP-017", mcp_017), ("MCP-018", mcp_018), ("MCP-019", mcp_019), ("MCP-020", mcp_020),
                        ("CONV-007", conv_007)):
            await self.check(rid, fn)

    # ================================================================= paid access (passive part)

    def _gated_examples(self) -> dict[str, dict[str, Any]]:
        zero_q, zero_p = "qt_" + "0" * 24, "pi_" + "0" * 24
        return {
            "search_products": {},
            "get_product": {"sku": "ABC-123"},
            "list_products": {},
            "catalog_changes": {"since_version": 0},
            "create_quote": {"items": [{"sku": "ABC-123", "quantity": 1}], "ships_to": self.country},
            "reserve": {"quote_id": zero_q},
            "checkout": {"quote_id": zero_q, "payment_reference": zero_p, "idempotency_key": "conformance-0001",
                         "shipping": {**ADDRESS, "country": self.country}},
        }

    async def phase_access_passive(self) -> None:
        if not self.manifest:
            return
        m = self.manifest

        async def acc_001() -> str:
            problems = []
            for tool, args in self._gated_examples().items():
                tr = await self.call(tool, args)
                auth = tr.reply.headers.get("www-authenticate", "")
                data = (tr.rpc_error or {}).get("data")
                if tr.status != 402 or (tr.rpc_error or {}).get("code") != -32040:
                    problems.append(f"{tool}: {tr.describe()}")
                    continue
                if "bearer" not in auth.lower() or "payment_required" not in auth:
                    problems.append(f"{tool}: WWW-Authenticate {auth!r}")
                problems.extend(f"{tool}: {p}" for p in self.schemas.errors("PaymentChallenge", data, 3))
                if tool == "search_products" and isinstance(data, dict):
                    self.challenge = data
                    self.observed.append(("payment_challenge", data))
            expect(not problems, "; ".join(problems))
            return "all seven gated tools answer 402"

        async def acc_002() -> str:
            ch = self.challenge
            expect(ch, "no challenge captured")
            access, payment = m.get("access") or {}, m.get("payment") or {}
            mismatches = [f for f, a, b in (
                ("vendor_id", ch.get("vendor_id"), m.get("vendor_id")), ("price", ch.get("price"), access.get("price")),
                ("currency", ch.get("currency"), access.get("currency")),
                ("pay_to.account_id", (ch.get("pay_to") or {}).get("account_id"), payment.get("account_id")),
                ("token_ttl_seconds", ch.get("token_ttl_seconds"), access.get("token_ttl_seconds"))) if a != b]
            methods = ch.get("methods") or []
            if not methods or not set(methods) <= set(payment.get("methods") or []):
                mismatches.append(f"methods {methods} not a subset of {payment.get('methods')}")
            if any(x not in INSTANT for x in methods):
                mismatches.append(f"methods {methods} include a non-instant method (PLAN §4.13.14)")
            expect(not mismatches, f"mismatched: {mismatches}")
            return "methods are the instant subset of the manifest methods"

        async def acc_003() -> str:
            tr = await self.call("search_products", {}, token="at_bogus-token-for-conformance")
            expect(tr.status == 402, f"bogus token → {tr.describe()} (must be 402, never 401)")
            raise Partial("a bogus token → 402", "a token past expires_at (needs a short TTL or a frozen clock)")

        async def tool_001() -> str:
            tr = await self.call("catalog_info", {})
            expect(tr.ok, f"catalog_info without a token: {tr.describe()}")
            self.info = tr.payload
            return ""

        async def tool_002() -> str:
            info = self.info
            expect(info, "no catalog_info")
            wrong = [k for k in ("vendor_id", "currency", "ships_to", "access", "payment", "policies")
                     if info.get(k) != m.get(k)]
            expect(not wrong, f"differ from the manifest: {wrong}")
            expect(info.get("protocol_version") == PROTOCOL_VERSION, f"protocol_version {info.get('protocol_version')!r}")
            return ""

        async def man_007() -> str:
            wrong = [k for k in ("access", "payment", "policies") if self.info.get(k) != m.get(k)]
            expect(self.info and not wrong, f"manifest terms differ from catalog_info: {wrong}")
            return ""

        for rid, fn in (("ACC-001", acc_001), ("ACC-002", acc_002), ("ACC-003", acc_003), ("TOOL-001", tool_001),
                        ("TOOL-002", tool_002), ("MAN-007", man_007)):
            await self.check(rid, fn)

    # ================================================================= paid access (active part)

    async def phase_access_active(self) -> None:
        ch = self.challenge
        price = _money(ch["price"])

        async def tool_004() -> str:
            cases: list[tuple[str, str, Callable[[ToolReply], bool]]] = []
            notes = []

            def invalid(field: str) -> Callable[[ToolReply], bool]:
                return lambda tr: tr.code == "payment_invalid" and field in (tr.error.get("details") or {}).get(
                    "mismatched", [])

            async def attempt(label: str, ok: Callable[[ToolReply], bool], **pay_kw: Any) -> None:
                try:
                    intent = await self.pay(pay_kw.pop("amount", price), payer=pay_kw.pop("payer", self.payer),
                                            purpose=pay_kw.pop("purpose", "access"), **pay_kw)
                except Exception as exc:
                    notes.append(f"{label}: could not create the test payment ({str(exc)[:80]})")
                    return
                tr = await self.call("redeem_access", {"payment_reference": intent.id})
                if not ok(tr):
                    cases.append((label, tr.describe(), ok))

            method = next(m for m in ch.get("methods", []) if m in INSTANT)
            await attempt("wrong amount", invalid("amount"), amount=price + Decimal("0.01"), method=method)
            await attempt("purpose=order", invalid("purpose"), purpose="order", method=method)
            others = [x for x in ("card", "upi", "bank_transfer") if x not in ch.get("methods", [])]
            if others:
                processing_ok = others[0] == "bank_transfer"
                await attempt(f"method {others[0]}", lambda tr: invalid("method")(tr) or (
                    processing_ok and tr.code == "payment_not_settled"), method=others[0])
            await attempt("declined card", lambda tr: tr.code == "payment_failed", payer=f"{self.payer}-decline",
                          method="card" if "card" in ch.get("methods", []) else method)
            if self.foreign_account:
                await attempt("another vendor's account", lambda tr: tr.code == "payment_invalid",
                              destination=self.foreign_account, method=method)
            else:
                notes.append("foreign-account case skipped (pass foreign_account)")
            expect(self.tokens.get(self.payer), "a correct access payment was not granted")
            expect(not cases, "; ".join(f"{label}: {got}" for label, got, _ in cases))
            if notes:
                raise Partial("the other sub-cases behave", "; ".join(notes))
            return "all sub-cases behave"

        async def tool_005() -> str:
            tr = await self.call("redeem_access", {"payment_reference": self.access_payment})
            self.expect_code(tr, "payment_reused", "second redemption")
            return ""

        async def tool_006() -> str:
            grant = getattr(self, "grant", {})
            expect(TOKEN_RE.fullmatch(grant.get("access_token", "")), "access_token is not at_<43 url-safe chars>")
            expect(grant.get("token_type") == "Bearer", f"token_type {grant.get('token_type')!r}")
            ttl = int((self.manifest.get("access") or {}).get("token_ttl_seconds", 3600))
            delta = (parse_iso(grant["expires_at"]) - self.clock.now()).total_seconds()
            expect(abs(delta - ttl) <= 60, f"expires_at is {delta:.0f} s ahead, expected ≈ {ttl} s")
            expect(grant.get("payer_id") == self.payer, f"payer_id {grant.get('payer_id')!r}")
            return ""

        for rid, fn in (("TOOL-004", tool_004), ("TOOL-005", tool_005), ("TOOL-006", tool_006)):
            await self.check(rid, fn)

    # ================================================================= catalog reads

    async def full_listing(self, limit: int = 200) -> tuple[list[dict[str, Any]], int]:
        items: list[dict[str, Any]] = []
        cursor = None
        first_version = None
        for _ in range(10000):
            tr = await self.call("list_products", {"limit": limit, **({"cursor": cursor} if cursor else {})},
                                 payer=self.payer)
            expect(tr.ok, f"list_products failed: {tr.describe()}")
            page = tr.payload
            first_version = page["catalog_version"] if first_version is None else first_version
            items.extend(page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                return items, first_version
        raise Fail("list_products never ended")

    async def phase_catalog(self) -> None:
        async def load() -> None:
            for _ in range(3):  # a consistent snapshot: the version did not move while listing
                items, version = await self.full_listing()
                info = await self.call("catalog_info", {})
                if info.ok and info.payload["catalog"]["version"] == version:
                    self.listing, self.listing_version, self.info = items, version, info.payload
                    break
            self.by_sku = {p["sku"]: p for p in self.listing}

        try:
            await load()
        except Fail as exc:
            self.skip_all(["TOOL-012", "TOOL-013", "TOOL-014", "CONV-006", "LC-008", "LC-009", "TOOL-003", "MAN-006",
                           "LC-010"], f"full listing unavailable: {exc}")
            return
        listing = self.listing
        stats = (self.info or {}).get("catalog") or {}

        async def tool_014() -> str:
            items, _ = await self.full_listing(limit=37)
            skus = [p["sku"] for p in items]
            expect(skus == sorted(skus) and len(skus) == len(set(skus)), "SKUs not strictly ascending across pages")
            expect(len(skus) == len(listing), f"limit 37 listed {len(skus)} products, limit 200 listed {len(listing)}")
            return f"{len(skus)} products in {-(-len(skus) // 37)} pages"

        async def conv_006() -> str:
            bad = [p["sku"] for p in listing if not SKU_RE.fullmatch(p["sku"])]
            expect(not bad, f"bad SKUs {bad[:5]}")
            raise Partial(f"{len(listing)} SKUs match the pattern", "that SKUs are never reused (needs two runs)")

        async def lc_008() -> str:
            expect(self.listing_version is not None, "no consistent listing")
            digest = catalog_digest({p["sku"]: p["version"] for p in listing})
            expect(digest == stats.get("digest"), f"listing digest {digest} != catalog_info {stats.get('digest')}")
            return f"{len(listing)} products"

        async def tool_003() -> str:
            await lc_008()
            expect(stats.get("version") == self.listing_version, "catalog_info.catalog.version is not live")
            return ""

        async def lc_009() -> str:
            counts = {"active": 0, "deprecated": 0, "discontinued": 0}
            for p in listing:
                counts[p["status"]] = counts.get(p["status"], 0) + 1
            expected = (len(listing), counts["active"], counts["deprecated"], counts["discontinued"])
            got = (stats.get("product_count"), stats.get("active_count"), stats.get("deprecated_count"),
                   stats.get("discontinued_count"))
            expect(got == expected, f"CatalogStats {got} != listing {expected}")
            return ""

        async def man_006() -> str:
            resp = await self.http.get(f"{self.origin}/.well-known/ashre.json", timeout=30.0)
            catalog = resp.json().get("catalog")
            expect(catalog is not None, "manifest has no catalog stats (SHOULD be present)")
            expect(catalog == stats, f"manifest catalog {catalog} != catalog_info {stats}")
            return ""

        async def tool_012() -> str:
            problems = []
            sample = listing if self.max_get_product is None else listing[: self.max_get_product]
            for p in sample:
                tr = await self.call("get_product", {"sku": p["sku"]}, payer=self.payer)
                if not tr.ok:
                    problems.append(f"{p['sku']}: {tr.describe()}")
                elif (tr.payload["version"], tr.payload["status"]) != (p["version"], p["status"]):
                    problems.append(f"{p['sku']}: get_product disagrees with list_products")
            tr = await self.call("get_product", {"sku": UNKNOWN_SKU}, payer=self.payer)
            if tr.code != "not_found" or (tr.error.get("details") or {}).get("sku") != UNKNOWN_SKU:
                problems.append(f"unknown SKU → {tr.describe()}")
            expect(not problems, "; ".join(problems[:5]))
            return f"{len(sample)} SKUs resolved (incl. {stats.get('discontinued_count', 0)} tombstones)"

        async def mcp_015() -> str:
            tr = await self.call("get_product", {"sku": UNKNOWN_SKU}, payer=self.payer)
            expect(tr.status == 200 and tr.is_error and tr.code == "not_found", f"got {tr.describe()}")
            err = tr.error
            expect(isinstance(err.get("message"), str) and isinstance(err.get("details"), dict), f"error shape {err}")
            return ""

        async def tool_013() -> str:
            now = self.clock.now()
            bad = []
            for p in listing:
                lifecycle_ok = p["status"] == "active" or (
                    p["status"] == "deprecated" and (not p.get("sunset_at") or parse_iso(p["sunset_at"]) > now))
                if p["purchasable"] != (lifecycle_ok and p["available"] > 0) or p["in_stock"] != (p["available"] > 0):
                    bad.append(p["sku"])
            expect(not bad, f"purchasable/in_stock wrong for {bad[:5]}")
            return ""

        async def lc_010() -> str:
            bad = []
            for p in listing:
                target = p.get("replaced_by")
                if not target:
                    continue
                t = self.by_sku.get(target)
                if t is None:
                    bad.append(f"{p['sku']} → unknown {target}")
                    continue
                if t["status"] == "discontinued" and p["status"] != "discontinued":
                    bad.append(f"{p['sku']} → discontinued {target}")
                seen, cur, hops = {p["sku"]}, target, 0
                while cur and hops <= 50:
                    if cur in seen:
                        bad.append(f"cycle through {p['sku']}")
                        break
                    seen.add(cur)
                    cur = (self.by_sku.get(cur) or {}).get("replaced_by")
                    hops += 1
            expect(not bad, "; ".join(bad[:5]))
            return f"{sum(1 for p in listing if p.get('replaced_by'))} replacement links"

        for rid, fn in (("TOOL-014", tool_014), ("CONV-006", conv_006), ("LC-008", lc_008), ("TOOL-003", tool_003),
                        ("LC-009", lc_009), ("MAN-006", man_006), ("TOOL-012", tool_012), ("MCP-015", mcp_015),
                        ("TOOL-013", tool_013), ("LC-010", lc_010)):
            await self.check(rid, fn)
        await self.phase_search()

    async def _search_all(self, args: dict[str, Any], max_pages: int = 400) -> tuple[list[dict[str, Any]], int]:
        results: list[dict[str, Any]] = []
        total = 0
        for page in range(1, max_pages + 1):
            tr = await self.call("search_products", {**args, "page": page, "page_size": 50}, payer=self.payer)
            expect(tr.ok, f"search {args} page {page}: {tr.describe()}")
            total = tr.payload["total"]
            if not tr.payload["results"]:
                break
            results.extend(tr.payload["results"])
            if len(results) >= total:
                break
        return results, total

    async def phase_search(self) -> None:
        listing = self.listing
        now = self.clock.now()

        async def tool_007() -> str:
            tr = await self.call("search_products", {"page_size": 51}, payer=self.payer)
            expect(tr.rpc_error and tr.rpc_error.get("code") == -32602, f"page_size 51 → {tr.describe()}")
            return ""

        async def mcp_009() -> str:
            tr = await self.call("search_products", {"page_size": 999}, payer=self.payer)
            errors = ((tr.rpc_error or {}).get("data") or {}).get("errors") or []
            expect(tr.rpc_error and tr.rpc_error.get("code") == -32602, f"page_size 999 → {tr.describe()}")
            expect(errors and errors[0].get("loc") == ["page_size"], f"data.errors {errors[:1]}")
            tr = await self.call("nope", {}, payer=self.payer)
            expect(tr.rpc_error and tr.rpc_error.get("code") == -32602, f"unknown tool → {tr.describe()}")
            return ""

        async def conv_010() -> str:
            tr = await self.call("search_products", {"max_price": 199.99, "page_size": 50}, payer=self.payer)
            expect(tr.ok, f"JSON-number max_price refused: {tr.describe()}")
            over = [r["sku"] for r in tr.payload["results"] if _money(r["price"]) > Decimal("199.99")]
            expect(not over, f"results above 199.99: {over[:5]}")
            return ""

        def gone(p: dict[str, Any]) -> bool:
            return p["status"] == "discontinued" or (
                p["status"] == "deprecated" and bool(p.get("sunset_at")) and parse_iso(p["sunset_at"]) <= now)

        async def tool_008() -> str:
            retired = [p for p in listing if gone(p)][:25]
            if not retired:
                raise Skip("no discontinued or past-sunset products in the catalog")
            leaked = []
            for p in retired:
                tr = await self.call("search_products", {"query": p["name"], "include_deprecated": True,
                                                         "page_size": 50}, payer=self.payer)
                expect(tr.ok, f"search failed: {tr.describe()}")
                if any(r["sku"] == p["sku"] for r in tr.payload["results"]):
                    leaked.append(p["sku"])
            expect(not leaked, f"retired products in search: {leaked}")
            return f"{len(retired)} retired products searched by name"

        async def tool_009() -> str:
            deprecated = [p for p in listing if p["status"] == "deprecated" and not gone(p)]
            if not deprecated:
                raise Skip("no deprecated (before sunset) products in the catalog")
            p = deprecated[0]
            hidden, _ = await self._search_all({"query": p["name"]}, max_pages=3)
            shown, _ = await self._search_all({"query": p["name"], "include_deprecated": True}, max_pages=3)
            expect(p["sku"] not in {r["sku"] for r in hidden}, f"{p['sku']} shown without include_deprecated")
            expect(p["sku"] in {r["sku"] for r in shown}, f"{p['sku']} missing with include_deprecated")
            return p["sku"]

        async def tool_010() -> str:
            sample = next((p for p in listing if p["status"] == "active" and p["available"] > 0), None)
            if sample is None:
                raise Skip("no active in-stock product")
            price = _money(sample["price"])
            args = {"category": sample["category"], "min_price": f"{price / 2:.2f}", "max_price": f"{price * 2:.2f}",
                    "in_stock": True, "ships_to": self.country}
            results, total = await self._search_all(args)
            bad = []
            for r in results:
                full = self.by_sku.get(r["sku"]) or {}
                if r["category"] != args["category"] or not (price / 2 <= _money(r["price"]) <= price * 2) \
                        or r["available"] <= 0 or self.country not in (full.get("ships_to") or [self.country]):
                    bad.append(r["sku"])
            expect(results, "a filter matching a known product returned nothing")
            expect(not bad, f"results violating the filters: {bad[:5]}")
            return f"{total} results checked"

        async def tool_011() -> str:
            problems = []
            for sort in ("relevance", "price_asc", "price_desc", "newest", "name"):
                results, total = await self._search_all({"sort": sort})
                skus = [r["sku"] for r in results]
                if len(skus) != len(set(skus)) or len(skus) != total:
                    problems.append(f"{sort}: {len(skus)} results, {len(set(skus))} distinct, total {total}")
                    continue

                def key(r: dict[str, Any]) -> tuple:
                    if sort == "price_asc":
                        return (_money(r["price"]), r["sku"])
                    if sort == "price_desc":
                        return (-_money(r["price"]), r["sku"])
                    if sort == "name":
                        return (r["name"].casefold(), r["sku"])
                    if sort == "newest":
                        created = (self.by_sku.get(r["sku"]) or {}).get("created_at", "")
                        return (tuple(-ord(c) for c in created), r["sku"])
                    return (r["sku"],)

                keys = [key(r) for r in results]
                if keys != sorted(keys):
                    problems.append(f"{sort}: not ordered by its key with SKU tie-break")
            expect(not problems, "; ".join(problems))
            return "five sort orders paged at page_size 50"

        for rid, fn in (("TOOL-007", tool_007), ("MCP-009", mcp_009), ("CONV-010", conv_010), ("TOOL-008", tool_008),
                        ("TOOL-009", tool_009), ("TOOL-010", tool_010), ("TOOL-011", tool_011)):
            await self.check(rid, fn)

    # ================================================================= change feed

    async def feed(self, since: int, limit: int = 500) -> ToolReply:
        return await self.call("catalog_changes", {"since_version": since, "limit": limit}, payer=self.payer)

    async def phase_feed(self) -> None:
        head = await self.feed(0, 1)
        if not head.ok:
            self.skip_all(["LC-004", "LC-005", "LC-006", "LC-007", "LC-013", "LC-014"],
                          f"catalog_changes failed: {head.describe()}")
            return
        current = head.payload["current_version"]
        oldest = head.payload["oldest_retained_version"]

        async def lc_004_005() -> None:
            since = max(oldest - 1, current - 20, 0)
            versions, problems, cursor = [], [], since
            for _ in range(100):
                tr = await self.feed(cursor, 7)
                expect(tr.ok, f"catalog_changes failed: {tr.describe()}")
                f = tr.payload
                evs = [e["version"] for e in f["events"]]
                if f["resync_required"]:
                    problems.append(f"resync_required at {cursor} although oldest retained is {oldest}")
                    break
                if len(evs) > 7 or evs != sorted(evs) or any(v <= cursor for v in evs):
                    problems.append(f"page from {cursor} not ascending/bounded: {evs}")
                if f["from_version"] != cursor:
                    problems.append(f"from_version {f['from_version']} != since {cursor}")
                if f["to_version"] != (evs[-1] if evs else cursor):
                    problems.append(f"to_version {f['to_version']} wrong for events {evs}")
                if f["has_more"] != (f["to_version"] < f["current_version"]):
                    problems.append(f"has_more {f['has_more']} wrong at to_version {f['to_version']}")
                versions.extend(evs)
                cursor = f["to_version"]
                if not f["has_more"]:
                    break
            self.feed_problems = problems
            self.feed_versions = (since, versions)

        await lc_004_005()

        async def lc_004() -> str:
            since, versions = self.feed_versions
            expect(versions == list(range(since + 1, current + 1)), f"events from {since} not contiguous: "
                                                                     f"{versions[:3]}…{versions[-3:]}")
            expect(not [p for p in self.feed_problems if "ascending" in p], "; ".join(self.feed_problems))
            return f"{len(versions)} events in pages of 7"

        async def lc_005() -> str:
            expect(not self.feed_problems, "; ".join(self.feed_problems[:3]))
            tr = await self.feed(current)
            expect(tr.ok and tr.payload["events"] == [] and tr.payload["has_more"] is False
                   and tr.payload["resync_required"] is False, f"since == current → {tr.describe()}")
            return ""

        async def lc_006() -> str:
            self.expect_code(await self.feed(current + 5), "invalid_request", "since_version = current + 5")
            return ""

        async def lc_007() -> str:
            problems, cursor, seen = [], max(oldest - 1, 0), 0
            for _ in range(40):
                tr = await self.feed(cursor)
                expect(tr.ok, tr.describe())
                for e in tr.payload["events"]:
                    seen += 1
                    changes = e.get("changes") or {}
                    if e["type"] not in EVENT_TYPES:
                        problems.append(f"v{e['version']}: type {e['type']!r}")
                    if not all(isinstance(v, list) and len(v) == 2 for v in changes.values()):
                        problems.append(f"v{e['version']}: changes values must be [old, new]")
                        continue
                    if e["type"] == "product.added" and any(v[0] is not None for v in changes.values()):
                        problems.append(f"v{e['version']}: added event with a non-null old value")
                    if e["type"] == "product.price_changed" and "price" not in changes:
                        problems.append(f"v{e['version']}: price_changed without changes.price")
                    if e["type"] in LIFECYCLE_EVENTS:
                        if "status" not in changes:
                            problems.append(f"v{e['version']}: {e['type']} without changes.status")
                        new_successor = (changes.get("replaced_by") or [None, None])[1]
                        if new_successor and e.get("replaced_by") != new_successor:
                            problems.append(f"v{e['version']}: replaced_by not carried on the event")
                cursor = tr.payload["to_version"]
                if not tr.payload["has_more"]:
                    break
            expect(not problems, "; ".join(problems[:5]))
            return f"{seen} retained events checked"

        async def lc_013() -> str:
            tr = await self.feed(max(oldest - 1, 0), 1)
            expect(tr.ok and not tr.payload["resync_required"], f"since oldest-1 → {tr.describe()}")
            evs = tr.payload["events"]
            if evs:
                expect(evs[0]["version"] == oldest, f"first retained event v{evs[0]['version']} != oldest {oldest}")
            else:
                expect(oldest == current + 1, f"no events kept but oldest_retained_version {oldest} != current+1")
            return f"oldest retained v{oldest}"

        async def lc_014() -> str:
            if oldest <= 1:
                raise Skip("history is within feed_retention_events (needs a vendor whose history was pruned)")
            tr = await self.feed(0)
            expect(tr.ok and tr.payload["resync_required"] is True and tr.payload["events"] == [],
                   f"since 0 with pruned history → {tr.describe()}")
            tr = await self.feed(oldest - 1)
            expect(tr.ok and tr.payload["resync_required"] is False, f"since oldest-1 → {tr.describe()}")
            return f"oldest retained v{oldest}"

        for rid, fn in (("LC-004", lc_004), ("LC-005", lc_005), ("LC-006", lc_006), ("LC-007", lc_007),
                        ("LC-013", lc_013), ("LC-014", lc_014)):
            await self.check(rid, fn)

    # ================================================================= quotes

    def candidates(self, *, min_available: int = 1, exclude: set[str] | None = None) -> list[dict[str, Any]]:
        """Purchasable active products that ship to the kit's country, cheapest first."""
        exclude = exclude or set()
        return sorted((p for p in self.listing if p["status"] == "active" and p["purchasable"]
                       and p["available"] >= min_available and self.country in (p.get("ships_to") or [self.country])
                       and p["sku"] not in exclude), key=lambda p: (_money(p["price"]), p["sku"]))

    async def fresh(self, sku: str) -> dict[str, Any]:
        tr = await self.call("get_product", {"sku": sku}, payer=self.payer)
        expect(tr.ok, f"get_product {sku}: {tr.describe()}")
        return tr.payload

    def quote_problems(self, raw: dict[str, Any], items: dict[str, int], prices: dict[str, str],
                       country: str) -> list[str]:
        p: list[str] = []
        if raw.get("object") != "quote":
            p.append(f"object {raw.get('object')!r}")
        if raw.get("vendor_id") != self.vendor_id or raw.get("currency") != self.currency:
            p.append("vendor_id/currency differ from the manifest")
        if raw.get("ships_to") != country:
            p.append(f"ships_to {raw.get('ships_to')!r}")
        subtotal = discount = Decimal(0)
        for line in raw.get("lines", []):
            sku = line["sku"]
            unit, total, disc = _money(line["unit_price"]), _money(line["line_total"]), _money(line["line_discount"])
            if line["quantity"] != items.get(sku):
                p.append(f"{sku}: quantity {line['quantity']}")
            if sku in prices and unit != _money(prices[sku]):
                p.append(f"{sku}: unit_price {unit} != catalog price {prices[sku]}")
            if total != unit * line["quantity"]:
                p.append(f"{sku}: line_total {total} != {line['quantity']} × {unit}")
            whole_percent = any((total * pct / 100).quantize(Decimal("0.01"), ROUND_HALF_UP) == disc
                                for pct in range(0, 91))
            if not whole_percent:
                p.append(f"{sku}: line_discount {disc} is not a whole percent of {total} (half-up)")
            subtotal += total
            discount += disc
        if set(items) != {ln["sku"] for ln in raw.get("lines", [])}:
            p.append("lines do not match the requested items")
        if _money(raw["subtotal"]) != subtotal or _money(raw["discount"]) != discount:
            p.append(f"subtotal/discount {raw['subtotal']}/{raw['discount']} != Σ {subtotal}/{discount}")
        if _money(raw["shipping"]) < 0 or _money(raw["total"]) != subtotal - discount + _money(raw["shipping"]):
            p.append(f"total {raw['total']} != subtotal − discount + shipping")
        return p

    async def quote(self, items: dict[str, int], *, payer: str | None = None, country: str | None = None) -> ToolReply:
        args = {"items": [{"sku": s, "quantity": q} for s, q in items.items()], "ships_to": country or self.country}
        tr = await self.call("create_quote", args, payer=payer or self.payer)
        if tr.ok:
            self.note_signed("quote", tr.payload)
        return tr

    async def phase_quotes(self) -> None:
        pool = self.candidates(min_available=12)
        if len(pool) < 3:
            self.skip_all(["QT-001", "QT-002", "QT-003", "QT-004", "QT-005", "QT-006", "QT-007", "QT-008", "QT-012",
                           "QT-013"], "fewer than three purchasable, well-stocked products")
            return
        self.pool = pool
        a, b = pool[0], pool[1]
        holder: dict[str, Any] = {}

        async def qt_001() -> str:
            country = next(c for c in ("AQ", "BV", "HM", "XK") if c not in self.manifest.get("ships_to", []))
            self.expect_code(await self.quote({a["sku"]: 1}, country=country), "ships_to_unsupported",
                             f"quote to {country}")
            return country

        async def qt_004_main() -> None:
            prices = {a["sku"]: (await self.fresh(a["sku"]))["price"], b["sku"]: (await self.fresh(b["sku"]))["price"]}
            items = {a["sku"]: 1, b["sku"]: 2}  # small orders: the kit buys for real
            tr = await self.quote(items)
            expect(tr.ok, f"create_quote failed: {tr.describe()}")
            holder.update(raw=tr.payload, items=items, prices=prices)
            second = await self.quote({a["sku"]: 1})
            expect(second.ok, f"second quote failed: {second.describe()}")
            holder["second"] = second.payload

        async def qt_004() -> str:
            await qt_004_main()
            problems = self.quote_problems(holder["raw"], holder["items"], holder["prices"], self.country)
            expect(not problems, "; ".join(problems))
            raise Partial("line totals, sums, total and whole-percent discounts are exact",
                          "which volume tier and shipping rate apply (the policy is not published)")

        await self.check("QT-001", qt_001)
        await self.check("QT-004", qt_004)
        raw = holder.get("raw")
        if raw is None:
            return
        self.q1 = holder

        async def qt_005() -> str:
            ttl = (parse_iso(raw["expires_at"]) - parse_iso(raw["created_at"])).total_seconds()
            expect(ttl == int(self.policies.get("quote_ttl_seconds", 900)), f"expires_at − created_at = {ttl} s")
            return ""

        async def qt_006() -> str:
            pay = self.manifest.get("payment") or {}
            want = {"provider": pay.get("provider"), "account_id": pay.get("account_id"), "psp_url": pay.get("psp_url")}
            got = {k: (raw.get("pay_to") or {}).get(k) for k in want}
            expect(got == want, f"pay_to {got} != {want}")
            return ""

        async def qt_007() -> str:
            self.verify(raw, "quote")
            return "verified with the manifest key (standalone mode)"

        async def qt_012() -> str:
            limit = int(self.policies.get("max_quantity_per_line", 1000))
            tr = await self.quote({a["sku"]: limit + 1})
            self.expect_code(tr, "quote_rejected", f"quantity {limit + 1}")
            reasons = [i.get("reason") for i in (tr.error.get("details") or {}).get("lines", [])]
            expect(reasons == ["quantity_limit"], f"reasons {reasons}")
            return ""

        def retired() -> list[dict[str, Any]]:
            return [p for p in self.listing if p["status"] == "discontinued"]

        def resolve(sku: str, need_stock: bool) -> str | None:
            cur, hops = (self.by_sku.get(sku) or {}).get("replaced_by"), 0
            now = self.clock.now()
            while cur and hops < 5:
                hops += 1
                p = self.by_sku.get(cur) or {}
                alive = p.get("status") == "active" or (p.get("status") == "deprecated" and (
                    not p.get("sunset_at") or parse_iso(p["sunset_at"]) > now))
                if alive and (p.get("available", 0) > 0 or not need_stock):
                    return cur
                cur = p.get("replaced_by")
            return None

        async def qt_002() -> str:
            short = next((p for p in self.candidates() if p["available"] + 1 <= int(
                self.policies.get("max_quantity_per_line", 1000))), None)
            expect(short is not None, "no product whose stock is below max_quantity_per_line")
            items: dict[str, int] = {UNKNOWN_SKU: 1, short["sku"]: short["available"] + 1}
            want = {UNKNOWN_SKU: "not_found", short["sku"]: "insufficient_stock"}
            tomb = next(iter(retired()), None)
            if tomb:
                items[tomb["sku"]] = 1
                want[tomb["sku"]] = "not_purchasable"
            tr = await self.quote(items)
            self.expect_code(tr, "quote_rejected", "quote with bad lines")
            details = tr.error.get("details") or {}
            problems = self.schemas.errors("QuoteRejection", details, 3)
            issues = {i["sku"]: i for i in details.get("lines", [])}
            got = {s: i.get("reason") for s, i in issues.items()}
            expect(got == want, f"issues {got} != {want}")
            fresh = await self.fresh(short["sku"])
            expect(issues[short["sku"]].get("available") == fresh["available"],
                   f"insufficient_stock issue available {issues[short['sku']].get('available')} != {fresh['available']}")
            expect(not problems, "; ".join(problems))
            if not tomb:
                raise Partial("not_found and insufficient_stock issues", "a not_purchasable issue (no tombstone)")
            return ""

        async def qt_003() -> str:
            tomb = next((p for p in retired() if p.get("replaced_by")), None)
            if tomb is None:
                raise Skip("no discontinued product with replaced_by")
            tr = await self.quote({tomb["sku"]: 1})
            self.expect_code(tr, "quote_rejected", f"quote of tombstone {tomb['sku']}")
            issue = ((tr.error.get("details") or {}).get("lines") or [{}])[0]
            accepted = {resolve(tomb["sku"], False), resolve(tomb["sku"], True)} - {None}
            expect(issue.get("replaced_by") in accepted, f"replaced_by {issue.get('replaced_by')!r}, expected {accepted}")
            return f"{tomb['sku']} → {issue.get('replaced_by')}"

        async def qt_013() -> str:
            dep = next((p for p in self.listing if p["status"] == "deprecated" and p["purchasable"]
                        and self.country in (p.get("ships_to") or [self.country])), None)
            if dep is None:
                raise Skip("no purchasable deprecated product")
            tr = await self.quote({dep["sku"]: 1})
            expect(tr.ok, f"quote of deprecated {dep['sku']}: {tr.describe()}")
            line = tr.payload["lines"][0]
            expect(line.get("status") == "deprecated" and line.get("sunset_at") and line.get("notice"),
                   f"line hints missing: {line}")
            expect(line.get("replaced_by") == dep.get("replaced_by"), f"replaced_by {line.get('replaced_by')!r}")
            return dep["sku"]

        async def qt_008() -> str:
            other = await self.acquire(f"{self.payer}-b")
            tr = await self.call("reserve", {"quote_id": raw["quote_id"]}, token=other)
            self.expect_code(tr, "quote_not_found", "another payer reserving the quote")
            return ""

        async def qt_014() -> str:
            second = await self.acquire_extra(self.payer)
            expect(second != self.tokens[self.payer], "the vendor issued the same token twice")
            for tool, args in (("reserve", {"quote_id": raw["quote_id"]}),
                               ("checkout", {"quote_id": raw["quote_id"], "payment_reference": "pi_" + "0" * 24,
                                             "idempotency_key": f"kit-{secrets.token_hex(8)}",
                                             "shipping": {**ADDRESS, "country": self.country}})):
                tr = await self.call(tool, args, token=second)
                self.expect_code(tr, "access_denied", f"{tool} of another token's quote (same payer)")
            return "reserve and checkout with a second token of the same payer are refused"

        for rid, fn in (("QT-005", qt_005), ("QT-006", qt_006), ("QT-007", qt_007), ("QT-012", qt_012),
                        ("QT-002", qt_002), ("QT-003", qt_003), ("QT-013", qt_013), ("QT-008", qt_008),
                        ("QT-014", qt_014)):
            await self.check(rid, fn)

        async def lc_011() -> str:
            now = self.clock.now()
            past = [p for p in self.listing if p["status"] == "deprecated" and p.get("sunset_at")
                    and parse_iso(p["sunset_at"]) <= now]
            if not past:
                raise Skip("no deprecated product past its sunset (needs a scheduled catalog change)")
            p = past[0]
            expect(not p["purchasable"], f"{p['sku']} past sunset is purchasable")
            tr = await self.quote({p["sku"]: 1})
            reasons = [i.get("reason") for i in (tr.error.get("details") or {}).get("lines", [])]
            expect(tr.code == "quote_rejected" and reasons == ["not_purchasable"], f"quote → {tr.describe()}")
            return p["sku"]

        await self.check("LC-011", lc_011)

    # ================================================================= reservations, checkout, orders

    async def phase_orders(self) -> None:
        q1 = getattr(self, "q1", None)
        if q1 is None:
            return
        raw = q1["raw"]
        qid = raw["quote_id"]
        sku_a = next(iter(q1["items"]))
        state: dict[str, Any] = {}

        async def res_003_004() -> None:
            before = {s: (await self.fresh(s))["available"] for s in q1["items"]}
            info_before = (await self.call("catalog_info", {})).payload["catalog"]
            tr = await self.call("reserve", {"quote_id": qid}, payer=self.payer)
            expect(tr.ok, f"reserve failed: {tr.describe()}")
            again = await self.call("reserve", {"quote_id": qid}, payer=self.payer)
            after = {s: (await self.fresh(s))["available"] for s in q1["items"]}
            info_after = (await self.call("catalog_info", {})).payload["catalog"]
            state.update(rsv=tr.payload, again=again, before=before, after=after, info=(info_before, info_after))

        async def res_003() -> str:
            await res_003_004()
            rsv = state["rsv"]
            expect(rsv.get("status") == "held" and str(rsv.get("reservation_id", "")).startswith("rsv_"), f"{rsv}")
            ttl = (parse_iso(rsv["expires_at"]) - self.clock.now()).total_seconds()
            want = int(self.policies.get("reservation_ttl_seconds", 600))
            expect(abs(ttl - want) <= 60, f"expires in {ttl:.0f} s, expected ≈ {want} s")
            drops = {s: state["before"][s] - state["after"][s] for s in q1["items"]}
            expect(drops == q1["items"], f"available dropped by {drops}, held {q1['items']}")
            return ""

        async def res_004() -> str:
            again = state["again"]
            expect(again.ok and again.payload["reservation_id"] == state["rsv"]["reservation_id"],
                   f"re-reserving → {again.describe()}")
            return "same reservation; available reduced once"

        async def lc_003() -> str:
            before, after = state["info"]
            expect((before["version"], before["digest"]) == (after["version"], after["digest"]),
                   "reserving stock changed catalog_version or digest")
            expect(state["before"] != state["after"], "available did not change")
            return ""

        await self.check("RES-003", res_003)
        if "rsv" not in state:
            return
        await self.check("RES-004", res_004)
        await self.check("LC-003", lc_003)
        rsv_id = state["rsv"]["reservation_id"]
        bogus = "pi_" + "0" * 24

        def params(payment: str, *, key: str | None = None, country: str | None = None,
                   callback: str | None = None, reservation: str | None = rsv_id, quote_id: str = qid) -> dict[str, Any]:
            out = {"quote_id": quote_id, "payment_reference": payment,
                   "shipping": {**ADDRESS, "country": country or self.country},
                   "idempotency_key": key or f"kit-{secrets.token_hex(8)}"}
            if reservation:
                out["reservation_id"] = reservation
            if callback:
                out["callback_url"] = callback
            return out

        async def checkout(args: dict[str, Any], payer: str | None = None) -> ToolReply:
            tr = await self.call("checkout", args, payer=payer or self.payer)
            if tr.ok and isinstance(tr.payload.get("receipt"), dict):
                self.note_signed("receipt", tr.payload["receipt"])
            return tr

        async def chk_003() -> str:
            other = next((c for c in self.manifest.get("ships_to", []) if c != self.country), None)
            if other is None:
                raise Skip("the vendor ships to one country only")
            self.expect_code(await checkout(params(bogus, country=other)), "ships_to_unsupported",
                             f"quote to {self.country}, ship to {other}")
            return ""

        async def callback_params_refused() -> list[str]:
            problems = []
            for url in ("http://user:pw@example.com/", "ftp://example.com/"):
                tr = await checkout(params(bogus, callback=url))
                if not (tr.code in ("invalid_request", "payment_invalid") or (
                        tr.rpc_error is not None and tr.rpc_error.get("code") == -32602)):
                    problems.append(f"{url} → {tr.describe()}")
            return problems

        await self.check("CHK-003", chk_003)
        callback_param_problems = await callback_params_refused()

        total = _money(raw["total"])
        q2 = q1["second"]

        async def bad_payment(label: str, field: str | None, **pay_kw: Any) -> str | None:
            try:
                intent = await self.pay(pay_kw.pop("amount", total), payer=pay_kw.pop("payer", self.payer),
                                        purpose=pay_kw.pop("purpose", "order"), quote_id=pay_kw.pop("quote_id", qid),
                                        **pay_kw)
            except Exception as exc:
                return f"{label}: could not create the test payment ({str(exc)[:80]})"
            tr = await checkout(params(intent.id))
            mismatched = (tr.error.get("details") or {}).get("mismatched", [])
            if tr.code != "payment_invalid" or (field and field not in mismatched):
                return f"{label}: {tr.describe()} mismatched={mismatched}"
            return None

        wrong: dict[str, Any] = {}

        async def chk_007() -> str:
            before = (await self.fresh(sku_a))["available"]
            intent = await self.pay(total + Decimal("0.01"), payer=self.payer, purpose="order", quote_id=qid)
            tr = await checkout(params(intent.id))
            wrong.update(intent=intent, tr=tr)
            mismatched = (tr.error.get("details") or {}).get("mismatched", [])
            expect(tr.code == "payment_invalid" and "amount" in mismatched,
                   f"wrong amount: {tr.describe()} mismatched={mismatched}")
            again = await self.call("reserve", {"quote_id": qid}, payer=self.payer)
            expect(again.ok and again.payload["reservation_id"] == rsv_id and again.payload["status"] == "held",
                   f"reservation no longer held after a rejected checkout: {again.describe()}")
            expect((await self.fresh(sku_a))["available"] == before, "available changed after a rejected checkout")
            return "rejected without side effects"

        async def pay_002() -> str:
            other_currency = next(c for c in ("USD", "EUR", "GBP") if c != self.currency)
            cases = [("currency", dict(currency=other_currency)), ("purpose", dict(purpose="access")),
                     ("vendor_id", dict(vendor_id="someone-else")), ("quote_id", dict(quote_id=q2["quote_id"]))]
            problems = [p for p in [await bad_payment(f, f, **kw) for f, kw in cases] if p]
            note = ""
            if self.foreign_account:
                p = await bad_payment("foreign account", None, destination=self.foreign_account)
                if p:
                    problems.append(p)
            else:
                note = "the wrong-destination case (pass foreign_account)"
            expect(not problems, "; ".join(problems))
            if note:
                raise Partial("currency, purpose, vendor_id and quote_id cases (amount: CHK-007)", note)
            return "every single-field mismatch, incl. a foreign account (amount: CHK-007)"

        async def chk_010() -> str:
            problem = await bad_payment("other payer", "payer_id", payer=f"{self.payer}-other")
            expect(problem is None, problem or "")
            return ""

        async def chk_011() -> str:
            accepted = (self.manifest.get("payment") or {}).get("methods") or []
            other = next((x for x in ("upi", "card", "bank_transfer") if x not in accepted), None)
            if other is None:
                raise Skip("the vendor accepts every method")
            problem = await bad_payment(f"method {other}", "method", method=other)
            expect(problem is None, problem or "")
            return other

        async def chk_004_a() -> str:
            tr = await checkout(params(self.access_payment))
            self.expect_code(tr, "payment_reused", "checkout with the access payment")
            return ""

        async def chk_015() -> str:
            tr = wrong.get("tr")
            expect(tr is not None, "the wrong-amount checkout did not run")
            expect((tr.error.get("details") or {}).get("refunded") is True,
                   f"a payment_invalid payment for the caller's own quote was not refunded: {tr.describe()}")
            status = await self.psp_status(wrong["intent"], self.payer)
            expect(status in (None, "refunded"), f"the PSP shows the payment {status}")
            return "refunded" + ("" if status else " (vendor's word; the wallet cannot read the PSP)")

        for rid, fn in (("CHK-007", chk_007), ("CHK-015", chk_015), ("PAY-002", pay_002), ("CHK-010", chk_010),
                        ("CHK-011", chk_011)):
            await self.check(rid, fn)
        access_reuse = await self._capture(chk_004_a)

        # ---- the successful order
        order_state: dict[str, Any] = {}

        async def chk_005() -> str:
            stock_before = (await self.fresh(sku_a))["stock"]
            intent = await self.pay(total, payer=self.payer, purpose="order", quote_id=qid)
            key = f"kit-order-{secrets.token_hex(6)}"
            args = params(intent.id, key=key, callback="http://169.254.169.254/latest/meta-data")
            tr = await checkout(args)
            expect(tr.ok, f"checkout failed: {tr.describe()}")
            order = tr.payload
            order_state.update(order=order, args=args, intent=intent, stock_before=stock_before)
            expect(order.get("status") == "confirmed", f"status {order.get('status')!r}")
            receipt = order.get("receipt")
            expect(isinstance(receipt, dict), "no receipt on a confirmed order")
            self.verify(receipt, "receipt")
            expect(receipt.get("object") == "receipt", f"receipt object {receipt.get('object')!r}")
            same = [k for k in ("subtotal", "discount", "shipping", "total", "currency")
                    if receipt.get(k) != raw.get(k)]
            expect(not same, f"receipt differs from the quote in {same}")
            expect(receipt.get("lines") == raw.get("lines"), "receipt lines differ from the quote")
            expect(receipt.get("payment_reference") == intent.id, "receipt payment_reference")
            expect(receipt.get("payer_id") == self.payer, f"receipt payer_id {receipt.get('payer_id')!r}")
            expect({k: (receipt.get("shipping_address") or {}).get(k) for k in args["shipping"]} == args["shipping"],
                   "receipt shipping_address differs from the request")
            return ""

        await self.check("CHK-005", chk_005)
        order = order_state.get("order")
        if order is None:
            self.skip_all(["CHK-001", "CHK-002", "CHK-004", "CHK-014", "TOOL-016", "TOOL-018", "TOOL-019", "CHK-018",
                           "CHK-012", "CHK-009", "CHK-016"], "no order could be placed")
            return
        self.order = order

        async def chk_001() -> str:
            replay = await checkout(order_state["args"])
            expect(replay.ok, f"replay failed: {replay.describe()}")
            same = [k for k in ("order_id", "order_token", "receipt") if replay.payload.get(k) != order.get(k)]
            expect(not same, f"replay differs in {same}")
            stock_after = (await self.fresh(sku_a))["stock"]
            expect(order_state["stock_before"] - stock_after == q1["items"][sku_a],
                   f"stock moved by {order_state['stock_before'] - stock_after}, ordered {q1['items'][sku_a]}")
            return ""

        async def chk_002() -> str:
            args = {**order_state["args"], "shipping": {**order_state["args"]["shipping"], "line1": "Other street 2"}}
            self.expect_code(await checkout(args), "idempotency_conflict", "same key, other address")
            return ""

        async def chk_004() -> str:
            expect(access_reuse is None, access_reuse or "")
            fresh_quote = await self.quote({sku_a: 1})
            expect(fresh_quote.ok, f"quote failed: {fresh_quote.describe()}")
            tr = await checkout(params(order_state["intent"].id, reservation=None,
                                       quote_id=fresh_quote.payload["quote_id"]))
            self.expect_code(tr, "payment_reused", "second order with an already-used order payment")
            return ""

        async def tool_019() -> str:
            token = order.get("order_token")
            expect(isinstance(token, str) and token_payload_length(token) >= 43
                   and re.fullmatch(r"[A-Za-z0-9_-]+", token), "order_token missing or shorter than 43 url-safe chars")
            return ""

        async def chk_014() -> str:
            expect(order.get("status_sequence") == 1 and len(order.get("status_history") or []) == 1,
                   f"status_sequence {order.get('status_sequence')} with {len(order.get('status_history') or [])} "
                   "history entries")
            raise Partial("status_sequence 1 with one history entry at checkout",
                          "later merchant status changes (need the admin API)")

        async def tool_016() -> str:
            wrong = await self.call("order_status", {"order_id": order["order_id"], "order_token": "x" * 43})
            unknown = await self.call("order_status", {"order_id": "ord_" + "0" * 24, "order_token": order["order_token"]})
            for label, tr in (("wrong token", wrong), ("unknown order", unknown)):
                self.expect_code(tr, "not_found", label)
            strip = lambda tr: re.sub(r"ord_[0-9a-f]+", "ord_", json.dumps(tr.error, sort_keys=True))  # noqa: E731
            expect(strip(wrong) == strip(unknown), "wrong-token and unknown-order errors are distinguishable")
            return ""

        async def tool_018() -> str:
            tr = await self.call("order_status", {"order_id": order["order_id"], "order_token": order["order_token"]})
            expect(tr.ok and tr.payload["order_id"] == order["order_id"], f"without Authorization → {tr.describe()}")
            return ""

        async def chk_018() -> str:
            callback = order.get("callback") or {}
            if self.allow_private_callbacks and callback.get("status") != "refused":
                raise Skip("the vendor runs in dev-allow mode and accepted the private callback URL")
            expect(order.get("status") == "confirmed", "the paid checkout with a refused callback_url failed")
            expect(callback.get("status") == "refused" and callback.get("reason"),
                   f"order.callback {callback!r} should be {{status: refused, reason}}")
            return "paid checkout succeeded; callback dropped"

        async def chk_012() -> str:
            problems = list(callback_param_problems)
            callback = order.get("callback") or {}
            if callback.get("status") != "refused":
                if self.allow_private_callbacks:
                    expect(not problems, "; ".join(problems))
                    raise Partial("credentials and non-http schemes refused",
                                  "the address policy (the vendor runs in dev-allow mode)")
                problems.append(f"http://169.254.169.254/… was not refused: order.callback {callback!r}")
            expect(not problems, "; ".join(problems))
            return "metadata address dropped from a paid order; credentials and ftp refused"

        async def chk_009() -> str:
            second = await self.pay(total, payer=self.payer, purpose="order", quote_id=qid)
            tr = await checkout(params(second.id, reservation=None))
            expect(tr.code == "conflict", f"second payment for an ordered quote: {tr.describe()}")
            expect((tr.error.get("details") or {}).get("refunded") is True, f"not refunded: {tr.describe()}")
            status = await self.psp_status(second, self.payer)
            expect(status in (None, "refunded"), f"the PSP shows the payment {status}")
            return "conflict, refunded"

        async def chk_016() -> str:
            sku = self.pool[1]["sku"]
            qt = await self.quote({sku: 1})
            expect(qt.ok, f"quote failed: {qt.describe()}")
            qid2 = qt.payload["quote_id"]
            rsv = await self.call("reserve", {"quote_id": qid2}, payer=self.payer)
            expect(rsv.ok, f"reserve failed: {rsv.describe()}")
            intent = await self.pay(qt.payload["total"], payer=self.payer, purpose="order", quote_id=qid2)
            calls = [checkout(params(intent.id, quote_id=qid2,
                                     reservation=rsv.payload["reservation_id"] if i % 2 else None)) for i in range(4)]
            outcomes = await asyncio.gather(*calls)
            orders = [o for o in outcomes if o.ok]
            others = [o.code for o in outcomes if not o.ok]
            refunded = [o for o in outcomes if (o.error.get("details") or {}).get("refunded")]
            expect(len(orders) == 1, f"{len(orders)} orders from one payment: {[o.describe() for o in outcomes]}")
            expect(not refunded, "a payment that fulfilled an order was also refunded")
            expect(all(c == "payment_reused" for c in others), f"other calls answered {others}")
            status = await self.psp_status(intent, self.payer)
            expect(status in (None, "succeeded"), f"the PSP shows the payment {status}")
            return "one order; the other three concurrent calls → payment_reused"

        async def chk_006() -> str:
            if not self.pending_orders:
                raise Skip("leaves a pending bank-transfer order behind; enable with pending_orders=True")
            if "bank_transfer" not in ((self.manifest.get("payment") or {}).get("methods") or []):
                raise Skip("the vendor does not accept bank_transfer")
            sku = self.pool[2]["sku"]
            qt = await self.quote({sku: 1})
            expect(qt.ok, f"quote failed: {qt.describe()}")
            intent = await self.pay(qt.payload["total"], payer=self.payer, purpose="order",
                                    quote_id=qt.payload["quote_id"], method="bank_transfer")
            tr = await checkout(params(intent.id, reservation=None, quote_id=qt.payload["quote_id"]))
            expect(tr.ok and tr.payload["status"] == "pending_payment" and tr.payload.get("receipt") is None,
                   f"bank transfer checkout → {tr.describe()} {(tr.payload or {}).get('status')}")
            return ""

        for rid, fn in (("CHK-001", chk_001), ("CHK-002", chk_002), ("CHK-004", chk_004), ("TOOL-019", tool_019),
                        ("CHK-014", chk_014), ("TOOL-016", tool_016), ("TOOL-018", tool_018), ("CHK-018", chk_018),
                        ("CHK-012", chk_012), ("CHK-009", chk_009), ("CHK-016", chk_016), ("CHK-006", chk_006)):
            await self.check(rid, fn)

    async def _capture(self, fn: Callable[[], Awaitable[Any]]) -> str | None:
        try:
            await fn()
            return None
        except Fail as exc:
            return str(exc)

    async def phase_reservations(self) -> None:
        pool = getattr(self, "pool", None)
        if not pool:
            return

        async def res_006() -> str:
            payer = f"{self.payer}-cap"
            token = await self.acquire(payer)
            skus = [p["sku"] for p in self.candidates(min_available=2)][:12]
            for i, sku in enumerate(skus, start=1):
                qt = await self.call("create_quote", {"items": [{"sku": sku, "quantity": 1}],
                                                      "ships_to": self.country}, token=token)
                expect(qt.ok, f"quote {i} failed: {qt.describe()}")
                tr = await self.call("reserve", {"quote_id": qt.payload["quote_id"]}, token=token)
                if tr.code == "rate_limited":
                    expect(i > 1, "the first reservation was rate limited")
                    return f"cap of {i - 1} held reservations" + ("" if i == 6 else " (configured; default 5)")
                expect(tr.ok, f"reservation {i}: {tr.describe()}")
            raise Fail(f"{len(skus)} held reservations by one payer and no rate_limited")

        async def res_001() -> str:
            used = {p["sku"] for p in pool[:3]}
            scarce = next((p for p in sorted(self.candidates(exclude=used), key=lambda p: (p["available"], p["sku"]))
                           if 2 <= p["available"] <= 10), None)
            if scarce is None:
                raise Skip("needs a product with 2–10 units available (larger holds hit the per-token caps)")
            plenty = pool[0]
            token_a = await self.acquire(f"{self.payer}-res-a")
            token_b = await self.acquire(f"{self.payer}-res-b")
            available = (await self.fresh(scarce["sku"]))["available"]
            two = await self.call("create_quote", {"items": [{"sku": plenty["sku"], "quantity": 1},
                                                             {"sku": scarce["sku"], "quantity": available}],
                                                   "ships_to": self.country}, token=token_a)
            expect(two.ok, f"two-line quote failed: {two.describe()}")
            hog = await self.call("create_quote", {"items": [{"sku": scarce["sku"], "quantity": 1}],
                                                   "ships_to": self.country}, token=token_b)
            expect(hog.ok and (await self.call("reserve", {"quote_id": hog.payload["quote_id"]}, token=token_b)).ok,
                   "another payer could not hold one unit")
            before = (await self.fresh(plenty["sku"]))["available"]
            tr = await self.call("reserve", {"quote_id": two.payload["quote_id"]}, token=token_a)
            self.expect_code(tr, "insufficient_stock", "two-line reservation whose second line is one unit short")
            expect((await self.fresh(plenty["sku"]))["available"] == before, "the other line was partly held")
            return f"{scarce['sku']}: one unit held by another payer made the whole reservation fail"

        async def res_007() -> str:
            limit = int(self.policies.get("max_quantity_per_line", 1000))
            used = {p["sku"] for p in pool[:3]}
            big = next((p for p in self.candidates(min_available=20, exclude=used) if p["available"] <= limit), None)
            if big is None:
                raise Skip("needs a product with between 20 units and max_quantity_per_line available")
            available = (await self.fresh(big["sku"]))["available"]
            big = {**big, "available": available}
            token = await self.acquire(f"{self.payer}-hog")
            qt = await self.call("create_quote", {"items": [{"sku": big["sku"], "quantity": available}],
                                                  "ships_to": self.country}, token=token)
            expect(qt.ok, f"quote for the whole stock failed: {qt.describe()}")
            tr = await self.call("reserve", {"quote_id": qt.payload["quote_id"]}, token=token)
            expect(tr.code == "rate_limited",
                   f"one token held the whole stock of {big['sku']} ({big['available']} units): {tr.describe()} "
                   "(SHOULD be rate_limited)")
            return f"{big['sku']}: a whole-stock hold by one token is refused"

        async def res_002() -> str:
            raise Skip("needs a product with a handful of units and many payers (merchant cooperation)")

        for rid, fn in (("RES-006", res_006), ("RES-001", res_001), ("RES-007", res_007), ("RES-002", res_002)):
            await self.check(rid, fn)

    # ================================================================= aggregate checks

    async def phase_aggregate(self) -> None:
        if not self.manifest:
            return

        async def conv_001() -> str:
            expect(self.signed, "no signed objects received")
            floats = [label for label, obj in self.signed if _has_float(obj)]
            expect(not floats, f"floats in {floats}")
            return f"{len(self.signed)} signed objects"

        async def conv_002() -> str:
            bad: list[str] = []

            def visit(key: str, value: Any) -> None:
                if key not in MONEY_KEYS or value is None or isinstance(value, (dict, list)):
                    return
                if key == "total" and isinstance(value, int) and not isinstance(value, bool):
                    return  # a result count (SearchResult.total), not an amount
                if not (isinstance(value, str) and MONEY_RE.fullmatch(value)):
                    bad.append(f"{key}={value!r}")

            for _, obj in self.observed:
                _walk(obj, visit)
            expect(not bad, f"malformed amounts: {sorted(set(bad))[:5]}")
            return f"{len(self.observed)} responses walked"

        async def conv_003() -> str:
            seen: set[str] = set()

            def visit(key: str, value: Any) -> None:
                if key == "currency" and isinstance(value, str):
                    seen.add(value)

            for label, obj in self.observed:
                if label in ("manifest", "catalog_info", "payment_challenge", "list_products", "get_product",
                             "search_products", "create_quote", "checkout", "order_status"):
                    _walk(obj, visit)
            expect(seen <= {self.currency}, f"currencies {sorted(seen)} besides {self.currency}")
            return ""

        async def conv_004() -> str:
            bad: list[str] = []

            def visit(key: str, value: Any) -> None:
                if (key.endswith("_at") or key == "at") and isinstance(value, str) and not TS_RE.fullmatch(value):
                    bad.append(f"{key}={value!r}")

            for _, obj in self.observed:
                _walk(obj, visit)
            expect(not bad, f"timestamps not UTC Z: {sorted(set(bad))[:5]}")
            return ""

        async def conv_005() -> str:
            quotes = [o for label, o in self.signed if label == "quote"]
            expect(len(quotes) >= 2, "fewer than two quotes received")
            ids = [q["quote_id"] for q in quotes]
            expect(all(re.fullmatch(r"qt_[0-9a-f]{24}", i) for i in ids) and len(set(ids)) == len(ids),
                   f"quote ids {ids[:3]}")
            order = getattr(self, "order", None)
            expect(order is not None, "no order placed")
            expect(re.fullmatch(r"ord_[0-9a-f]{24}", order["order_id"]), f"order id {order['order_id']!r}")
            expect(re.fullmatch(r"rcpt_[0-9a-f]{24}", order["receipt"]["receipt_id"]), "receipt id")
            rsv = [o for label, o in self.observed if label == "reserve"]
            expect(all(re.fullmatch(r"rsv_[0-9a-f]{24}", r["reservation_id"]) for r in rsv), "reservation ids")
            expect(TOKEN_RE.fullmatch(self.tokens.get(self.payer, "")), "access token format")
            expect(token_payload_length(order["order_token"]) >= 43, "order_token too short")
            return ""

        async def sig_006() -> str:
            tags = {"quote": "quote", "receipt": "receipt", "challenge_response": "challenge_response"}
            wrong = [label for label, obj in self.signed if obj.get("object") != tags.get(label, obj.get("object"))]
            kinds = sorted({label for label, _ in self.signed})
            expect(self.signed and not wrong, f"wrong object tags on {wrong}")
            raise Partial(f"tags on {kinds}", "order_callback (needs the admin API)")

        async def sig_007() -> str:
            wrong = [label for label, obj in self.signed
                     if not str((obj.get("signature") or {}).get("kid", "")).startswith(f"{self.vendor_id}#")]
            expect(self.signed and not wrong, f"kid not owned by {self.vendor_id} on {wrong}")
            return "vendor part (buyer part not checked)"

        async def sig_008() -> str:
            values = [(label, (obj.get("signature") or {}).get("value")) for label, obj in self.signed]
            values.append(("public_key.x", (self.manifest.get("public_key") or {}).get("x")))
            bad = [label for label, v in values if not _canonical_b64(v)]
            expect(not bad, f"non-canonical base64url in {bad}")
            return "vendor part (buyer part not checked)"

        async def mcp_014() -> str:
            expect(not self.issues["MCP-014"], "; ".join(self.issues["MCP-014"][:5]))
            return f"{len(self.observed)} results validated against {self.schemas.source}"

        async def mcp_015() -> str:
            expect(not self.issues["MCP-015"], "; ".join(self.issues["MCP-015"][:5]))
            return ""

        async def mcp_016() -> str:
            expect(not self.issues["MCP-016"], "; ".join(self.issues["MCP-016"][:5]))
            return "no tracebacks or file paths in error texts"

        checks = [("CONV-002", conv_002), ("CONV-004", conv_004), ("SIG-008", sig_008), ("MCP-016", mcp_016)]
        if self.wallet is not None and self.tokens:
            checks += [("CONV-001", conv_001), ("CONV-003", conv_003), ("CONV-005", conv_005), ("SIG-006", sig_006),
                       ("SIG-007", sig_007), ("MCP-014", mcp_014), ("MCP-015", mcp_015)]
        for rid, fn in checks:
            await self.check(rid, fn)


def tool_label(tr: ToolReply) -> str:
    return tr.tool


async def _raise(exc: Exception) -> str:
    raise exc


async def run_conformance(mcp_url: str, http: httpx.AsyncClient, *, wallet: Any = None,
                          payer_id: str = "conformance-kit", clock: Clock | None = None,
                          foreign_account: str | None = None, allow_private_callbacks: bool = False,
                          max_get_product: int | None = None, allow_dev_keys: bool = False,
                          pending_orders: bool = False) -> ConformanceReport:
    """Check the vendor behind ``mcp_url`` against every requirement of spec §14.

    ``wallet`` (a ``PaymentWallet`` for the vendor's PSP) enables the active checks; ``payer_id`` is the
    payer the kit pays as (variants with suffixes are used for second-payer checks); ``clock`` is the
    kit's notion of now (expiry and ``signed_at`` checks); ``foreign_account`` is another existing PSP
    account for the wrong-destination payment cases; ``allow_private_callbacks`` tolerates a vendor in
    dev-allow mode accepting loopback/private callback URLs; ``max_get_product`` caps TOOL-012;
    ``allow_dev_keys`` tolerates a development key (SIG-011); ``pending_orders`` lets CHK-006 leave a
    pending bank-transfer order behind. See the module docstring for an active run's side effects.
    """
    kit = Kit(mcp_url, http, wallet=wallet, payer_id=payer_id, clock=clock, foreign_account=foreign_account,
              allow_private_callbacks=allow_private_callbacks, max_get_product=max_get_product,
              allow_dev_keys=allow_dev_keys, pending_orders=pending_orders)
    return await kit.run()


def main(argv: list[str] | None = None) -> int:
    """``ashre conformance <mcp_url>``: print the report; exit 0 when nothing failed, 1 otherwise.

    ``--pay`` pays through the vendor's declared PSP (``payment.psp_url``) with the reference
    simulator's wallet, enabling the active checks. Never point ``--pay`` at real money.
    """
    parser = argparse.ArgumentParser(prog="ashre conformance", description="Check a vendor agent against ASHRE v0.2")
    parser.add_argument("mcp_url")
    parser.add_argument("--pay", action="store_true",
                        help="run active checks through the vendor's PSP (simulator/sandbox only): pays access fees "
                             "and order payments, places two small orders and short-lived reservations, and makes "
                             "invalid payments the vendor should refund; all listed in the report")
    parser.add_argument("--psp-url", help="PSP base URL (default: the manifest's payment.psp_url)")
    parser.add_argument("--payer-id", default="conformance-kit")
    parser.add_argument("--foreign-account", help="another existing PSP account for wrong-destination cases")
    parser.add_argument("--allow-private-callbacks", action="store_true",
                        help="the vendor runs in dev-allow mode (loopback callback URLs accepted)")
    parser.add_argument("--max-get-product", type=int)
    parser.add_argument("--allow-dev-keys", action="store_true", help="tolerate the derivable development key")
    parser.add_argument("--pending-orders", action="store_true",
                        help="let CHK-006 leave a pending bank-transfer order behind")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    async def go() -> ConformanceReport:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as http:
            wallet = None
            if args.pay:
                from ..payments.psp import PspWallet

                psp = args.psp_url
                if not psp:
                    origin = "{0.scheme}://{0.netloc}".format(urlparse(args.mcp_url))
                    manifest = (await http.get(f"{origin}/.well-known/ashre.json")).json()
                    psp = (manifest.get("payment") or {}).get("psp_url")
                if not psp:
                    raise SystemExit("--pay needs a PSP URL (manifest payment.psp_url or --psp-url)")
                wallet = PspWallet(psp, http)
            return await run_conformance(args.mcp_url, http, wallet=wallet, payer_id=args.payer_id,
                                         foreign_account=args.foreign_account,
                                         allow_private_callbacks=args.allow_private_callbacks,
                                         max_get_product=args.max_get_product, allow_dev_keys=args.allow_dev_keys,
                                         pending_orders=args.pending_orders)

    report = asyncio.run(go())
    print(json.dumps(report.to_dict(), indent=2) if args.json else report.to_markdown())
    return 0 if report.ok else 1
