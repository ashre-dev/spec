# Orchestrator response to review R1

Context: R1 reviewed `df34e66`, before the design datasets were merged. M2, M3 and M4 were tagged under
the wave-1 gate (PLAN §7) before R1 finished. Every Blocker and Major below must be fixed before M9;
the fixes ship as milestone **M4.1** (`v0.2-m4.1-security-r1`). New normative rules: PLAN §4.13 rules
11–17.

| ID | Sev | Decision | Owner | Rule / where |
|---|---|---|---|---|
| R1-01 | Blocker | Fix: per-account PSP secret keys for retrieve/list/refund; account ids are not credentials | Network | §4.13.11 |
| R1-02 | Blocker | Fix: quotes bound to the creating access token (hash); reserve/checkout require it | Vendor (+ Buyer re-quote on token change) | §4.13.12 |
| R1-03 | Blocker | Fix: claim the payment reference before refunding; failed claim → `payment_reused`, no refund | Vendor | §4.13.13 |
| R1-04 | Major | Fix: refund on merchant cancel; `refund_on_settle` for pending payments | Vendor | §4.13.13 |
| R1-05 | Major | Fix: refund-pending for processing payments rejected at checkout, refunded on settlement | Vendor | §4.13.13 |
| R1-06 | Major | Fix: refund own-account `payment_invalid` payments from the token's payer; wallet refuses methods the vendor does not accept | Vendor + Buyer | §4.13.13 |
| R1-07 | Major | **Fixed** (orchestrator): wire-log redaction also covers JSON inside MCP `text` blocks | Orchestrator | `ashre/mcp/client.py` |
| R1-08 | Major | Fix: order book tracks the highest sequence across polls and callbacks (`status_sequence`) | Buyer | §4.13.10 |
| R1-09 | Major | Fix: challenges list only instant methods; wallet never pays access by bank transfer | Vendor + Buyer | §4.13.14 |
| R1-10 | Major | **Shared policy shipped** (`ashre/netpolicy.py`: shorthand IPs, IPv4-mapped IPv6, resolution of every address); vendor adopts it | Orchestrator + Vendor | §4.13.16 |
| R1-11 | Major | Registry adopts `ashre.netpolicy` for well-known, challenge and health | Network | §4.13.16 |
| R1-12 | Major | Fix: only identity mismatch / bad signature demote a verified vendor | Network | §4.13.17 |
| R1-13 | Major | Fix: vendor refuses derivable dev keys outside explicit dev mode; registry rejects them unless configured for dev | Vendor + Network (+ stack dev mode) | §4.13.15 |
| R1-14 | Major | **Resolved**: datasets merged (`41bc003`); `tests/platform/stack/test_real_catalogs.py` covers the default stack; M2 tagged after | — | — |
| R1-15 | Major | Fix: PSP admin `fail` control + stack test for §4.13.8 | Network | §4.13.11 |
| R1-16 | Minor | Fix: cap held units per token/payer | Vendor | |
| R1-17 | Minor | Fix: refuse stock below active holds without `force` | Vendor | |
| R1-18 | Minor | **Fixed** (orchestrator): non-integer JSON-RPC codes → protocol error | Orchestrator | `ashre/mcp/client.py` |
| R1-19 | Minor | Accepted for v0.2: single worker per vendor process; documented | — | |
| R1-20 | Minor | Deferred: registry suspend/key rotation are post-v0.2 | — | |
| R1-21 | Minor | Fix: approvals only from verified quotes; invariant check in the wallet | Buyer | |
| R1-22 | Minor | Fix: attempt suffix on the order-payment idempotency key after a decline; record once | Buyer | |
| R1-23 | Minor | In progress (M7): `/admin/scenarios/seasonal-refresh` with `dry_run`; lazy sunset | Vendor | |
| R1-24 | Minor | Fix: budget filter excludes other-currency offers | Buyer | |
| R1-25 | Minor | Fix: stack closes stores where possible; e2e may opt out of raising app exceptions | Orchestrator | `ashre/stack.py` |
| R1-26 | Minor | Fix: the probes become regression tests in each owner's area; tests that encoded the bugs are corrected | All | |
| R1-27 | Nit | Fix: stop-word-only query returns no results | Vendor | |
| R1-28 | Nit | Fix: store order tokens hashed | Vendor | |
| R1-29 | Nit | Fix: account list and confirm require credentials | Network | §4.13.11 |
| R1-30 | Nit | Deferred (Stripe restricted keys are a deployment concern) | — | |
| R1-31 | Nit | Optional: docs off outside dev | Vendor | |
