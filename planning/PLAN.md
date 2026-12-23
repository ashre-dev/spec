# ASHRE Platform v0.2 — Master Plan

Status: **active** · Branch: `feat/ashre-platform-v0.2` · Owner: Orchestrator · Last revised: 2026-12-22

This is the single source of truth for building ASHRE v0.2 as a working product. Every agent
(design, developer, review) reads this file before starting and works only inside the scope and
files it assigns. Changes to the contracts in §4 go through the Orchestrator (see §11.5).

---

## 1. Goal

Turn the ASHRE v0.1 prototype into a complete, verifiable product that shows:

1. **A medium-size company managing its catalog**: Kestrel Outdoor Co., ~120 SKUs with variants,
   stock, pricing and a merchant back-office.
2. **An agent finding that catalog, paying and securing the purchase**: registry discovery,
   cryptographic vendor verification, HTTP 402 paid access, signed price-locked quotes, inventory
   reservation, verified payment, signed receipts.
3. **A GUI**: a web console where a person shops, approves and tracks orders. Behind it, every
   step is **agent-to-agent communication over the ASHRE standard** (buyer agent ↔ registry ↔
   vendor agents over MCP JSON-RPC), shown live in a wire inspector.
4. **Scale and change**: a second vendor, Voltline Components, with ~600 SKUs, and a lifecycle
   model for **deprecated, discontinued and updated products** that keeps catalogs, mirrors,
   saved orders and reorders working.

Built **milestone by milestone, test-first, verified and validated**, by parallel design,
developer and review agents.

### 1.1 Non-goals (v0.2)

- Real money. Payments run against a local payment-processor simulator (`ashre-pay-sim`). A
  Stripe rail is implemented and unit-tested against a mocked transport, and is used only when
  `STRIPE_SECRET_KEY` is set.
- Production hosting, multi-tenant auth, OAuth. Admin APIs use a static admin key.
- Currency conversion. Both v0.2 vendors price in EUR.
- Replacing the v0.1 prototype. `src/` and `sdk/` stay untouched and their 85 tests stay green.
- Changing the public site (`docs/`), which auto-deploys to ashre.dev on merge to `main`.

### 1.2 Personas

| Persona | Wants | Surface |
|---|---|---|
| Shopper | "Find me X under €Y shipped to Z", see options, approve, track, reorder | Console › Shop, Orders |
| Merchant ops (Kestrel, Voltline) | Manage catalog and stock, deprecate and replace products, see orders, ship | Console › Merchants (vendor admin API) |
| ASHRE operator | See who is registered and verified, health, catalog freshness | Console › Registry |
| Third-party agent developer | Integrate any agent with ASHRE vendors | MCP tools + spec + conformance kit |

---

## 2. Architecture

```mermaid
flowchart LR
  subgraph Human
    U[Shopper in browser]
    M[Merchant ops in browser]
  end
  subgraph Console["Console :8000 (GUI + buyer agent host)"]
    GUI[Static SPA]
    BA[Buyer agent]
    OB[(Buyer order book + catalog mirrors)]
  end
  R[Registry :8100]
  P[ashre-pay-sim PSP :8101]
  K[Vendor agent: Kestrel Outdoor :8201]
  V[Vendor agent: Voltline Components :8202]

  U --> GUI --> BA
  M --> GUI
  BA -- "discover / keys" --> R
  BA -- "MCP JSON-RPC (402, quotes, checkout)" --> K
  BA -- "MCP JSON-RPC" --> V
  BA -- "create + confirm payment" --> P
  K -- "verify payment (scoped to own account)" --> P
  V -- "verify payment" --> P
  R -- "well-known + key challenge, health" --> K
  R -- "well-known + key challenge, health" --> V
  K -- "signed order callbacks" --> BA
  GUI -- "admin API (server-side key)" --> K
  GUI -- "admin API" --> V
  BA --- OB
```

**Key decisions (carry over from v0.1):** ASHRE (the registry) is never in the payment path; it is
a discovery and trust layer. Agent-agnostic: any HTTP-capable agent can speak the protocol.

### 2.1 Purchase sequence (the agent-to-agent conversation)

```mermaid
sequenceDiagram
  participant H as Shopper
  participant B as Buyer agent
  participant R as Registry
  participant V as Vendor agent
  participant P as PSP (pay-sim)
  H->>B: "waterproof jacket under €200, ship to FI" + query budget €0.50
  B->>R: GET /v2/vendors?q=&ships_to=FI&verified=true
  R-->>B: verified vendors + public keys
  par each vendor
    B->>V: initialize, tools/call catalog_info (free)
    B->>V: tools/call search_products
    V-->>B: HTTP 402 + PaymentChallenge (€0.05)
    B->>P: create + confirm payment intent (purpose=access)
    B->>V: tools/call redeem_access(payment_reference)
    V->>P: GET payment intent (scoped to vendor account)
    V-->>B: access_token (Bearer)
    B->>V: tools/call search_products (Bearer)
  end
  B->>V: create_quote(items, ships_to)
  V-->>B: Quote (Ed25519-signed, price-locked, expires_at)
  B->>B: verify quote signature with registry key
  B->>H: approval_required: offers side by side
  H->>B: approve offer
  B->>V: reserve(quote_id) → stock held
  B->>P: create + confirm payment intent (purpose=order, quote_id)
  B->>V: checkout(quote_id, reservation_id, payment_reference, idempotency_key)
  V->>P: verify amount, currency, destination, quote_id, not reused
  V-->>B: Order + Receipt (Ed25519-signed)
  B->>B: verify receipt with registry key, store in order book
  V-->>B: later: signed callback order.status_changed (shipped)
```

### 2.2 Services and ports (dev stack)

| Service | Module | Port | Persistence |
|---|---|---|---|
| Console (GUI + buyer agent) | `ashre.console` | 8000 | `var/console.db` |
| Registry v2 | `ashre.registry` | 8100 | `var/registry.db` |
| PSP simulator | `ashre.psp` | 8101 | `var/psp.db` |
| Vendor: Kestrel Outdoor Co. | `ashre.vendor` (`VENDOR=kestrel-outdoor`) | 8201 | `var/kestrel-outdoor.db` |
| Vendor: Voltline Components | `ashre.vendor` (`VENDOR=voltline-components`) | 8202 | `var/voltline-components.db` |

Every service is a FastAPI app built by a factory function that takes its dependencies
(config, clock, outbound `httpx.AsyncClient`, db path). No service reads global state at import
time. This is what lets the whole stack run in-process in tests (§9.3) and as separate processes
in the dev stack.

### 2.3 Trust model

