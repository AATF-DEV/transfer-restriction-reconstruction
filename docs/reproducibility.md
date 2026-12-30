# Reproducibility and Output Separation

`0.1.0` strictly separates deterministic business artifacts from run-specific environment telemetry so identical business inputs produce byte-for-byte identical outputs across runs, Python versions, and schema validator engines.

## Output Directory Layout

Every run of `reproduce.py` (or `verify_all.py` under `python_core/`) writes two isolated subdirectories:

```text
<out_dir>/
├── business/
│   ├── actual.csv
│   ├── audit_trail.json
│   ├── comparison.csv
│   ├── control_actual.csv
│   ├── control_audit_trail.json
│   ├── control_comparison.csv
│   ├── extra_actual.csv
│   ├── extra_audit_trail.json
│   ├── extra_comparison.csv
│   ├── ext_finality_actual.json
│   ├── ext_omnibus_actual.json
│   ├── linked_exception_records.jsonl
│   ├── exception_records_summary.json
│   ├── summary.json
│   └── business_SHA256SUMS.txt
└── run_metadata/
    ├── env_info.json
    └── run_log.txt
```

- **`business/`**: Contains deterministic business outputs, summaries, and `business_SHA256SUMS.txt` only. No wall-clock timestamps, absolute paths, Python versions, OS strings, runtime durations, or validator package versions (`validator_version`, `mode`, `full_draft_2020_12_compliant`) are permitted in `business/`.
- **`run_metadata/`**: Explicitly records Python version/implementation, platform, exact command, output directory, elapsed seconds, `schema_validation_engine` (honestly distinguishing `jsonschema_draft_2020_12` from `stdlib_structural_subset`), exit codes, required-tests inventory results, and per-trial fuzz execution statistics.

## Cross-Environment Verification Targets

Reproducibility is checked across five independent comparisons (`verify_all.py` automates item 1; items 2–5 are cross-environment checks):

1. Two fresh directories in the same environment (`repro_run_a` vs `repro_run_b`).
2. Python `3.12.16` vs Python `3.14.10`.
3. Stdlib structural subset mode vs full `jsonschema` Draft 2020-12 mode.
4. Two compatible `jsonschema` versions (`>=4.20,<5.0`), when available offline/cached (otherwise recorded honestly as `BLOCKED`).
5. Source checkout run vs clean-room installed wheel run (`trr-reproduce --no-tests`).

## Independent Wheel and Sdist Checks

`verify_all.py`'s `packaging` stage verifies:

1. Building both `sdist` and `wheel` cleanly with `--no-isolation`.
2. Unpacking the `sdist`, rebuilding a second `wheel`, and comparing program/resource file SHA-256 hashes (excluding build-volatile `RECORD`/`WHEEL`).
3. Installing the wheel offline into a brand-new virtual environment outside the source tree with `PYTHONPATH` cleared and executing imports plus `trr-explain --version` and `SEC-06C` queries from a neutral empty working directory.
