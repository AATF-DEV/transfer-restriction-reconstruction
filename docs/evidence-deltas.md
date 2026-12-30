# Evidence Deltas & Typed Conflict Tracking

In `0.1.0`, evidence-change calculation is centralized in [`src/transfer_restriction_reconstruction/evidence_deltas.py`](../src/transfer_restriction_reconstruction/evidence_deltas.py). Reconstruction amendments (`reconstruct._evaluate_amendment`) and batch exception-record generation (`records.generate_exception_records`) share the exact same snapshot-and-diff pipeline.

## 1. Visible Evidence Snapshots

`VisibleEvidenceSnapshot` captures everything strictly visible at a review cutoff `R`:

- History coverage state (`coverage_complete`, `coverage_status`, `coverage_observed_tick`)
- Finality coverage state (`finality_coverage_complete`, `finality_coverage_status`, `finality_observed_tick`)
- Event-level finality summary (`finality_status`), `status`, `effective_determination`, `capacity_bounds`
- All visible pre-close events (`pre_close_events`), **including reverted events** (`excluded_from_replay: true`, `exclusion_reason: "reverted_by_reorg"`)
- Active typed conflicts keyed by 4-tuple `(conflict_type, scope, normalized_subject_id, restriction_id)`, carried-over `unresolved_historical_conflicts`, `historical_pre_close_events`, `historical_conflict_contexts`, and `resolved_snapshot_conflicts` (superseding snapshot readings observed strictly after a prior snapshot conflict)
- Omnibus status, `omnibus_unallocated_qty`, and `review_tick`

Snapshots are built via:

- `snapshot_from_view(...)` — directly from `VisibleEvidenceView` during `reconstruct_position`
- `snapshot_from_result(...)` — from `ReconstructionResult` (used by `generate_exception_records`)
- `snapshot_from_prior_record(..., prior_history=...)` — solely from a validated prior linked exception record and scoped, validated same-sequence ancestors (filtered by 6D `RecordScope` and `review_tick <= prior_record.review_tick`; never reading foreign, future, or unanchored records)

## 2. Typed Conflict Model

Every conflict emitted by `visibility.py` carries a typed `conflict_type` rather than relying on the generic `CONFLICTING_EVIDENCE` reason code:

| `conflict_type` | `scope` | Meaning |
|---|---|---|
| `HISTORY_COVERAGE_CONFLICT` | `history` | Conflicting history coverage declarations covering `close_at` at the latest visible observation tick |
| `FINALITY_COVERAGE_CONFLICT` | `finality` | Conflicting finality coverage assertions covering `close_at` at the latest visible observation tick |
| `EVENT_FINALITY_CONFLICT` | `event_finality` | Conflicting per-event timestamps/declared outcomes, or `pending` event vs. complete finality assertion |
| `SNAPSHOT_CONFLICT` | `snapshot` | Conflicting direct point-in-time snapshots observed at `at_tick == R` |
| `ATTRIBUTION_CONFLICT` | `attribution` | Reserved conflict type for contradictory customer attribution evidence |

`CONFLICTING_EVIDENCE` remains in `reason_codes` for backward compatibility, while `conflicts` (reports) and `evidence_provenance.active_conflicts` (linked exception records) persist the typed conflict entries. Out-of-scope or evidence-missing conflicts persist in optional `unresolved_historical_conflicts` with optional `origin_context`. **A generic `CONFLICTING_EVIDENCE` reason code is never assumed to be a finality conflict.** See [`conflict-lifecycle.md`](conflict-lifecycle.md) for the full lifecycle distinguishing `detected`, `persistent`, `resolved`, `out_of_scope`, `prior_evidence_missing`, and `comparison_scope_limited`.

When comparing against a sparse legacy prior record that lacks `active_conflicts`:

- Provable sources are reconstructed only from explicit status fields (`coverage_status == "conflicting"`, `finality_coverage_status == "conflicting"`, or per-event `finality_status == "conflicting"`).
- If `CONFLICTING_EVIDENCE` appeared with no provable source, `has_untyped_prior_conflict` is set; if it later clears, the delta emits `PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED` honestly rather than fabricating `FINALITY_CONFLICT_RESOLVED`.

