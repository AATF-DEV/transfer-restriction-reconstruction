# Contributing

Use synthetic data in examples and regression tests. For a change to the reconstruction rules, include a small example showing what is known at each review time and the expected result. See [Offline setup](docs/offline-setup.md) to prepare a development environment.

1. Keep the core package, `explain.py`, and `reproduce.py` strictly on the Python standard library (zero required third-party packages).
2. Never hardcode outputs by case ID, file name, or fixed tick constants, and never modify locked expected tables to make tests pass.
3. Never call `shutil.rmtree` on caller-supplied output directories; use `fs_safety.py` helpers.
4. Route all JSON/JSONL parsing through `strict_json.py` so duplicate keys and non-finite constants are rejected consistently.
5. Update `tests/required_tests.json` deliberately when adding/renaming required tests — never auto-generate it at runtime.
6. Preserve upstream Solidity snapshots unmodified; run EVM cross-checks exclusively via disposable copies (`evm_crosscheck/run_evm_crosscheck.py`).
7. Run `python3 verify_all.py --mode full --out-dir /tmp/trr_check` (or `--release-candidate` with pinned `--p1-dir`/`--p2-dir`) and confirm deterministic `business/` outputs match across repeated runs.
