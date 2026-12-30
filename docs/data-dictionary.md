# Data Dictionary & Schemas

Three Draft 2020-12 JSON Schemas are included in `schemas/` (and mirrored inside package resources):

1. [`schemas/position_input.schema.json`](../schemas/position_input.schema.json) — External query input (`schema_version: "1.0"`).
   - Optional property: `finality_policy` (`"event_driven"` | `"require_assertion"`, default `"event_driven"`).
   - `coverage[]` items support `scope`: `"history"` (default) or `"finality"`. Both scopes are strictly partitioned and never cross-satisfy each other.
   - `finality_assertions[]` items represent ledger finality declarations (`scope: "finality"`).
   - Events supplying `finality_outcome`, `finality_at_close`, or `requires_explicit_finality_time: true` opt statically into explicit finality timestamp checking. In `0.1.0`, bare non-null `finalized_tick`/`reorg_reverted_tick` without an explicit finality lifecycle opt-in are rejected by `adapters.py`.
2. [`schemas/reconstruction_report.schema.json`](../schemas/reconstruction_report.schema.json) — Machine-readable report output (`schema_version: "1.0"`, backward-compatible optional extensions).
   - Optional properties: `provenance.finality_policy`, `amendment.prior_verification_scope` (`"single_prior_record_only_ancestors_not_verified"` | `"full_history_chain_verified"` — see [`amendment-integrity.md`](amendment-integrity.md) for verification scope limits), `amendment.evidence_changes` (structured array of attribute-level deltas including optional `evidence_source`, `evidence_scope`, `subject_id`), top-level `conflicts` (typed conflict objects with `conflict_type`, `scope`, `subject_id`, `event_id`, `restriction_id`, `observed_tick`, `detail`), top-level `finality_coverage_status`, `finality_observed_tick`, and `unresolved_historical_conflicts` (with optional `origin_context`, added in `0.1.0`).
3. [`schemas/linked_exception_record.schema.json`](../schemas/linked_exception_record.schema.json) — 7-field linked exception record (`schema_version: "2.0"`, backward-compatible optional extensions).
   - Optional properties under `evidence_provenance`: `finality_coverage_status`, `finality_observed_tick`, `active_conflicts`, `unresolved_historical_conflicts` (with optional `origin_context`, added in `0.1.0`), and under `event_references[]`: `excluded_from_replay`, `exclusion_reason`, plus canonical ordering keys `block_number`, `transaction_index`, `log_index` (added in `0.1.0`).
   - Optional properties under `quantity_and_scope`: `customer_bounds_coverage` (`"complete"` | `"partial"`), `customer_balances` (map of customer name to non-negative integer balance).

## External CSV Formats

### Event CSV
Required columns:
`case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount`

Optional canonical ordering columns (all three required if any is present; non-negative base-10 integers; unique per source):
`block_number,transaction_index,log_index`

Optional provenance column: `source`

### Coverage CSV (Two Strict Formats)
1. **Explicit bitemporal format** (recommended for custom inputs, arbitrary `C`, negative ticks, and finality assertions):
   - Required: `case_id,through_tick,observed_tick,complete` (`complete` in `true|false|yes|no`).
   - Optional: `scope` (`history` | `finality`, default `history`), `source`, `assertion_id`.
2. **Legacy 3-column fixed-clock format** (compatibility with locked benchmark fixtures only):
   - Columns: `case_id,complete_through_C_at_V,complete_through_C_at_W` (values: `yes` or `no`).
   - Always converts using the fixed legacy benchmark clock (`C=0, V=100, W=150`). Query parameters `--close` and `--as-of` are **never** substituted for assertion timestamps.

## Linked Exception Record (7 Domain Sections + `schema_version`)

1. `position_and_custody_ref`: `position_id`, `custody_location_ref`, `network`, `wallet_address`, `asset_identifier`.
2. `close_reference`: `close_tick`, `close_label`, `timezone`.
3. `effective_time`: `effective_tick` (nullable when unknown), `basis`, `finality_status`.
4. `observation_time`: `observed_tick` (nullable when unknown), `review_tick`.
5. `quantity_and_scope`: `position_balance`, `affected_quantity` (confirmed impact, nullable when unknown), `quantity_under_review` (pending/unallocated amount), `scope`, `unallocated_portion`, `capacity_bounds`, `customer_bounds`.
6. `evidence_provenance`: `source_type`, `source_ref`, `coverage_complete_through_C`, `coverage_status`, `verification_method`, `reason_codes`, `event_references` (per-event IDs, ticks, amounts, attribution, finality timestamps).
7. `disposition_and_corrections`: `record_id`, `initial_determination`, `status`, `amended_determination`, `amendment_reason`, `prior_record_id`, `evidence_delta`, `escalation_required`.

## Structural vs Semantic Validation

All external JSON and JSONL inputs pass through `strict_json.py` first (rejecting duplicate keys at any nesting depth and `NaN`/`Infinity`). `schema_validation.py` runs structural Draft 2020-12 checks via `jsonschema.Draft202012Validator` when installed (`mode: "jsonschema_draft_2020_12"`), or a partial stdlib fallback disclosed transparently in `run_metadata/env_info.json` as `mode: "stdlib_structural_subset"` (`full_draft_2020_12_compliant: false`). Semantic and chain checks in `records.py` run independently after structural validation.
