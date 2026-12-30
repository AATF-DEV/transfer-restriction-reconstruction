"""Reproducible batch runner with non-destructive output isolation, required-test inventory,
deterministic business outputs separated from environment metadata, and real per-trial fuzz tracking.
"""

from __future__ import annotations

import hashlib
import io
import json
import platform
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .adapters import evaluate_csv_dataset, get_resource_root
from .compare import compare_dataset, write_csv, write_json
from .errors import InputContractError, VerificationError
from .finality import evaluate_finality
from .fs_safety import prepare_safe_output_dir
from .fuzz import (
    get_fuzz_stats,
    new_fuzz_bucket,
    pop_fuzz_bucket,
    push_fuzz_bucket,
    record_fuzz_trial,
    reset_fuzz_stats,
)
from .omnibus import evaluate_omnibus
from .records import generate_exception_records, validate_record_set
from .schema_validation import load_schema
from .state_machine import OUTPUT_COLUMNS
from .strict_json import load_strict_json_file

__all__ = [
    "reset_fuzz_stats",
    "record_fuzz_trial",
    "get_fuzz_stats",
    "sha256_file",
    "write_strict_manifest",
    "verify_strict_manifest",
    "load_required_tests_manifest",
    "run_reproduction",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_strict_manifest(base_dir: Path, files: Sequence[Path], manifest_path: Path) -> Dict[str, Any]:
    """Write sorted SHA-256 manifest excluding manifest itself."""
    rel_map: Dict[str, Path] = {}
    for p in files:
        if not p.is_file():
            raise VerificationError(f"Cannot hash missing file: {p}")
        rel = p.resolve().relative_to(base_dir.resolve()).as_posix()
        if p.resolve() == manifest_path.resolve():
            continue
        if rel in rel_map:
            raise VerificationError(f"Duplicate manifest path: {rel}")
        rel_map[rel] = p
    lines = [f"{sha256_file(rel_map[rel])}  {rel}" for rel in sorted(rel_map)]
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"manifest": manifest_path.name, "file_count": len(rel_map), "files": sorted(rel_map)}


