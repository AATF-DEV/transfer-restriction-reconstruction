#!/usr/bin/env python3
"""Unified local verification orchestrator with 14 independent stages.

Verification modes:
- core              : core/unit/causality/amendment/negative/audit-regression/schema/semantic/CLI checks
- full              : adds required full Draft 2020-12 schema validator, reproducibility, and packaging
- release-candidate : ALL 14 stages MUST be PASS (any FAIL/BLOCKED/NOT_RUN yields overall FAIL, exit 1)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction import __version__  # noqa: E402
from transfer_restriction_reconstruction.adapters import (  # noqa: E402
    evaluate_csv_dataset,
    get_resource_root,
    load_position_input_json,
)
from transfer_restriction_reconstruction.errors import TRRError  # noqa: E402
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.fs_safety import prepare_safe_output_dir  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.reconstruct import reconstruct_position  # noqa: E402
from transfer_restriction_reconstruction.records import (  # noqa: E402
    generate_exception_records,
    validate_record_set,
)
from transfer_restriction_reconstruction.runner import (  # noqa: E402
    load_required_tests_manifest,
    run_reproduction,
    sha256_file,
)
from transfer_restriction_reconstruction.schema_validation import (  # noqa: E402
    load_schema,
    validate_structural,
)
from transfer_restriction_reconstruction.strict_json import load_strict_json_file, loads_strict_json  # noqa: E402

ALL_14_STAGES = (
    "source_integrity",
    "python_core",
    "required_tests_inventory",
    "random_histories",
    "schema_validation",
    "semantic_validation",
    "cli_verification",
    "historical_causality",
    "amendment_integrity",
    "negative_tests",
    "rc_audit_regressions",
    "evm_crosscheck",
    "reproducibility",
    "packaging",
)


def _stage(
    *,
    status: str,
    exit_code: Optional[int],
    tests_planned: Any = "N/A",
    tests_executed: Any = "N/A",
    passed: Any = "N/A",
    failed: Any = "N/A",
    skipped: Any = "N/A",
    evidence_paths: Optional[List[str]] = None,
    errors: Optional[List[str]] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "status": status,
        "exit_code": exit_code,
        "tests_planned": tests_planned,
        "tests_executed": tests_executed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "evidence_paths": list(evidence_paths or []),
        "errors": list(errors or []),
    }
    if details:
        out["details"] = details
    return out


def _run_targeted_test_modules(modules: List[str], *, label: str) -> Dict[str, Any]:
    """Run specific unittest modules in-process without altering outer fuzz totals."""
    import io

    from transfer_restriction_reconstruction.fuzz import pop_fuzz_bucket, push_fuzz_bucket

    tests_dir = ROOT / "tests"
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    load_errors: List[str] = []
    if str(tests_dir) not in sys.path:
        sys.path.insert(0, str(tests_dir))
    for mod in modules:
        mod_file = tests_dir / f"{mod}.py"
        if not mod_file.is_file():
            load_errors.append(f"MISSING_MODULE:{mod}")
            continue
        sub = loader.loadTestsFromName(mod)
        suite.addTests(sub)

    def _count_and_check(s: Any, ids: List[str]) -> None:
        if isinstance(s, unittest.TestSuite):
            for it in s:
                _count_and_check(it, ids)
        else:
            tid = s.id()
            if "unittest.loader._FailedTest" in tid:
                load_errors.append(f"LOAD_ERROR:{tid}")
            ids.append(tid)

    planned_ids: List[str] = []
    _count_and_check(suite, planned_ids)

    buf = io.StringIO()
    push_fuzz_bucket()
    try:
        res = unittest.TextTestRunner(stream=buf, verbosity=1).run(suite)
    finally:
        pop_fuzz_bucket()

    errors: List[str] = list(load_errors)
    if len(planned_ids) == 0:
        errors.append(f"ZERO_TESTS_IN_STAGE:{label}")
    if res.skipped:
        errors.append(f"SKIPPED_TESTS:{len(res.skipped)}")
    for _t, tb in res.failures + res.errors:
        errors.append(tb.splitlines()[-1] if tb.splitlines() else "test failure")

    ok = res.wasSuccessful() and res.testsRun > 0 and not errors
    n_fail = len(res.failures) + len(res.errors)
    n_skip = len(res.skipped)
    n_pass = max(0, res.testsRun - n_fail - n_skip)
    return _stage(
        status="PASS" if ok else "FAIL",
        exit_code=0 if ok else 1,
        tests_planned=len(planned_ids),
        tests_executed=res.testsRun,
        passed=n_pass,
        failed=n_fail,
        skipped=n_skip,
        errors=errors,
        details={"modules": modules},
    )


def _stage_source_integrity() -> Dict[str, Any]:
    errors: List[str] = []
    required_files = [
        "pyproject.toml",
        "reproduce.py",
        "explain.py",
        "verify_all.py",
        "LICENSE",
        "LICENSE-STATUS.md",
        "CITATION.cff",
        "tests/required_tests.json",
        "evm_crosscheck/pinned_upstream_manifests.json",
        "schemas/position_input.schema.json",
        "schemas/reconstruction_report.schema.json",
        "schemas/linked_exception_record.schema.json",
    ]
    for rel in required_files:
        if not (ROOT / rel).is_file():
            errors.append(f"MISSING_FILE:{rel}")

    # Check resource sync between top-level schemas/examples/fixtures and package resources/
    res_root = ROOT / "src" / "transfer_restriction_reconstruction" / "resources"
    synced = 0
    for folder in ("schemas", "examples", "fixtures"):
        src_dir = ROOT / folder
        dst_dir = res_root / folder
        if not src_dir.is_dir() or not dst_dir.is_dir():
            errors.append(f"MISSING_DIR:{folder}")
            continue
        src_map = {p.relative_to(src_dir).as_posix(): sha256_file(p) for p in sorted(src_dir.rglob("*")) if p.is_file()}
        dst_map = {p.relative_to(dst_dir).as_posix(): sha256_file(p) for p in sorted(dst_dir.rglob("*")) if p.is_file()}
        if src_map != dst_map:
            missing = sorted(set(src_map) - set(dst_map))
            extra = sorted(set(dst_map) - set(src_map))
            diff = sorted(k for k in (set(src_map) & set(dst_map)) if src_map[k] != dst_map[k])
            errors.append(f"RESOURCE_DRIFT:{folder}:missing={missing},extra={extra},diff={diff}")
        else:
            synced += len(src_map)

    license_path = ROOT / "LICENSE"
    if license_path.is_file() and not license_path.read_bytes().startswith(b"MIT License"):
        errors.append("EXPECTED_MIT_LICENSE")
    if (ROOT / "CITATION.cff").is_file():
        citation = (ROOT / "CITATION.cff").read_text(encoding="utf-8").splitlines()
        if f"version: {__version__}" not in citation or "license: MIT" not in citation:
            errors.append("CITATION_METADATA_MISMATCH")

    ok = len(errors) == 0
    return _stage(
        status="PASS" if ok else "FAIL",
        exit_code=0 if ok else 1,
        tests_planned=len(required_files) + 3,
        tests_executed=len(required_files) + 3,
        passed=(len(required_files) + 3) if ok else 0,
        failed=len(errors),
        skipped=0,
        errors=errors,
        details={"version": __version__, "synced_resource_files": synced},
    )


def _stage_cli_verification() -> Dict[str, Any]:
    checks = []
    errors: List[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for args, exp_rc, exp_cap in [
            (["--case", "SEC-06C", "--close", "0", "--as-of", "100", "--format", "json"], 0, None),
            (["--case", "SEC-06C", "--close", "0", "--as-of", "150", "--format", "json"], 0, 0),
            (["--input", str(ROOT / "examples" / "example-input.json"), "--close", "0", "--as-of", "130", "--format", "json"], 0, None),
            (["--input", str(ROOT / "examples" / "example-input.json"), "--close", "0", "--as-of", "150", "--format", "json"], 0, 0),
            (["--input", str(ROOT / "fixtures" / "core" / "events.csv"), "--coverage", str(ROOT / "fixtures" / "core" / "coverage.csv"), "--position-id", "SEC-01A", "--close", "0", "--as-of", "99", "--format", "json"], 0, None),
            (["--input", str(ROOT / "fixtures" / "core" / "events.csv"), "--coverage", str(ROOT / "fixtures" / "core" / "coverage.csv"), "--position-id", "SEC-01A", "--close", "0", "--as-of", "100", "--format", "json"], 0, 0),
            (["--version"], 0, "VERSION_OK"),
        ]:
            p = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=30,
            )
            ok = p.returncode == exp_rc
            got: Any = None
            if ok and exp_cap == "VERSION_OK":
                ok = __version__ in (p.stdout + p.stderr)
                got = (p.stdout + p.stderr).strip()
            elif ok:
                obj = loads_strict_json(p.stdout, context="explain_stdout")
                got = obj.get("closing_transfer_capacity")
                ok = got == exp_cap and type(got) is type(exp_cap)
            if not ok:
                errors.append(f"CLI_CHECK_FAILED:{args}:rc={p.returncode}:got={got}")
            checks.append({"args": args, "exit_code": p.returncode, "expected_capacity": exp_cap, "actual": got, "ok": ok})
    passed = sum(1 for c in checks if c["ok"])
    failed = len(checks) - passed
    return _stage(
        status="PASS" if failed == 0 else "FAIL",
        exit_code=0 if failed == 0 else 1,
        tests_planned=len(checks),
        tests_executed=len(checks),
        passed=passed,
        failed=failed,
        skipped=0,
        errors=errors,
        details={"checks": checks},
    )


def _stage_schema_and_semantic(require_full_validator: bool) -> tuple[Dict[str, Any], Dict[str, Any]]:
    res = get_resource_root()
    in_schema = load_schema(res / "schemas" / "position_input.schema.json")
    rep_schema = load_schema(res / "schemas" / "reconstruction_report.schema.json")
    rec_schema = load_schema(res / "schemas" / "linked_exception_record.schema.json")

    structural_items = []
    for name in ("example-input.json", "custom-position.json"):
        doc = load_strict_json_file(res / "examples" / name)
        sr = validate_structural(doc, in_schema, require_full_validator=require_full_validator)
        structural_items.append({"target": f"examples/{name}", **sr.to_dict()})

    pos, bundle, _ = load_position_input_json(res / "examples" / "example-input.json")
    for r_tick in (100, 130, 150):
        rep_dict = reconstruct_position(pos, 0, r_tick, bundle).to_json_dict()
        sr = validate_structural(rep_dict, rep_schema, require_full_validator=require_full_validator)
        structural_items.append({"target": f"report@example-input:{r_tick}", **sr.to_dict()})

    _, core_audit = evaluate_csv_dataset(res / "fixtures" / "core" / "events.csv", res / "fixtures" / "core" / "coverage.csv")
    omni = evaluate_omnibus(res / "fixtures" / "extensions" / "ext_omnibus_inputs.json")
    fin = evaluate_finality(res / "fixtures" / "extensions" / "ext_finality_inputs.json")
    recs = generate_exception_records(core_audit, omni, fin)
    for idx, rec in enumerate(recs):
        sr = validate_structural(rec, rec_schema, require_full_validator=require_full_validator)
        structural_items.append({"target": f"exception_record[{idx}]", **sr.to_dict()})

    n_pass = sum(1 for i in structural_items if i["valid"])
    n_fail = len(structural_items) - n_pass
    modes = sorted({i["mode"] for i in structural_items})
    full_std = all(i["full_draft_2020_12_compliant"] for i in structural_items)
    schema_stage = _stage(
        status="PASS" if n_fail == 0 else "FAIL",
        exit_code=0 if n_fail == 0 else 1,
        tests_planned=len(structural_items),
        tests_executed=len(structural_items),
        passed=n_pass,
        failed=n_fail,
        skipped=0,
        errors=[f"{i['target']}: {i['errors']}" for i in structural_items if not i["valid"]],
        details={"modes": modes, "full_draft_2020_12_compliant": full_std},
    )

    try:
        sem_rep = validate_record_set(recs, rec_schema, require_full_validator=require_full_validator)
        sem_stage = _stage(
            status="PASS",
            exit_code=0,
            tests_planned=sem_rep["total_records"],
            tests_executed=sem_rep["total_records"],
            passed=sem_rep["total_records"],
            failed=0,
            skipped=0,
            details={"total_records": sem_rep["total_records"]},
        )
    except Exception as exc:
        sem_stage = _stage(
            status="FAIL",
            exit_code=1,
            tests_planned=len(recs),
            tests_executed=len(recs),
            passed=0,
            failed=1,
            skipped=0,
            errors=[str(exc)],
        )
    return schema_stage, sem_stage


def _stage_reproducibility(out_dir: Path, require_full_validator: bool, run_enabled: bool) -> Dict[str, Any]:
    if not run_enabled:
        return _stage(status="NOT_RUN", exit_code=None, details={"reason": "Skipped in core mode (enabled in full / release-candidate modes)"})
    run_a = out_dir / "repro_run_a"
    run_b = out_dir / "repro_run_b"
    info_a = run_reproduction(out_dir=run_a, run_tests=False, require_full_schema_validator=require_full_validator)
    info_b = run_reproduction(out_dir=run_b, run_tests=False, require_full_schema_validator=require_full_validator)
    biz_a = run_a / "business"
    biz_b = run_b / "business"
    files_a = sorted(p.name for p in biz_a.iterdir() if p.is_file())
    files_b = sorted(p.name for p in biz_b.iterdir() if p.is_file())
    diffs: List[str] = []
    if files_a != files_b:
        diffs.append(f"file_list_mismatch:{files_a}!={files_b}")
    for fname in sorted(set(files_a) & set(files_b)):
        if (biz_a / fname).read_bytes() != (biz_b / fname).read_bytes():
            diffs.append(f"byte_mismatch:{fname}")
    ok = (info_a["overall_ok"] and info_b["overall_ok"] and not diffs)
    return _stage(
        status="PASS" if ok else "FAIL",
        exit_code=0 if ok else 1,
        tests_planned=len(files_a),
        tests_executed=len(files_a),
        passed=len(files_a) - len(diffs),
        failed=len(diffs),
        skipped=0,
        evidence_paths=[
            "repro_run_a/business/business_SHA256SUMS.txt",
            "repro_run_b/business/business_SHA256SUMS.txt",
        ],
        errors=diffs,
        details={"identical_business_files": len(files_a) if ok else len(files_a) - len(diffs)},
    )


def _stage_evm(
    p1_dir: Optional[Path],
    p2_dir: Optional[Path],
    actual_csv: Path,
    control_csv: Path,
    evm_out: Path,
) -> Dict[str, Any]:
    if p1_dir is None or p2_dir is None:
        return _stage(
            status="NOT_RUN",
            exit_code=None,
            details={"reason": "No --p1-dir / --p2-dir supplied (mandatory in --release-candidate mode)"},
        )
    p = subprocess.run(
        [
            sys.executable,
            str(ROOT / "evm_crosscheck" / "run_evm_crosscheck.py"),
            "--p1-dir", str(p1_dir),
            "--p2-dir", str(p2_dir),
            "--actual-csv", str(actual_csv.resolve()),
            "--control-csv", str(control_csv.resolve()),
            "--out-dir", str(evm_out),
        ],
        capture_output=True,
        text=True,
    )
    ev_paths = []
    if (evm_out / "evm_env_info.json").is_file():
        ev_paths.extend([
            "evm_crosscheck/evm_env_info.json",
            "evm_crosscheck/parity_report.json",
            "evm_crosscheck/SHA256SUMS.txt",
        ])
    details: Dict[str, Any] = {"stdout": p.stdout.strip()[-1000:], "stderr": p.stderr.strip()[-1000:]}
    if p.returncode == 0 and (evm_out / "evm_env_info.json").is_file():
        details["evm_env_info"] = load_strict_json_file(evm_out / "evm_env_info.json")
    return _stage(
        status="PASS" if p.returncode == 0 else "FAIL",
        exit_code=p.returncode,
        tests_planned="see evm_env_info",
        tests_executed="see evm_env_info",
        passed="see evm_env_info" if p.returncode == 0 else 0,
        failed=0 if p.returncode == 0 else 1,
        skipped=0,
        evidence_paths=ev_paths,
        errors=[] if p.returncode == 0 else [p.stderr.strip()[-500:] or f"EVM exit {p.returncode}"],
        details=details,
    )


def _wheel_content_hashes(whl_path: Path) -> Dict[str, str]:
    """Hash all program/resource files inside a wheel, excluding volatile RECORD/WHEEL."""
    import hashlib
    import zipfile

    out: Dict[str, str] = {}
    with zipfile.ZipFile(whl_path, "r") as zf:
        for info in sorted(zf.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            name = info.filename
            if name.endswith(".dist-info/RECORD") or name.endswith(".dist-info/WHEEL"):
                continue
            out[name] = hashlib.sha256(zf.read(name)).hexdigest()
    return out


def _stage_packaging(run_packaging: bool, out_dir: Path) -> Dict[str, Any]:
    if not run_packaging:
        return _stage(
            status="NOT_RUN",
            exit_code=None,
            details={"reason": "Pass --run-packaging (implied by --release-candidate) to build wheel/sdist"},
        )
    import os
    import tarfile
    import venv

    dist_dir = prepare_safe_output_dir(out_dir / "dist")
    p = subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--wheel", "--no-isolation", "--outdir", str(dist_dir)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    artifacts = sorted(f.name for f in dist_dir.iterdir() if f.is_file()) if dist_dir.is_dir() else []
    wheels = [a for a in artifacts if a.endswith(".whl")]
    sdists = [a for a in artifacts if a.endswith(".tar.gz")]
    errs: List[str] = []
    checks_done = 0
    checks_passed = 0
    details: Dict[str, Any] = {"artifacts": artifacts}

    if p.returncode != 0:
        errs.append(p.stderr.strip()[-1000:])
        return _stage(
            status="FAIL",
            exit_code=p.returncode,
            tests_planned=4,
            tests_executed=1,
            passed=0,
            failed=1,
            skipped=0,
            evidence_paths=[f"dist/{a}" for a in artifacts],
            errors=errs,
            details=details,
        )

    checks_done += 1
    if len(wheels) == 1 and len(sdists) == 1 and __version__ in wheels[0] and __version__ in sdists[0]:
        details["artifacts_present"] = True
    else:
        errs.append(f"Unexpected dist artifacts for version {__version__}: {artifacts}")
        return _stage(
            status="FAIL", exit_code=1, tests_planned=4, tests_executed=checks_done,
            passed=checks_passed, failed=len(errs), skipped=0,
            evidence_paths=[f"dist/{a}" for a in artifacts], errors=errs, details=details,
        )

    whl_path = dist_dir / wheels[0]
    # Check the built artifact as well as the source tree.
    from email.parser import BytesParser
    from zipfile import ZipFile
    with ZipFile(whl_path) as archive:
        meta = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if len(meta) != 1:
            errs.append("Expected one wheel METADATA file")
        else:
            metadata = BytesParser().parsebytes(archive.read(meta[0]))
            license_entry = meta[0].rsplit("/", 1)[0] + "/licenses/LICENSE"
            if metadata.get("Version") != __version__ or metadata.get("License-Expression") != "MIT":
                errs.append("Wheel version or MIT license metadata mismatch")
            if license_entry not in archive.namelist() or archive.read(license_entry) != (ROOT / "LICENSE").read_bytes():
                errs.append("Wheel does not contain the source MIT license")
    if not errs:
        checks_passed += 1
    sdist_path = dist_dir / sdists[0]

    with tempfile.TemporaryDirectory(prefix="trr_pkg_verify_") as tmp:
        base = Path(tmp)
        # 2. Unpack sdist -> build second wheel -> compare wheel contents
        sdist_extract = base / "sdist_unpacked"
        sdist_extract.mkdir()
        with tarfile.open(sdist_path, "r:gz") as tf:
            try:
                tf.extractall(sdist_extract, filter="data")
            except TypeError:
                tf.extractall(sdist_extract)
        top_dirs = [d for d in sdist_extract.iterdir() if d.is_dir()]
        checks_done += 1
        if len(top_dirs) != 1:
            errs.append(f"Expected 1 top-level dir in sdist, got {[d.name for d in top_dirs]}")
        else:
            # A wheel can contain resources while their source examples are missing.
            # Compare the unpacked inputs before the second build creates any files.
            required = {Path(name) for name in (
                "LICENSE", "CITATION.cff", "MANIFEST.in", "pyproject.toml",
                "explain.py", "reproduce.py", "verify_all.py",
            )}
            required.update(path.relative_to(ROOT) for path in ROOT.glob("*.md"))
            for folder in ("docs", "examples", "fixtures", "schemas", "tests", "evm_crosscheck",
                           "src/transfer_restriction_reconstruction"):
                for path in (ROOT / folder).rglob("*"):
                    if path.is_file() and path.suffix in {".json", ".csv", ".py", ".sol", ".md"}:
                        required.add(path.relative_to(ROOT))
            mismatches = [
                str(rel) for rel in sorted(required)
                if not (top_dirs[0] / rel).is_file()
                or (top_dirs[0] / rel).read_bytes() != (ROOT / rel).read_bytes()
            ]
            details["sdist_required_files"] = len(required)
            if mismatches:
                errs.append(f"Missing or different source files in sdist: {mismatches}")
            sdist_dist = base / "sdist_dist"
            sdist_dist.mkdir()
            p_w2 = subprocess.run(
                [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(sdist_dist)],
                cwd=top_dirs[0],
                capture_output=True,
                text=True,
            )
            w2_files = sorted(sdist_dist.glob("*.whl"))
            if p_w2.returncode != 0 or len(w2_files) != 1:
                errs.append(f"Failed to build wheel from unpacked sdist: {p_w2.stderr[-400:]}")
            else:
                h1 = _wheel_content_hashes(whl_path)
                h2 = _wheel_content_hashes(w2_files[0])
                details["wheel_file_count"] = len(h1)
                details["sdist_rebuilt_wheel_file_count"] = len(h2)
                if h1 == h2:
                    details["source_vs_sdist_wheel_identical"] = True
                    if not mismatches:
                        checks_passed += 1
                else:
                    missing = sorted(set(h1) - set(h2))
                    extra = sorted(set(h2) - set(h1))
                    diff = sorted(k for k in (set(h1) & set(h2)) if h1[k] != h2[k])
                    details["source_vs_sdist_wheel_identical"] = False
                    errs.append(f"Wheel mismatch source vs sdist: missing={missing}, extra={extra}, diff={diff}")

        # 3. Clean-room venv install outside source tree with PYTHONPATH cleared
        venv_dir = base / "clean_venv"
        neutral_cwd = base / "neutral_cwd"
        neutral_cwd.mkdir()
        clean_env = os.environ.copy()
        clean_env.pop("PYTHONPATH", None)
        clean_env.pop("PYTHONHOME", None)

        checks_done += 1
        try:
            venv.create(venv_dir, with_pip=True, system_site_packages=False)
            vpy = venv_dir / "bin" / "python"
            vpip = venv_dir / "bin" / "pip"
            p_inst = subprocess.run(
                [str(vpip), "install", "--no-deps", "--no-index", str(whl_path)],
                cwd=neutral_cwd,
                env=clean_env,
                capture_output=True,
                text=True,
            )
        except Exception:
            import shutil as _shutil

            venv.create(venv_dir, with_pip=False, system_site_packages=False)
            vpy = venv_dir / "bin" / "python"
            uv_bin = _shutil.which("uv") or "/opt/pipx/bin/uv"
            p_inst = subprocess.run(
                [uv_bin, "pip", "install", "--no-deps", "--offline", "--python", str(vpy), str(whl_path)],
                cwd=neutral_cwd,
                env=clean_env,
                capture_output=True,
                text=True,
            )
        if p_inst.returncode != 0:
            errs.append(f"Offline wheel install into fresh venv failed: {p_inst.stderr[-400:]}")
        else:
            checks_passed += 1
            checks_done += 1
            p_imp = subprocess.run(
                [
                    str(vpy), "-c",
                    "import transfer_restriction_reconstruction as t; "
                    f"assert t.__version__ == {__version__!r}, t.__version__; "
                    "print(t.__file__)",
                ],
                cwd=neutral_cwd,
                env=clean_env,
                capture_output=True,
                text=True,
            )
            trr_explain = venv_dir / "bin" / "trr-explain"
            p_ver = subprocess.run([str(trr_explain), "--version"], cwd=neutral_cwd, env=clean_env, capture_output=True, text=True)
            p_100 = subprocess.run(
                [str(trr_explain), "--case", "SEC-06C", "--close", "0", "--as-of", "100", "--format", "json"],
                cwd=neutral_cwd, env=clean_env, capture_output=True, text=True,
            )
            p_150 = subprocess.run(
                [str(trr_explain), "--case", "SEC-06C", "--close", "0", "--as-of", "150", "--format", "json"],
                cwd=neutral_cwd, env=clean_env, capture_output=True, text=True,
            )
            j100 = loads_strict_json(p_100.stdout, context="wheel_100") if p_100.returncode == 0 else {}
            j150 = loads_strict_json(p_150.stdout, context="wheel_150") if p_150.returncode == 0 else {}
            installed_from_venv = (str(venv_dir.resolve()) in p_imp.stdout) and (str(ROOT.resolve()) not in p_imp.stdout)
            if (
                p_imp.returncode == 0
                and installed_from_venv
                and p_ver.returncode == 0
                and __version__ in (p_ver.stdout + p_ver.stderr)
                and p_100.returncode == 0 and j100.get("closing_transfer_capacity") is None
                and p_150.returncode == 0 and j150.get("closing_transfer_capacity") == 0
            ):
                checks_passed += 1
                details["clean_venv_install_ok"] = True
                details["installed_module_isolated_from_source"] = True
            else:
                errs.append(
                    f"Clean venv smoke check failed: imp_rc={p_imp.returncode} isolated={installed_from_venv} "
                    f"ver_rc={p_ver.returncode} r100_rc={p_100.returncode} r150_rc={p_150.returncode}"
                )

    ok = len(errs) == 0
    return _stage(
        status="PASS" if ok else "FAIL",
        exit_code=0 if ok else 1,
        tests_planned=4,
        tests_executed=checks_done,
        passed=checks_passed,
        failed=len(errs),
        skipped=0,
        evidence_paths=[f"dist/{a}" for a in artifacts],
        errors=errs,
        details=details,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified local verification runner (14-stage strict reporting).")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--out-dir", type=Path, required=True, help="Fresh empty output directory (never deletes existing files).")
    parser.add_argument("--create-run-subdir", action="store_true", help="Create unique child run directory if --out-dir is non-empty.")
    parser.add_argument(
        "--mode",
        choices=("core", "full", "release-candidate"),
        default="core",
        help="Verification scope mode (default: core).",
    )
    parser.add_argument(
        "--release-candidate",
        action="store_true",
        help="Shorthand for --mode release-candidate --require-full-schema-validator --run-packaging.",
    )
    parser.add_argument("--require-full-schema-validator", action="store_true")
    parser.add_argument("--p1-dir", type=Path, default=None)
    parser.add_argument("--p2-dir", type=Path, default=None)
    parser.add_argument("--run-packaging", action="store_true")
    args = parser.parse_args()

    mode = "release-candidate" if args.release_candidate else args.mode
    req_full = args.require_full_schema_validator or mode in ("full", "release-candidate")
    do_pkg = args.run_packaging or mode in ("full", "release-candidate")
    do_repro = mode in ("full", "release-candidate")

    try:
        out_dir = prepare_safe_output_dir(args.out_dir, create_run_subdir_if_nonempty=args.create_run_subdir)
    except TRRError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    t0 = time.monotonic()

    # 1. Source integrity
    src_stage = _stage_source_integrity()

    # 2-4. Core reproduction + required tests inventory + 1,000 random histories
    manifest_info: Dict[str, Any] = {}
    try:
        manifest_info = load_required_tests_manifest(ROOT / "tests" / "required_tests.json")
    except Exception as exc:
        manifest_info = {"error": str(exc)}

    py_info = run_reproduction(
        out_dir=out_dir / "python_core",
        tests_dir=ROOT / "tests",
        clean=False,
        run_tests=True,
        require_full_schema_validator=req_full,
        enforce_required_manifest=True,
    )
    n_run = int(py_info["unittest_run"])
    n_fail = int(py_info["unittest_failures"]) + int(py_info["unittest_errors"])
    n_skip = int(py_info["unittest_skipped"])
    n_pass = max(0, n_run - n_fail - n_skip)
    py_stage = _stage(
        status="PASS" if py_info["overall_ok"] else "FAIL",
        exit_code=py_info["overall_exit_code"],
        tests_planned=n_run,
        tests_executed=n_run,
        passed=n_pass,
        failed=n_fail,
        skipped=n_skip,
        evidence_paths=[
            "python_core/business/business_SHA256SUMS.txt",
            "python_core/run_metadata/env_info.json",
            "python_core/run_metadata/run_log.txt",
        ],
        errors=list(py_info["test_problems"]),
        details={"schema_validation_engine": py_info["schema_validation_engine"]},
    )

    inv = py_info.get("required_tests_inventory", {})
    inv_errors: List[str] = []
    if not inv.get("manifest_loaded"):
        inv_errors.append("REQUIRED_TESTS_MANIFEST_NOT_LOADED")
    if inv.get("missing_modules"):
        inv_errors.append(f"MISSING_MODULES:{inv['missing_modules']}")
    if inv.get("missing_test_ids"):
        inv_errors.append(f"MISSING_TEST_IDS:{inv['missing_test_ids']}")
    if inv.get("not_executed_test_ids"):
        inv_errors.append(f"NOT_EXECUTED_TEST_IDS:{inv['not_executed_test_ids']}")
    if inv.get("not_passed_test_ids"):
        inv_errors.append(f"NOT_PASSED_TEST_IDS:{inv['not_passed_test_ids']}")
    if inv.get("duplicate_discovered_ids"):
        inv_errors.append(f"DUPLICATE_DISCOVERED_IDS:{inv['duplicate_discovered_ids']}")
    if inv.get("expected_failure_test_ids"):
        inv_errors.append(f"EXPECTED_FAILURE_TEST_IDS:{inv['expected_failure_test_ids']}")
    if inv.get("unexpected_success_test_ids"):
        inv_errors.append(f"UNEXPECTED_SUCCESS_TEST_IDS:{inv['unexpected_success_test_ids']}")
    if inv.get("load_errors"):
        inv_errors.append(f"LOAD_ERRORS:{inv['load_errors']}")
    if n_skip > 0:
        inv_errors.append(f"SKIPPED_TESTS:{n_skip}")

    req_set = set(inv.get("required_test_ids", []))
    exec_set = set(inv.get("executed_test_ids", []))
    pass_set = set(inv.get("passed_test_ids", []))
    req_t_count = len(req_set)
    req_exec_count = len(req_set & exec_set)
    req_pass_count = len(req_set & pass_set)
    req_inv_stage = _stage(
        status="PASS" if (inv.get("manifest_loaded") and not inv_errors and n_run > 0 and req_pass_count == req_t_count) else "FAIL",
        exit_code=0 if (inv.get("manifest_loaded") and not inv_errors and n_run > 0 and req_pass_count == req_t_count) else 1,
        tests_planned=req_t_count,
        tests_executed=req_exec_count,
        passed=req_pass_count,
        failed=len(inv.get("missing_modules", []))
        + len(inv.get("missing_test_ids", []))
        + len(inv.get("not_executed_test_ids", []))
        + len(inv.get("not_passed_test_ids", []))
        + len(inv.get("duplicate_discovered_ids", []))
        + len(inv.get("load_errors", [])),
        skipped=n_skip,
        evidence_paths=["python_core/run_metadata/env_info.json"],
        errors=inv_errors,
        details=inv,
    )

    fs = py_info.get("fuzz_stats", {})
    min_fuzz = int(inv.get("min_fuzz_histories", 1000)) if inv.get("manifest_loaded") else 1000
    fuzz_errors: List[str] = []
    if fs.get("completed_histories", 0) < min_fuzz:
        fuzz_errors.append(f"COMPLETED_LT_MIN:{fs.get('completed_histories', 0)}<{min_fuzz}")
    if fs.get("failed_histories", 0) > 0:
        fuzz_errors.append(f"FAILED_HISTORIES:{fs.get('failed_histories', 0)}")
    if fs.get("interrupted_histories", 0) > 0:
        fuzz_errors.append(f"INTERRUPTED_HISTORIES:{fs.get('interrupted_histories', 0)}")
    if inv.get("required_fuzz_seed") is not None and inv.get("required_fuzz_seed") not in fs.get("seeds", []):
        fuzz_errors.append(f"MISSING_SEED:{inv.get('required_fuzz_seed')}")
    fuzz_stage = _stage(
        status="PASS" if not fuzz_errors else "FAIL",
        exit_code=0 if not fuzz_errors else 1,
        tests_planned=max(min_fuzz, int(fs.get("planned_histories", 0))),
        tests_executed=int(fs.get("started_histories", 0)),
        passed=int(fs.get("completed_histories", 0)),
        failed=int(fs.get("failed_histories", 0)),
        skipped=int(fs.get("skipped_histories", 0)),
        evidence_paths=["python_core/run_metadata/env_info.json"],
        errors=fuzz_errors,
        details=fs,
    )

    # 5-6. Schema & semantic validation
    try:
        schema_stage, sem_stage = _stage_schema_and_semantic(req_full)
    except Exception as exc:
        schema_stage = _stage(status="FAIL", exit_code=1, errors=[str(exc)])
        sem_stage = _stage(status="NOT_RUN", exit_code=None, errors=["skipped due to schema validation error"])

    # 7. CLI verification
    cli_stage = _stage_cli_verification()

    # 8-11. Focused stage roll-ups from EXACT callback results inside python_core
    def _rollup_from_manifest(group_key: str) -> Dict[str, Any]:
        groups = manifest_info.get("stage_test_map", {}) if isinstance(manifest_info, dict) else {}
        expected_ids: List[str] = list(groups.get(group_key, []))
        if not expected_ids:
            return _stage(status="FAIL", exit_code=1, errors=[f"MISSING_STAGE_TEST_MAP:{group_key}"])
        missing_set = set(inv.get("missing_test_ids", []))
        not_exec_set = set(inv.get("not_executed_test_ids", []))
        executed_cnt = sum(1 for tid in expected_ids if tid in exec_set)
        passed_cnt = sum(1 for tid in expected_ids if tid in pass_set)
        bad_ids = sorted(tid for tid in expected_ids if tid in missing_set or tid in not_exec_set or tid not in pass_set)
        errs = [f"MISSING_OR_NOT_PASSED:{tid}" for tid in bad_ids]
        ok = len(errs) == 0 and py_info["overall_ok"] and executed_cnt == len(expected_ids) and passed_cnt == len(expected_ids)
        return _stage(
            status="PASS" if ok else "FAIL",
            exit_code=0 if ok else 1,
            tests_planned=len(expected_ids),
            tests_executed=executed_cnt,
            passed=passed_cnt,
            failed=len(bad_ids),
            skipped=0,
            evidence_paths=["python_core/run_metadata/env_info.json", "python_core/run_metadata/run_log.txt"],
            errors=errs,
            details={"mapped_from_python_core_run": True, "test_ids": expected_ids},
        )

    causality_stage = _rollup_from_manifest("historical_causality")
    amendment_stage = _rollup_from_manifest("amendment_integrity")
    negative_stage = _rollup_from_manifest("negative_tests")
    audit_reg_stage = _rollup_from_manifest("rc_audit_regressions")

    # 12. EVM cross-check
    evm_stage = _stage_evm(
        args.p1_dir,
        args.p2_dir,
        out_dir / "python_core" / "business" / "actual.csv",
        out_dir / "python_core" / "business" / "control_actual.csv",
        out_dir / "evm_crosscheck",
    )

    # 13. Reproducibility
    repro_stage = _stage_reproducibility(out_dir, req_full, do_repro)

    # 14. Packaging
    pkg_stage = _stage_packaging(do_pkg, out_dir)

    stages = {
        "source_integrity": src_stage,
        "python_core": py_stage,
        "required_tests_inventory": req_inv_stage,
        "random_histories": fuzz_stage,
        "schema_validation": schema_stage,
        "semantic_validation": sem_stage,
        "cli_verification": cli_stage,
        "historical_causality": causality_stage,
        "amendment_integrity": amendment_stage,
        "negative_tests": negative_stage,
        "rc_audit_regressions": audit_reg_stage,
        "evm_crosscheck": evm_stage,
        "reproducibility": repro_stage,
        "packaging": pkg_stage,
    }

    if mode == "release-candidate":
        overall_pass = all(stages[s]["status"] == "PASS" for s in ALL_14_STAGES)
        scope_label = "release_candidate_all_14_stages_required"
    elif mode == "full":
        req_stages = [s for s in ALL_14_STAGES if s != "evm_crosscheck"]
        overall_pass = all(stages[s]["status"] == "PASS" for s in req_stages) and stages["evm_crosscheck"]["status"] != "FAIL"
        scope_label = "full_without_mandatory_evm"
    else:
        overall_pass = all(s["status"] != "FAIL" for s in stages.values())
        scope_label = "core_partial_not_release_candidate"

    summary = {
        "version": __version__,
        "verification_mode": mode,
        "verification_scope": scope_label,
        "python_executable": sys.executable,
        "python_version": py_info["python_version"],
        "output_dir": str(out_dir),
        "elapsed_seconds": round(time.monotonic() - t0, 4),
        "stage_note": (
            "Stages historical_causality, amendment_integrity, negative_tests, and rc_audit_regressions "
            "report mapped subsets of the single python_core unittest run; do NOT sum them with python_core."
        ),
        "stages": stages,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "overall_exit_code": 0 if overall_pass else 1,
    }
    (out_dir / "verify_all_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if overall_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