## 3. Reverted Pre-Close Event Retention & Canonical Order

In `0.1.0`, `records._derive_event_times` **always retains both**:

- applied pre-close events (`excluded_from_replay: false`), and
- reverted pre-close events (`excluded_from_replay: true`, `exclusion_reason: "reverted_by_reorg"`),

sorted deterministically using canonical `(block_number, transaction_index, log_index)` order when order keys exist (via `canonical_event_sort_key`, persisting those optional fields on `event_references[]`), and falling back to `(effective_tick, observed_tick, event_id)` only when order keys are absent. Subsequent reviews with no new evidence emit `amendment_reason: "none"` and `evidence_delta: ["review_reconfirmed_no_new_pre_close_delta"]`.

## 4. Non-Suppressed Multi-Evidence & Late-Event Reporting

Cross-object delta suppression (`saw_event_fin_confirmed`) is disabled, and newly observed late pre-close events (`curr - prev`) are also inspected for independent timestamped attributes arriving in the same review interval:

- `LATE_PRE_CLOSE_EVENT_OBSERVED` (`evidence_scope="event"`, `observed_tick`) — or `PRIOR_PRE_CLOSE_EVENT_REAPPEARED` when the same event object was already present in an earlier ancestor snapshot and temporarily disappeared during an intermediate review
- plus `FINALITY_CONFIRMED` / `FINALITY_REVERTED` (when `finality_timestamp_observed` is present), `EVENT_FINALITY_CONFLICT_DETECTED` (when `finality_status == "conflicting"`), and `CUSTOMER_ATTRIBUTION_RECEIVED` (when both `attributed_customer` and `attribution_observed_tick` are present).
- Plain legacy late events without independent finality timestamps emit **only** `LATE_PRE_CLOSE_EVENT_OBSERVED`.

This ensures direct (`100 -> 150 -> 160`) and split (`100 -> 120 -> 150 -> 160`) paths report the exact same independent facts with zero duplicates.

Primary change types (joined with `+` into `amendment_reason`):

- `HISTORY_COVERAGE_COMPLETED`, `PRIOR_COVERAGE_SUPERSEDED`, `HISTORY_COVERAGE_STATUS_CHANGED`
- `LATE_PRE_CLOSE_EVENT_OBSERVED`, `PRIOR_PRE_CLOSE_EVENT_REAPPEARED`, `PRIOR_PRE_CLOSE_EVENT_REMOVED`
- `FINALITY_CONFIRMED`, `FINALITY_REVERTED`, `FINALITY_EVIDENCE_UPDATED`
- `FINALITY_COVERAGE_COMPLETED`, `FINALITY_COVERAGE_SUPERSEDED`, `PRIOR_FINALITY_ASSERTION_MISSING`
- `HISTORY_COVERAGE_CONFLICT_DETECTED` / `_RESOLVED` / `_COMPARISON_SCOPE_LIMITED`
- `FINALITY_COVERAGE_CONFLICT_DETECTED` / `_RESOLVED` / `_COMPARISON_SCOPE_LIMITED`
- `EVENT_FINALITY_CONFLICT_DETECTED` / `_RESOLVED` / `_COMPARISON_SCOPE_LIMITED`
- `SNAPSHOT_CONFLICT_DETECTED` / `_RESOLVED` / `_OUT_OF_SCOPE`
- `ATTRIBUTION_CONFLICT_DETECTED` / `_RESOLVED` / `_COMPARISON_SCOPE_LIMITED`
- `PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED`
- `CUSTOMER_ATTRIBUTION_RECEIVED`, `CUSTOMER_ATTRIBUTION_UPDATED`
- `RESTRICTION_AMOUNT_UPDATED`

Secondary summary (does not force `AMENDED` alone): `CAPACITY_BOUNDS_UPDATED`.

When no new substantive evidence arrives between `R_old` and `R_new`, `compare_visible_evidence` returns `changed = False`, `amendment_reason = "none"`, and `evidence_delta = ("review_reconfirmed_no_new_pre_close_delta",)`.
