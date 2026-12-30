# Conflict Lifecycle Semantics

In `0.1.0`, the mere absence of a previously active conflict — or deletion of a conflicting assertion or timestamp — **never** proves that the conflict was resolved, and unresolved historical conflicts persist across intermediate review ticks with their originating context until genuinely resolved on the exact same business object.

## 1. Conflict Lifecycle States

Each typed conflict keyed by 4-tuple `(conflict_type, scope, normalized_subject_id, restriction_id)` follows explicit transitions in [`src/transfer_restriction_reconstruction/evidence_deltas.py`](../src/transfer_restriction_reconstruction/evidence_deltas.py):

| Lifecycle State | `change_type` | `current_status` | Condition |
|---|---|---|---|
| **Detected** | `*_CONFLICT_DETECTED` | `"conflicting"` | Present in current review, absent in prior record |
| **Persistent** | *(no delta emitted)* | `"conflicting"` | Present in both prior and current review |
| **Resolved** | `*_CONFLICT_RESOLVED` | `"resolved"` | Absent in current review **and** genuine superseding corrective evidence on the **same object** (`event_id` and `restriction_id`) was observed (`observed_tick > prior_obs` when `prior_obs` is known) |
| **Out of scope** | `SNAPSHOT_CONFLICT_OUT_OF_SCOPE` | `"out_of_scope"` | Prior `SNAPSHOT_CONFLICT` (`at_tick == R_old`) is outside the current direct-snapshot window (`at_tick == R_new`), and no superseding corrective snapshot was observed; retained in `unresolved_historical_conflicts` |
| **Prior evidence missing** | `EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED` | `"prior_evidence_missing"` | Previously conflicting event, finality timestamp, or complete finality assertion disappeared without superseding corrective proof; retained in `unresolved_historical_conflicts` with `origin_context` |
| **Comparison scope limited** | `*_CONFLICT_COMPARISON_SCOPE_LIMITED` (or `PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED` for untyped legacy priors) | `"comparison_scope_limited"` | Prior conflict is no longer active and no superseding corrective evidence proves resolution; retained in `unresolved_historical_conflicts` |

## 2. Event Finality Conflict Proof Condition

`_evaluate_event_finality_conflict_resolution(...)` is enforced identically in both the per-event diff and typed conflict diff branches. An `EVENT_FINALITY_CONFLICT` resolves **only** when `_same_event_object(...)` matches both `event_id` and `restriction_id` (so confirming `OTHER` on the same `event_id` never resolves `R-DEMO`), **and**:

1. The same event object now carries a finalized or reverted status with an independent `finality_timestamp_observed` strictly greater than `prior_obs` (when known), **or**
2. A prior pending-event-vs-complete-assertion conflict (established from the current prior event or persisted `origin_context`) is reconciled by a superseding `incomplete` finality assertion with `finality_observed_tick > prior_obs`.

Removing a `finality_assertions` declaration emits `EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED` (`current_status="prior_evidence_missing"`, `evidence_observed_tick=null`) and `PRIOR_FINALITY_ASSERTION_MISSING`. Removing a conflicting `finalized_tick` emits `EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED` (`current_status="prior_evidence_missing"`, `evidence_observed_tick=null`).

## 3. Multi-Stage Unresolved Conflict Persistence & Origin Context

- Unresolved non-active conflicts are carried in optional `evidence_provenance.unresolved_historical_conflicts` (`linked_exception_record.schema.json` v2.0) and optional top-level `unresolved_historical_conflicts` (`reconstruction_report.schema.json` v1.0), including optional `origin_context` capturing original `event_type`, `finality_coverage_status`, `restriction_id`, and observation ticks.
- When `--history-file` (or `prior_history`) is supplied, `resolve_validated_prior_history(...)` isolates ancestors strictly to the target 6D `RecordScope` and `review_tick <= prior_record.review_tick`. `collect_prior_unresolved_conflicts(...)` and `snapshot_from_prior_record(...)` recover open conflicts and origin context seamlessly across legacy histories (including chains lacking `origin_context`).
- Split-path example (`100 -> 120 -> 150 -> 160`): tick `100` records an open conflict (`SNAPSHOT_CONFLICT` or `EVENT_FINALITY_CONFLICT`); tick `120` temporarily omits the reading/event/assertion, preserves the conflict and `origin_context` in `unresolved_historical_conflicts`; tick `150` sees the corrective reading/evidence from tick `130`, emits `*_CONFLICT_RESOLVED@tick=130` (and `PRIOR_PRE_CLOSE_EVENT_REAPPEARED` rather than false `LATE_PRE_CLOSE_EVENT_OBSERVED` if a prior event reappears), and clears it; tick `160` emits `"none"`.

## 4. Conflict Types Covered

All five typed conflicts obey the same rule: `HISTORY_COVERAGE_CONFLICT`, `FINALITY_COVERAGE_CONFLICT`, `EVENT_FINALITY_CONFLICT`, `SNAPSHOT_CONFLICT`, and `ATTRIBUTION_CONFLICT`.