- **Vendor identity**: each vendor holds an Ed25519 key. Its public key (JWK) is in its manifest.
- **Verification**: the registry marks a vendor `verified` only after (a) fetching
  `{origin}/.well-known/ashre.json` from the vendor's own MCP origin and matching `vendor_id`,
  `mcp_endpoint` and public key, and (b) the vendor signing a fresh registry nonce with that key.
  This proves endpoint control and key possession.
- **Buyer trust anchor**: the buyer agent trusts a vendor key only if the registry serves it for a
  `verified` vendor. Quotes and receipts that fail verification are never shown as verified and
  block purchase.
- **Payments**: the vendor never trusts the buyer's claim of payment. It retrieves the payment
  intent from the PSP with its own account scope and checks status, amount, currency,
  destination, purpose, quote binding and single use.
- **Human in the loop**: no purchase payment is made without an explicit approval. Access fees are
  covered by a per-session query budget the human sets when starting the session.

---

## 3. What already exists (baseline)

- v0.1 prototype: `src/vendor_server`, `src/registry`, `src/agent`, `sdk/` (in-memory dicts,
  REST endpoints `/catalog` `/pay` `/reserve` `/buy`, Claude tool-use agent). **85 tests pass.**
- `vendor-manifest.json` schema v0.1.0, `examples/*.json`.
- Public site in `docs/` (auto-deploys on push to `main`).
- Environment: Python 3.13 via `uv`, no `ANTHROPIC_API_KEY`, no Docker daemon. **Everything must
  run and test offline and deterministically.** Claude is an optional enhancement.

---

## 4. Protocol v0.2 contract (summary)

The code in `ashre/protocol/` is the binding contract; the design agent turns it into the
normative spec in `spec/ashre-v0.2.md`. Names below are exact.

### 4.1 Conventions

- **Canonical JSON**: `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
  encoded UTF-8. Used for signing and digests.
- **Money**: decimal strings with exactly two places (`"18.00"`) plus ISO 4217 currency. The PSP
  uses integer minor units (`amount_minor`), as Stripe does. Conversions live in
  `ashre.protocol.money`.
- **Time**: ISO 8601 UTC with `Z`. All services take an injectable `Clock`.
- **IDs**: `<prefix>_<24 hex>`: `qt_` quote, `rsv_` reservation, `ord_` order, `rcpt_` receipt,
  `pi_` payment intent, `ses_` buyer session, `evt_`. Access tokens: `at_<urlsafe 32 bytes>`.
- **SKU**: `^[A-Z0-9][A-Z0-9-]{2,47}$`, unique per vendor, **never reused**.

### 4.2 Signatures

Signed objects carry `signature: {alg: "Ed25519", kid, value}`. To verify: remove `signature`,
canonicalize the rest, verify `value` (base64url, no padding) with the JWK whose `kid` matches.
`kid = "<vendor_id>#<first 16 hex of sha256(raw public key)>"`. Signed objects: `Quote`,
`Receipt`, `OrderCallback`, `ChallengeResponse`.

### 4.3 Vendor manifest v0.2.0

Served at `GET {origin}/.well-known/ashre.json` and submitted to the registry.

```json
{
  "schema_version": "0.2.0",
  "vendor_id": "kestrel-outdoor",
  "name": "Kestrel Outdoor Co.",
  "description": "...",
  "categories": ["jackets", "footwear", "camping"],
  "ships_to": ["FI", "SE", "NO", "DK", "EE", "DE"],
  "currency": "EUR",
  "mcp_endpoint": "http://localhost:8201/mcp",
  "access": {"price": "0.05", "currency": "EUR", "token_ttl_seconds": 3600},
  "payment": {"provider": "ashre-pay-sim", "account_id": "acct_kestrel", "methods": ["card", "upi", "bank_transfer"], "psp_url": "http://localhost:8101"},
  "public_key": {"kty": "OKP", "crv": "Ed25519", "x": "<b64url>", "kid": "kestrel-outdoor#…"},
  "policies": {"quote_ttl_seconds": 900, "reservation_ttl_seconds": 600, "deprecation_notice_days": 30, "feed_retention_events": 5000},
  "catalog": {"version": 412, "product_count": 120, "active_count": 112, "digest": "sha256:…", "updated_at": "…"},
  "contact_email": "ops@kestrel.example",
  "verified": false
}
```

Key challenge: `POST {origin}/.well-known/ashre/challenge` with `{"nonce", "audience"}` returns a
signed `ChallengeResponse {object: "challenge_response", vendor_id, nonce, purpose:
"ashre-registry-verification", mcp_endpoint, audience, signed_at, signature}`. The vendor fills
`mcp_endpoint` from **its own configuration** (never from the request) and echoes `audience`. The
registry requires `mcp_endpoint` to equal the endpoint being verified and `audience` to equal its own
identifier — a relayed challenge then fails (R0-01). A manifest update to an already-verified vendor
does not replace the served manifest until the new one is verified.

### 4.4 MCP transport

- `POST {mcp_endpoint}`, one JSON-RPC 2.0 message per request (no batching), response
  `application/json`. Header `MCP-Protocol-Version: 2025-06-18`. `initialize` returns
  `Mcp-Session-Id`; clients echo it.
- Methods: `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`.
  `initialize` advertises `capabilities.experimental.ashre = {version: "0.2.0", vendor_id}`.
- `tools/call` success: `{content: [{type: "text", text: <json>}], structuredContent: {...}, isError: false}`.
- Business errors: `isError: true`, `structuredContent: {error: {code, message, details}}`.
- **Payment required**: gated tool without a valid `Authorization: Bearer <access_token>` gets
  **HTTP 402** and a JSON-RPC error `{code: -32040, message: "Payment Required", data: PaymentChallenge}`.
- Protocol errors: standard JSON-RPC codes (`-32700` parse, `-32600` invalid request, `-32601`
  method not found, `-32602` invalid params, `-32603` internal).

### 4.5 ASHRE commerce tools

| Tool | Gated | Params → Result |
|---|---|---|
| `catalog_info` | no | `{}` → `CatalogInfo` (stats, digest, categories with counts, access and payment terms, policies) |
| `redeem_access` | no | `{payment_reference}` → `AccessGrant {access_token, token_type, expires_at, payer_id}` |
| `search_products` | yes | `{query?, category?, min_price?, max_price?, in_stock?, include_deprecated?, ships_to?, sort?, page?, page_size≤50}` → `SearchResult {total, page, page_size, catalog_version, results: [ProductSummary]}` |
| `get_product` | yes | `{sku}` → `Product` (any SKU ever published, including tombstones) |
| `list_products` | yes | `{cursor?, limit≤200, include_inactive?}` → `ProductPage {items, next_cursor, catalog_version}` (stable SKU order) |
| `catalog_changes` | yes | `{since_version, limit≤500}` → `ChangeFeed {from_version, to_version, current_version, events, has_more, resync_required}` |
| `create_quote` | yes | `{items: [{sku, quantity}], ships_to, buyer_ref?}` → signed `Quote` |
| `reserve` | yes | `{quote_id}` → `Reservation {reservation_id, quote_id, expires_at, status}` |
| `checkout` | yes | `{quote_id, reservation_id?, payment_reference, shipping, idempotency_key, callback_url?}` → `Order` with signed `Receipt` |
| `order_status` | no | `{order_id, order_token}` → `Order` (`order_token` is the secret returned by `checkout`) |

### 4.6 Error codes (tool level)

`invalid_request`, `not_found`, `access_denied`, `quote_rejected`, `quote_expired`,
`quote_not_found`, `insufficient_stock`, `not_purchasable`, `ships_to_unsupported`,
`reservation_expired`, `reservation_not_found`, `payment_invalid`, `payment_not_settled`,
`payment_reused`, `payment_failed`, `idempotency_conflict`, `rate_limited`, `verification_failed`
(registry, 422), `unavailable` (a dependency such as the PSP is unreachable, 503), `internal_error`.
HTTP-level: `payment_required` (402), `unauthorized` (401, admin API). Unknown codes from newer
peers are preserved as strings. `quote_rejected` details are a `QuoteRejection {lines:
[QuoteLineIssue {sku, reason, message, available, replaced_by, alternatives}]}` with `reason` one of
`not_found`, `not_purchasable`, `insufficient_stock`, `ships_to_unsupported`, `quantity_limit`.

### 4.7 Catalog content vs. inventory

- **Catalog content** (name, description, price, category, tags, attributes, ships_to, status,
  replaced_by, sunset) is versioned. Every content change bumps the product's `version` and the
  vendor's monotonic `catalog_version`, and appends a `CatalogEvent` to the change feed.
- **Inventory** (`stock`, `available` = stock − active holds) is live data. It does **not** bump
  versions or emit feed events. Mirrors never cache availability; quotes check it live.
- **Catalog digest**: `sha256:` + hex sha256 of canonical JSON of `[[sku, version], …]` sorted by
  SKU, over every product ever published. A mirror that computes the same digest is provably in
  sync.

### 4.8 Product lifecycle

```mermaid
stateDiagram-v2
  [*] --> active: create / import
  active --> deprecated: deprecate(replaced_by?, sunset_at?)
  deprecated --> active: reactivate
  active --> discontinued: discontinue(replaced_by?)
  deprecated --> discontinued: discontinue / sunset passed (lazy)
  discontinued --> [*]
