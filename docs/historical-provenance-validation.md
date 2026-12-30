# Historical Provenance Timestamp & Consistency Validation

In `0.1.0`, imported linked exception records (`--prior-record`, `--history-file`, `validate_record_semantics`, `validate_record_set`, `resolve_validated_prior_history`, and `append_exception_record*`) are validated against **the record's own review tick** and checked for **full bidirectional provenance-state consistency**, never merely the caller's later current review tick.

## 1. Per-Field Temporal Contract

Let `R_rec = record.observation_time.review_tick` and `C_rec = record.close_reference.close_tick`.

| Field | Semantic Role | Required Inequality |
|---|---|---|
| `close_reference.close_tick` | Target historical closing tick | `C_rec <= R_rec` |
| `effective_time.effective_tick` | Fact effective tick (nullable) | `<= observed_tick` (when both non-null) and `<= R_rec` |
| `observation_time.observed_tick` | Primary observation tick | `<= R_rec` |
| `event_references[].effective_tick` | Event effective tick | `<= event_references[].observed_tick` |
| `event_references[].observed_tick` | Event arrival tick | `<= R_rec` |
| `event_references[].block_number`, `transaction_index`, `log_index` | Optional canonical log ordering tuple | All three non-negative integers when any is present; unique per `(source, order_key)` |
| `event_references[].attribution_observed_tick` | Customer attribution arrival tick (nullable) | `<= R_rec` (and requires non-null `attributed_customer`) |
| `event_references[].finality_timestamp_observed` | Per-event finality/reversion arrival tick (nullable) | `<= R_rec` (when non-null) |
| `evidence_provenance.finality_observed_tick` | Finality coverage assertion arrival tick (nullable) | `<= R_rec` (required non-null when `finality_coverage_status` in `{"complete", "incomplete", "conflicting"}`) |
| `evidence_provenance.active_conflicts[].observed_tick` | Active conflict observation tick (nullable) | `<= R_rec` (required non-null for history, finality, event-finality, and snapshot conflicts) |
| `evidence_provenance.unresolved_historical_conflicts[].observed_tick` | Out-of-scope unresolved conflict observation tick (nullable) | `<= R_rec` (same entry contract as `active_conflicts`, plus optional `origin_context` timestamp checks and zero overlap with `active_conflicts`) |

Valid negative ticks (e.g., `-15 <= -10 <= 0`) remain allowed.

## 2. Bidirectional Internal Consistency Rules

Implemented in `validate_provenance_timestamps_and_consistency(...)` in [`src/transfer_restriction_reconstruction/records.py`](../src/transfer_restriction_reconstruction/records.py):

- **Coverage**: `coverage_complete_through_C == "yes"` `<=>` `coverage_status == "complete"`; `coverage_status in {"missing", "incomplete"}` `<=>` `"MISSING_HISTORY" in reason_codes`.
- **Finality coverage**: `finality_coverage_status in {"missing", "not_declared"}` cannot carry a non-null `finality_observed_tick`; `{"complete", "incomplete", "conflicting"}` requires a non-null integer `finality_observed_tick <= R_rec`; `{"incomplete", "missing"}` requires `"PENDING_FINALITY" in reason_codes`.
- **Per-event finality `<=>` summary `<=>` reason codes**:
  - `"missing_confirmation_time"` in pre-close `event_references` `<=>` `"MISSING_CONFIRMATION_TIME" in reason_codes`; `effective_time.finality_status == "missing_confirmation_time"` requires both.
  - `"pending"` in pre-close `event_references` `=>` `"PENDING_FINALITY" in reason_codes` (and reverse when `finality_coverage_status` is present).
  - `"conflicting"` in pre-close `event_references` `=>` `"CONFLICTING_EVIDENCE" in reason_codes` and `effective_time.finality_status == "conflicting"`.
  - `effective_time.finality_status == "reverted"` requires non-empty all-reverted pre-close `event_references`.
  - `effective_time.finality_status == "finalized"` cannot coexist with pending/conflicting/missing-confirmation-time pre-close events, incomplete/conflicting finality coverage, or all-reverted pre-close events.
- **Active conflicts `<=>` status & reason codes** (when `active_conflicts` key is present):
  - `"CONFLICTING_EVIDENCE" in reason_codes` `<=>` `len(active_conflicts) > 0`.
  - `HISTORY_COVERAGE_CONFLICT in active_conflicts` `<=>` `coverage_status == "conflicting"` (with `coverage_complete_through_C == "no"` and `subject_id == "close:<C_rec>"`).
  - `FINALITY_COVERAGE_CONFLICT in active_conflicts` `<=>` `finality_coverage_status == "conflicting"` (with `subject_id == "close:<C_rec>"`).
  - `EVENT_FINALITY_CONFLICT` event IDs in `active_conflicts` must match the exact set of pre-close events that are `"conflicting"` or `"pending"` under `finality_coverage_status == "complete"`.
- **Blocking states vs. determinations**: Any blocking reason code (`MISSING_HISTORY`, `PENDING_FINALITY`, `CONFLICTING_EVIDENCE`, `AMBIGUOUS_EVENT_ORDER`, `MISSING_CONFIRMATION_TIME`), incomplete coverage, pending/conflicting/missing-confirmation-time finality, or non-empty `active_conflicts` requires `effective_determination(record) == "UNKNOWN"`. (Immutable non-`AMENDED` link checks for stray `amended_determination`/`prior_record_id` execute first in `validate_record_semantics` so chain-link errors stay `ChainIntegrityError`.)
- **Conflict identity, arrays & exclusions**: Both `active_conflicts` and `unresolved_historical_conflicts` share `_validate_conflict_entry(..., close_tick=C_rec)`, returning normalized 4-tuple keys `(conflict_type, scope, normalized_subject_id, restriction_id)`. Contradictory `event_id`/`subject_id`, mismatched `restriction_id` vs. `event_references`, malformed `origin_context` (including future timestamps `> R_rec`), duplicate conflict keys, and overlaps between `active_conflicts` and `unresolved_historical_conflicts` are rejected. `excluded_from_replay`, `exclusion_reason`, and `attribution_observed_tick` consistency checks remain enforced.
- **Shared API/CLI history isolation**: `resolve_validated_prior_history(...)` validates `prior_record` and `prior_history`, filters strictly to the target 6D `RecordScope` and `review_tick <= prior_record.observation_time.review_tick`, rejects conflicting same-tick records, walks `prior_record_id` links back to the root, and rejects disconnected/forked same-scope records. Both CLI and `reconstruct_position(...)` share this single path.

## 3. Legacy Compatibility & Non-Destructive Rejection

- Sparse legacy records that **omit** optional fields (`finality_coverage_status`, `finality_observed_tick`, `active_conflicts`, `unresolved_historical_conflicts`, `excluded_from_replay`, `block_number`/`transaction_index`/`log_index`, or `origin_context`) remain readable with explicit comparison scope limitations.
- Records that **explicitly supply** a violating, contradictory, or future-dated field are **rejected immediately** (exit code `2`) before delta comparison or any JSONL append, leaving the original history file byte-for-byte intact.
