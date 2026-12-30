# Legacy History Compatibility & Consistent Idempotent Export

`0.1.0` preserves append-only compatibility with earlier record formats while guaranteeing that exported record files match the persisted JSONL history byte-for-content.

## 1. The Export Consistency Guarantee

Earlier formats used a shorter default ID (`EX-<stem>-R<tick>`) without a 6-dimensional scope digest. Returning only a status string (`"appended"` or `"idempotent_noop"`) from `append_exception_record(...)` could leave `history.jsonl` untouched with the legacy ID while `cli.py --save-dir` exported the freshly generated object carrying the canonical 6D-digest ID (`EX-<stem>-<12hex>-R<tick>`).

`0.1.0` resolves this via `AppendRecordResult` and `append_exception_record_with_result(...)` in [`src/transfer_restriction_reconstruction/records.py`](../src/transfer_restriction_reconstruction/records.py):

- On `"created"` (new history file): returns `AppendRecordResult(operation="created", effective_record=<new record>, created=True, appended=True, idempotent=False)`.
- On `"appended"` (existing history file): returns `AppendRecordResult(operation="appended", effective_record=<new record>, created=False, appended=True, idempotent=False)`.
- On `"idempotent_noop"`: returns `AppendRecordResult(operation="idempotent_noop", effective_record=<deep copy of existing JSONL row>, created=False, appended=False, idempotent=True)`, so `effective_record` matches the persisted JSONL row (including its `record_id` and historical optional field set).
- `cli.py --save-dir` exports `append_res.effective_record` to `exception_record.json` so both persisted and exported artifacts agree completely.
- `append_exception_record(...)` remains available as a backward-compatible wrapper returning only `operation` (`"created"` | `"appended"` | `"idempotent_noop"`).

## 2. Narrow Compatibility Scope

Idempotent matching treats an incoming record as equivalent to an existing record for `(RecordScope, review_tick)` only when **all substantive fields match** (ignoring only):

1. Legacy default `record_id` format (`EX-<stem>-R<tick>` matching the canonical 6D default format `EX-<stem>-<12hex>-R<tick>` when `active_conflicts` is absent on the existing record).
2. Optional forward-compatible provenance fields absent on older records (`active_conflicts`, `unresolved_historical_conflicts`, `finality_coverage_status`, `finality_observed_tick`, `excluded_from_replay`, `exclusion_reason`, `customer_bounds_coverage`, `customer_balances`, `event_references[].{block_number, transaction_index, log_index}`, and `unresolved_historical_conflicts[].origin_context`). `event_references` are aligned by unique `event_id` when lengths and ID sets match so canonical ordering differences never cause false retry mismatches.

## 3. Guarantees Preserved

- Existing JSONL lines are never rewritten, normalized, or upgraded during idempotent retry.
- Explicit `--prior-record` strict equality checks against the latest history line are **not** relaxed.
- Any substantive difference at the same `(RecordScope, review_tick)` (status, determination, balance, bounds, events, conflicts, or incompatible ID) raises `ChainIntegrityError` (exit code `2`) and writes nothing.
- Mixed-scope and mixed-ID JSONL histories continue to resolve strictly per 6-dimensional `RecordScope`.
