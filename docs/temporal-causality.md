# Temporal Causality and Prefix Invariance

`transfer-restriction-reconstruction` (`0.1.0`) enforces a strict causal invariant across every reconstruction layer (Python API, built-in cases, JSON CLI, CSV CLI, installed wheel CLI, and linked exception records).

## Causal Contract

Let:

- `C` = target closing tick (`close_at`)
- `R` = review cutoff tick (`as_of`, requiring `R >= C`)
- `H` = complete raw evidence history supplied to the engine
- `Visible(H, R)` = evidence actually known at or before `R`
- `P` = explicit pre-committed policy applicable at `R` (for example `finality_policy` and `ordering_mode`)

Whenever two inputs share the same position metadata, closing tick `C`, explicit policy `P`, and identical visible evidence `Visible(H1, R) == Visible(H2, R)`, the engine must satisfy:

```text
Reconstruct(H1, C, R, P) == Reconstruct(H2, C, R, P)
```

This equality applies to closing capacity, status, reason codes, `evidence_needed`, `finality_detail`, typed `conflicts`, verification method, text reports, and linked exception records.

## Evaluation Pipeline

```text
Raw evidence
    -> Explicit policy applicable at R (never inferred from post-R entries)
    -> Evidence visible at R (observed_tick <= R; per-attribute timestamp projection into VisibleFinalityEvidence)
    -> Evidence applicable to C (effective_tick <= C; post-close kept in excluded_events)
    -> Historical reconstruction (replay + omnibus bounds + ambiguity checks)
    -> Explanation, typed conflicts, and linked exception record
```

## Specific Guarantees

1. **No policy back-inference from future declarations**: Adding a future `finality_assertions[]` entry with `observed_tick > R` never switches the review at `R` from `"event_driven"` to `"require_assertion"` or alters `provenance.verification_method`.
2. **No future finality outcome or existence leakage**: `project_event_finality_at_as_of` strips all timestamps `> R` and emits no `has_future_fin` / `has_future_reorg` flags. Explicit `"finalized"`/`"reverted"` events with no visible timestamp always emit `missing_confirmation_time` with identical neutral wording (`NEUTRAL_MISSING_FINALITY_TIME_DETAIL`), whether a future timestamp is omitted, `null`, or `> R`. `"pending"` events with no visible timestamp emit `pending` with identical neutral wording (`NEUTRAL_PENDING_FINALITY_DETAIL`).
3. **No conflict suppression or synthesis by future finality/reorg timestamps**: `determine_event_finality` consumes only `VisibleFinalityEvidence`. An invisible future `reorg_reverted_tick > R` never erases a visible `pending` vs `finalized_tick <= R` conflict, and an invisible future `finalized_tick > R` / `reorg_reverted_tick > R` never turns `missing_confirmation_time` into `CONFLICTING_EVIDENCE` against `fin_cov_complete=True`.
4. **No forged CSV observation timestamps**: Legacy 3-column CSVs (`case_id,complete_through_C_at_V,complete_through_C_at_W`) convert strictly to fixed clock ticks (`C=0, V=100, W=150`), never copying user query parameters into `through_tick` or `observed_tick`. Explicit bitemporal CSVs carry authentic per-row timestamps.
5. **Systematic prefix-invariance verification**: `tests/test_rc2_causality_and_finality.py`, `tests/test_rc3_temporal_conflicts.py`, and `tests/test_rc4_temporal_prefix_invariance.py` systematically verify prefix invariance across outcome, confirmation-time, reversion-time, finality-policy, finality-coverage, and history-coverage combinations across ticks `0, 49, 50, 69, 70, 71, 99, 100, 129, 130, 131, 149, 150`.
6. **Cross-entry consistency**: `tests/test_rc2_entry_consistency_and_prior.py` verifies identical semantic outputs across Python API, built-in case, external JSON CLI, legacy/explicit CSV CLI, and exception records over ticks `0, 1, 50, 99, 100, 101, 120, 129, 130, 149, 150, 151` and non-default negative ticks/balances.
7. **Per-record historical provenance timestamp validation**: Every imported prior or ancestor record must satisfy `evidence_observed_tick <= record.observation_time.review_tick` across all provenance timestamp fields (`event_references`, `attribution_observed_tick`, `finality_timestamp_observed`, `finality_observed_tick`, `active_conflicts[].observed_tick`), even when `evidence_observed_tick <= current_review_tick`. See [`historical-provenance-validation.md`](historical-provenance-validation.md).