def verify_strict_manifest(
    manifest_path: Path,
    base_dir: Path,
    *,
    expected_files: Optional[Set[str]] = None,
    check_no_extra_in_dir: Optional[Path] = None,
    exclude_names: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Strictly validate a SHA-256 manifest checking duplicates, missing, extra, and hash mismatches."""
    if not manifest_path.is_file():
        return {
            "present": False,
            "verified": False,
            "checked_files": 0,
            "duplicates": [],
            "missing": ["MANIFEST_MISSING"],
            "extra_in_manifest": [],
            "extra_on_disk": [],
            "hash_mismatches": [],
        }

    seen: Set[str] = set()
    duplicates: List[str] = []
    missing: List[str] = []
    hash_mismatches: List[str] = []

    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            hash_mismatches.append(f"MALFORMED_LINE:{line}")
            continue
        expected_hash, rel = parts
        if rel in seen:
            duplicates.append(rel)
            continue
        seen.add(rel)
        target = base_dir / rel
        if target.is_symlink() or not target.is_file():
            missing.append(rel)
        elif sha256_file(target) != expected_hash:
            hash_mismatches.append(rel)

    extra_in_manifest: List[str] = []
    if expected_files is not None:
        for req in sorted(expected_files - seen):
            missing.append(f"MISSING_EXPECTED:{req}")
        extra_in_manifest = sorted(seen - expected_files)

    extra_on_disk: List[str] = []
    if check_no_extra_in_dir is not None and check_no_extra_in_dir.is_dir():
        excl = exclude_names or set()
        for f in sorted(check_no_extra_in_dir.rglob("*")):
            if not f.is_file():
                continue
            if f.resolve() == manifest_path.resolve() or f.name in excl:
                continue
            rel = f.resolve().relative_to(base_dir.resolve()).as_posix()
            if rel not in seen:
                extra_on_disk.append(rel)

    verified = (
        len(seen) > 0
        and not duplicates
        and not missing
        and not extra_in_manifest
        and not extra_on_disk
        and not hash_mismatches
    )
    return {
        "present": True,
        "verified": verified,
        "checked_files": len(seen),
        "duplicates": duplicates,
        "missing": missing,
        "extra_in_manifest": extra_in_manifest,
        "extra_on_disk": extra_on_disk,
        "hash_mismatches": hash_mismatches,
    }


def _normalize_test_id(tid: str) -> str:
    """Normalize a unittest ID without collapsing distinct classes or methods (D7)."""
    text = tid.strip()
    if text.startswith("tests.") and len(text.split(".")) >= 4:
        return text[len("tests."):]
    return text


class _TrackingTextTestResult(unittest.TextTestResult):
    """TextTestResult recording exact executed, passed, failed, skipped, xfail, and unexpected-success IDs."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.executed_ids: List[str] = []
        self.passed_ids: List[str] = []
        self.failed_only_ids: List[str] = []
        self.error_ids: List[str] = []
        self.skipped_only_ids: List[str] = []
        self.expected_failure_ids: List[str] = []
        self.unexpected_success_ids: List[str] = []

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.executed_ids.append(_normalize_test_id(test.id()))

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self.passed_ids.append(_normalize_test_id(test.id()))

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addFailure(test, err)
        self.failed_only_ids.append(_normalize_test_id(test.id()))

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        super().addError(test, err)
        self.error_ids.append(_normalize_test_id(test.id()))

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self.skipped_only_ids.append(_normalize_test_id(test.id()))

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addExpectedFailure(test, err)
        self.expected_failure_ids.append(_normalize_test_id(test.id()))

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self.unexpected_success_ids.append(_normalize_test_id(test.id()))


def load_required_tests_manifest(manifest_path: Path) -> Dict[str, Any]:
    """Load and strictly validate the static versioned required-tests inventory manifest (A10, D7)."""
    data = load_strict_json_file(manifest_path)
    if not isinstance(data, dict):
        raise VerificationError(f"Required-tests manifest must be a JSON object: {manifest_path}")
    for key in (
        "manifest_schema_version",
        "project_version",
        "required_modules",
        "required_test_ids",
        "min_fuzz_histories",
        "required_fuzz_seed",
    ):
        if key not in data:
            raise VerificationError(f"Required-tests manifest missing key {key!r}: {manifest_path}")
    if not isinstance(data["manifest_schema_version"], str) or not data["manifest_schema_version"].strip():
        raise VerificationError("manifest_schema_version must be a non-empty string")
    if not isinstance(data["project_version"], str) or not data["project_version"].strip():
        raise VerificationError("project_version must be a non-empty string")
    if not isinstance(data["required_modules"], list) or not data["required_modules"]:
        raise VerificationError("required_modules must be a non-empty list")
    if not isinstance(data["required_test_ids"], list) or not data["required_test_ids"]:
        raise VerificationError("required_test_ids must be a non-empty list")
    if isinstance(data["min_fuzz_histories"], bool) or not isinstance(data["min_fuzz_histories"], int) or data["min_fuzz_histories"] < 1:
        raise VerificationError("min_fuzz_histories must be a positive integer")
    if isinstance(data["required_fuzz_seed"], bool) or not isinstance(data["required_fuzz_seed"], int):
        raise VerificationError("required_fuzz_seed must be an integer")

    seen_mods: Set[str] = set()
    for mod in data["required_modules"]:
        if not isinstance(mod, str) or not mod.strip() or any(ch.isspace() for ch in mod):
            raise VerificationError(f"Invalid module name in required_modules: {mod!r}")
        if mod in seen_mods:
            raise VerificationError(f"Duplicate module in required_modules: {mod!r}")
        seen_mods.add(mod)

    seen_ids: Set[str] = set()
    for raw_id in data["required_test_ids"]:
        if not isinstance(raw_id, str) or not raw_id.strip() or any(ch.isspace() for ch in raw_id):
            raise VerificationError(f"Invalid test ID in required_test_ids: {raw_id!r}")
        norm = _normalize_test_id(raw_id)
        if len(norm.split(".")) < 3:
            raise VerificationError(
                f"Required test ID must be fully qualified module.Class.method, got {raw_id!r}"
            )
        if norm in seen_ids:
            raise VerificationError(f"Duplicate test ID in required_test_ids: {norm!r}")
        seen_ids.add(norm)

    if "stage_test_map" in data:
        stm = data["stage_test_map"]
        if not isinstance(stm, dict) or not stm:
            raise VerificationError("stage_test_map must be a non-empty object when present")
        for gname, gids in stm.items():
            if not isinstance(gids, list) or not gids:
                raise VerificationError(f"stage_test_map[{gname!r}] must be a non-empty list")
            seen_g: Set[str] = set()
            for raw_gid in gids:
                if not isinstance(raw_gid, str) or not raw_gid.strip():
                    raise VerificationError(f"Invalid test ID in stage_test_map[{gname!r}]: {raw_gid!r}")
                ngid = _normalize_test_id(raw_gid)
                if ngid in seen_g:
                    raise VerificationError(f"Duplicate test ID in stage_test_map[{gname!r}]: {ngid!r}")
                if ngid not in seen_ids:
                    raise VerificationError(
                        f"stage_test_map[{gname!r}] references ID not in required_test_ids: {ngid!r}"
                    )
                seen_g.add(ngid)

    return data


def _discover_and_run_tests(
    tests_dir: Optional[Path],
    *,
    required_test_names: Sequence[str] = (),
    required_manifest_path: Optional[Path] = None,
    enforce_manifest: bool = True,
) -> Tuple[unittest.TestResult, str, List[str], Dict[str, Any], Dict[str, Any]]:
    """Run unittest discovery strictly with EXACT full-ID matching and execution-callback tracking (A10, D7)."""
    buf = io.StringIO()
    inv_info: Dict[str, Any] = {
        "manifest_path": None,
        "manifest_loaded": False,
        "required_modules": [],
        "required_test_ids": [_normalize_test_id(t) for t in required_test_names],
        "discovered_test_ids": [],
        "executed_test_ids": [],
        "passed_test_ids": [],
        "failed_test_ids": [],
        "skipped_test_ids": [],
        "expected_failure_test_ids": [],
        "unexpected_success_test_ids": [],
        "duplicate_discovered_ids": [],
        "missing_modules": [],
        "missing_test_ids": [],
        "not_executed_test_ids": [],
        "not_passed_test_ids": [],
        "load_errors": [],
        "discovered_count": 0,
        "executed_count": 0,
        "min_fuzz_histories": 0,
        "required_fuzz_seed": None,
    }
    if tests_dir is None or not tests_dir.is_dir():
        res = _TrackingTextTestResult(buf, False, 2)
        return res, f"Tests directory missing: {tests_dir}", ["MISSING_TESTS_DIR"], new_fuzz_bucket(), inv_info

    req_modules: List[str] = []
    req_ids: List[str] = [_normalize_test_id(t) for t in required_test_names]
    min_fuzz = 0
    req_seed: Optional[int] = None

    if enforce_manifest and not required_test_names:
        mpath = required_manifest_path if required_manifest_path is not None else (tests_dir / "required_tests.json")
        if not mpath.is_file():
            res = _TrackingTextTestResult(buf, False, 2)
            return (
                res,
                f"Required-tests manifest missing: {mpath}",
                [f"MISSING_REQUIRED_TESTS_MANIFEST:{mpath.name}"],
                new_fuzz_bucket(),
                inv_info,
            )
        try:
            manifest = load_required_tests_manifest(mpath)
        except Exception as exc:
            res = _TrackingTextTestResult(buf, False, 2)
            return (
                res,
                f"Invalid required-tests manifest {mpath}: {exc}",
                [f"INVALID_REQUIRED_TESTS_MANIFEST:{exc}"],
                new_fuzz_bucket(),
                inv_info,
            )
        req_modules = [str(m) for m in manifest["required_modules"]]
        req_ids = [_normalize_test_id(str(t)) for t in manifest["required_test_ids"]]
        min_fuzz = int(manifest["min_fuzz_histories"])
        req_seed = int(manifest["required_fuzz_seed"])
        inv_info["manifest_path"] = mpath.name
        inv_info["manifest_loaded"] = True
        inv_info["required_modules"] = req_modules
        inv_info["required_test_ids"] = req_ids
        inv_info["min_fuzz_histories"] = min_fuzz
        inv_info["required_fuzz_seed"] = req_seed

    push_fuzz_bucket()
    try:
        loader = unittest.TestLoader()
        suite = loader.discover(str(tests_dir), pattern="test_*.py")
        discovered_ids: List[str] = []
        load_errors: List[str] = []

        def _collect(s: Any) -> None:
            if isinstance(s, unittest.TestSuite):
                for item in s:
                    _collect(item)
            else:
                tid = _normalize_test_id(s.id())
                if "unittest.loader._FailedTest" in tid:
                    load_errors.append(tid)
                discovered_ids.append(tid)

        _collect(suite)
        inv_info["discovered_test_ids"] = list(discovered_ids)
        inv_info["discovered_count"] = len(discovered_ids)
        inv_info["load_errors"] = load_errors

        runner = unittest.TextTestRunner(stream=buf, verbosity=2, resultclass=_TrackingTextTestResult)
        test_result = runner.run(suite)
        fuzz_stats = pop_fuzz_bucket()
    except BaseException:
        pop_fuzz_bucket()
        raise

    seen_disc: Set[str] = set()
    dup_disc: List[str] = []
    for tid in discovered_ids:
        if tid in seen_disc:
            dup_disc.append(tid)
        seen_disc.add(tid)

    executed_ids = list(getattr(test_result, "executed_ids", []))
    passed_ids = list(getattr(test_result, "passed_ids", []))
    failed_ids = sorted(
        set(getattr(test_result, "failed_only_ids", [])) | set(getattr(test_result, "error_ids", []))
    )
    skipped_ids = sorted(getattr(test_result, "skipped_only_ids", []))
    xfail_ids = sorted(getattr(test_result, "expected_failure_ids", []))
    unexp_ids = sorted(getattr(test_result, "unexpected_success_ids", []))

    executed_set = set(executed_ids)
    passed_set = set(passed_ids)
    discovered_set = set(discovered_ids)
    req_set = set(req_ids)

    inv_info["executed_test_ids"] = sorted(executed_set)
    inv_info["executed_count"] = len(executed_ids)
    inv_info["passed_test_ids"] = sorted(passed_set)
    inv_info["failed_test_ids"] = failed_ids
    inv_info["skipped_test_ids"] = skipped_ids
    inv_info["expected_failure_test_ids"] = xfail_ids
    inv_info["unexpected_success_test_ids"] = unexp_ids
    inv_info["duplicate_discovered_ids"] = sorted(set(dup_disc))

    problems: List[str] = []
    if test_result.testsRun == 0:
        problems.append("ZERO_TESTS_DISCOVERED")
    if skipped_ids:
        problems.append(f"SKIPPED_TESTS:{len(skipped_ids)}")
    if xfail_ids:
        problems.append(f"EXPECTED_FAILURE_TESTS:{len(xfail_ids)}")
    if unexp_ids:
        problems.append(f"UNEXPECTED_SUCCESS_TESTS:{len(unexp_ids)}")
    if dup_disc:
        problems.extend(f"DUPLICATE_DISCOVERED_TEST_ID:{tid}" for tid in sorted(set(dup_disc)))
    if load_errors:
        problems.extend(f"TEST_LOAD_ERROR:{e}" for e in load_errors)

    discovered_modules = {tid.split(".", 1)[0] for tid in discovered_set if "unittest.loader._FailedTest" not in tid}
    missing_mods = sorted(set(req_modules) - discovered_modules)
    # D7: STRICT exact full-ID set difference — ZERO substring or fuzzy matching!
    missing_tids = sorted(req_set - discovered_set)
    not_executed_tids = sorted((req_set & discovered_set) - executed_set)
    not_passed_tids = sorted((req_set & executed_set) - passed_set)

    inv_info["missing_modules"] = missing_mods
    inv_info["missing_test_ids"] = missing_tids
    inv_info["not_executed_test_ids"] = not_executed_tids
    inv_info["not_passed_test_ids"] = not_passed_tids
    for m in missing_mods:
        problems.append(f"MISSING_REQUIRED_MODULE:{m}")
    for req in missing_tids:
        problems.append(f"MISSING_REQUIRED_TEST:{req}")
    for req in not_executed_tids:
        problems.append(f"REQUIRED_TEST_NOT_EXECUTED:{req}")
    for req in not_passed_tids:
        problems.append(f"REQUIRED_TEST_NOT_PASSED:{req}")

    if min_fuzz > 0:
        if fuzz_stats["completed_histories"] < min_fuzz:
            problems.append(
                f"INSUFFICIENT_FUZZ_HISTORIES:{fuzz_stats['completed_histories']}<{min_fuzz}"
            )
        if fuzz_stats["failed_histories"] > 0:
            problems.append(f"FAILED_FUZZ_HISTORIES:{fuzz_stats['failed_histories']}")
        if fuzz_stats["interrupted_histories"] > 0:
            problems.append(f"INTERRUPTED_FUZZ_HISTORIES:{fuzz_stats['interrupted_histories']}")
        if req_seed is not None and req_seed not in fuzz_stats["seeds"]:
            problems.append(f"MISSING_REQUIRED_FUZZ_SEED:{req_seed}")

    return test_result, buf.getvalue().strip(), problems, fuzz_stats, inv_info


def run_reproduction(
    *,
    out_dir: Path,
    tests_dir: Optional[Path] = None,
    clean: bool = False,
    create_run_subdir: bool = False,
    run_tests: bool = True,
    require_full_schema_validator: bool = False,
    required_test_names: Sequence[str] = (),
    required_manifest_path: Optional[Path] = None,
    enforce_required_manifest: bool = True,
) -> Dict[str, Any]:
    """Execute full reproducible pipeline into a fresh/empty output directory (NEVER deletes existing user files!).

    Deterministic business artifacts are written to <run_dir>/business/ (free of environment versions).
    Non-deterministic telemetry (wall clock, python/platform/validator versions, runtime) is isolated
    in <run_dir>/run_metadata/.
    """
    if clean:
        # A1: Never perform destructive rmtree even if a legacy caller passes clean=True!
        if out_dir.exists() and out_dir.is_dir() and any(out_dir.iterdir()):
            raise InputContractError(
                f"Destructive clean=True is disabled in 0.1.0 to protect user files. "
                f"Refusing to delete non-empty output directory: {out_dir}. "
                "Specify a fresh empty --out-dir or pass create_run_subdir=True."
            )

    safe_out_dir = prepare_safe_output_dir(
        out_dir,
        create_run_subdir_if_nonempty=create_run_subdir,
    )

    t0 = time.monotonic()
    started_utc = datetime.now(timezone.utc).isoformat()
    res_root = get_resource_root()
    fixtures = res_root / "fixtures"
    schemas = res_root / "schemas"

    biz_dir = safe_out_dir / "business"
    meta_dir = safe_out_dir / "run_metadata"
    biz_dir.mkdir(parents=True, exist_ok=False)
    meta_dir.mkdir(parents=True, exist_ok=False)

    log_lines: List[str] = [
        f"transfer-restriction-reconstruction 0.1.0 run started: {started_utc}",
        f"Python: {sys.version}",
        f"Platform: {platform.platform()}",
        f"Output dir: {safe_out_dir}",
        "Original Solidity/EVM executed in this run: NO (see evm_crosscheck/ for separate offline Foundry execution)",
        "",
    ]
    exit_codes: Dict[str, int] = {}

    # 1. Core 9 histories
    core_rows, core_audit = evaluate_csv_dataset(
        fixtures / "core" / "events.csv",
        fixtures / "core" / "coverage.csv",
        ordering_mode="legacy_event_id",
    )
    write_csv(biz_dir / "actual.csv", core_rows, OUTPUT_COLUMNS)
    write_json(biz_dir / "audit_trail.json", core_audit)
    exit_codes["core_engine"] = 0

    # 2. Separate control CTRL-00
    ctrl_rows, ctrl_audit = evaluate_csv_dataset(
        fixtures / "control" / "control_events.csv",
        fixtures / "control" / "control_coverage.csv",
        ordering_mode="legacy_event_id",
    )
    write_csv(biz_dir / "control_actual.csv", ctrl_rows, OUTPUT_COLUMNS)
    write_json(biz_dir / "control_audit_trail.json", ctrl_audit)
    exit_codes["control_engine"] = 0

    # 3. Extra CHECK-PRE / CHECK-POST
    extra_rows, extra_audit = evaluate_csv_dataset(
        fixtures / "extra" / "events.csv",
        fixtures / "extra" / "coverage.csv",
        ordering_mode="legacy_event_id",
    )
    write_csv(biz_dir / "extra_actual.csv", extra_rows, OUTPUT_COLUMNS)
    write_json(biz_dir / "extra_audit_trail.json", extra_audit)
    exit_codes["extra_engine"] = 0

    # 4. Separate independent comparator checks
    core_cmp_rows, core_cmp = compare_dataset(
        fixtures / "core" / "coverage.csv",
        biz_dir / "actual.csv",
        fixtures / "core" / "expected.csv",
    )
    ctrl_cmp_rows, ctrl_cmp = compare_dataset(
        fixtures / "control" / "control_coverage.csv",
        biz_dir / "control_actual.csv",
        fixtures / "control" / "control_expected.csv",
    )
    extra_cmp_rows, extra_cmp = compare_dataset(
        fixtures / "extra" / "coverage.csv",
        biz_dir / "extra_actual.csv",
        fixtures / "extra" / "expected.csv",
    )
    write_csv(biz_dir / "comparison.csv", core_cmp_rows)
    write_csv(biz_dir / "control_comparison.csv", ctrl_cmp_rows)
    write_csv(biz_dir / "extra_comparison.csv", extra_cmp_rows)
    summary = {
        "core_9_histories": core_cmp,
        "unrestricted_control_CTRL00": ctrl_cmp,
        "extra_CHECK_PRE_POST": extra_cmp,
    }
    write_json(biz_dir / "summary.json", summary)
    cmp_ok = (
        core_cmp["all_rows_match_expected"] is True
        and ctrl_cmp["all_rows_match_expected"] is True
        and extra_cmp["all_rows_match_expected"] is True
    )
    exit_codes["compare"] = 0 if cmp_ok else 1

    # 5. Extended omnibus & finality (inputs strictly separated from expected files!)
    omni_out = evaluate_omnibus(
        fixtures / "extensions" / "ext_omnibus_inputs.json",
        expected_path=fixtures / "extensions" / "ext_omnibus_expected.json",
    )
    fin_out = evaluate_finality(
        fixtures / "extensions" / "ext_finality_inputs.json",
        expected_path=fixtures / "extensions" / "ext_finality_expected.json",
    )
    write_json(biz_dir / "ext_omnibus_actual.json", omni_out)
    write_json(biz_dir / "ext_finality_actual.json", fin_out)
    ext_ok = (omni_out["all_match_expected"] is True) and (fin_out["all_match_expected"] is True)
    exit_codes["extensions"] = 0 if ext_ok else 1

    # 6. Linked exception records (7-field schema)
    rec_schema = load_schema(schemas / "linked_exception_record.schema.json")
    records = generate_exception_records(core_audit, omni_out, fin_out)
    val_report = validate_record_set(
        records,
        rec_schema,
        require_full_validator=require_full_schema_validator,
    )
    jsonl_text = "\n".join(json.dumps(r, sort_keys=False, ensure_ascii=False) for r in records) + "\n"
    (biz_dir / "linked_exception_records.jsonl").write_text(jsonl_text, encoding="utf-8")

    status_counts: Dict[str, int] = {}
    amendment_links: List[Dict[str, str]] = []
    for rec in records:
        d = rec["disposition_and_corrections"]
        st = str(d["status"])
        status_counts[st] = status_counts.get(st, 0) + 1
        if d["prior_record_id"] is not None:
            amendment_links.append(
                {
                    "record_id": str(d["record_id"]),
                    "prior_record_id": str(d["prior_record_id"]),
                    "reason": str(d["amendment_reason"]),
                }
            )
    # B2: Keep business/exception_records_summary.json strictly deterministic —
    # NO validator_version, validation engine mode, or environment metadata here!
    # Actual validator engine disclosure is recorded honestly in run_metadata/env_info.json.
    ex_summary = {
        "schema_path": "schemas/linked_exception_record.schema.json",
        "schema_field_count": len([k for k in rec_schema["required"] if k != "schema_version"]),
        "total_records": len(records),
        "status_counts": dict(sorted(status_counts.items())),
        "amendment_links": amendment_links,
        "structural_schema_valid": True,
        "semantic_validation": val_report["semantic_validation"],
        "all_records_valid": True,
    }
    write_json(biz_dir / "exception_records_summary.json", ex_summary)
    exit_codes["exception_records"] = 0

    # Deterministic business manifest (identical byte-for-byte across Python/validator versions!)
    biz_files = sorted(p for p in biz_dir.iterdir() if p.is_file() and p.name != "business_SHA256SUMS.txt")
    biz_manifest = write_strict_manifest(biz_dir, biz_files, biz_dir / "business_SHA256SUMS.txt")

    # 7. Tests (mandatory unless explicitly disabled via --no-tests for installed-wheel smoke runs)
    test_summary: Dict[str, Any]
    inv_info: Dict[str, Any] = {}
    tests_ok = True
    if run_tests:
        if tests_dir is None:
            candidate = Path(__file__).resolve().parents[2] / "tests"
            tests_dir = candidate if candidate.is_dir() else None
        t_res, t_out, t_problems, fuzz_stats, inv_info = _discover_and_run_tests(
            tests_dir,
            required_test_names=required_test_names,
            required_manifest_path=required_manifest_path,
            enforce_manifest=enforce_required_manifest,
        )
        tests_ok = (
            t_res.wasSuccessful()
            and t_res.testsRun > 0
            and not t_res.skipped
            and not t_problems
            and fuzz_stats["failed_histories"] == 0
            and fuzz_stats["interrupted_histories"] == 0
        )
        test_summary = {
            "executed": True,
            "tests_run": t_res.testsRun,
            "failures": len(t_res.failures),
            "errors": len(t_res.errors),
            "skipped": len(t_res.skipped),
            "problems": t_problems,
            "ok": tests_ok,
            "fuzz_stats": fuzz_stats,
            "required_tests_inventory": inv_info,
        }
        log_lines.append("=== Unit, Property, Boundary, Causality & Negative Tests ===")
        log_lines.append(t_out)
        log_lines.append(json.dumps(test_summary, indent=2))
        log_lines.append("")
        exit_codes["tests"] = 0 if tests_ok else 1
    else:
        test_summary = {
            "executed": False,
            "tests_run": 0,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "problems": ["NOT_RUN_BY_FLAG"],
            "ok": None,
            "fuzz_stats": new_fuzz_bucket(),
            "required_tests_inventory": inv_info,
        }
        exit_codes["tests"] = 0

    elapsed = round(time.monotonic() - t0, 4)
    overall_ok = cmp_ok and ext_ok and tests_ok and all(v == 0 for v in exit_codes.values())
    env_info = {
        "timestamp_utc": started_utc,
        "elapsed_seconds": elapsed,
        "output_dir": str(safe_out_dir),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "command": " ".join(sys.argv),
        "third_party_dependencies_used_by_core": [],
        "original_solidity_executed_in_this_run": False,
        "schema_validation_engine": val_report["structural_validation"],
        "exit_codes": exit_codes,
        "unittest_run": test_summary["tests_run"],
        "unittest_failures": test_summary["failures"],
        "unittest_errors": test_summary["errors"],
        "unittest_skipped": test_summary["skipped"],
        "unittest_ok": test_summary["ok"],
        "fuzz_histories_verified": test_summary["fuzz_stats"]["completed_histories"],
        "fuzz_stats": test_summary["fuzz_stats"],
        "required_tests_inventory": inv_info,
        "test_problems": test_summary["problems"],
        "business_manifest": biz_manifest,
        "overall_ok": overall_ok,
        "overall_exit_code": 0 if overall_ok else 1,
    }
    write_json(meta_dir / "env_info.json", env_info)
    (meta_dir / "run_log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    print(f"Core 9 histories match expected: {core_cmp['all_rows_match_expected']} ({core_cmp['n_cases']} cases)")
    print(f"CTRL-00 matches expected: {ctrl_cmp['all_rows_match_expected']} ({ctrl_cmp['n_cases']} cases)")
    print(f"Extra CHECK-PRE/POST match expected: {extra_cmp['all_rows_match_expected']} ({extra_cmp['n_cases']} cases)")
    print(f"Extensions: omnibus={omni_out['verification_status']} ({omni_out['n_cases']}), finality={fin_out['verification_status']} ({fin_out['n_cases']})")
    print(f"Exception records: valid={ex_summary['all_records_valid']} ({ex_summary['total_records']} records, {ex_summary['schema_field_count']} fields, engine={val_report['structural_validation']['mode']})")
    if test_summary["executed"]:
        print(f"Tests: {test_summary['tests_run']} run, failures={test_summary['failures']}, errors={test_summary['errors']}, skipped={test_summary['skipped']}, fuzz={test_summary['fuzz_stats']['completed_histories']}, OK={tests_ok}")
    else:
        print("Tests: NOT_RUN (smoke mode only — NOT full acceptance)")
    return env_info
