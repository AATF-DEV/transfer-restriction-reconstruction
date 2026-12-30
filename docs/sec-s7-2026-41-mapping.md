# Crosswalk: SEC File No. S7-2026-41 (Release No. 34-107081)

This document provides a neutral technical crosswalk between the synthetic benchmark cases, invariants, and schemas in `transfer-restriction-reconstruction` (`0.1.0`) and relevant provisions of the U.S. Securities and Exchange Commission's proposed rulemaking:

- **Title:** *Broker-Dealer Financial Responsibility Rules as Applied to Tokenized Securities and Non-Security Crypto Assets*
- **Identifiers:** File No. `S7-2026-41` · Release No. `34-107081` · RIN `3235-AN48` · `91 FR 83412` (published Dec. 17, 2026; comments due Feb. 16, 2027)
- **Page citations:** All page numbers below refer to the **Conformed to Federal Register version** of Release No. `34-107081` (536 pp.).

> **Scope & Limitations Notice:** This crosswalk maps synthetic engineering abstractions to regulatory concepts solely for technical discussion. All benchmark fixtures in this repository use synthetic integer ticks, synthetic wallets, and synthetic restriction events. Nothing in this repository establishes empirical broker-dealer error rates, financial loss, redeemability, legal possession or control, regulatory compliance, or regulatory endorsement.

---

## 1. Provision-to-Repository Crosswalk

| Proposed Rule / Request for Comment (`34-107081`, 536 pp.) | Regulatory Concept | Relevant Repository Artifacts | Synthetic Cases / Mechanisms |
|---|---|---|---|
| **Net Capital — Other Q2** (pp. 62–63); proposed `17 CFR 240.15c3-1(c)(2)(vi)(Q)` (p. 354) | Proprietary non-security crypto asset and tokenized security haircuts; whether a possession-or-control or transferability requirement should apply under Rule 15c3-1 (including 2% payment stablecoin treatment vs. 100% deduction). | [`docs/methodology.md`](methodology.md), [`docs/evm-crosscheck.md`](evm-crosscheck.md), [`fixtures/core/events.csv`](../fixtures/core/events.csv) | `SEC-01A`–`SEC-06C` (`CTRL-00` separate): distinguishes account balance, review-time current transfer capacity, and close-of-business historical ordinary outbound capacity. |
| **Customer Protection — Custody Q12** (p. 122); proposed `17 CFR 240.15c3-3(d)` (p. 362) & `15c3-6(d)` (pp. 375–376) | Daily determination "as of the close of the preceding business day" and "by no later than the next business day" of quantities in and not in possession or control. | [`src/transfer_restriction_reconstruction/visibility.py`](../src/transfer_restriction_reconstruction/visibility.py), [`docs/temporal-causality.md`](temporal-causality.md), [`docs/historical-provenance-validation.md`](historical-provenance-validation.md) | Two-step bitemporal filtering (`observed_tick <= R`, then `effective_tick <= C`); `SEC-01A`, `SEC-03`, `SEC-05`, `SEC-06A/B/C`, `CHECK-PRE/POST`. Causal prefix invariance prevents future observations from leaking into earlier reviews. |
| **Custody Q7–Q9** (pp. 119–120); proposed `17 CFR 240.15c3-6(a)(19), (b)(1)–(2), (c)(2)` (pp. 370–374) | Control locations including `customer omnibus non-security crypto asset account` structures, temporary business-delay provisions, and third-party/smart-contract administrative controls. | [`src/transfer_restriction_reconstruction/omnibus.py`](../src/transfer_restriction_reconstruction/omnibus.py), [`src/transfer_restriction_reconstruction/quantities.py`](../src/transfer_restriction_reconstruction/quantities.py), [`docs/quantity-invariants.md`](quantity-invariants.md), [`docs/quantity-feasibility.md`](quantity-feasibility.md) | `SEC-07A` (partial hold `120` in `500`-unit shared wallet, unattributed at `V=100`, attributed to `CUST_C` at `W=150`; non-additive customer intervals `[L, H]`) and `SEC-07B` (wallet-wide block; `500` restricted total, zero double-counting). |
| **Proposed `17 CFR 240.17a-4(b)(14)` & Footnote 458** (pp. 150, 408); **Custody Q12** (p. 122) | Written policies and procedures for blockchain malfunctions, 51% attacks, hard forks, airdrops, and compliance with lawful orders (*"seizing, freezing, burning or prevention of transfer"*). | [`src/transfer_restriction_reconstruction/finality.py`](../src/transfer_restriction_reconstruction/finality.py), [`docs/finality-policy.md`](finality-policy.md), [`fixtures/extensions/ext_finality_inputs.json`](../fixtures/extensions/ext_finality_inputs.json) | `SEC-08A` (pre-close pending block reverted by reorg before `V`: unfinalized snapshot reads `0` vs. finalized `100`) and `SEC-08B` (pending block finalized at tick `120` after `V=100`: `UNKNOWN` at `V`, amended to `0` at `W=150`). Decouples `scope: "history"` from `scope: "finality"`. |
| **Rule 17a-3 Q1, Q2, Q5** (pp. 144–146); proposed `17 CFR 240.17a-3(a)(1), (a)(4)(vi), (a)(5)(iii), (a)(26)` (pp. 396–398, 405) | Blockchain transaction data elements, late-observed events, and `(a)(26)`: *"A record of compliance with possession or control requirements under § 240.15c3-3 and § 240.15c3-6."* | [`schemas/linked_exception_record.schema.json`](../schemas/linked_exception_record.schema.json), [`docs/data-dictionary.md`](data-dictionary.md), [`docs/record-identity.md`](record-identity.md) | 7-section `linked_exception_record` (`schema_version: "2.0"`) capturing `position_and_custody_ref`, `close_reference`, `effective_time`, `observation_time`, `quantity_and_scope`, `evidence_provenance`, and `disposition_and_corrections`. |
| **Rule 17a-4 Q1–Q2** (pp. 153–154); proposed `17 CFR 240.17a-4(b)(8)(xv)–(xvi), (b)(9), (b)(14), (e)(8)` (pp. 408–409); **Rule 17a-11 Q2** (p. 206) | Preservation of `15c3-3(d)`/`15c3-6(d)` possession-or-control records, detail for net-capital differences, audit-trail immutability, and reproducing historical records with documented changes. | [`src/transfer_restriction_reconstruction/records.py`](../src/transfer_restriction_reconstruction/records.py), [`docs/amendment-integrity.md`](amendment-integrity.md), [`docs/evidence-deltas.md`](evidence-deltas.md), [`docs/conflict-lifecycle.md`](conflict-lifecycle.md) | Append-only JSONL history with `UNKNOWN → AMENDED` links, preserved prior bytes, typed conflict lifecycle (`detected`, `persistent`, `resolved`, `out_of_scope`, `prior_evidence_missing`, `comparison_scope_limited`), and non-suppressed multi-evidence deltas. |
| **Proposed `17 CFR 240.17a-13(b)(1)(ii), (b)(5)`** (pp. 207–209, 419–421) | Quarterly examination, count, and verification of non-security crypto assets, and recording all unresolved differences within 7 business days. | [`docs/evidence-and-states.md`](evidence-and-states.md), [`src/transfer_restriction_reconstruction/explain_text.py`](../src/transfer_restriction_reconstruction/explain_text.py) | Honest abstention (`UNKNOWN`) with explicit reason codes (`MISSING_HISTORY`, `MISSING_CONFIRMATION_TIME`, `UNRESOLVED_ALLOCATION`, `AMBIGUOUS_EVENT_ORDER`) and linked follow-up resolution once evidence arrives. |

