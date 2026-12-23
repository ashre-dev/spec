# ASHRE Platform v0.2 — Verification & Validation Log

Evidence for PLAN §10. Filled in as milestones land; final state recorded at M9.

## Verification (built right)

| Milestone | Tag | Commit | Tests (total / new) | Review | Notes |
|---|---|---|---|---|---|
| M0 Plan | `v0.2-m0-plan` | 19e87e8 | 85 / 0 | — | Legacy suite baseline |
| M1 Protocol core | `v0.2-m1-protocol-core` | 24508ae | 152 / 67 | R0 done | Signing, tamper, MCP 402, payment contract |
| M1.1 Contracts (R0) | `v0.2-m1.1-contracts-r0` | 536d270 | 180 / 28 | R0 fixes | 2 blockers + 11 majors fixed |
| M2 Vendor | `v0.2-m2-vendor` | a713560 | 910 / 222 | R1 running | Kestrel boots from seed (121 SKUs); search median ~0.4 ms at 600 SKUs |
| M3 Payments | `v0.2-m3-payments` | 1354440 | 368 / 107 | R1 (wave 2) | PSP + Stripe pass shared payment contract |
| M4 Registry | `v0.2-m4-registry` | 1354440 | 368 / 81 | R1 (wave 2) | Relay-attack tests, pending manifests |
| M4.1 Security (R1) | `v0.2-m4.1-security-r1` | 535e8c2 | 1130 / ~120 | R1 fixed | 3 blockers + 12 majors closed; reviewer probes became regression tests |
| M5 Buyer | `v0.2-m5-buyer` | 535e8c2 | 1130 / 268 | R1 fixed | BuyerAgent; 23 e2e tests on the real network |
| M6 Console | | | | | |
| M7 Lifecycle | `v0.2-m7-lifecycle` | 3057307 | 1145 / ~60 | R2 pending | S6 continuity; conformance kit 0 failures on both vendors |
| M8 Hardening | | | | | |
| M9 Validated | | | | | |

## Validation (built the right thing)

| # | Scenario | In-process test | Live run | Evidence |
|---|---|---|---|---|
| S1 | Single-vendor purchase with verified receipt | ✅ `e2e/test_s1_single_vendor_purchase.py` (Kestrel rain jacket < €200 → FI) | M9 | receipt verified via registry key |
| S2 | Cross-vendor comparison | ✅ `e2e/test_s2_cross_vendor.py` (Voltline €49.80 vs Kestrel €65.90; one vendor down) | M9 | |
| S3 | Large catalog + volume discount | ✅ `e2e/test_s3_large_catalog.py` (100× 10 kΩ → 12 %, 10× → 5 %) | M9 | |
| S4 | Reorder follows deprecation successor | ✅ `e2e/test_s4_reorder_successor.py` (real 2027-Q1 refresh; PD45 → G2; mirror digest equal) | M9 | |
| S5 | Discontinued → alternatives | ✅ `e2e/test_s5_discontinued_alternatives.py` (Kestrel mat) | M9 | |
| S6 | Mirror continuity at 600 SKUs | ✅ `lifecycle/test_s6_mirror_continuity.py` (refresh, retention overflow → resync, edits during paging) | M9 | digest equality |
| S7 | Price lock across a price change | ✅ `e2e/test_s7_price_lock.py` | M9 | |
| S8 | Security abuse cases | ✅ `e2e/test_s8_security.py` + R0/R1 regression tests | M9 | |
| S9 | GUI over live A2A stack | | | |
| S10 | Bank transfer pending → confirmed, signed callbacks | ✅ `e2e/test_s10_async_payment_callback.py`; failed transfer → cancelled: `stack/test_inprocess_stack.py` | M9 | |

## Process log

- 2026-12-22 — Wave 1 worktrees were created from `main` instead of the integration branch; all
  agents were told to fast-forward to `24508ae` before building. Wave 2+ briefs start with an
  explicit `git merge --ff-only <integration HEAD>` step.
- 2026-12-23 — `v0.2-m7-lifecycle` was first created on a commit with one failing conformance test,
  because the tagging command piped pytest through `tail` and lost its exit code. Fixed the test and
  moved the tag to the green commit `3057307`. Tags are now created only after a gate script checks
  pytest's real exit code.
