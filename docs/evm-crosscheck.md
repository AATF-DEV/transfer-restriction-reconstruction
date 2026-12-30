# Offline EVM Cross-Check & Upstream Archive Relationship

The Python reconstruction engine has zero runtime dependency on Solidity or Foundry. Separately, `evm_crosscheck/` cross-checks ordinary outbound transfer capacity against two pinned, **unmodified** upstream Solidity repositories:

1. **`AATF-DEV/stablecoin-compliance-controls` (`v2.0.0`)**
   - Commit: `7d625d9c0a146072c144ae3d702863f010a826ba`
   - Software DOI: `10.5281/zenodo.25335255`
   - Compiler: `solc 0.8.28`, `evm_version = "prague"`
   - Pinned snapshot file count: `60` files (manifest `SNAPSHOT.sha256` separate)
   - Cases checked: `SEC-01A`, `SEC-01B`, `SEC-02`, `SEC-03`, `SEC-04`, `SEC-06A` (on-chain state), `SEC-06B` (on-chain state), `CTRL-00`, plus contract fail-closed invariants and `ComplianceAction` log replay.
2. **`AATF-DEV/racing-the-exploit` (`v1.0`)**
   - Commit: `5a960b378b3b2135de652233758c0dc5fccc36bb`
   - Software DOI: `10.5281/zenodo.25511484`
   - Compiler: `solc 0.8.24`
   - Pinned snapshot file count: `20` files (manifest `SNAPSHOT.sha256` separate)
   - Cases checked: `SEC-05`, `CTRL-00`, plus escalation/rollback invariants and `FreezeStatusChanged`/`FastFreeze`/`TempFreezeExpired` log replay.

## Pinned Manifest Integrity Verification

`evm_crosscheck/run_evm_crosscheck.py` does **not** blindly trust whatever lines appear in an input directory's own `SNAPSHOT.sha256`. It cross-verifies every input against the repository's authoritative [`evm_crosscheck/pinned_upstream_manifests.json`](../evm_crosscheck/pinned_upstream_manifests.json) and rejects:

- Empty or truncated manifests (for example a single `LICENSE` line),
- Missing required files or unexpected extra files (in the manifest or on disk),
- Duplicate manifest entries,
- Absolute paths, backslashes, or path traversal (`..`),
- Symlinks as the root directory or anywhere inside the snapshot,
- File digest mismatches (disk vs manifest, disk vs pinned, manifest vs pinned),
- Wrong Git commit SHA or dirty working trees (`git status --porcelain`).

Output directories are prepared non-destructively via `fs_safety.prepare_safe_output_dir` (refusing symlinks at target, parent, or any higher ancestor component, plus non-empty directories unless `--create-run-subdir` is specified).

## Scope Split: EVM vs Python-Only

- **Executed on real offline EVM**: `8` core histories (`SEC-01A`, `SEC-01B`, `SEC-02`, `SEC-03`, `SEC-04`, `SEC-05`, `SEC-06A`, `SEC-06B`) plus `CTRL-00` (verified identically across both P1 and P2).
- **Python-model-only (not executable as pure on-chain state checks)**: `SEC-06C`, off-chain `observed_tick` latency, missing-coverage `UNKNOWN` handling, `SEC-07A/B` omnibus attribution bounds, and `SEC-08A/B` finality/reorganization simulations.

## Independent Measurement Guarantees

- Capacity numbers are measured by invoking `transfer(to, amt)` for every `amt` in `1..100` on isolated `vm.snapshotState()` / `vm.revertToState()` snapshots, checking balance deltas and exact allowed revert selectors, and asserting monotonic outcomes.
- Verbatim native contract logs are emitted separately from synthetic off-chain mapping annotations and test-layer eligibility observations.
- `parity_bridge.py` recomputes Ethereum Keccak-256 (`0x01` padding) hash-chain links and ABI-encoded `paramsHash` preimages in pure Python stdlib before replaying both event sequences through `reconstruct_position`. Forge JSON reports are parsed strictly via `loads_strict_json`.
- Upstream directories are copied to disposable temp directories and tree-hashed before and after execution (including on error), never modifying upstream source trees or `TestBase.sol`.