---

## 2. Dataset Separation Reminder

Consistent with [`docs/methodology.md`](methodology.md) and [`README.md`](../README.md), the locked synthetic datasets are always reported separately:

1. **Core 9 locked synthetic histories** (`SEC-01A`–`SEC-06C`) — balance only `1/9`, current capacity at `V` `5/9`, bitemporal replay at `V` `8/9` (+ `1` `UNKNOWN`), bitemporal replay at `W` `9/9`.
2. **Unrestricted control** (`CTRL-00`) — all methods report `100`.
3. **Checkpoint extensions** (`CHECK-PRE`, `CHECK-POST`) — pre-close vs. post-close events observed late (`observed_tick=130`) with incomplete coverage at `V=100` (`UNKNOWN`) and complete coverage at `W=150` (`0` vs. `100`).
4. **Omnibus / shared-wallet extensions** (`SEC-07A`, `SEC-07B`) — partial unattributed hold and full wallet-wide block.
5. **Finality / reorganization extensions** (`SEC-08A`, `SEC-08B`) — reverted pending restriction vs. late-finalized restriction.

---

## 3. Upstream Pinned Solidity / EVM Context

Optional offline EVM cross-checks (see [`docs/evm-crosscheck.md`](evm-crosscheck.md)) validate ordinary outbound transfer capacity on two unmodified upstream MIT-licensed snapshots:

- `AATF-DEV/stablecoin-compliance-controls` (`v2.0.0`, commit `7d625d9c0a146072c144ae3d702863f010a826ba`, DOI `10.5281/zenodo.25335255`) — models layered, reversible value-specific holds, wallet blocks, and hash-chained `ComplianceAction` logs.
- `AATF-DEV/racing-the-exploit` (`v1.0`, commit `5a960b378b3b2135de652233758c0dc5fccc36bb`, DOI `10.5281/zenodo.25511484`) — models temporary freezes (`FastGuardian`) that remain transfer-blocking until explicitly expired or rolled back.

Off-chain observation delays, missing history coverage, omnibus customer attribution, and synthetic consensus reorganization timings are modeled exclusively in Python and are not claimed as EVM-executed guarantees.
