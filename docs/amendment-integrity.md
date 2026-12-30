# Amendment Integrity and Append-Only History

Linked exception records (`schemas/linked_exception_record.schema.json`, Schema v2.0) preserve the entire review timeline without rewriting prior determinations.

## Unified Validation for `--prior-record` and `--history-file`

Both `cli.py` and `reconstruct_position(...)` apply the same validation contract to caller-supplied prior records:

1. **Strict JSON and full-path safety**: Duplicate object keys, `NaN`/`Infinity`, and symlinks at the target, direct parent, or any higher ancestor component are rejected before `resolve()` or parsing.
2. **Structural Draft 2020-12 schema check**: Rejects missing fields, wrong types, or unexpected properties.
3. **Uniform single-record semantic check** (`validate_record_semantics`, delegating quantity/allocation/feasibility checks to [`quantity-invariants.md`](quantity-invariants.md) and [`quantity-feasibility.md`](quantity-feasibility.md), and provenance timestamp/consistency checks to [`historical-provenance-validation.md`](historical-provenance-validation.md)):
   - `review_tick >= close_tick`, `observed_tick <= review_tick`, and `observed_tick >= effective_tick` (when non-null).
   - Every provenance observation timestamp — `event_references[].observed_tick`, `attribution_observed_tick`, `finality_timestamp_observed`, `finality_observed_tick`, and `active_conflicts[].observed_tick` — must satisfy `<= record.observation_time.review_tick` (never checked only against the later current review tick).
   - Both `initial_determination` and (when non-null) `amended_determination` must be valid non-boolean determinations within `[0, position_balance]` or an allowed status string (`UNKNOWN`, `UNALLOCATED`, `WALLET_BLOCKED_UNATTRIBUTED`, `WALLET_BLOCKED_ATTRIBUTED`).
   - `AMENDED` requires non-null `prior_record_id`, non-empty `amendment_reason`, and non-null `amended_determination`; non-`AMENDED` records may not carry `prior_record_id` or `amended_determination`.
   - Quantity, allocation, and joint shared-wallet feasibility invariants apply **uniformly across all statuses including `AMENDED`**: `0 <= U <= A <= B`, positive `U` requires omnibus context, numeric capacities satisfy `L <= C <= H` with `U in {0, null}` and `A + C == B` unconditionally when `A` is non-null, and shared-wallet bounds must have a non-empty feasible intersection (including `L + U <= B` even when `A` is `null`, and `sum(clo) <= C <= sum(chi) + rem_bal`).
   - No self-reference (`prior_record_id == record_id`).
4. **Full 6-dimensional business scope (`RecordScope`) and unique default IDs ([`record-identity.md`](record-identity.md))**: Every record in a chain — root, intermediate ancestor, and direct prior — must share the exact `(position_id, asset_identifier, custody_location_ref, wallet_address, network, close_tick)` tuple, preserve `initial_determination`, and advance `review_tick` strictly monotonically. Default record IDs incorporate a canonical SHA-256 hex digest of the 6D scope (`EX-<stem>-<12hex>-R<tick>`).
5. **Typed conflict lifecycle & non-suppressed evidence deltas ([`evidence-deltas.md`](evidence-deltas.md), [`conflict-lifecycle.md`](conflict-lifecycle.md))**: Both `reconstruct._evaluate_amendment` and `records.generate_exception_records` use `evidence_deltas.compare_visible_evidence`. Conflicts are tracked strictly by 4-tuple `(conflict_type, scope, normalized_subject_id, restriction_id)` and never assumed resolved merely because they disappear from the current review window. Reverted pre-close events remain in persisted `event_references` (`excluded_from_replay: true`, `exclusion_reason: "reverted_by_reorg"`).
6. **Disclosure of verification scope** (`amendment.prior_verification_scope`):
   - `"single_prior_record_only_ancestors_not_verified"` when only `--prior-record` (or API `prior_record`) is supplied without the full ancestor chain.
   - `"full_history_chain_verified"` when `--history-file` passes structural schema, joint quantity feasibility, historical provenance timestamp/consistency, and 6-dimensional ancestor chain-link checks. **Limitation:** this label describes verification performed on the supplied JSONL artifact; it does **not** independently certify the external real-world truth or completeness of upstream source facts.

When both `--prior-record` and a non-empty `--history-file` are supplied, the explicit prior record must match the latest validated record in `--history-file` for that 6-dimensional sequence.

## Safe Atomic JSONL Append & Persistent Lock Files

`append_exception_record(...)` and `append_exception_record_with_result(...)` guarantee that existing valid records remain byte-for-byte unchanged as the file prefix and pre-existing lock files are never harmed:

- Rejects symlinks at target, direct parent, and all higher ancestor components on both `history_path` and sibling `.<name>.lock` before directory creation or file access.
- Acquires a non-blocking single-writer POSIX advisory lock (`fcntl.flock`) on a **persistent regular lock inode** (`O_CREAT|O_RDWR|O_NOFOLLOW`, falling back to `O_RDONLY|O_NOFOLLOW` if read-only), verifies inode identity before and after locking, never truncates or writes to the lock file, and **never unlinks** it in `finally`. Pre-existing lock files remain byte-for-byte intact and the POSIX `flock`+`unlink` split-inode race is eliminated.
- Strictly parses and validates the entire existing JSONL chain before attempting any write.
- Returns `AppendRecordResult(operation="idempotent_noop", effective_record=<deep copy of existing JSONL row>, created=False, appended=False, idempotent=True)` without modifying the file if an identical (or compatible legacy) record already exists for `(RecordScope, review_tick)`; `cli.py --save-dir` exports `effective_record` (see [`legacy-history-compatibility.md`](legacy-history-compatibility.md)). Conflicting entries at the same tick are rejected.
- Handles empty files, LF, CRLF, and valid files missing a trailing newline safely (inserting `\n` before the new record without altering any prior byte).
- Writes to a sibling temp file, calls `flush()` and `os.fsync()`, verifies exact byte-prefix preservation and full JSONL chain validity on re-read, and commits via atomic `os.replace`. Simulated or real write failures leave the original file intact and remove the temp file.
