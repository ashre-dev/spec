# ASHRE — Agent Shopping Registry

ASHRE is an open specification and reference platform for **agent-native commerce**. Vendors expose
their catalogs as MCP servers, buyer agents discover verified vendors at runtime through a registry,
pay for catalog access with HTTP 402, receive signed price-locked quotes, and buy only after a human
approves, using standard payment rails. ASHRE itself is a discovery and trust layer: it is never in
the payment path.

ASHRE is agent-agnostic: any agent that can make HTTP calls can use it.

> **Status: v0.2 reference platform.** The normative spec is [`spec/ashre-v0.2.md`](spec/ashre-v0.2.md)
> (158 numbered conformance requirements, JSON Schemas in [`spec/schemas/`](spec/schemas/)). Payments
> run against a local payment-processor simulator; a Stripe connector is included and contract-tested.
> The v0.1 prototype in `src/` and `sdk/` is kept for reference.

## What is in the box

| Component | Package | What it does |
|---|---|---|
| Protocol | `ashre.protocol`, `ashre.mcp` | Wire models, Ed25519 signing, MCP (JSON-RPC 2.0) server/client with HTTP 402 paid access |
| Vendor agent | `ashre.vendor` | Catalog engine (search, lifecycle, versioned change feed, digest), signed quotes, reservations, checkout with payment verification and refunds, merchant admin API |
| Registry | `ashre.registry` | Vendor registration and verification (well-known match + key challenge bound to the vendor's endpoint), discovery, health |
| Payments | `ashre.psp`, `ashre.payments` | `ashre-pay-sim` (Stripe-like simulator: card, UPI, bank transfer) and PSP/Stripe connectors |
| Buyer agent | `ashre.buyer` | Discovers, pays access within a human-approved budget, compares vendors in parallel, verifies quotes and receipts, never pays an order without approval, reorders across deprecations |
| Console | `ashre.console` | Web GUI over the buyer agent: live agent-to-agent timeline with a wire inspector, approvals, orders, merchant back-office, registry view |
| Conformance kit | `ashre.conformance` | Checks any live vendor against the spec's requirements |

Reference vendors (seed data in `ashre/seed/`):

- **Kestrel Outdoor Co.**: a medium-size Finnish outdoor retailer, 121 SKUs across 44 product families.
- **Voltline Components**: an electronics distributor with 606 SKUs and volume discounts.

## How a purchase works

```
Shopper ──▶ Buyer agent ──▶ Registry: verified vendors + public keys
                │
                ├─▶ Vendor agents (MCP, in parallel)
                │     catalog_info → search_products ─▶ HTTP 402 ─▶ pay access fee (PSP) ─▶ redeem_access
                │     search_products ─▶ create_quote (Ed25519-signed, price-locked)
                │
                ├─▶ verify quote signatures with registry keys ─▶ ask the shopper to approve
                │
                └─▶ reserve ─▶ pay (PSP) ─▶ checkout ─▶ signed receipt, verified ─▶ signed status callbacks
```

Products are never deleted. Deprecated products stay purchasable until their sunset date and point to
their successor (`replaced_by`); discontinued products remain resolvable as tombstones. Every content
change bumps a catalog version and appends to a change feed, so buyers keep exact mirrors (proved by
digest equality) and reorders follow successors automatically.

## Quick start

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest -q                 # the whole suite: protocol, components, end-to-end scenarios
uv run ashre up                  # start PSP, registry, Kestrel, Voltline and the console locally
open http://127.0.0.1:8000       # the console
```

Headless:

```bash
uv run ashre shop "waterproof rain jacket under 200 EUR" --ships-to FI
uv run ashre conformance http://127.0.0.1:8202/mcp --pay --psp-url http://127.0.0.1:8101 --allow-private-callbacks
uv run ashre reset               # wipe local state in ./var
```

Onboard a webshop in seconds (v0.3 draft, listing level 1: the shopper still buys on the merchant's webshop):

```bash
uv run ashre onboard http://127.0.0.1:8400 --ships-to FI,SE   # Kuura Knitwear, the demo shop `ashre up` starts
curl -X POST http://127.0.0.1:8400/admin/declare/kuura-knitwear  # demo only: "paste" the ownership tag
uv run ashre onboard http://127.0.0.1:8400                       # re-check: live, findable by agents
uv run ashre shop "merino socks" --ships-to FI                    # offers + links to the shop's own pages
```

The design is in `planning/v0.3-onboarding.md`, the protocol additions in `spec/ashre-v0.3-catalog-profile.md`,
and a plain-language explainer video for webshop owners in `docs/assets/video/` (rebuild with
`scripts/video/build_video.sh`).

How ready is a webshop for AI shopping assistants? `ashre check` reads public pages only, follows robots.txt and
makes at most about ten requests per shop. It answers four questions in plain language: can assistants visit the
shop, can they understand its products, can they read the whole catalog, and does it speak the agent standards
(a UCP profile, MCP server cards, llms.txt). It's useful to a shop owner with or without ASHRE.

```bash
uv run ashre check shop.example                             # a report for one shop
uv run ashre check --batch shops.txt --out var/readiness    # many shops: a report each, plus summary.md and .csv
```

Run the whole network in one process (tests, notebooks):

```python
from ashre.stack import InProcessStack
stack = await InProcessStack.start()          # PSP + registry + Kestrel + Voltline, registered and verified
```

## Verification and validation

- `planning/PLAN.md`: architecture, protocol contract, milestones, test strategy.
- `planning/VALIDATION.md`: evidence per milestone and per user scenario (S1–S10).
- `planning/reviews/`: independent review reports (R0–R2) and how each finding was resolved.
- `planning/validation/`: screenshots of the console and live conformance reports from the live runs.
- CI runs the full suite on every push and pull request (`.github/workflows/ci.yml`).

## Repository map

```
ashre/            platform v0.2 (see table above)
spec/             normative spec v0.2 + JSON Schemas; v0.3 draft addendum (catalog profile)
planning/         plan, validation log, design specs, reviews
tests/platform/   v0.2 tests (unit, component, contract, e2e, lifecycle, conformance)
src/, sdk/        v0.1 prototype (frozen)
docs/             public site (ashre.dev)
```
