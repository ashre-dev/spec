# ASHRE conformance report — kestrel-outdoor

- Endpoint: `http://127.0.0.1:8201/mcp`
- Run: 2026-12-23T06:11:22.314Z → 2026-12-23T06:11:22.760Z
- Result: **PASS** — 92 pass, 0 fail, 66 skip (158 requirements)

## Side effects of this run

- 20 payments through the vendor's PSP (11 access, 9 order); invalid ones should be refunded
- order ord_3e471a4ae1ee614a511a7697 (confirmed, total 63.90)
- order ord_b7c5519acb07450f922e762a (confirmed, total 25.90)
- 8 reservations (they lapse by 2026-12-23T06:21:22.742Z)

## All requirements

| ID | Status | Mode | Requirement | Detail |
|---|---|---|---|---|
| ASHRE-CONV-001 | PASS | A | Signed objects contain no floats. | 8 signed objects |
| ASHRE-CONV-002 | PASS | P/A | Emitted amounts match ^[0-9]{1,12}\.[0-9]{2}$. | 206 responses walked |
| ASHRE-CONV-003 | PASS | P/A | One currency: product, quote and access currencies equal the manifest currency. |  |
| ASHRE-CONV-004 | PASS | P/A | Timestamps are UTC ending in Z. |  |
| ASHRE-CONV-005 | PASS | A | Generated ids are prefixed and unguessable; tokens carry ≥ 256 bits. |  |
| ASHRE-CONV-006 | SKIP | A | SKUs match the pattern and are never reused. | partial: 121 SKUs match the pattern; not checked: that SKUs are never reused (needs two runs) |
| ASHRE-CONV-007 | PASS | A | Unknown input fields are rejected. |  |
| ASHRE-CONV-008 | SKIP | B | Unknown output fields are kept for verification. | buyer-agent requirement; not checked against a vendor |
| ASHRE-CONV-009 | SKIP | M | Amount inputs accept only plain ASCII decimals. | needs merchant cooperation (admin API or scheduled catalog change) |
| ASHRE-CONV-010 | PASS | A | Search price filters accept JSON numbers. |  |
| ASHRE-SIG-001 | SKIP | B | Unsigned objects are unverified. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SIG-002 | SKIP | R | A JWK whose kid does not match x is rejected. | registry requirement; not checked against a vendor |
| ASHRE-SIG-003 | SKIP | B | Trusted keys come only from the registry for verified vendors. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SIG-004 | SKIP | B | No payment for an unverified quote. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SIG-005 | SKIP | B | Unverified receipts are flagged. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SIG-006 | SKIP | A/P | Signed objects carry the correct object tag. | partial: tags on ['challenge_response', 'quote', 'receipt']; not checked: order_callback (needs the admin API) |
| ASHRE-SIG-007 | PASS | A/B | Key owner is bound to vendor_id. | vendor part (buyer part not checked) |
| ASHRE-SIG-008 | PASS | P/B | base64url is canonical and unpadded. | vendor part (buyer part not checked) |
| ASHRE-SIG-009 | SKIP | B | Verify the raw object, then parse. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SIG-010 | PASS | P | Published JWKs contain no private material. |  |
| ASHRE-SIG-011 | PASS | P | No derivable development key outside explicit dev mode. |  |
| ASHRE-MAN-001 | PASS | P | GET {origin}/.well-known/ashre.json → 200 JSON. | 200 application/json |
| ASHRE-MAN-002 | PASS | P | The manifest's mcp_endpoint origin is the origin serving it. |  |
| ASHRE-MAN-003 | PASS | P | Manifest validates against VendorManifest. | valid VendorManifest |
| ASHRE-MAN-004 | PASS | P | public_key.kid matches public_key.x. |  |
| ASHRE-MAN-005 | PASS | P | The well-known never claims verified: true. |  |
| ASHRE-MAN-006 | PASS | A | Manifest catalog equals live stats and digest. |  |
| ASHRE-MAN-007 | PASS | P | Manifest terms equal catalog_info terms. |  |
| ASHRE-MAN-008 | PASS | P | Challenge returns a ChallengeResponse with the same nonce and the fixed purpose. |  |
| ASHRE-MAN-009 | PASS | P | The challenge signature verifies with the manifest key. |  |
| ASHRE-MAN-010 | PASS | P | signed_at is current. | skew 0 s |
| ASHRE-MAN-011 | PASS | P | Invalid challenge bodies get 4xx. | statuses [400, 400, 400, 400] |
| ASHRE-MAN-012 | PASS | P | The challenge signs only the fixed structure. |  |
| ASHRE-MAN-013 | PASS | P | mcp_endpoint comes from the vendor's configuration. |  |
| ASHRE-MAN-014 | PASS | P | audience is echoed exactly (null when absent). |  |
| ASHRE-REG-001 | SKIP | R | verified iff status == verified. | registry requirement; not checked against a vendor |
| ASHRE-REG-002 | SKIP | R | Re-registration with a different key → 409. | registry requirement; not checked against a vendor |
| ASHRE-REG-003 | SKIP | R | Verification performs well-known match and key challenge. | registry requirement; not checked against a vendor |
| ASHRE-REG-004 | SKIP | R | Failures → failed, verification_error, 422 verification_failed. | registry requirement; not checked against a vendor |
| ASHRE-REG-005 | SKIP | R | Keys only for verified vendors. | registry requirement; not checked against a vendor |
| ASHRE-REG-006 | SKIP | R | Discovery ranking order. | registry requirement; not checked against a vendor |
| ASHRE-REG-007 | SKIP | B | Buyers transact only with verified vendors. | buyer-agent requirement; not checked against a vendor |
| ASHRE-REG-008 | SKIP | R | Refresh detects a key change. | registry requirement; not checked against a vendor |
| ASHRE-REG-009 | SKIP | R | The challenge carries a fresh nonce and the registry's own audience. | registry requirement; not checked against a vendor |
| ASHRE-REG-010 | SKIP | R | Relayed challenges fail. | registry requirement; not checked against a vendor |
| ASHRE-REG-011 | SKIP | R | Updates to verified vendors take effect only after re-verification. | registry requirement; not checked against a vendor |
| ASHRE-REG-012 | SKIP | R | Development keys are refused. | registry requirement; not checked against a vendor |
| ASHRE-REG-013 | SKIP | R | Only identity failures demote a verified vendor. | registry requirement; not checked against a vendor |
| ASHRE-MCP-001 | PASS | P | GET on the endpoint → 405 with Allow. |  |
| ASHRE-MCP-002 | PASS | P | Unknown method → -32601. |  |
| ASHRE-MCP-003 | PASS | P | initialize returns protocol version and Mcp-Session-Id. |  |
| ASHRE-MCP-004 | PASS | P | Capabilities advertise tools and experimental.ashre {version, vendor_id}. |  |
| ASHRE-MCP-005 | PASS | P | Unknown session id → HTTP 404 + -32001. |  |
| ASHRE-MCP-006 | PASS | P | Notifications → 202, empty body. |  |
| ASHRE-MCP-007 | PASS | P | Malformed JSON → 400 + -32700. |  |
| ASHRE-MCP-008 | PASS | P | Batches and non-2.0 requests → 400 + -32600. |  |
| ASHRE-MCP-009 | PASS | A | Invalid arguments and unknown tools → -32602 with data.errors. |  |
| ASHRE-MCP-010 | PASS | P | tools/list lists exactly the ten tools. | ten tools |
| ASHRE-MCP-011 | PASS | P | Tool schemas equal the published schemas. | compared with /Users/chanukya/GIT/spec/spec/schemas |
| ASHRE-MCP-012 | PASS | P | _meta["ashre/gated"] is correct per tool. |  |
| ASHRE-MCP-013 | PASS | P | Argument validation precedes the access check. |  |
| ASHRE-MCP-014 | PASS | P/A | Success results carry matching structuredContent and text content. | 206 results validated against /Users/chanukya/GIT/spec/spec/schemas |
| ASHRE-MCP-015 | PASS | A | Business errors use isError with {code, message, details}. |  |
| ASHRE-MCP-016 | PASS | A | Internal errors leak no internals. | no tracebacks or file paths in error texts |
| ASHRE-MCP-017 | PASS | P | Duplicate JSON keys → -32700. |  |
| ASHRE-MCP-018 | PASS | P | Invalid id types → 400 + -32600. |  |
| ASHRE-MCP-019 | PASS | P | Unsupported MCP-Protocol-Version → 400. |  |
| ASHRE-MCP-020 | PASS | P | Oversized bodies → 413. |  |
| ASHRE-ACC-001 | PASS | P | Gated tool without token → HTTP 402 + WWW-Authenticate + -32040 + PaymentChallenge. | all seven gated tools answer 402 |
| ASHRE-ACC-002 | PASS | P | Challenge terms equal manifest terms; methods are the manifest's instant subset. | methods are the instant subset of the manifest methods |
| ASHRE-ACC-003 | SKIP | P/M | Invalid or expired tokens → 402 (never 401). | partial: a bogus token → 402; not checked: a token past expires_at (needs a short TTL or a frozen clock) |
| ASHRE-ACC-004 | SKIP | B | Pay a challenge only if it matches the registry-served manifest. | buyer-agent requirement; not checked against a vendor |
| ASHRE-TOOL-001 | PASS | P | catalog_info is free. |  |
| ASHRE-TOOL-002 | PASS | P | catalog_info identity and terms equal the manifest. |  |
| ASHRE-TOOL-003 | PASS | A | catalog_info.catalog is live. |  |
| ASHRE-TOOL-004 | SKIP | A | redeem_access verifies the access payment. | partial: the other sub-cases behave; not checked: foreign-account case skipped (pass foreign_account) |
| ASHRE-TOOL-005 | PASS | A | Payment references redeem once. |  |
| ASHRE-TOOL-006 | PASS | A | Grant format and expiry. |  |
| ASHRE-TOOL-007 | PASS | A | page_size ≤ 50. |  |
| ASHRE-TOOL-008 | SKIP | A | Discontinued and past-sunset products never in search. | no discontinued or past-sunset products in the catalog |
| ASHRE-TOOL-009 | SKIP | A, skipped if none | Deprecated products hidden by default. | no deprecated (before sunset) products in the catalog |
| ASHRE-TOOL-010 | PASS | A | Filters are honoured. | 6 results checked |
| ASHRE-TOOL-011 | PASS | A | Ordering is deterministic with SKU tie-break; pages do not overlap. | five sort orders paged at page_size 50 |
| ASHRE-TOOL-012 | PASS | A | get_product resolves every published SKU, including tombstones. | 121 SKUs resolved (incl. 0 tombstones) |
| ASHRE-TOOL-013 | PASS | A | purchasable semantics. |  |
| ASHRE-TOOL-014 | PASS | A | list_products is in ascending SKU order across pages. | 121 products in 4 pages |
| ASHRE-TOOL-015 | SKIP | A+M | Cursors survive catalog changes. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-TOOL-016 | PASS | A | order_status is authorized by order_token. |  |
| ASHRE-TOOL-017 | SKIP | A, simulator | Pending orders confirm on settlement. | not checked by the kit |
| ASHRE-TOOL-018 | PASS | A | order_status is free. |  |
| ASHRE-TOOL-019 | PASS | A | checkout returns an order_token. |  |
| ASHRE-LC-001 | SKIP | A+M | A content change bumps product and catalog version and emits exactly one event. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-LC-002 | SKIP | A+M | No-op edits change nothing. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-LC-003 | PASS | A | Inventory changes do not version. |  |
| ASHRE-LC-004 | PASS | A | Feed returns events after since_version, ascending, contiguous, ≤ limit. | 20 events in pages of 7 |
| ASHRE-LC-005 | PASS | A | Feed bookkeeping fields. |  |
| ASHRE-LC-006 | PASS | A | A future since_version is invalid. |  |
| ASHRE-LC-007 | PASS | A | Event types and changes shapes. | 121 retained events checked |
| ASHRE-LC-008 | PASS | A | Digest equals the digest of the full listing. | 121 products |
| ASHRE-LC-009 | PASS | A | Counts are consistent. |  |
| ASHRE-LC-010 | PASS | A | replaced_by targets exist, are not discontinued and form no cycles. | 0 replacement links |
| ASHRE-LC-011 | SKIP | A+M | Past-sunset deprecated products behave as discontinued. | no deprecated product past its sunset (needs a scheduled catalog change) |
| ASHRE-LC-012 | SKIP | M | Discontinued products cannot be reactivated. | needs merchant cooperation (admin API or scheduled catalog change) |
| ASHRE-LC-013 | PASS | A | oldest_retained_version semantics. | oldest retained v1 |
| ASHRE-LC-014 | SKIP | A+M | Lost history requires resync. | history is within feed_retention_events (needs a vendor whose history was pruned) |
| ASHRE-QT-001 | PASS | A | Unsupported destination → ships_to_unsupported. | AQ |
| ASHRE-QT-002 | SKIP | A | Unquotable lines → quote_rejected with details = QuoteRejection, one issue per failing line. | partial: not_found and insufficient_stock issues; not checked: a not_purchasable issue (no tombstone) |
| ASHRE-QT-003 | SKIP | A, skipped if none | Issues for retired SKUs name the successor. | no discontinued product with replaced_by |
| ASHRE-QT-004 | SKIP | A | Quote arithmetic. | partial: line totals, sums, total and whole-percent discounts are exact; not checked: which volume tier and shipping rate apply (the policy is not published) |
| ASHRE-QT-005 | PASS | A | Quote expiry. |  |
| ASHRE-QT-006 | PASS | A | pay_to equals the manifest payment terms. |  |
| ASHRE-QT-007 | PASS | A | Quotes verify with the registry key. | verified with the manifest key (standalone mode) |
| ASHRE-QT-008 | PASS | A | Quotes are payer-bound. |  |
| ASHRE-QT-009 | SKIP | A+M | Price lock until expiry. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-QT-010 | SKIP | A+M | Expired quotes without a held reservation are refused. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-QT-011 | SKIP | A+M | Lifecycle beats price lock at reserve. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-QT-012 | PASS | A | Over-limit quantities are line issues. |  |
| ASHRE-QT-013 | SKIP | A, skipped if none | Deprecated lines carry lifecycle hints. | no purchasable deprecated product |
| ASHRE-QT-014 | PASS | A | Quotes are bound to the creating access token. | reserve and checkout with a second token of the same payer are refused |
| ASHRE-RES-001 | PASS | A | Reservations are all-or-nothing. | KST-HB-ERA-43-BRN: one unit held by another payer made the whole reservation fail |
| ASHRE-RES-002 | SKIP | A | No overselling under concurrency. | needs a product with a handful of units and many payers (merchant cooperation) |
| ASHRE-RES-003 | PASS | A | Holds reduce available. |  |
| ASHRE-RES-004 | PASS | A | Re-reserving returns the existing hold. | same reservation; available reduced once |
| ASHRE-RES-005 | SKIP | A+M | Expired holds release stock. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-RES-006 | PASS | A | Held reservations per payer are capped. | cap of 5 held reservations |
| ASHRE-RES-007 | PASS | A | One token cannot hold a product's whole stock. | KST-AC-KUIVA-20L: a whole-stock hold by one token is refused |
| ASHRE-CHK-001 | PASS | A | Idempotent replay returns the same order. |  |
| ASHRE-CHK-002 | PASS | A | Same key, different request → idempotency_conflict. |  |
| ASHRE-CHK-003 | PASS | A | Shipping country must match the quote. |  |
| ASHRE-CHK-004 | PASS | A | Reused payment → payment_reused. |  |
| ASHRE-CHK-005 | PASS | A | Confirmed orders carry a matching signed receipt. |  |
| ASHRE-CHK-006 | SKIP | A, simulator | Processing payments create pending_payment orders without receipt. | leaves a pending bank-transfer order behind; enable with pending_orders=True |
| ASHRE-CHK-007 | PASS | A | Early failures have no side effects. | rejected without side effects |
| ASHRE-CHK-008 | SKIP | A+M | Honour rule: a held reservation is honoured. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-CHK-009 | PASS | A | Refund backstop. | conflict, refunded |
| ASHRE-CHK-010 | PASS | A | Order payments are bound to the token's payer. |  |
| ASHRE-CHK-011 | SKIP | A, simulator; skipped if all methods accepted | Order payments use an accepted method. | the vendor accepts every method |
| ASHRE-CHK-012 | SKIP | A | Callback URL policy. | partial: credentials and non-http schemes refused; not checked: the address policy (the vendor runs in dev-allow mode) |
| ASHRE-CHK-013 | SKIP | A, simulator | Failed pending payments cancel the order and release stock. | not checked by the kit |
| ASHRE-CHK-014 | SKIP | A+M | status_sequence equals len(status_history). | partial: status_sequence 1 with one history entry at checkout; not checked: later merchant status changes (need the admin API) |
| ASHRE-CHK-015 | PASS | A | Invalid payments for the caller's own quote are refunded. | refunded |
| ASHRE-CHK-016 | PASS | A | Claim before refund: a payment never both fulfils and is refunded. | one order; the other three concurrent calls → payment_reused |
| ASHRE-CHK-017 | SKIP | A+M | Merchant cancellations are refunded. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-CHK-018 | SKIP | A | A callback URL never fails a paid checkout. | the vendor runs in dev-allow mode and accepted the private callback URL |
| ASHRE-CHK-019 | SKIP | A+M | A lapsed reservation falls back to the no-reservation path. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-PAY-001 | SKIP | B | Payment metadata carries purpose, vendor_id and quote_id; one payer id per access token. | buyer-agent requirement; not checked against a vendor |
| ASHRE-PAY-002 | SKIP | A | Vendors verify payments with account-scoped retrieval and exact checks. | partial: currency, purpose, vendor_id and quote_id cases (amount: CHK-007); not checked: the wrong-destination case (pass foreign_account) |
| ASHRE-PAY-003 | SKIP | A+M | Unclaimed order payments are swept. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-PAY-004 | SKIP | B | Buyers retry with the same idempotency keys. | buyer-agent requirement; not checked against a vendor |
| ASHRE-CB-001 | SKIP | A+M | Callbacks are signed. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-CB-002 | SKIP | A+M | Callback status/time match the order history. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-CB-003 | SKIP | B | Receivers reject invalid callback signatures. | buyer-agent requirement; not checked against a vendor |
| ASHRE-CB-004 | SKIP | A+M | event_id and sequence. | needs merchant cooperation (admin API, short TTLs or a scheduled catalog change) |
| ASHRE-CB-005 | SKIP | B | Receivers ignore replays. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SEC-001 | SKIP | B | No purchase payment without explicit approval. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SEC-002 | SKIP | B | Access spending stays within the query budget. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SEC-003 | SKIP | B | Catalog text cannot steer the agent. | buyer-agent requirement; not checked against a vendor |
| ASHRE-SEC-004 | SKIP | B | Tokens are redacted in logs and UIs. | buyer-agent requirement; not checked against a vendor |

