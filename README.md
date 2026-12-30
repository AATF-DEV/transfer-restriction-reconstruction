# transfer-restriction-reconstruction

**Version 0.1.0** · [MIT License](LICENSE) · [Citation](CITATION.cff)

How much could a wallet transfer at closing tick `C`, given only evidence visible by review tick `R`? This offline Python tool reconstructs ordinary outbound capacity under synthetic rules. It explains late events, pending finality, shared-wallet attribution and missing history. When evidence is insufficient, the result can remain `UNKNOWN` until a later review.

The examples use synthetic data. Results do not establish financial loss, redeemability, legal control, regulatory compliance or industry error rates. This project has no regulatory endorsement.

## Five-Minute Walkthrough

Run the examples from the source directory on a POSIX system with `fcntl.flock` (Linux or WSL). Requires Python `3.10+` (locally tested on Python `3.12.16` and `3.14.10`). Core execution and CLIs use the **Python standard library only**.

If you have the wheel, install it in an active virtual environment and use the console commands from any directory.

```bash
python3 -m pip install --no-index --no-deps ./transfer_restriction_reconstruction-0.1.0-py3-none-any.whl
trr-explain --case SEC-06C --close 0 --as-of 100 --format json
```

### 1. Query `SEC-06C` at Review Tick `100` vs `150`

```bash
python3 explain.py --case SEC-06C --close 0 --as-of 100 --format json
python3 explain.py --case SEC-06C --close 0 --as-of 150 --format text
```

- At **`R = 100`**: Only the balance (`100`), a direct point-in-time snapshot (`0`), and incomplete historical coverage (`coverage_complete: false`) are visible. Closing capacity is **`UNKNOWN`** (`null`), escalated with `MISSING_HISTORY`. Future timestamps (`-15`, `130`) and identifiers (`W1`) are completely absent.
- At **`R = 150`**: The block observed at `130` (effective `-15`) and the complete coverage declaration at `150` are visible. Closing capacity resolves to **`0`**.

The same closing tick `0` yields two different determinations because the evidence available at `R = 100` does not justify ruling on closing capacity, whereas by `R = 150` the missing restriction event and complete history coverage have arrived. Both `explain.py` and `reproduce.py` work from **any working directory**.

### 2. Run a Custom JSON Case and Append-Only Amendment Chain

[`examples/custom-position.json`](examples/custom-position.json) (`SYNTH-ALPHA-250`, balance `250`, target close tick `10`):

- Tick `2`: `HOLD-A1` (`60`) effective, observed at tick `5`.
- Tick `8`: `HOLD-A2` (`40`) effective, observed late at tick `40`.
- Tick `20`: release of `HOLD-A1` effective, observed at tick `22` (post-close: must **not** rewrite close tick `10`).
- Coverage at tick `30` is `false`; coverage at tick `50` is `true`. A direct snapshot at tick `30` reads `250`.

```bash
workdir=$(mktemp -d)
python3 explain.py --input examples/custom-position.json --close 10 --as-of 30 --format json --history-file "$workdir/alpha.jsonl" --record-id EX-ALPHA-30
python3 explain.py --input examples/custom-position.json --close 10 --as-of 45 --format text --history-file "$workdir/alpha.jsonl" --record-id EX-ALPHA-45
python3 explain.py --input examples/custom-position.json --close 10 --as-of 50 --format text --history-file "$workdir/alpha.jsonl" --record-id EX-ALPHA-50
```

- At tick `30`: `UNKNOWN` (`MISSING_HISTORY`), current snapshot `250`, zero mention of `HOLD-A2`.
- At tick `45`: `AMENDED` (still `UNKNOWN` because coverage is incomplete), now includes `HOLD-A2` (`observed=40`), `current_transfer_capacity` is `null` (tick-30 snapshot is **not** reused).
- At tick `50`: `AMENDED` -> closing capacity **`150`** (`250 - 60 - 40`), with the tick-20 release listed under `excluded_events`. Prior JSONL lines remain byte-for-byte unchanged (even if an existing valid JSONL file lacks a trailing newline).

### 3. Key Terms

| Term | Meaning |
|---|---|
| **Target closing time (`C`)** | Historical tick whose ordinary outbound transfer capacity is being evaluated (`close_at`). |
| **Review cutoff (`R`)** | Latest observation tick permitted in the determination (`as_of`, must satisfy `R >= C`). |
| **Effective time** | Tick at which a restriction event takes effect on the ledger (`effective_tick`). |
| **Observation time** | Tick at which an event, attribute, assertion, or snapshot became known (`observed_tick`). |
| **History coverage** | Independent declaration (`scope: "history"`) stating whether event history through `C` is complete. |
| **Finality evidence** | Independent declaration (`scope: "finality"` or per-event confirmation/reversion timestamp) establishing settlement finality; never conflated with history coverage. |
| **Customer attribution** | Mapping of an active shared-wallet (omnibus) restriction to a customer; never implies history completeness. |
| **Current snapshot** | Point-in-time read-only reading at exactly `at_tick == R` (`observed_tick <= R`); never reused across later ticks and never proves closing capacity. |
| **Historical capacity** | Reconstructed ordinary outbound transfer capacity at `C` using only evidence visible by `R` (`null` when unresolved). |
| **Confirmed restricted quantity** | Units demonstrably restricted at `C` from visible, resolved, attributed evidence. |
| **Quantity under review** | Units whose closing status or customer allocation cannot yet be established at `R`. |
| **`UNKNOWN`** | Honest abstention when visible evidence is missing, incomplete, pending, ambiguous, or conflicting. |
| **`AMENDED`** | Linked follow-up record referencing a validated prior record at a strictly later review tick (`R_new > R_old`). |

