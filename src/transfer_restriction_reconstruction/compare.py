"""Independent comparator separating computation from verification (stdlib only)."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adapters import load_coverage_csv
from .errors import InputContractError, VerificationError
from .state_machine import OUTPUT_COLUMNS

METHODS = (
    "balance_only_V",
    "current_capacity_V",
    "replay_C_at_V",
    "replay_C_at_W",
)


def _read_table(path: Path) -> List[Dict[str, str]]:
    if not path.is_file():
        raise InputContractError(f"Missing CSV table: {path}")
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames != OUTPUT_COLUMNS:
            raise InputContractError(
                f"{path.name}: expected columns {OUTPUT_COLUMNS}, got {reader.fieldnames}"
            )
        rows = list(reader)
    if not rows:
        raise InputContractError(f"{path.name}: table has no data rows")
    return rows


def _index_rows(rows: List[Dict[str, str]], label: str) -> Dict[str, Dict[str, str]]:
    indexed: Dict[str, Dict[str, str]] = {}
    for row in rows:
        cid = (row.get("case_id") or "").strip()
        if not cid:
            raise InputContractError(f"{label}: blank case_id")
        if cid in indexed:
            raise InputContractError(f"{label}: duplicate case_id {cid!r}")
        indexed[cid] = row
    return indexed


def compare_dataset(
    coverage_path: Path,
    actual_path: Path,
    expected_path: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Compare actual CSV against coverage and optional expected CSV.

    If expected_path is None, computation proceeds cleanly with verification_status='NOT_CHECKED'
    and all_rows_match_expected=None (never silently reporting True!).
    """
    coverage = load_coverage_csv(coverage_path)
    actual_rows = _index_rows(_read_table(actual_path), actual_path.name)

    if set(actual_rows) != set(coverage):
        raise VerificationError(
            f"Actual vs coverage case mismatch: {sorted(set(actual_rows) ^ set(coverage))}"
        )

    if expected_path is None:
        return (
            [
                {
                    "case_id": cid,
                    "row_matches_expected": "NOT_CHECKED",
                    "mismatched_columns": "",
                    "true_C": actual_rows[cid]["true_C"],
                }
                for cid in sorted(actual_rows)
            ],
            {
                "n_cases": len(actual_rows),
                "coverage_mirror_check": "NOT_CHECKED",
                "verification_status": "NOT_CHECKED",
                "all_rows_match_expected": None,
                "mismatches": [],
                "method_diagnostics_vs_true_C": {},
            },
        )

    expected_rows = _index_rows(_read_table(expected_path), expected_path.name)
    if set(expected_rows) != set(coverage):
        raise VerificationError(
            f"Coverage vs expected case mismatch: {sorted(set(coverage) ^ set(expected_rows))}"
        )
    if set(actual_rows) != set(expected_rows):
        raise VerificationError(
            f"Actual vs expected case mismatch: {sorted(set(actual_rows) ^ set(expected_rows))}"
        )

    for cid in sorted(coverage):
        cov = coverage[cid]
        exp = expected_rows[cid]
        if (
            exp["complete_through_C_at_V"] != cov["complete_through_C_at_V"]
            or exp["complete_through_C_at_W"] != cov["complete_through_C_at_W"]
        ):
            raise VerificationError(
                f"Coverage mirror mismatch for {cid}: "
                f"coverage=({cov['complete_through_C_at_V']}, {cov['complete_through_C_at_W']}) vs "
                f"expected=({exp['complete_through_C_at_V']}, {exp['complete_through_C_at_W']})"
            )

    comparison_rows: List[Dict[str, Any]] = []
    all_match = True
    mismatches: List[str] = []

    tallies: Dict[str, Dict[str, Any]] = {
        m: {
            "exact_match_vs_true_C": 0,
            "misclassified_vs_true_C": 0,
            "unknown_vs_true_C": 0,
            "missing_or_unresolved_benchmark": 0,
            "exact_match_cases": [],
            "misclassified_cases": [],
            "unknown_cases": [],
            "missing_or_unresolved_cases": [],
        }
        for m in METHODS
    }

    for cid in sorted(expected_rows):
        exp = expected_rows[cid]
        act = actual_rows[cid]
        diffs = [col for col in OUTPUT_COLUMNS if exp[col] != act[col]]
        row_ok = len(diffs) == 0
        if not row_ok:
            all_match = False
            mismatches.append(f"{cid}: mismatched columns {diffs}")

        # Compare methods against the authoritative expected true_C (NOT mutating silently if swapped!)
        true_c = exp["true_C"]
        row_out: Dict[str, Any] = {
            "case_id": cid,
            "row_matches_expected": "PASS" if row_ok else "FAIL",
            "mismatched_columns": ";".join(diffs),
            "true_C_expected": true_c,
            "true_C_actual": act["true_C"],
        }
        for m in METHODS:
            val = act[m]
            if true_c in ("", "UNKNOWN", "null", "None"):
                status = "BENCHMARK_UNRESOLVED"
                tallies[m]["missing_or_unresolved_benchmark"] += 1
                tallies[m]["missing_or_unresolved_cases"].append(cid)
            elif val in ("UNKNOWN", "", "null", "None"):
                status = "UNKNOWN"
                tallies[m]["unknown_vs_true_C"] += 1
                tallies[m]["unknown_cases"].append(cid)
            elif val == true_c:
                status = "EXACT_MATCH"
                tallies[m]["exact_match_vs_true_C"] += 1
                tallies[m]["exact_match_cases"].append(cid)
            else:
                status = "MISCLASSIFIED"
                tallies[m]["misclassified_vs_true_C"] += 1
                tallies[m]["misclassified_cases"].append(f"{cid} ({val} vs {true_c})")
            row_out[f"{m}_actual"] = val
            row_out[f"{m}_expected"] = exp[m]
            row_out[f"{m}_vs_true_C"] = status
        comparison_rows.append(row_out)

    return comparison_rows, {
        "n_cases": len(expected_rows),
        "coverage_mirror_check": "PASS",
        "verification_status": "PASS" if all_match else "FAIL",
        "all_rows_match_expected": all_match,
        "mismatches": mismatches,
        "method_diagnostics_vs_true_C": tallies,
        "scope_note": (
            "Diagnostic counts are derived strictly from the rows in this dataset. "
            "UNKNOWN and unresolved benchmarks are separated from MISCLASSIFIED and must "
            "not be extrapolated to industry error rates."
        ),
    }


def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: Optional[List[str]] = None) -> None:
    if not rows:
        raise InputContractError(f"Refusing to write empty CSV table: {path.name}")
    cols = fieldnames or list(rows[0].keys())
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row[k] for k in cols})


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False) + "\n", encoding="utf-8")