```

- `active`: purchasable (stock and shipping permitting).
- `deprecated`: still purchasable until `sunset_at` (default now + `deprecation_notice_days`);
  hidden from search unless `include_deprecated`; carries `replaced_by` when a successor exists.
- `discontinued`: terminal tombstone; not purchasable; `get_product` still answers (never 404 for
  a known SKU). SKUs are never deleted or reused.
- `replaced_by` must name an existing, non-discontinued SKU of the same vendor; no cycles.
  Successor resolution follows `replaced_by` up to 5 hops to the first purchasable product.
- **Price lock**: a quote's prices hold until `expires_at` even if the catalog price changes.
  A product discontinued after quoting is rejected at reserve/checkout (`not_purchasable`).
- **Change feed rules** (R0-12): `catalog_changes(since_version, limit)` returns events with
  `version > since_version` in ascending order, at most `limit`. `from_version = since_version`;
  `to_version` = version of the last returned event, or `since_version` when none; `has_more` is true
  when events beyond `to_version` exist; `oldest_retained_version` is the version of the oldest event
  still kept (`current_version + 1` when none are kept). `since_version > current_version` →
  `invalid_request`. When `since_version < current_version` and `since_version + 1 <
  oldest_retained_version` the needed history is gone: `resync_required: true`, no events.
- **Mirror resume point**: a full sync records the `catalog_version` of its **first**
  `list_products` page and, once all pages are read, applies `catalog_changes` from that version.
  Re-applying a change for a product already fetched at a newer version is harmless because the
  client re-fetches the product with `get_product`.

Event types: `product.added`, `product.updated`, `product.price_changed`, `product.deprecated`,
`product.discontinued`, `product.reactivated`. Each event:
`{version, type, sku, product_version, at, changes: {field: [old, new]}, replaced_by}`.

### 4.9 Payments contract

`ashre.payments.base` defines what vendors and buyers depend on; implementations are swappable:

- `PaymentGateway.retrieve(payment_reference) -> PaymentIntent`: vendor side, scoped to the
  vendor's own account (the PSP refuses intents destined elsewhere).
- `PaymentWallet.pay(amount, currency, pay_to, method, payer_id, metadata) -> PaymentIntent`:
  buyer side, creates and confirms.
- `metadata` always carries `purpose` (`access` | `order`), `vendor_id`, and for orders `quote_id`.
- `InMemoryPaymentLedger` (`ashre.payments.fake`) implements both for unit tests.
- PSP statuses: `requires_confirmation`, `processing` (bank transfer, until settled),
  `succeeded`, `failed`, `refunded`. Card payments with `payer_id` ending `-decline` fail.

An order paid by a `processing` payment is created as `pending_payment`; `order_status`
re-checks the PSP and moves it to `confirmed` (with receipt) once settled.

### 4.13 Checkout, payment and callback rules (normative; from review R0)

1. **Quote arithmetic**: `line_total = quantity × unit_price`; `line_discount` = best matching
   volume tier percent × `line_total`, rounded half-up to cents; `subtotal = Σ line_total`;
   `discount = Σ line_discount`; `shipping` from the vendor's shipping policy (free when
   `subtotal − discount ≥ free_over`); `total = subtotal − discount + shipping`.
2. **Shipping country**: checkout's `shipping.country` must equal the quote's `ships_to`
   (`ships_to_unsupported` otherwise).
3. **Reservation honour rule** (R0-02): while a reservation is `held` and unexpired, checkout honours
   its quote even if the quote itself has expired or a reserved line was deprecated or discontinued
   after reserving. Reserved stock is committed to the buyer.
4. **Refund backstop** (R0-02): if checkout rejects an otherwise valid payment for a vendor-side
   reason (quote expired without a held reservation, line not purchasable, insufficient stock), the
   vendor refunds it through `PaymentGateway.refund` and returns the error with
   `details.refunded: true`. Buyers should reserve, then pay, then check out immediately.
5. **Payer binding** (R0-08): the access token is bound to the access payment's `payer_id`. Checkout
   requires the order payment's `payer_id` to equal the token's payer (`verify_intent(payer_id=…)`)
   and its method to be one the vendor accepts. Payment references are single-use across access and
   orders.
6. **Order capability** (R0-08, R0-31): checkout returns a secret `order_token` (32 random bytes,
   urlsafe). `order_status` is free and authorized only by `order_id` + `order_token`.
7. **Reservation caps** (R0-31): at most 5 held reservations per payer (configurable); more →
   `rate_limited`. A quote has at most one held reservation; reserving again returns it.
8. **Pending payments** (R0-28): a `pending_payment` order commits its reserved stock. When the PSP
   reports the payment `failed`, the order moves to `cancelled` and the stock is released.
9. **402 challenge binding** (R0-07): the challenge is not signed. The buyer pays it only if `price`,
   `currency` and `pay_to.account_id` equal the registry-served manifest's `access` and `payment`
   terms for that vendor; otherwise it skips the vendor and reports why.
10. **Callbacks** (R0-10, R0-11): `OrderCallback` carries `event_id` and `sequence`. The status set at
    checkout has sequence 1 (`Order.status_sequence`), every later change +1, so the first callback has
    sequence 2; a polled `Order` and callbacks compare on the same counter. Receivers apply only callbacks
    with a greater sequence than
    the last applied and a valid vendor signature. Vendors refuse `callback_url`s that are not
    http(s), contain credentials, or point to loopback/private/link-local addresses unless
    explicitly configured to allow them (the dev stack allows localhost); they never follow
    redirects and use short timeouts.
11. **PSP controls** (R0-10, R1-01, R1-29): each PSP account has a **secret key** issued when the
    account is created (returned only to the PSP admin caller). Retrieving, listing and refunding by a
    destination account require `Authorization: Bearer <account secret>`; account management, `confirm`
    outside create, `settle` and `fail` require the PSP admin key. Account ids are public (they appear in
    manifests) and are never credentials.
12. **Quote ↔ access-token binding** (R1-02): the vendor stores a hash of the access token that created
    a quote. `reserve` and `checkout` of that quote require the same token (`access_denied` otherwise), so
    a party that learns someone else's quote id and payment reference cannot redirect the order. Payer
    binding (rule 5) stays as defence in depth. A buyer whose token expired re-acquires access and
    re-quotes.
13. **Refund policy** (R1-03…R1-06): every payment to the vendor's account that does not end in a
    fulfilled order is refunded:
    - checkout rejected after a valid payment (rule 4);
    - `payment_invalid` payments whose metadata names this vendor, made by the token's payer;
    - merchant cancellation of a confirmed order;
    - a pending payment whose order was cancelled or rejected is refunded when it settles (`refund_on_settle`).
    Before refunding, the vendor atomically **claims** the payment reference in its single-use table; if the
    claim fails (another request used it) it refunds nothing and answers `payment_reused`. A payment can
    therefore never both fulfil an order and be refunded.
14. **Access payments are instant** (R1-09): 402 challenges list only instant methods (`card`, `upi`);
    buyers never pay access fees by bank transfer.
15. **Signing keys** (R1-13): a vendor refuses to start with the derivable development key
    (`KeyPair.deterministic`) unless dev mode is explicit; a registry refuses manifests whose public key
    equals the development key for that vendor id unless it is configured for development.
16. **Outbound URLs** (R1-10, R1-11): vendors (callbacks) and registries (well-known, challenge, health)
    check every user-supplied URL with `ashre.netpolicy.check_outbound_url`: http(s) only, no credentials,
    no `localhost`, every resolved address publicly routable (IPv4 shorthand spellings included), unless
    explicitly allowed for development. They never follow redirects and use short timeouts.
18. **A paid checkout never fails on side issues** (R2-01, R2-02): once the order payment verifies, the
    vendor does not reject the checkout because of its `callback_url` (an unsafe or unreachable URL is
    dropped, and the order reports `callback: {status: "refused", reason}`) or because the reservation
    expired (it falls back to the no-reservation path: atomic stock check at current availability; if
    the stock is gone, rule 13 refunds the payment). Reservation expiry is evaluated after payment
    verification.
19. **Unclaimed payments are swept** (R2-03): a vendor whose gateway implements `PaymentLister`
    periodically refunds succeeded order payments to its account that name this vendor, are not
    claimed by any order, and whose quote has expired (plus the reservation TTL as grace). Buyers retry
    PSP and checkout calls with the same idempotency keys before giving up, and keep the payment
    reference so a later retry can finish the checkout.
17. **Registry demotion** (R1-12): only an identity mismatch or a bad signature demotes a verified vendor.
    A transient failure (unreachable, timeout, 5xx) during `verify` or `refresh` of a verified vendor is
    recorded in its health and leaves its verified status unchanged.

### 4.10 Registry v2 API

| Endpoint | Purpose |
|---|---|
| `POST /v2/vendors` | Register or update a manifest. Same `vendor_id` with a different public key → 409. Returns `VendorRecord` (`status: pending`). |
| `POST /v2/vendors/{id}/verify` | Run well-known match + key challenge; `verified` on success, `failed` with `verification_error` otherwise. |
| `GET /v2/vendors` | Discover: `q`, `category` (repeatable), `ships_to`, `currency`, `verified`, `limit`. Ranked: verified, then healthy, then text relevance. |
| `GET /v2/vendors/{id}` | Full `VendorRecord` (manifest, status, health, catalog snapshot). |
| `GET /v2/vendors/{id}/keys` | `KeySet {vendor_id, keys: [Jwk]}` — only for verified vendors (404 otherwise). |
| `POST /v2/vendors/{id}/refresh` | Re-fetch well-known: catalog stats + health. |
| `GET /v2/vendors/{id}/health` | Live probe via MCP `ping`. |
| `GET /healthz` | Liveness. |

### 4.11 Vendor admin API (merchant back-office)

Header `X-Admin-Key`. `GET /admin/products` (q, status, category, page, page_size),
`POST /admin/products`, `PATCH /admin/products/{sku}`, `POST /admin/products/{sku}/deprecate`,
`/discontinue`, `/reactivate`, `/stock`, `POST /admin/import` (upsert, returns
created/updated/unchanged/errors), `GET /admin/changes?since=`, `GET /admin/orders`,
`POST /admin/orders/{id}/status` (sends signed callback), `GET /admin/stats`,
`POST /admin/scenarios/{name}` (demo lifecycle scenarios). Plus `GET /healthz`.

### 4.12 Seed dataset interface (`ashre.seed`)

Shared by the design agent (who authors datasets) and the vendor platform (which loads them).
Models live in `ashre/seed/models.py` (contract, Orchestrator-owned).

- `ashre.seed.available_vendors() -> list[str]`
- `ashre.seed.load_catalog(vendor_id) -> SeedCatalog` — reads `ashre/seed/data/<vendor_id>.json`,
  else calls `build_catalog()` in module `ashre.seed.<vendor_id with - → _>` (e.g.
  `ashre/seed/voltline_components.py`).
- `SeedCatalog {profile: VendorProfile, products: [ProductInput]}`;
  `VendorProfile {vendor_id, name, description, categories, ships_to, currency, access_price,
  account_id, contact_email, homepage, shipping: ShippingPolicy {flat, free_over, per_country},
  volume_discounts: [VolumeTier {min_quantity, percent}], policies: {Policies overrides}}`.
- `ashre.seed.scenarios.refresh_plan(vendor_id, products) -> RefreshPlan {name, vendor_id,
  additions, price_changes: [{sku, price}], deprecations: [{sku, replaced_by, reason}],
  discontinuations: [...]}`, applied in that order.

---

## 5. Repository layout and ownership

New product package `ashre/` alongside the untouched v0.1 prototype. **Each path has exactly one
owner.** An agent edits only paths it owns; anything else goes in its report as a request.

| Path | Owner | Wave |
|---|---|---|
| `pyproject.toml`, `uv.lock`, `.gitignore`, `CLAUDE.MD`, `README.MD` | Orchestrator | all |
| `ashre/__init__.py`, `ashre/protocol/**`, `ashre/mcp/**` | Orchestrator | 0 |
| `ashre/payments/base.py`, `ashre/payments/fake.py`, `ashre/testing.py`, `ashre/seed/__init__.py`, `ashre/seed/models.py` | Orchestrator | 0 |
| `ashre/stack.py` (in-process full network harness), `tests/platform/stack/**` | Orchestrator | 1 |
| `tests/platform/conftest.py`, `tests/platform/{protocol,mcp,payments_contract}/**` | Orchestrator | 0 |
| `planning/PLAN.md`, `planning/VALIDATION.md` | Orchestrator | all |
| `spec/**` (normative spec, exported JSON Schemas), `scripts/export_schemas.py`, `tests/platform/spec/**` | Design | 1–2 |
| `planning/design/**` (console UX spec, catalog design notes) | Design | 1 |
| `ashre/seed/data/**`, `ashre/seed/voltline_components.py`, `ashre/seed/scenarios.py`, `tests/platform/seed/**` | Design | 1 |
| `ashre/vendor/**`, `tests/platform/vendor/**` | Dev · Vendor | 1–2 |
| `ashre/conformance/**`, `tests/platform/conformance/**` | Dev · Vendor | 2 |
| `ashre/psp/**`, `ashre/payments/psp.py`, `ashre/payments/stripe.py`, `tests/platform/{psp,payments}/**` | Dev · Network | 1 |
| `ashre/registry/**`, `tests/platform/registry/**` | Dev · Network | 1 |
| `ashre/buyer/**`, `tests/platform/buyer/**`, `tests/platform/e2e/**` | Dev · Buyer | 1–2 |
| `ashre/console/**`, `ashre/devstack.py`, `ashre/cli.py`, `tests/platform/console/**` | Dev · Console | 2 |
| `planning/reviews/**` | Review | 1–3 |
| `.github/workflows/ci.yml`, `docker-compose.platform.yml`, `Dockerfile.platform` | Orchestrator | 3 |
| `src/**`, `sdk/**`, `tests/test_*.py`, `docs/**` | frozen (v0.1 / public site) | — |

---

## 6. Milestones

Each milestone ends with: all tests green (legacy + platform), review findings of severity
Blocker/Major closed, a `--no-ff` merge commit on the integration branch, an annotated git tag,
and a board update. Tags are local until the user approves a push.

| ID | Milestone | Owner | Wave | Depends | Tag |
|---|---|---|---|---|---|
| M0 | Plan, ownership, V&V matrix, board | Orchestrator | 0 | — | `v0.2-m0-plan` |
| M1 | Protocol core: models, signing, MCP transport, payments contract, test harness | Orchestrator | 0 | M0 | `v0.2-m1-protocol-core` |
| M2 | Vendor platform + Kestrel Outdoor | Dev · Vendor (+ Design dataset) | 1 | M1 | `v0.2-m2-vendor` |
| M3 | Payments: PSP simulator, rails, 402 access, receipts | Dev · Network | 1 | M1 | `v0.2-m3-payments` |
| M4 | Registry v2: verification and discovery | Dev · Network | 1 | M1 | `v0.2-m4-registry` |
| M5 | Buyer agent: A2A orchestration, approval, verification, mirror | Dev · Buyer | 1–2 | M2–M4 | `v0.2-m5-buyer` |
| M6 | Console GUI + dev stack | Dev · Console (+ Design UX spec) | 2 | M5 | `v0.2-m6-console` |
| M7 | Voltline 600 SKUs + lifecycle continuity | Dev · Vendor (+ Design generator) | 2 | M2, M5 | `v0.2-m7-lifecycle` |
| M1.1 | Contract revision from review R0 (security + gaps) | Orchestrator | 1 | R0 | `v0.2-m1.1-contracts-r0` |
| M4.1 | Security fixes from review R1 (money movement, SSRF, credentials) | Orchestrator + Vendor + Network + Buyer | 2 | R1 | `v0.2-m4.1-security-r1` |
| M8 | Normative spec, conformance kit, CI, Docker | Design + Dev · Vendor + Orchestrator | 2–3 | M2–M7 | `v0.2-m8-hardening` |
| M9 | Final V&V: scenarios S1–S10, live run, screenshots, final review | Orchestrator + Review | 3 | all | `v0.2-m9-validated` |

### M0 — Plan (Orchestrator)
- Deliverables: this file; Agent Board; branch; dependency additions.
- Acceptance: every path has an owner (§5); every requirement maps to tests (§10).

### M1 — Protocol core (Orchestrator)
- Deliverables: `ashre/protocol/{version,canonical,crypto,money,clock,ids,errors,models,tools}.py`;
  `ashre/mcp/{server,client}.py`; `ashre/payments/{base,fake}.py`; `ashre/testing.py`
  (`RoutingTransport`, deterministic keys); tests.
- Acceptance:
  - Sign/verify round-trips; any tampered field, wrong key or wrong kid fails verification.
  - Canonical JSON is key-order independent; digest stable.
  - Money: `"0.10"+"0.20"=="0.30"`, minor-unit round trip, rejects >2 decimals and negatives.
  - MCP server: initialize/session id, tools/list exposes JSON Schema per tool, tools/call
    validates params (`-32602`), business error → `isError`, gated → HTTP 402 + `-32040`,
    unknown method → `-32601`, malformed JSON → `-32700`.
  - MCP client: maps the above to `ToolError` / `PaymentRequired`; records wire log entries.
  - `RoutingTransport` routes by origin to in-process ASGI apps.
  - Legacy 85 tests still pass.

### M2 — Vendor platform + Kestrel Outdoor (Dev · Vendor)
- Deliverables: `ashre/vendor/` — `config.py` (`VendorConfig`), `store.py` (SQLite: products,
  events, quotes, reservations, orders, access_tokens, redeemed_payments, idempotency), `search.py`,
  `lifecycle.py`, `service.py` (business logic, clock-injected), `policy.py` (shipping, volume
  discounts), `mcp_tools.py` (the 10 tools on `ashre.mcp.server`), `admin.py` (admin router),
  `app.py` (`create_vendor_app(config, *, clock, http_client, gateway)`), `well_known.py`.
  Loads seed products from `ashre.seed` when the store is empty.
- Acceptance (each is a test):
  - Search: relevance ranking, filters (category, price range, in_stock, ships_to), deprecated
    hidden by default, pagination bounds (page_size ≤ 50), stable ordering.
  - Lifecycle: deprecate/discontinue/reactivate rules, `replaced_by` validation and cycle
    rejection, successor resolution, tombstones resolvable, SKU never reusable.
  - Versioning: content edits bump product + catalog version and emit exactly one event; stock
    edits bump nothing; digest changes iff content changes; feed paging and `resync_required`.
  - Quotes: signed, verifiable with manifest key; price lock across a catalog price change;
    expiry; rejects unknown SKU, discontinued, past-sunset, insufficient stock, unsupported
    country with per-line reasons and successor hints.
  - Reservations: holds reduce `available`; expiry releases; concurrent reservations never
    oversell (threaded test).
  - Checkout via `InMemoryPaymentLedger`: amount/currency/destination/purpose/quote mismatch →
    `payment_invalid`; reused reference → `payment_reused`; idempotent replay returns the same
    order; same key + different payload → `idempotency_conflict`; receipt verifies.
  - Access: 402 without token, redeem → token, expired token → 402, reference single-use,
    `order_status` scoped to payer.
  - Admin API: 401 without key; CRUD, import upsert summary, stats.
  - Kestrel boots from seed with ≥ 100 SKUs.

### M3 — Payments (Dev · Network)
- Deliverables: `ashre/psp/app.py` (`create_psp_app(db_path, clock)`), accounts, payment intents
  (create, confirm, settle, refund, retrieve, list), account-scoped retrieval via
  `X-Psp-Account`; `ashre/payments/psp.py` (`PspGateway`, `PspWallet`); `ashre/payments/stripe.py`
  (`StripeGateway`, `StripeWallet` over Stripe's REST API with httpx, tested with a mock transport).
- Acceptance: state machine (requires_confirmation → succeeded | processing → succeeded | failed;
  refund only from succeeded); idempotency keys on create; scoped retrieval refuses other
  accounts (404); decline simulation; amounts in minor units; both client classes satisfy the
  `ashre.payments.base` protocols (contract test shared with the fake).

### M4 — Registry v2 (Dev · Network)
- Deliverables: `ashre/registry/` — `store.py` (SQLite), `verify.py`, `health.py`, `app.py`
  (`create_registry_app(db_path, *, clock, http_client)`).
- Acceptance: register → pending; verify succeeds against a real in-process vendor app (or a
  test double implementing §4.3); fails on mismatched well-known, wrong key, bad signature,
  unreachable vendor; key change on re-register → 409; discovery filters and ranking; keys
  endpoint only for verified; refresh updates catalog snapshot.

### M5 — Buyer agent (Dev · Buyer)
- Wave 1 (units, against contracts and fakes): `intent.py` (rule-based parser: budget, quantity,
  country, category hints, keywords), `ranking.py`, `wallet.py` (query budget, spend ledger),
  `trust.py` (registry key cache, quote/receipt verification), `mirror.py` (catalog mirror: full
  sync, delta sync, digest, successor lookup), `orders.py` (order book), `events.py`
  (`AgentEvent` stream), `llm.py` (optional Claude intent parsing and offer explanation; off
  unless configured; always mocked in tests).
- Wave 2 (integration): `agent.py` — `BuyerAgent` session state machine:
  `discovering → connecting → paying_access → searching → quoting → awaiting_approval →
  purchasing → completed | failed | cancelled`; parallel vendor fan-out; approval gate; reorder
  flow with successor resolution and alternatives. E2E tests in `tests/platform/e2e/`.
- Acceptance: never pays for a purchase without approval; never exceeds query budget; skips
  vendors whose key is not registry-verified; detects tampered quote/receipt; works when one
  vendor is down; reorder of a deprecated SKU proposes its successor with a notice; discontinued
  without successor proposes alternatives.

### M6 — Console GUI + dev stack (Dev · Console)
- Deliverables: `ashre/console/app.py` (`create_console_app(config, *, clock, http_client)`),
  `static/` (no build step: HTML + CSS + ES modules), SSE event stream per session, callback
  receiver, merchant proxy; `ashre/devstack.py` (start all services as processes, seed,
  register, verify); `ashre/cli.py` (`ashre up | shop | conformance | reset`).
- Screens (per `planning/design/console-ux.md`): Shop (intent → live A2A timeline with wire
  inspector → offers → approval → receipt), Orders (status, reorder), Merchants (catalog table
  with search and paging over 600 SKUs, edit price/stock, deprecate with successor, change feed,
  orders with ship action, scenario button), Registry (vendors, verification, health, catalog
  freshness).
- Acceptance: API tests for every console endpoint; SSE stream closes on terminal state; callback
  with bad signature rejected; live run passes S9 (§10) with screenshots of every screen.

### M7 — Voltline + lifecycle continuity (Dev · Vendor, Design data)
- Deliverables: Voltline vendor config (volume discounts: ≥10 units −5 %, ≥100 −12 %); seasonal
  refresh scenario (`POST /admin/scenarios/seasonal-refresh`: ~30 deprecations with successors,
  ~10 discontinuations, ~40 additions, ~60 price changes); performance guardrails.
- Acceptance: Voltline boots with ≥ 550 SKUs; search median < 50 ms in-process over 50 queries
  (tests assert < 250 ms to absorb slow CI machines); full mirror sync of
  600 SKUs then delta sync after refresh yields digest equality; retention overflow forces
  resync which also ends equal; quotes for 100× resistor apply the volume discount.

### M8 — Hardening (Design + Dev · Vendor + Orchestrator)
- Deliverables: `spec/ashre-v0.2.md` (normative, RFC 2119 language), `spec/schemas/*.json`
  exported from models with a drift test; `ashre/conformance/` kit (`ashre conformance <mcp_url>`)
  that checks a live vendor against the spec and validates every response against the schemas;
  `.github/workflows/ci.yml` (pytest on push/PR to any branch, uv cache); `Dockerfile.platform`,
  `docker-compose.platform.yml`; README and CLAUDE.MD updates.
- Acceptance: conformance passes against both vendors in-process and live; CI config validates;
  `docker compose -f docker-compose.platform.yml config` succeeds.

### M9 — Final validation (Orchestrator + Review)
- Run S1–S10 in-process (pytest) and against the live dev stack; capture screenshots; final
  review with no open Blocker/Major; `planning/VALIDATION.md` filled with evidence.

---

## 7. Waves (how the agents run in parallel)

| Wave | Runs in parallel | Merge gate |
|---|---|---|
| 0 | Orchestrator alone: M0, M1 | M1 tests green → commit, tag M0 and M1 |
| 1 | Design (spec draft, UX spec, Kestrel + Voltline datasets) · Dev · Vendor (M2) · Dev · Network (M3, M4) · Dev · Buyer (M5 units) · Review (R0: plan + protocol core) | Each branch green alone → merge in order Design, Network, Vendor, Buyer → integration fixes → full suite green → tags M2–M4 |
| 2 | Dev · Buyer (M5 integration + e2e) · Dev · Console (M6) · Dev · Vendor (M7 + conformance) · Design (spec final + schemas + docs) · Review (R1: wave 1 code) | R1 Blockers/Majors fixed → merge → tags M5–M7 |
| 3 | Review (R2: wave 2 code) · Orchestrator (CI, Docker, live run, screenshots, validation) · developers fix R2 findings | No open Blocker/Major → tags M8, M9 |

---

## 8. Data models (persistence)

**Vendor (SQLite, one file per vendor)**
- `products(sku PK, name, description, category, tags_json, brand, price, currency, stock,
  attributes_json, ships_to_json, family, status, version, replaced_by, deprecated_at, sunset_at,
  discontinued_at, lifecycle_note, created_at, updated_at)`
- `catalog_events(version PK, type, sku, product_version, at, changes_json, replaced_by)`
- `meta(key PK, value)` — `catalog_version`, `oldest_retained_version`
- `access_tokens(token PK, payer_id, payment_reference, expires_at)`
- `redeemed_payments(payment_reference PK, purpose, used_at, ref_id)`
- `quotes(quote_id PK, body_json, expires_at, created_at)`
- `reservations(reservation_id PK, quote_id, expires_at, status, lines_json)`
- `orders(order_id PK, payer_id, quote_id, status, body_json, payment_reference, callback_url, created_at, updated_at)`
- `idempotency(key PK, payer_id, request_hash, order_id)`

**Registry**: `vendors(vendor_id PK, manifest_json, status, verified_at, registered_at, updated_at,
verification_error, health_json, catalog_json)`.

**PSP**: `accounts(account_id PK, display_name)`, `payment_intents(id PK, amount_minor, currency,
destination, method, payer_id, metadata_json, status, idempotency_key UNIQUE, created_at,
updated_at, failure_reason)`.

**Console / buyer**: `sessions`, `session_events`, `orders`, `receipts`, `mirrors(vendor_id,
sku, version, body_json)`, `mirror_meta(vendor_id, catalog_version, digest, synced_at)`.

---

## 9. Test strategy

### 9.1 Layers
1. **Unit** — pure logic (money, canonical JSON, crypto, search scoring, intent parsing, ranking,
   lifecycle rules). Fast, no I/O beyond SQLite `:memory:`/tmp.
2. **Component** — one FastAPI app through `httpx.ASGITransport` (vendor, registry, PSP, console).
3. **Contract** — the same assertions run against every implementation of a contract
   (`PaymentGateway`/`PaymentWallet`: fake, PSP client, Stripe mock; vendor MCP surface:
   conformance kit against Kestrel and Voltline).
4. **Integration / E2E** — the full stack in-process via `RoutingTransport`
   (`http://registry.test`, `http://psp.test`, `http://kestrel.test`, `http://voltline.test`,
   `http://console.test`); scenario tests S1–S8.
5. **Live** — `@pytest.mark.live`: against the running dev stack on real ports (skipped unless
   `ASHRE_LIVE=1`). Plus headless-browser screenshots of the console.
6. **LLM** — `@pytest.mark.llm`: real Claude calls, skipped unless an API key is set. Default
   suite mocks the Anthropic client.

### 9.2 Determinism
- `FrozenClock` for every TTL/expiry test (`clock.advance(seconds)`), never `sleep`.
- Deterministic vendor keys in tests (`ashre.testing.test_keypair(label)`).
- Seed datasets are static or generated from a fixed seed; generator output is snapshot-tested
  (count + digest).
- No network: tests use in-process transports only.

### 9.3 Conventions
- Tests live in `tests/platform/<area>/test_*.py` (each directory has `__init__.py`).
- `pytest` runs from repo root; `testpaths = ["tests"]`. Run: `uv run pytest -q`.
- Every acceptance criterion in §6 has at least one test whose name says what it proves, e.g.
  `test_checkout_rejects_reused_payment_reference`.
- A milestone is not done while any test is skipped without a marker reason.

---

## 10. Verification and validation matrix

**Verification** (built right) = §6 acceptance tests + review reports + conformance kit.
**Validation** (built the right thing) = the user-story scenarios below, run in-process and live.

| # | Scenario (user story) | Proves requirement | Evidence |
|---|---|---|---|
| S1 | Shopper: "waterproof jacket under €200, ship to FI" → Kestrel offer → approve → order + verified receipt | Catalog discovery, paid access, secure purchase | `e2e/test_s1_single_vendor_purchase.py`, live run, screenshot |
| S2 | "USB-C power bank 20000mAh" → offers from both vendors compared → cheaper verified offer chosen by shopper | Multi-vendor A2A in parallel | `e2e/test_s2_cross_vendor.py` |
| S3 | "100 × 10k ohm resistor" among 600 SKUs → volume discount in signed quote | Large catalog search + vendor policy | `e2e/test_s3_large_catalog.py` |
| S4 | Merchant deprecates a purchased SKU with successor and new price → shopper reorders → successor proposed with notice → approve → order | Deprecation continuity | `e2e/test_s4_reorder_successor.py` |
| S5 | Discontinued without successor → alternatives proposed | Discontinuation continuity | `e2e/test_s5_discontinued_alternatives.py` |
| S6 | Mirror syncs 600 SKUs; seasonal refresh; delta sync → digest equal; retention overflow → resync → equal | Catalog continuity at scale | `e2e/test_s6_mirror_continuity.py` |
| S7 | Price rises after quote → checkout at locked price before expiry; after expiry → requote at new price | Price updates | `e2e/test_s7_price_lock.py` |
| S8 | Abuse: replayed payment, tampered quote/receipt, wrong-destination payment, other payer's order, unverified vendor | Security | `e2e/test_s8_security.py` + unit tests |
| S9 | Live: dev stack up, S1 driven through console API + SSE, every screen screenshotted | GUI over A2A | `planning/validation/` screenshots + log |
| S10 | Bank transfer: order `pending_payment` until PSP settles, then `confirmed` with receipt; merchant ships → signed callback → buyer order updated | Async rails + callbacks | `e2e/test_s10_async_payment_callback.py` |

---

## 11. Agent operating model

### 11.1 Roles
- **Orchestrator** (this session): owns plan and contracts, launches agents, merges, resolves
  conflicts, runs the full suite, tags milestones, updates the board, runs live validation. The
  only role that commits to the integration branch.
- **Design agent**: protocol spec, JSON Schemas, console UX spec, catalog datasets and generators.
  Writes no service code.
- **Developer agents**: implement one area each with tests. Work in an isolated git worktree,
  commit on their own branch, never touch paths they do not own.
- **Review agent**: reads the plan, spec and diff; runs the suite; probes edge cases with
  throwaway scripts in its scratch area; writes `planning/reviews/R<n>.md`. **Never edits source
  or tests.**

### 11.2 Worktrees and branches
- Each agent runs in its own worktree. Worktrees are cut from `main`, so every brief starts with
  `git merge --ff-only <integration HEAD>` and a check that `planning/PLAN.md` exists.
- Agents commit early and often on their worktree branch with messages `M<n>: <what>`.
- The Orchestrator merges agent branches with `git merge --no-ff` (one merge per milestone
  deliverable), runs the full suite, then tags.
- Nobody pushes. Pushing to GitHub happens only after the user approves.

### 11.3 Definition of done (every agent task)
1. All acceptance criteria for the task have tests, and they pass.
2. `uv run pytest -q` passes in the worktree (legacy + platform).
3. Public functions and classes have docstrings; no TODOs left in the main path.
4. No edits outside owned paths.
5. Final report lists: files added/changed, test counts, acceptance criteria → test names,
   deviations from the contract, and contract change requests.

### 11.4 Review rubric
Severity: **Blocker** (wrong money movement, security hole, data loss, crash in a main flow,
contract violation) · **Major** (wrong behavior in a secondary flow, acceptance criterion
untested) · **Minor** (edge case, unclear error, missing doc) · **Nit**. Each finding: file:line,
failure scenario (concrete input → wrong result), suggested fix. Blockers and Majors must be fixed
before the milestone is tagged.

### 11.5 Contract changes
Agents do not edit `ashre/protocol/**`, `ashre/mcp/**`, `ashre/payments/{base,fake}.py` or
`ashre/testing.py`. If a contract is wrong or missing something, the agent works around it
locally and files a **Contract change request** in its report (what, why, proposed signature).
The Orchestrator applies accepted changes between waves and announces them on the board.

### 11.6 Board
`https://claude.ai/artifact/DC6aj3MKfN1WzvZFBTm688` shows agents, milestones (with tags and
commits), activity and review findings, plus this plan. The Orchestrator updates it whenever an
agent starts, reports, or a merge/tag happens.

---

## 12. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Parallel agents diverge from each other | Contract code first (M1); single-owner paths; contract change requests; merge order fixed |
| Integration breaks at merge time | Every service factory takes injected deps; shared `RoutingTransport` e2e harness from wave 1; Orchestrator runs full suite after each merge |
| Flaky time-based tests | `FrozenClock` everywhere; no sleeps |
| SQLite concurrency in threaded FastAPI | One connection per store guarded by an `RLock`; `BEGIN IMMEDIATE` for reservations; oversell test with threads |
| GUI untestable in CI | Console API fully tested; SSE closes on terminal state so ASGI tests finish; live screenshots in M9 |
| No API key / Docker here | Deterministic planner is the default path; Claude path mocked; Docker validated with `compose config` only |
| Merging triggers deploy workflows on `main` | Nothing is pushed without approval. The Fly.io registry deploy (`deploy-registry.yml`, `fly.toml`, `Dockerfile.registry`) was retired on 2026-12-23: it never had a token and never deployed. Only the GitHub Pages deploy (`docs/**`) remains |
| Scope creep | Non-goals (§1.1); milestones gate on acceptance tests, not polish |

---

## 13. Runbook (target state after M6)

```bash
uv sync
uv run pytest -q                      # full suite (legacy + platform)
uv run ashre up                       # start PSP, registry, Kestrel, Voltline, console; seed; register; verify
open http://localhost:8000            # console
uv run ashre shop "waterproof jacket under 200 EUR to FI" --yes
uv run ashre conformance http://localhost:8202/mcp
uv run ashre reset                    # wipe ./var
```

---

## 14. Decision log

| # | Decision | Why |
|---|---|---|
| D1 | New `ashre/` package; v0.1 `src/`+`sdk/` frozen | Proper import name for `pip install ashre`; zero risk to existing tests |
| D2 | MCP over JSON-RPC implemented in-house (minimal, spec-shaped) | Full control over HTTP 402 semantics and in-process testing; no heavy dependency |
| D3 | HTTP 402 + JSON-RPC error `-32040` for paid access | Keeps ASHRE's 402 model visible at the HTTP layer and in JSON-RPC |
| D4 | Ed25519 signatures on quotes, receipts, callbacks, challenges | Public verifiability through the registry; small, fast, standard |
| D5 | Inventory excluded from catalog versioning | Keeps the change feed meaningful at scale; availability is always checked live |
| D6 | Tombstones, never deletes; SKUs never reused | Old orders and mirrors always resolve; reorders can follow successors |
| D7 | Price lock until quote expiry | Standard commerce behavior; makes the human's approval binding |
| D8 | PSP simulator with account-scoped retrieval; Stripe rail optional | Offline, deterministic, still models Stripe Connect's trust boundary |
| D9 | Query budget approved by the human at session start | Consistent with "no money moves without a human saying yes" |
| D10 | Engineering docs in `planning/`, spec in `spec/` (not `docs/`) | `docs/` auto-deploys to ashre.dev |
