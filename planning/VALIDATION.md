# ASHRE Platform v0.2 — Verification & Validation Log

Evidence for PLAN §10. Final state recorded at M9 (2026-12-23).

**Final result: 1315 tests passing (85 legacy v0.1 + 1230 platform v0.2), 1 skipped (the opt-in live
dev-stack test, run separately below). Three independent reviews (R0, R1, R2) found 6 Blockers and 28
Majors in total; all are fixed and re-verified with the reviewers' own probes. The full stack was
validated live on real sockets twice, the second time on the final code.**

## Verification (built right)

| Milestone | Tag | Commit | Tests (total / new) | Review | Notes |
|---|---|---|---|---|---|
| M0 Plan | `v0.2-m0-plan` | 19e87e8 | 85 / 0 | — | Legacy suite baseline |
| M1 Protocol core | `v0.2-m1-protocol-core` | 24508ae | 152 / 67 | R0 done | Signing, tamper, MCP 402, payment contract |
| M1.1 Contracts (R0) | `v0.2-m1.1-contracts-r0` | 536d270 | 180 / 28 | R0 fixes | 2 blockers + 11 majors fixed |
| M2 Vendor | `v0.2-m2-vendor` | a713560 | 910 / 222 | R1 | Kestrel boots from seed (121 SKUs); search median ~0.4 ms at 600 SKUs |
| M3 Payments | `v0.2-m3-payments` | 1354440 | 368 / 107 | R1 | PSP + Stripe pass the shared payment contract |
| M4 Registry | `v0.2-m4-registry` | 1354440 | 368 / 81 | R1 | Relay-attack tests, pending manifests |
| M4.1 Security (R1) | `v0.2-m4.1-security-r1` | 535e8c2 | 1130 / ~120 | R1 fixed | 3 blockers + 12 majors closed; reviewer probes became regression tests |
| M5 Buyer | `v0.2-m5-buyer` | 535e8c2 | 1130 / 268 | R1 fixed | BuyerAgent; 23 e2e tests on the real network |
| M6 Console | `v0.2-m6-console` | see tag | 1315 / ~122 | R2 | Console API (§12), SSE A2A timeline, GUI, dev stack, CLI; live run below |
| M7 Lifecycle | `v0.2-m7-lifecycle` | 3057307 | 1145 / ~60 | R2 | S6 continuity; conformance kit 0 failures on both vendors |
| M8 Hardening | `v0.2-m8-hardening` | see tag | 1315 | R2 fixed | Spec (158 conformance IDs) + schemas + kit + CI + Docker + README |
| M8.1 Final fixes (R2) | `v0.2-m8.1-fixes-r2` | see tag | 1315 / ~45 | R2 fixed | 1 blocker + 4 majors closed (paid-but-no-order edge cases, spec/kit coverage) |
| M9 Validated | `v0.2-m9-validated` | see tag | 1315 | R0–R2 closed | Live runs, screenshots, live conformance below |

## Validation (built the right thing)

| # | Scenario | In-process test | Live run (real sockets) | Evidence |
|---|---|---|---|---|
| S1 | Single-vendor purchase with verified receipt | ✅ `e2e/test_s1_single_vendor_purchase.py` | ✅ `ashre shop "waterproof rain jacket under 200 EUR"` → Kestrel order, €95.90, receipt verified | receipt verified via registry key |
| S2 | Cross-vendor comparison | ✅ `e2e/test_s2_cross_vendor.py` (one vendor down too) | ✅ console session: Voltline €49.80 vs Kestrel €65.90, shopper approved Voltline | `screenshots/01-shop-approval-light.png` |
| S3 | Large catalog + volume discount | ✅ `e2e/test_s3_large_catalog.py` (100× 10 kΩ → 12 %, 10× → 5 %) | ✅ `ashre shop "10k ohm resistor" --ships-to DE` on the final code | |
| S4 | Reorder follows deprecation successor | ✅ `e2e/test_s4_reorder_successor.py` | ✅ live seasonal refresh v606 → v746, reorder of the bought power bank → Gen 2 with vendor notice and +€5.00 | `screenshots/08-reorder-deprecated-to-successor.png` |
| S5 | Discontinued → alternatives | ✅ `e2e/test_s5_discontinued_alternatives.py` | — | |
| S6 | Mirror continuity at 600 SKUs | ✅ `lifecycle/test_s6_mirror_continuity.py` | ✅ reorder session shows mirror delta-synced to v746 | digest equality |
| S7 | Price lock across a price change | ✅ `e2e/test_s7_price_lock.py` | — | |
| S8 | Security abuse cases | ✅ `e2e/test_s8_security.py` + R0/R1/R2 regression tests; reviewer probes re-run: R1 22/23 hold (the 23rd is the R1-04 timing expectation superseded by R2-10, proven by `stack/test_inprocess_stack.py::test_r1_04_…`), R2 6/6, reservations 3/3 | — | `reviews/` |
| S9 | GUI over live A2A stack | ✅ console API tests over the real agent | ✅ approval panel, timeline with 402 chips and wire inspector, receipt, orders, merchant back-office over 606 SKUs, registry, phone width, dark mode | `screenshots/01…10` |
| S10 | Bank transfer pending → confirmed, signed callbacks | ✅ `e2e/test_s10_async_payment_callback.py`; failed transfer → cancelled and cancelled pending → refunded in `stack/test_inprocess_stack.py` | — | |

**Live conformance (final code, real sockets, paid checks enabled):** Kestrel Outdoor **PASS 92 / 0 fail
/ 66 skip**, Voltline Components **PASS 92 / 0 fail / 66 skip**, against 158 requirements
(`conformance/*-live.md`). Skips are requirements that need merchant, registry or buyer cooperation,
opt-in checks, or checks the kit can only run partially (reported as skip, not pass).

## Known limitations (accepted for v0.2)

- Payments run on the local simulator; the Stripe rail is contract-tested against a fake Stripe
  server, never against real Stripe test mode.
- Registry registration is unauthenticated: anyone holding a vendor's public key can overwrite its
  *pending* manifest (never the served one, never the verified status). No rate limits (R2-16).
- Callback DNS is checked but not pinned for the connection (rebinding window is narrowed by
  re-checking before each delivery, R2-11).
- Single worker per vendor process (SQLite behind an in-process lock, R1-19).
- Offers can be several variants of one product family when the request names no size or colour.
- The Claude advisor path is optional and covered by mocked tests only (no API key in this environment).
- Docker: `docker compose config` validates; the image was not built here (no Docker daemon).

## Process log

- 2026-12-22 — Wave 1 worktrees were created from `main` instead of the integration branch; all
  agents were told to fast-forward to `24508ae` before building. Wave 2+ briefs start with an
  explicit `git merge --ff-only <integration HEAD>` step.
- 2026-12-22/23 — Two plan usage-limit pauses; running agents resumed in place from saved state.
- 2026-12-23 — `v0.2-m7-lifecycle` was first created on a commit with one failing conformance test,
  because the tagging command piped pytest through `tail` and lost its exit code. Fixed the test and
  moved the tag to the green commit `3057307`. Tags are now created only after a gate script checks
  pytest's real exit code.
- 2026-12-23 — First live screenshots showed an empty session timeline; diagnosis via the Chrome
  DevTools protocol showed the page worked (32 SSE events received) and Chrome's one-shot
  `--screenshot` mode was the cause. Screenshots are taken through CDP.
