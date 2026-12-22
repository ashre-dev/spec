# Orchestrator response to review R0

All Blockers and Majors were triaged; fixes landed in the M1.1 contract revision
(`v0.2-m1.1-contracts-r0`) with regression tests in `tests/platform/protocol/test_r0_hardening.py`,
`tests/platform/mcp/test_r0_transport.py` and the extended payment contract
(`tests/platform/payments_contract/contract.py`). Normative rules are in PLAN §4.3, §4.6, §4.8 and
the new §4.13. Developer contract change requests folded into M1.1: `verification_failed` (422) and
`unavailable` (503) error codes, `DiscoverResult.total`, and fake-ledger parity with the PSP
(confirming a non-`requires_confirmation` intent → `conflict`).

| ID | Sev | Decision | Where |
|---|---|---|---|
| R0-01 | Blocker | **Fixed**: `ChallengeRequest.audience`; `ChallengeResponse.mcp_endpoint` (from vendor config) + `audience` + `object`; registry must check both and not swap a verified manifest until re-verified | models.py, PLAN §4.3 |
| R0-02 | Blocker | **Fixed**: reservation honour rule + `PaymentGateway.refund()` backstop (`details.refunded`) | base.py, fake.py, contract, PLAN §4.13.3–4 |
| R0-03 | Major | **Fixed**: `verify_signed(raw, model, keys)`; verify raw wire objects | crypto.py |
| R0-04 | Major | **Fixed**: kid owner bound to `obj.vendor_id` by default | crypto.py |
| R0-05 | Major | **Fixed**: `Jwk`/`KeySet` accepted; malformed input → `SignatureInvalid` | crypto.py |
| R0-06 | Major | **Fixed**: gated tool without authorizer refused at registration | server.py |
| R0-07 | Major | **Rule**: buyer matches the 402 challenge to the registry manifest (PLAN §4.13.9) | PLAN |
| R0-08 | Major | **Fixed**: `verify_intent(payer_id=, allowed_methods=)`; `order_token`; `order_status` free + token-authorized | base.py, models.py, tools.py |
| R0-09 | Major | **Rule**: shipping country must equal quote `ships_to` | PLAN §4.13.2 |
| R0-10 | Major | **Rule**: callback URL policy; PSP refund/settle authenticated | PLAN §4.13.10–11 |
| R0-11 | Major | **Fixed**: `OrderCallback.event_id`, `sequence`, `object` | models.py |
| R0-12 | Major | **Fixed**: exact feed rules + `oldest_retained_version`; mirror resume point | models.py, PLAN §4.8 |
| R0-13 | Major | **Fixed**: `QuoteIssueReason`, `QuoteRejection` | models.py |
| R0-14 | Major | **Deferred**: the real vendor replaces test fakes after the wave-1 merge; cross-component tests are added at integration | — |
| R0-15 | Minor | Fixed (strict base64url) | crypto.py |
| R0-16 | Minor | Fixed (`d` refused, kid/x checked in `Jwk`, no URL credentials); manifest `verified` documented as informational | models.py |
| R0-17 | Minor | Fixed (strict canonical JSON for signatures, no NaN; `object` type tags) | canonical.py, models.py |
| R0-18 | Minor | Fixed (1 MB body cap → 413, RecursionError → parse error, money range limits) | server.py, money.py |
| R0-19 | Minor | Fixed (id type, protocol header, optional Origin allow-list) | server.py |
| R0-20 | Minor | Accepted risk: sessions are optional for tools; eviction only forces re-initialize | — |
| R0-21 | Minor | Fixed (initialize once, response id check, malformed challenge → protocol error); SSE not needed because servers answer JSON | client.py |
| R0-22 | Minor | Fixed as an option (`raise_app_exceptions=False`) | testing.py |
| R0-23 | Minor | Fixed (currency case, `quote_id` required for orders, method allow-list) | base.py |
| R0-24 | Minor | Fixed (idempotency scoped per payer; conflict on mismatch; contract test) | fake.py, contract |
| R0-25 | Minor | Fixed (timestamps must be UTC `Z`; FrozenClock refuses naive datetimes) | models.py, clock.py |
| R0-26 | Minor | Fixed (ASCII-only amounts; `FilterMoney` accepts JSON numbers in search filters) | money.py, models.py |
| R0-27 | Minor | Fixed (unknown codes kept; `payment_failed` → 422; new codes added) | errors.py |
| R0-28 | Minor | Rule (PLAN §4.13.8) | PLAN |
| R0-29 | Minor | Fixed (`QuoteLine.replaced_by`, `sunset_at`); vendor computes alternatives in quote rejections, buyer computes reorder alternatives | models.py |
| R0-30 | Minor | Fixed (`line_discount`; arithmetic invariants) | models.py, PLAN §4.13.1 |
| R0-31 | Minor | Fixed/rule (free `order_status`; reservation caps) | tools.py, PLAN §4.13.7 |
| R0-32 | Minor | Fixed (deep copy, `PolicyOverrides`, `payment_methods`) | seed |
| R0-33 | Minor | Fixed (wire log redacts access/order tokens by default) | client.py |
| R0-34 | Minor | Partly fixed (golden vector + R0 regression tests); remaining gaps covered as components land | tests |
| R0-35 | Minor | Fixed (all worktrees fast-forwarded; briefs include the step) | PLAN §11.2 |
| R0-36 | Minor | Fixed (median over 50 queries; test bound 250 ms) | PLAN M7 |
| R0-37 | Nit | Fixed | server.py |
| R0-38 | Nit | Deferred (conformance kit validates outputs against schemas in M8) | — |
| R0-39 | Nit | Already supported via `experimental=`; vendor passes `vendor_id` | — |
| R0-40 | Nit | Fixed (pyproject 0.2.0; PLAN names `KeySet`) | pyproject.toml, PLAN |
| R0-41 | Nit | Deferred (dev keys documented as insecure; production config supplies a seed) | — |
| R0-42 | Nit | Fixed (duplicate JSON keys rejected) | server.py |
| R0-43 | Nit | Fixed (generator modules discovered) | seed/__init__.py |
| R0-44 | Nit | Fixed (`per_country` keys validated; `LifecycleOp.sunset_at`) | seed/models.py |
