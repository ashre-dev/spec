# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Platform v0.2

The product is the `ashre/` package (branch `feat/ashre-platform-v0.2`). `planning/PLAN.md` is the
source of truth (architecture, protocol contract incl. the normative checkout/payment rules in §4.13,
milestones, ownership); `planning/VALIDATION.md` holds the evidence; `planning/reviews/` the review
reports R0–R2 and responses. The normative spec is `spec/ashre-v0.2.md` (158 conformance IDs, JSON
Schemas in `spec/schemas/`, drift-tested). The v0.1 prototype in `src/` and `sdk/` is frozen; keep its
tests green. `docs/` is the public site (auto-deploys to ashre.dev) — do not edit it.

- Packages: `protocol` (models, signing, money, errors, tools), `mcp` (JSON-RPC server/client with
  HTTP 402), `payments` (gateway/wallet/lister contracts, PSP + Stripe rails), `psp` (simulator),
  `registry`, `vendor`, `buyer` (BuyerAgent), `console` (GUI), `conformance` (kit), `seed` (Kestrel
  121 SKUs, Voltline 606 SKUs, refresh plans), `netpolicy` (SSRF policy), `stack` (whole network
  in one process), `devstack` + `cli` (`ashre up | shop | onboard | check | conformance | reset`), `onboard` (v0.3
  draft: catalog importers, hosted operator, Kuura Knitwear demo shop), `readiness` (`ashre check`: how ready
  a webshop is for AI shopping assistants; public pages only, robots.txt honoured).
- v0.3 draft (branch `feat/onboard-in-seconds`): the catalog profile (listing level 1) in
  `spec/ashre-v0.3-catalog-profile.md`, design in `planning/v0.3-onboarding.md`, tags `v0.3-o1…o5`.
- Tests: `uv run pytest -q` (≈1315). In-process network: `ashre.stack.InProcessStack`; frozen time:
  `FrozenClock`. Live stack: `uv run ashre up` then `ASHRE_LIVE=1 uv run pytest -q tests/platform/devstack -k live`.
- Tag milestones only after checking pytest's real exit code (never pipe it through `tail`).

## What is ASHRE

ASHRE (Agent Shopping Registry) is an open specification for agent-native commerce discovery. It defines:
- How vendors expose products/services as MCP servers
- How agents discover verified vendors at runtime
- How payments are routed via standard payment rails (Stripe, UPI, bank transfer)

ASHRE is agent-agnostic (works with Claude, GPT, or any HTTP-capable agent) and is a commerce-specific sub-registry on top of the MCP registry ecosystem — a lean alternative to SAP/Shopify registries. Open source spec; hosted service is the business model. Domain: ashre.dev, GitHub org: ashre-dev.

## Flow

```
User → Agent → ASHRE Registry → Vendor MCP Servers → HTTP 402 → Payment (Stripe/UPI) → Purchase Confirmed
```

1. Agent queries ASHRE registry for matching vendors
2. ASHRE returns verified vendor MCP endpoints
3. Agent calls all vendors in parallel
4. Vendor returns HTTP 402 (payment required, e.g. $0.05)
5. Agent pays via Stripe/standard rails, vendor unlocks catalog
6. Agent reasons over results, picks best match, executes purchase

## Tech Stack

- **Python** + **FastAPI** — vendor server and registry API
- **MCP protocol** — vendor server transport
- **HTTP 402** — payment-required flow (Stripe Connect for vendor payouts)
- **Anthropic SDK** — buying agent (Claude)
- **Pytest** — testing
- **PyPI** — SDK publishing target (`pip install ashre`)

## Repo Structure

- `vendor-manifest.json` — core spec schema (v0.1.0); JSON Schema draft-07
- `examples/` — sample vendor manifests (e.g. `helsinki-maker-store.json`)
- `src/vendor_server/` — FastAPI vendor mock (to be built)
- `src/agent/` — buying agent script (to be built)
- `src/registry/` — registry API (to be built)
- `sdk/vendor/` and `sdk/agent/` — vendor and agent SDKs (to be built)
- `docs/` — protocol documentation (to be built)

## Vendor Manifest Schema

Required fields: `vendor_id` (lowercase-hyphenated), `name`, `category` (array), `mcp_endpoint` (URI), `payment` (protocol, currency, provider), `schema_version`.

Optional: `description`, `ships_to` (ISO 3166-1 alpha-2 codes), `verified` (set by ASHRE, default false).

## Build Phases

| Phase | Target |
|-------|--------|
| 1 | Repo layout + `pyproject.toml` |
| 2 | Vendor server: `GET /catalog` (402-gated), `POST /pay` (mock token), `POST /buy` |
| 3 | Buying agent: handles 402 automatically, pays via Stripe, queries catalog, executes purchase |
| 4 | Multi-vendor: Docker Compose + asyncio parallel queries |
| 5 | Stripe Connect integration for vendor payouts |
| 6 | Registry API: `POST /vendors/register`, `GET /vendors/discover`, `GET /vendors/{id}/health` |
| 7 | SDKs published to PyPI |

## Key Decisions

- ASHRE is not in the payment flow — it is a discovery and trust layer only
- Start with mock payments, graduate to Stripe Connect for real transactions
- Agent-agnostic: no tight coupling to any specific agent runtime