## Safe Output Directories & Verification Modes

`0.1.0` **never** recursively deletes or silently overwrites pre-existing directories or files:

- `--out-dir`, `--save-dir`, and `--history-file` reject symlinks at the target, direct parent, and all higher ancestor components *before* `resolve()`, plus filesystem roots, home directory, project roots, and protected source subdirectories (`src/`, `tests/`, `schemas/`, `fixtures/`, `examples/`, `docs/`, `evm_crosscheck/`).
- JSONL locking uses persistent non-unlinking advisory lock inodes (`fcntl.flock`), so pre-existing lock files are never deleted or truncated.
- Default record IDs incorporate a deterministic canonical SHA-256 hex digest of the full 6-dimensional business scope (`EX-<stem>-<12hex>-R<tick>`), helping distinguish distinct networks, wallets, custody locations, assets, or close ticks (see [`docs/record-identity.md`](docs/record-identity.md)). Idempotent retries return and export the exact existing canonical history record without rewriting prior JSONL bytes (see [`docs/legacy-history-compatibility.md`](docs/legacy-history-compatibility.md)).
- `prior_verification_scope: "full_history_chain_verified"` certifies that structural schema, joint quantity feasibility, historical provenance timestamps, and ancestor scope/chain-link checks passed across the supplied JSONL file — it does **not** independently verify external real-world truth of source facts.
- Pass `--create-run-subdir` to `reproduce.py`, `verify_all.py`, or `run_evm_crosscheck.py` to allocate a unique timestamped child directory inside an existing directory without touching sibling files.

The core check runs without installing dependencies. For full verification or release acceptance, set up a development environment from the source directory first.

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install ".[dev]"
```

Choose a fresh output directory for each run. The third command also needs the [pinned local snapshots and Solidity tools](docs/offline-setup.md).

```bash
# 1. Core partial verification (stdlib OK; NOT release-candidate acceptance)
python3 verify_all.py --mode core --out-dir /tmp/trr_core

# 2. Full verification without mandatory offline EVM snapshots
python3 verify_all.py --mode full --out-dir /tmp/trr_full

