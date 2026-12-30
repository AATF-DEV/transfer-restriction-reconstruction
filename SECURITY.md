# Security Policy

This research tool (`0.1.0`) operates **strictly offline** on synthetic data only. It does not handle real wallets, private keys, production RPC endpoints, customer records, or mainnet transactions.

- **Non-destructive execution**: Output and history paths reject symlinks at target, parent, and all higher ancestor components before `resolve()`, plus filesystem/home/project roots, protected source directories, and non-empty directories unless `--create-run-subdir` is explicitly passed. JSONL locking uses persistent non-unlinking advisory lock inodes so pre-existing lock files are never deleted or truncated.
- **Strict parsing**: External JSON and JSONL inputs reject duplicate object keys, `NaN`/`Infinity`, non-integer timestamps, booleans as quantities, and symlink targets.
- **Offline upstream verification**: `evm_crosscheck/run_evm_crosscheck.py` verifies supplied upstream directories against pinned authoritative manifests (`evm_crosscheck/pinned_upstream_manifests.json`), rejects symlinks, path traversals, extra files, and dirty git worktrees, and runs strictly on disposable temp copies.
- Do not pass real keys, credentials, or personally identifiable information into any input CSV/JSON or issue report.
- Report suspected defects privately to the maintainer when a private channel is available. Include the software version and a minimal synthetic example. Keep sensitive details out of public issues.
- No remote telemetry, auto-update, or network calls exist in the core package or CLIs.
