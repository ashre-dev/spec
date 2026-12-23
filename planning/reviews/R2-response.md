# Orchestrator response to review R2

R2 verified every R1 Blocker/Major as fixed against the real components (23 probes). New findings
are fixed in milestone **M8.1** before M8/M9 are tagged. New normative rules: PLAN §4.13 rules 18–19.

| ID | Sev | Decision | Owner |
|---|---|---|---|
| R2-01 | Blocker | Fix: a verified payment is never rejected for its callback URL; the vendor drops an unsafe callback and reports it (rule 18); the agent also retries checkout without `callback_url` on such a refusal | Vendor + Buyer |
| R2-02 | Major | Fix: reservation expiry evaluated after payment verification; fall back to the no-reservation path, else refund (rule 18) | Vendor |
| R2-03 | Major | Fix: `PaymentLister` contract (orchestrator: shipped for the fake ledger and the PSP gateway) + vendor sweep of unclaimed order payments (rule 19) + agent retries/resume | Orchestrator + Vendor + Buyer |
| R2-04 | Major | Fix: MCP client turns malformed results into protocol errors (orchestrator: shipped); agent skips only the offending vendor | Orchestrator + Buyer |
| R2-05 | Major | Fix: spec gains rules 12, 13, 15, 17, 18, 19 with conformance IDs; kit gains active checks for token binding and refunds | Vendor (spec + kit) |
| R2-06 | Minor | **Fixed** (orchestrator): the PSP has no default admin key | Orchestrator |
| R2-07 | Minor | Fix: order tokens keyed by a separate random secret | Vendor |
| R2-08 | Minor | Fix: `refund_pending` is its own outcome; refunds confirmed with the PSP | Buyer |
| R2-09 | Minor | Fix: cap held units per product per token | Vendor |
| R2-10 | Minor | Fix: refund retries with backoff, rate-limited outside buyer requests | Vendor |
| R2-11 | Minor | Fix: callback DNS resolution off the event loop; pinning documented as residual | Vendor |
| R2-12 | Minor | Fix: kit discloses side effects, cleans up where it can, reports partial checks as `skip` | Vendor |
| R2-13 | Minor | Fix: buyer tests against the real stack for refunds; S8 exercises token binding | Buyer |
| R2-14 | Minor | **Fixed** (orchestrator): stack closes service stores | Orchestrator |
| R2-15 | Minor | Fix: evict finished sessions after a bound; cap wire payloads | Buyer |
| R2-16 | Minor | Deferred: signed registrations and rate limits are post-v0.2 (documented risk: pending-manifest overwrite, no impersonation) | — |
| R2-17 | Nit | Fix: scrub payment references and order ids from summaries/errors | Buyer + Vendor |
| R2-18 | Nit | **Fixed** (orchestrator): wire logs mask `payment_reference` | Orchestrator |
