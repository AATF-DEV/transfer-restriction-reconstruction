# Verification Architecture and Modes

`verify_all.py` provides explicit verification tiers and 14 independently reported stages.

## Verification Modes

| Mode | Command | Requirement |
|---|---|---|
| **`core`** (partial) | `python3 verify_all.py --mode core --out-dir <DIR>` | Runs Python core, required-tests inventory, 1,000 random histories, schema/semantic checks (stdlib fallback disclosed), CLI, causality, amendments, negatives, and audit regressions. Clearly labeled `core_partial_not_release_candidate`. |
| **`full`** | `python3 verify_all.py --mode full --out-dir <DIR>` | Requires full `jsonschema` Draft 2020-12 validator, repeated-run reproducibility, and wheel/sdist packaging checks. EVM remains optional unless supplied. |
| **`release-candidate`** | `python3 verify_all.py --release-candidate --p1-dir <P1> --p2-dir <P2> --out-dir <DIR>` | **All 14 stages MUST report `PASS`.** Any stage in `FAIL`, `BLOCKED`, or `NOT_RUN` causes overall `FAIL` and exit code `1`. |

## The 14 Stages

1. `source_integrity` — Required files, MIT license and citation metadata, and byte-for-byte sync between top-level `schemas/`, `examples/`, `fixtures/` and `src/transfer_restriction_reconstruction/resources/`.
2. `python_core` — Core 9 histories, `CTRL-00`, `CHECK-PRE/POST`, omnibus, finality, linked exception records, and full unittest suite.
3. `required_tests_inventory` — Enforces the static versioned `tests/required_tests.json` manifest (41 modules, 150 exact full test IDs, zero substring matching, execution callback tracking via `_TrackingTextTestResult`, zero skips/xfails/unexpected successes, zero duplicates, zero load errors, `min_fuzz_histories=1000`, `required_fuzz_seed=20261229`).
4. `random_histories` — Verifies per-trial statistics from `fuzz.py` (`planned_histories`, `started_histories`, `completed_histories`, `failed_histories`, `interrupted_histories`, `master_seed`, `failed_trial_indices`).
5. `schema_validation` — Structural check across examples, reports, and all 16 exception records (with honest engine disclosure).
6. `semantic_validation` — Single-record and full-chain semantic invariants across generated exception records.
7. `cli_verification` — Subprocess checks for `SEC-06C`, `example-input.json`, legacy CSV fixed-clock semantics (`R=99` vs `R=100`), and `--version`.
8. `historical_causality` — Checks evidence visibility and isolation from future observations.
9. `amendment_integrity` — Checks record identity, scope, quantity feasibility, evidence changes and conflict tracking.
10. `negative_tests` — Checks rejection of invalid inputs, inconsistent records and unsafe output paths.
11. `rc_audit_regressions` — Checks regression suites across causality, amendment, conflict, and quantity-feasibility invariants. Stages 8–11 report overlapping subsets of the Python suite defined by `stage_test_map`. Count unique tests once.
12. `evm_crosscheck` — Offline disposable-copy Foundry execution verifying pinned upstream manifests (`P1`: 60 files, `P2`: 20 files), native suites, specialized suites, `9/9` measured parity, and `2/2` native log replays.
13. `reproducibility` — Two independent fresh runs compared byte-for-byte across every file in `business/`.
14. `packaging` — Build a wheel directly from the checkout, verify the MIT license and version, compare the unpacked source distribution with the source files (including CSV examples), compare a rebuilt wheel with the direct build, and test offline installation in an isolated environment.

Every stage reports `status` (`PASS` | `FAIL` | `BLOCKED` | `NOT_RUN`), `exit_code`, `tests_planned`, `tests_executed`, `passed`, `failed`, `skipped`, `evidence_paths`, and `errors`.

## Installed-Wheel Smoke Runs

`reproduce.py --no-tests` is supported strictly for installed-wheel smoke runs where `tests/` is not bundled. It records `Tests: NOT_RUN` honestly and must never be counted as full or release-candidate test acceptance.
