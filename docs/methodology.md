# Methodology & Limitations

## 1. Problem Formulation

This tool (`0.1.0`) studies historical ordinary outbound transfer capacity when:
- Account balances remain unchanged,
- Restrictions (`hold_on`, `block_out`, `eligible`, `release`) activate or lift on a business-effective timeline (`effective_tick`),
- Evidence arrives late on an observation timeline (`observed_tick`),
- History coverage, ledger finality, and omnibus customer attribution can be incomplete or delayed.

All clocks use a single signed integer tick baseline per query. Quantities are non-negative integers. Requests with `as_of < close_at` (`R < C`) are rejected with exit code `2`.

## 2. Explicit Policy & Two-Step Bitemporal Filtering

Every module (`reconstruct_position`, omnibus, finality, text renderer, exception records) shares `visibility.py`:

1. **Explicit pre-committed policy (`P`)**: `finality_policy` (`"event_driven"` | `"require_assertion"`) and `ordering_mode` (`"strict"` | `"legacy_event_id"`) are declared up front and never inferred from future evidence.
2. **Visibility filter (`observed_tick <= R`)**: Excludes every event, coverage declaration, finality assertion, and snapshot observed after `R`. Scrubs per-attribute late fields (`attributed_customer` gated by `attribution_observed_tick <= R`; `finalized_tick` / `reorg_reverted_tick` projected into `VisibleFinalityEvidence` with zero future flags).
3. **Applicability filter (`effective_tick <= C`)**: Applies only visible events effective at or before `C`. Visible post-close events (`effective_tick > C`) are retained in `excluded_events` with reason `effective_after_close`.

**Prefix-invariance guarantee:** See [`temporal-causality.md`](temporal-causality.md) and [`historical-provenance-validation.md`](historical-provenance-validation.md). Changing or removing any evidence observed strictly after `R` leaves the JSON report, text explanation, and linked exception record at `R` identical; imported historical records must satisfy `evidence_observed_tick <= record.observation_time.review_tick`.

## 3. State Transition Rules

Events are ordered by `(effective_tick, order_key, event_id)` where `order_key` is `(block_number, transaction_index, log_index)` (all three present or all omitted; unique per source).

- `hold_on`: positive integer amount, lifetime-unique `restriction_id`, `sum(active_holds) + amount <= initial_balance`.
- `block_out`: null amount, lifetime-unique `restriction_id`. Wallet-wide block overrides capacity to `0` (`restricted_amount = initial_balance`, never double-counted with holds).
- `eligible`: null amount, references an active `block_out`. Records eligibility without lifting the block.
- `release`: null amount, lifts only the specified active hold or block. Unknown or retired IDs fail closed.

In `strict` mode (default for external JSON/CSV inputs), order-sensitive same-tick ties without complete `order_key` produce `UNKNOWN` with `AMBIGUOUS_EVENT_ORDER`.

## 4. Shared-Wallet (Omnibus) Bounds & Joint Quantity Feasibility

See [`quantity-invariants.md`](quantity-invariants.md) and [`quantity-feasibility.md`](quantity-feasibility.md). For a wallet of balance `B` with customer balances summing to `B`:
- Post-close holds (`effective_tick > C`) do not reduce close capacity.
- Unobserved pre-close holds with incomplete history coverage at `R` return `UNKNOWN` (`MISSING_HISTORY`).
- Active unallocated partial hold `H` yields exact wallet capacity `B - H`, unallocated quantity `H`, and per-customer feasible capacity bounds `[max(0, b_i - H), min(b_i, B - H)]` (`upper_bounds_additive: false` because independent upper bounds must not be summed).
- Active wallet-wide block restricts every customer to `[0, 0]` with total restricted quantity `B` (never double-counted).
- All linked exception records enforce `0 <= U <= A <= B`, omnibus-only positive `U`, unconditional `A + C == B` when both are known, `L + U <= B` even when `A` is `null`, and non-empty joint wallet/customer feasible-interval containment regardless of record status (including `AMENDED`).
- Legacy omnibus fixture coverage assumptions apply strictly to the built-in `ext_omnibus` fixture and never propagate to general external JSON inputs.

## 5. Finality, Reorganization & Conflict Lifecycle Rules

See [`finality-policy.md`](finality-policy.md), [`evidence-deltas.md`](evidence-deltas.md), and [`conflict-lifecycle.md`](conflict-lifecycle.md). History coverage (`scope: "history"`), ledger finality (`scope: "finality"`), and customer attribution are evaluated independently. Explicit lifecycle events lacking a visible independent confirmation or reversion timestamp at `R` yield `UNKNOWN` (`MISSING_CONFIRMATION_TIME`) with neutral wording identically whether or not a future timestamp exists. Independent evidence deltas within the same review interval are never suppressed across objects. Conflicts are tracked and diffed by typed `conflict_type` (`HISTORY_COVERAGE_CONFLICT`, `FINALITY_COVERAGE_CONFLICT`, `EVENT_FINALITY_CONFLICT`, `SNAPSHOT_CONFLICT`, `ATTRIBUTION_CONFLICT`), distinguishing `detected`, `persistent`, `resolved`, `out_of_scope`, `prior_evidence_missing`, and `comparison_scope_limited`; reverted pre-close events remain in persisted `event_references` (`excluded_from_replay: true`). Always-pending benchmarks set `true_C = "UNKNOWN"` and are excluded from accuracy and false-positive denominators.

## 6. Limitations

- Synthetic model only; no claim of empirical broker-dealer frequency, financial loss, redeemability, regulatory endorsement, or legal possession/control.
- Post-effective observation assumption (`observed_tick >= effective_tick`); advance notices use optional `notice_tick` metadata.
- Single-asset, single-wallet ordinary outbound path (recipient restrictions, gas, multi-chain bridges, and governance committees are modeled only in separate upstream contract tests).
- JSONL append supports single-writer discipline via advisory locking (`flock`).
- `prior_verification_scope: "full_history_chain_verified"` verifies structural, feasibility, provenance-timestamp, and ancestor-chain rules over the supplied JSONL artifact only; it does not independently attest external source-system truth.
