# Evidence Provenance, Status Transitions, and Amendment Chains

## Determination Statuses

- `RESOLVED`: Sufficient consistent visible evidence establishes an exact integer `closing_transfer_capacity` (note: omnibus allocations may still set `escalation_required: true` with `UNRESOLVED_ALLOCATION` while wallet capacity is resolved).
- `UNKNOWN`: Closing capacity is `null` and `escalation_required` is `true`. One or more reason codes explain the gap.
- `AMENDED`: A query explicitly linked to a validated prior record via `--prior-record` or `--history-file` produced a new determination or material evidence delta.

## Canonical Reason Codes

| Code | Meaning | Typical Evidence Needed |
|---|---|---|
| `MISSING_HISTORY` | No `scope: "history"` coverage declaration through `C` visible by `R`, or latest declaration is `complete: false`. | Complete history coverage declaration covering through `C`. |
| `PENDING_FINALITY` | Visible event or required finality assertion through `C` has not reached finality by `R`. | Finalization or reorganization timestamp `<= R`, or complete finality assertion. |
| `UNRESOLVED_ALLOCATION` | Wallet-level restriction amount is known, but customer-level attribution is incomplete. | Custodian attribution confirmation (`attribution_observed_tick <= R`). |
| `CONFLICTING_EVIDENCE` | Conflicting declarations within the same scope, snapshots, finality timestamps, or pending event vs finalized assertion. | Authoritative reconciliation of conflicting sources. |
| `AMBIGUOUS_EVENT_ORDER` | Two or more same-tick events lack complete `order_key` and reordering changes state or legality. | Complete `(block_number, transaction_index, log_index)` keys. |
| `MISSING_CONFIRMATION_TIME` | Explicit finality lifecycle event (`finalized`/`reverted`) lacks an independent non-null timestamp (`finalized_tick` / `reorg_reverted_tick`). | Timestamped confirmation or reversion evidence. |

## Typed Conflicts & Neutral Finality Explanations

In `0.1.0`, every conflict emitted by `visibility.py` carries a typed `conflict_type` (`HISTORY_COVERAGE_CONFLICT`, `FINALITY_COVERAGE_CONFLICT`, `EVENT_FINALITY_CONFLICT`, `SNAPSHOT_CONFLICT`, `ATTRIBUTION_CONFLICT`) alongside `CONFLICTING_EVIDENCE` in `reason_codes` (see [`evidence-deltas.md`](evidence-deltas.md) and [`conflict-lifecycle.md`](conflict-lifecycle.md)).

When finality timestamps are projected strictly to `<= R` and neither is visible:

- `declared_outcome == "pending"` yields `finality_status = "pending"` (`PENDING_FINALITY`) with:
  `"Finality outcome has not been established from evidence available at the review tick."`
- `declared_outcome` in `{"finalized", "reverted"}` yields `finality_status = "missing_confirmation_time"` (`MISSING_CONFIRMATION_TIME`) with:
  `"Independent confirmation or reversion timestamp has not been established from evidence available at the review tick."`

Neither wording reveals any invisible future timestamp or outcome, and neither triggers branch divergence when a future timestamp is added or removed (see [`finality-policy.md`](finality-policy.md)).

## Immutable Append-Only Amendment Chain Rules

See [`amendment-integrity.md`](amendment-integrity.md), [`quantity-invariants.md`](quantity-invariants.md), [`quantity-feasibility.md`](quantity-feasibility.md), [`historical-provenance-validation.md`](historical-provenance-validation.md), [`record-identity.md`](record-identity.md), and [`legacy-history-compatibility.md`](legacy-history-compatibility.md). Both `--prior-record` and `--history-file` enforce strict JSON, full-path symlink checks, structural validation, uniform joint quantity/allocation feasibility (including `AMENDED`), per-record historical provenance timestamp bounds, full 6-dimensional `RecordScope` matching across all ancestors, scope-unique default record IDs, non-suppressed multi-evidence deltas with retained reverted pre-close events, and explicit disclosure of `amendment.prior_verification_scope`. `append_exception_record_with_result` uses a persistent non-unlinking single-writer advisory lock (`flock`), returns the exact persisted canonical record on idempotent retry (including legacy default record IDs and earlier records omitting optional provenance fields), handles empty/LF/CRLF/missing-trailing-newline files without altering prior bytes, re-validates after writing to a sibling temp file, and commits atomically via `os.replace`.
