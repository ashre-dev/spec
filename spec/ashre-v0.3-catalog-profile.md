# ASHRE v0.3 draft — the catalog profile (listing level 1)

*Draft addendum to [ASHRE Protocol v0.2](ashre-v0.2.md), 24 December 2026. Not yet part of a released
version; requirement IDs `ASHRE-CAT-…` are provisional until v0.3 is released. Design rationale:
`planning/v0.3-onboarding.md`.*

The key words **MUST**, **MUST NOT**, **SHOULD** and **MAY** are to be interpreted as in v0.2.

## 1. Purpose

A merchant can be listed on ASHRE without taking payments through it: shopping agents find the merchant
and its products, and the shopper buys on the merchant's own webshop. This is the **catalog profile**.
Everything in v0.2 is the **checkout profile**, and is unchanged.

## 2. Profile declaration

`VendorManifest` and `CatalogInfo` gain:

| Field | Type | Rules |
|---|---|---|
| `profile` | `"checkout"` \| `"catalog"` | Default `"checkout"`. |
| `homepage` | URL | Already in v0.2 (optional). **Required** in the catalog profile: the merchant's webshop. |
| `operator` | string ≤ 120 | Optional, informational: who runs the endpoint for the merchant (for example `ashre-hosted`). |

In the checkout profile, `access` and `payment` remain required. In the catalog profile they **MUST** be
absent, and `homepage` **MUST** be an absolute `http`/`https` URL `[ASHRE-CAT-006]`. `CatalogInfo` carries
the same `profile`, `homepage` and `operator` as the manifest, and no `access` or `payment`.

## 3. Tools

A catalog-profile vendor serves exactly five tools: `catalog_info`, `search_products`, `get_product`,
`list_products`, `catalog_changes` `[ASHRE-CAT-001]`. Every one of them **MUST** answer without an access
token, and `tools/list` **MUST** report `_meta["ashre/gated"] = false` for each `[ASHRE-CAT-002]`. There is
no HTTP 402 in this profile.

`redeem_access`, `create_quote`, `reserve`, `checkout` and `order_status` **MUST NOT** exist: a call to
any of them is answered with JSON-RPC `-32602` (unknown tool) `[ASHRE-CAT-003]`.

These v0.2 requirements therefore do not apply to a catalog-profile vendor: all of `ASHRE-ACC-*`,
`ASHRE-QT-*`, `ASHRE-RES-*`, `ASHRE-CHK-*`, `ASHRE-PAY-*` and `ASHRE-CB-*`, and `ASHRE-TOOL-004`–`006`,
`ASHRE-TOOL-016`–`019`, `ASHRE-CONV-005` and `ASHRE-MCP-013`. `ASHRE-MCP-010` and `ASHRE-MCP-012` are
replaced by `ASHRE-CAT-001` and `ASHRE-CAT-002`. All other v0.2 requirements apply unchanged.

## 4. Product links

`ProductInput`, `Product` and `ProductSummary` gain an optional `url`: the product's page on the
merchant's webshop, an absolute `http`/`https` URL of at most 2048 characters. `url` is catalog content:
changing it bumps the product version and emits a change event (Section 9.1 of v0.2).

In the catalog profile, every product that is not discontinued **MUST** have a `url` `[ASHRE-CAT-005]`.
In the checkout profile `url` is optional.

## 5. Shop-ownership proof

Anyone can read a webshop's public catalog, so the registry lists a catalog-profile vendor only when the
shop declares the listing. During verification (v0.2 Section 6.3), after the well-known match and the key
challenge, the registry **MUST** also check one of these proofs for a catalog-profile manifest
`[ASHRE-CAT-004]`:

1. the page at `homepage` contains `<meta name="ashre-vendor" content="<vendor_id>">` (attribute order,
   quoting and letter case are free; `content` may list several vendor ids separated by commas); or
2. a DNS TXT record `ashre-vendor=<vendor_id>` exists at `_ashre.<host of homepage>` (a leading `www.` is
   removed from the host).

When fetching `homepage`, the registry applies the outbound URL policy (v0.2 Section 13) to every request
and follows redirects only within the same site (hosts equal after removing a leading `www.`). A failure
is reported as `verification_failed` with one of these `verification_error` reasons:
`shop_proof_missing` (no proof, or a redirect to another site), `shop_http_error`, `shop_unreachable`.

`shop_proof_missing` is an identity failure: it demotes a verified vendor (v0.2 Section 6.5).
`shop_http_error` and `shop_unreachable` are transient and do not.

## 6. Discovery

`GET /v2/vendors` accepts `profile=checkout|catalog` and filters on the served manifest's `profile`.
Records carry the manifest unchanged, so buyers see `profile`, `homepage` and `operator`.

## 7. Buyer agents

A buyer agent **MUST NOT** pay a catalog-profile vendor, and **MUST** present its prices as indicative:
the shopper buys at the webshop's live price, at the product's `url`. A buyer agent **SHOULD** say which
operator hosts the listing when `operator` is present.

## 8. Conformance

| ID | Level | Role | Requirement | Mode |
|---|---|---|---|---|
| ASHRE-CAT-001 | MUST | Vendor | `tools/list` lists exactly the five catalog tools. | P |
| ASHRE-CAT-002 | MUST | Vendor | Every tool answers without an access token and none is marked gated. | P |
| ASHRE-CAT-003 | MUST | Vendor | Tools that take money do not exist (`-32602` unknown tool). | P |
| ASHRE-CAT-004 | MUST | Vendor | The homepage declares the listing (`meta ashre-vendor`, or DNS TXT). | P |
| ASHRE-CAT-005 | MUST | Vendor | Every product links to its page on the webshop (absolute http(s) `url`). | P |
| ASHRE-CAT-006 | MUST | Vendor | The manifest has no access or payment terms and names its homepage. | P |

The conformance kit (`ashre conformance <mcp_url>`) runs these for catalog-profile vendors, and reports
the requirements listed in Section 3 as *not applicable*. It checks the meta-tag proof only, and skips
`ASHRE-CAT-004` when the tag is absent, because the registry may have verified a DNS proof.
