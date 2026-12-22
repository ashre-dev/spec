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
| M5 Buyer | | | | | |
| M6 Console | | | | | |
| M7 Lifecycle | | | | | |
| M8 Hardening | | | | | |
| M9 Validated | | | | | |

## Validation (built the right thing)

| # | Scenario | In-process test | Live run | Evidence |
|---|---|---|---|---|
| S1 | Single-vendor purchase with verified receipt | | | |
| S2 | Cross-vendor comparison | | | |
| S3 | Large catalog + volume discount | | | |
| S4 | Reorder follows deprecation successor | | | |
| S5 | Discontinued → alternatives | | | |
| S6 | Mirror continuity at 600 SKUs | | | |
| S7 | Price lock across a price change | | | |
| S8 | Security abuse cases | | | |
| S9 | GUI over live A2A stack | | | |
| S10 | Bank transfer pending → confirmed, signed callbacks | | | |

## Process log

- 2026-12-22 — Wave 1 worktrees were created from `main` instead of the integration branch; all
  agents were told to fast-forward to `24508ae` before building. Wave 2+ briefs start with an
  explicit `git merge --ff-only <integration HEAD>` step.
