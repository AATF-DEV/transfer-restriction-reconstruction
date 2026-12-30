# Independent Offline EVM Cross-Check

This directory verifies the ordinary outbound transfer capacity model against two pinned, **unmodified** upstream Solidity repositories run strictly offline in disposable temporary copies:

| Source | Repository & Tag | Pinned Commit | Compiler | Scope |
|---|---|---|---|---|
| Paper 1 (`P1`) | `AATF-DEV/stablecoin-compliance-controls` `v2.0.0` | `7d625d9c0a146072c144ae3d702863f010a826ba` | `solc 0.8.28` (`prague`) | `SEC-01A`, `SEC-01B`, `SEC-02`, `SEC-03`, `SEC-04`, `SEC-06A`, `SEC-06B`, `CTRL-00` + contract invariants + `ComplianceAction` log replay |
| Paper 2 (`P2`) | `AATF-DEV/racing-the-exploit` `v1.0` | `5a960b378b3b2135de652233758c0dc5fccc36bb` | `solc 0.8.24` | `SEC-05`, `CTRL-00` + escalation/rollback invariants + `FreezeStatusChanged`/`FastFreeze`/`TempFreezeExpired` log replay |

Out of scope for EVM execution (Python model only): `SEC-06C`, off-chain `observed_tick` latency, `SEC-07A/B` omnibus bounds, and `SEC-08A/B` finality/reorganization simulations.

## Measurement & Provenance Design

- **Exhaustive transfer probing**: Each capacity figure emitted in `SecMeasuredCapacity` is measured by calling `transfer(to, amt)` for every integer `amt` in `1..100` on an isolated `vm.snapshotState()` / `vm.revertToState()` snapshot, asserting balance deltas on success, asserting exact allowed revert selectors on failure (`Restricted(from)` / `InsufficientSpendable` for P1; `Frozen(from)` / `InsufficientBalance` for P2), and enforcing monotonic outcomes.
- **Native logs vs annotations**: `SecNativeComplianceLog`, `SecNativeFreezeLog`, `SecNativeFastFreezeLog`, and `SecNativeExpiredLog` carry verbatim contract log fields. Synthetic off-chain timestamps, preimages, and unexecuted eligibility observations are emitted separately in `SecOffchainMappingAnnotation` and `SecTestEligibilityAnnotation`.
- **Independent Keccak-256 verification**: `parity_bridge.py` uses pure-Python Ethereum Keccak-256 (0x01 padding) to verify P1 hash-chain linkage and ABI-encoded `paramsHash` preimages before replaying both P1 and P2 event sequences through `reconstruct_position`.
- **Read-only upstream protection**: `run_evm_crosscheck.py` verifies `SNAPSHOT.sha256` (or Git commit SHA), records full directory digests before and after execution, and copies both upstream trees into a disposable temporary directory before injecting test files.

## Usage

```bash
python3 evm_crosscheck/run_evm_crosscheck.py \
  --p1-dir /path/to/upstream/p1 \
  --p2-dir /path/to/upstream/p2 \
  --actual-csv /tmp/trr_out/business/actual.csv \
  --control-csv /tmp/trr_out/business/control_actual.csv \
  --out-dir /tmp/evm_crosscheck_out
```

Note: Forge 1.10+/1.11.0 summarizes invariant contracts per contract (`75` tests in P1 under `--mc "Security|Invariants|Tiered|Bridge"`, `142` tests in P2). Earlier versions may count individual invariant functions separately (`89` / `155`). Always compare covered contract/function inventories, not headline totals alone.
