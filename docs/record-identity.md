# Canonical Record Identity & Legacy Compatibility

In `0.1.0`, default `record_id` generation for linked exception records (`build_exception_record(..., record_id=None)`) incorporates a deterministic canonical digest of the full 6-dimensional `RecordScope` (`position_id`, `asset_identifier`, `custody_location_ref`, `wallet_address`, `network`, `close_tick`).

## 1. Format

```text
EX-<safe_stem>-<12hex>-R<review_tick>
```

- `<safe_stem>`: `position_id` with an optional leading `"POS-"` stripped and contiguous whitespace normalized to `"_"`.
- `<12hex>`: First 12 lowercase hexadecimal characters of SHA-256 over the UTF-8 canonical JSON array:
  ```json
  [
    "position_id",
    "asset_identifier",
    "custody_location_ref",
    "wallet_address",
    "network",
    close_tick
  ]
  ```
  serialized with `ensure_ascii=False, separators=(",", ":")`.
- `R<review_tick>`: Signed integer review tick (or caller-supplied `label_suffix`).

## 2. Guarantees

- **Scope matching** uses all six business fields. The 12 hexadecimal digits are a short identifier with no guarantee of global uniqueness. An explicit `--record-id` can be used when needed.
- **No delimiter ambiguity**: Canonical JSON array encoding prevents collisions such as `("a|b", "c")` vs. `("a", "b|c")`, and handles non-ASCII characters and spaces cleanly.
- **Deterministic and environment-independent**: Uses `hashlib.sha256` only — never Python `hash()` (salted per process), random UUIDs, wall-clock timestamps, OS paths, working directories, or future evidence.
- **Explicit `--record-id` preserved**: Caller-supplied `--record-id` values continue to be honored verbatim (and still enforce global uniqueness inside a record set).

## 3. Backward Compatibility with Legacy Histories

See [`legacy-history-compatibility.md`](legacy-history-compatibility.md) for the full `AppendRecordResult` and idempotent export contract:

- **Built-in fixture batch records**: `records.generate_exception_records` continues to assign explicit fixture IDs (`EX-<case_id>-V` / `EX-<case_id>-W`) so external acceptance checks referencing `EX-SEC-06C-V`, `EX-SEC-06C-W`, `EX-SEC-04-V`, and `EX-SEC-06A-V` remain unchanged.
- **Continuing legacy JSONL histories**: Appending a new review (`R_new > R_old`) onto a legacy JSONL file whose root carries the older default ID (`EX-<stem>-R<old>`) links `prior_record_id` cleanly to the legacy ID and passes 6D scope verification.
- **Consistent idempotent export**: Re-running the same input at the same `(6D scope, review_tick)` with default IDs against a legacy record carrying `EX-<stem>-R<tick>` (or an earlier record missing only optional provenance fields) returns `AppendRecordResult(operation="idempotent_noop", effective_record=<deep copy of existing JSONL row>, created=False, appended=False, idempotent=True)`. `cli.py --save-dir` exports `effective_record` so `saved/exception_record.json` matches the persisted JSONL row exactly without altering prior bytes. Any substantive difference still raises `ChainIntegrityError`.