# 3. Release-candidate verification (ALL 14 stages MUST PASS; any FAIL/BLOCKED/NOT_RUN fails overall)
python3 verify_all.py --release-candidate --p1-dir /path/to/p1 --p2-dir /path/to/p2 --out-dir /tmp/trr_rc
```

`reproduce.py` separates deterministic outputs in `<out_dir>/business/` from environment information in `<out_dir>/run_metadata/`. For `verify_all.py`, look under `<out_dir>/python_core/` for those two directories.

## Exit Codes & Input Strictness

- `--case` and `--input` are mutually exclusive; `--version` prints `0.1.0`.
- JSON parsers strictly reject **duplicate object keys** at any nesting depth and non-finite constants (`NaN`, `Infinity`, `-Infinity`), booleans as quantities, floats as ticks, negative quantities, infeasible shared-wallet bounds, future provenance timestamps on historical records, and bare non-null finality timestamps without an explicit finality lifecycle opt-in.
- CSV coverage loaders support both the legacy 3-column fixed-clock format (`C=0, V=100, W=150` — query times are **never** substituted as observation times) and the explicit bitemporal format (`case_id,through_tick,observed_tick,complete[,scope,source,assertion_id]`).
- Exit `0`: valid query completed (including `UNKNOWN` determinations).
- Exit `2`: input contract, duplicate key, strict type, symlink, non-empty directory, provenance timestamp, quantity feasibility, or record-chain integrity error (no partial output or history write).
- Exit `1`: unexpected runtime failure or failed verification gate.

## What Python vs. EVM vs. Synthetic Assumptions Validate

| Layer | What Is Validated | What Is Not Claimed |
|---|---|---|
| **Offline Solidity/EVM (`evm_crosscheck/`)** | Actual contract execution, `transfer(1..100)` capacity probes on unmodified pinned P1 (`v2.0.0`, solc `0.8.28`) & P2 (`v1.0`, solc `0.8.24`) snapshots, native log replay with Ethereum Keccak-256 verification. | Does not verify off-chain observation delays, missing history coverage, omnibus customer attribution, or synthetic consensus reorg timings. |
| **Python Model (`src/`)** | Bitemporal visibility filtering, strict causal prefix invariance, unified quantity/allocation feasibility, provenance timestamp validation, typed conflict lifecycle & non-suppressed evidence-delta tracking, finality/reorg policy gating, shared-wallet customer bounds, scope-unique record identity, idempotent legacy export, and CLI/schema consistency. | Does not simulate real production blockchains, custody APIs, or mainnet RPC feeds. |
| **Synthetic Assumptions** | Abstract signed integer ticks, custom evidence arrival timestamps, single-asset/single-wallet scenarios, and fixed benchmark cases (`SEC-01A`–`SEC-08B`, `CTRL-00`). | Must not be generalized as empirical industry error rates, legal conclusions, or financial-loss metrics. |

## Benchmark Summary (Locked Datasets Kept Separate)

- **Core 9 locked synthetic histories** (`SEC-01A`–`SEC-06C`): Balance only = `1/9`, Current capacity at `V` = `5/9`, Historical replay at `V` = `8/9` (+ `1` `UNKNOWN`), Historical replay at `W` = `9/9`.
- **Unrestricted control** (`CTRL-00`): separate table, all methods `100`.
- **Extensions & checkpoints** (strictly separated): `CHECK-PRE`/`CHECK-POST`, omnibus (`SEC-07A/B`), finality/reorg (`SEC-08A/B`).

## Documentation

- [`docs/methodology.md`](docs/methodology.md) — Bitemporal replay, omnibus bounds, finality policies, and limitations.
- [`docs/data-dictionary.md`](docs/data-dictionary.md) — Input JSON/CSV, report JSON, and 7-field linked exception record schemas.
- [`docs/evidence-and-states.md`](docs/evidence-and-states.md) — Evidence provenance, reason codes, typed conflicts, and state transitions.
- [`docs/quantity-invariants.md`](docs/quantity-invariants.md) — Unified quantity definitions (`B`, `C`, `A`, `U`, `Q`, `[L, H]`), allocation rules, and status invariants.
- [`docs/quantity-feasibility.md`](docs/quantity-feasibility.md) — Joint shared-wallet feasible-interval intersection contract and customer-coverage semantics.
- [`docs/temporal-causality.md`](docs/temporal-causality.md) — Formal causal visibility contract, prefix invariance, and cross-entry consistency.
- [`docs/historical-provenance-validation.md`](docs/historical-provenance-validation.md) — Per-record historical observation timestamp upper bounds and provenance consistency rules.
- [`docs/finality-policy.md`](docs/finality-policy.md) — Explicit finality policy, prefix-invariant timestamp projection, neutral explanations, and scope isolation.
- [`docs/evidence-deltas.md`](docs/evidence-deltas.md) — Visible evidence snapshots, non-suppressed multi-evidence deltas, reverted-event retention, and delta taxonomy.
- [`docs/conflict-lifecycle.md`](docs/conflict-lifecycle.md) — Conflict lifecycle states (`detected`, `persistent`, `resolved`, `out_of_scope`, `prior_evidence_missing`, `comparison_scope_limited`).
- [`docs/record-identity.md`](docs/record-identity.md) — Deterministic 6D-scope default `record_id` scheme and scope matching.
- [`docs/legacy-history-compatibility.md`](docs/legacy-history-compatibility.md) — Legacy record compatibility and consistent idempotent export semantics.
- [`docs/amendment-integrity.md`](docs/amendment-integrity.md) — Atomic locked JSONL append, `full_history_chain_verified` scope, and unified prior-record validation.
- [`docs/reproducibility.md`](docs/reproducibility.md) — Deterministic `business/` vs `run_metadata/` separation and packaging checks.
- [`docs/verification.md`](docs/verification.md) — 14-stage verifier, static required-tests inventory, fuzz stats, and pinned upstream manifests.
- [`docs/evm-crosscheck.md`](docs/evm-crosscheck.md) — Pinned Solidity archives, manifest verification, and measurement methodology.
- [`docs/offline-setup.md`](docs/offline-setup.md) — Offline installation, wheel/sdist checks, and optional dependencies.
- [`docs/sec-s7-2026-41-mapping.md`](docs/sec-s7-2026-41-mapping.md) — Neutral crosswalk between synthetic benchmarks, schemas, and SEC File No. `S7-2026-41` (`34-107081`, 536 pp.).

## Package & Metadata

- Python `>=3.10` (verified locally on `3.12.16` and `3.14.10`).
- Zero required core dependencies; optional `[schema]` installs `jsonschema>=4.20,<5.0` for full Draft 2020-12 compliance. Without `jsonschema`, validation transparently reports `mode: "stdlib_structural_subset"`.
- Author: **Meng Wang** (`ORCID 0009-0008-6248-7965`), see [`CITATION.cff`](CITATION.cff).
