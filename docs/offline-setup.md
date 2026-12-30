# Offline Setup & Packaging Guide

## 1. Zero-Dependency Source Execution

No package installation or internet access is required for core functionality:

```bash
python3 reproduce.py --out-dir /tmp/trr_out
python3 explain.py --case SEC-06C --close 0 --as-of 100 --format json
```

Note: `reproduce.py` and `verify_all.py` never delete or overwrite existing non-empty output directories; specify a fresh path or pass `--create-run-subdir`.

Tested locally on Python `3.12.16` and `3.14.10`. Minimum supported version: Python `3.10`.

## 2. Optional Dependencies (Draft 2020-12 Validator & Packaging)

To run full Draft 2020-12 structural JSON Schema validation and build wheels/sdists locally:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install ".[dev]"
python3 -m pip check
```

The development extra includes the Draft 2020-12 validator (`jsonschema>=4.20,<5.0`) and the build backend. To install with no network, supply `--no-index --find-links /path/to/wheelhouse` with all dependencies and build requirements available locally.

## 3. Wheel & Sdist Build and Clean-Room Verification

```bash
python3 -m build --no-isolation --outdir dist
python3 -m venv /tmp/trr_wheel_venv
/tmp/trr_wheel_venv/bin/pip install --no-deps --no-index dist/transfer_restriction_reconstruction-0.1.0-py3-none-any.whl
mkdir -p /tmp/trr_empty_cwd
(cd /tmp/trr_empty_cwd && env -u PYTHONPATH /tmp/trr_wheel_venv/bin/trr-explain --version)
(cd /tmp/trr_empty_cwd && env -u PYTHONPATH /tmp/trr_wheel_venv/bin/trr-explain --case SEC-06C --close 0 --as-of 100 --format json)
(cd /tmp/trr_empty_cwd && env -u PYTHONPATH /tmp/trr_wheel_venv/bin/trr-reproduce --out-dir /tmp/trr_empty_cwd/out --no-tests)
```

All schemas, examples, and benchmark fixtures are bundled under `transfer_restriction_reconstruction/resources/` so installed wheels never depend on the source checkout. Note that `--no-tests` is strictly an installed-wheel smoke check and never counts as full acceptance.

## 4. Offline Upstream Snapshots for Release-Candidate EVM Cross-Check

Provide local read-only directories for the pinned commits listed in [`evm-crosscheck.md`](evm-crosscheck.md) along with local `forge` (`v1.10+` tested, e.g., `v1.10.1` / `v1.11.0`) and cached `solc 0.8.28` / `solc 0.8.24`:

```bash
python3 verify_all.py \
  --release-candidate \
  --p1-dir /path/to/p1 \
  --p2-dir /path/to/p2 \
  --out-dir /tmp/trr_rc_verify --create-run-subdir
```

Each snapshot directory is verified against `evm_crosscheck/pinned_upstream_manifests.json` (`P1`: 60 files, `P2`: 20 files), rejecting empty, truncated, tampered, symlinked, or dirty working trees.
