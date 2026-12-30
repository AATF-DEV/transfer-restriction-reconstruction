"""Tests for P0-7, P1-3, P1-5: zero-test failure, skips, empty datasets, swapped expected, and strict manifests."""

from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction import ValidationError, VerificationError  # noqa: E402
from transfer_restriction_reconstruction.adapters import evaluate_csv_dataset, get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.compare import compare_dataset, write_csv  # noqa: E402
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.runner import (  # noqa: E402
    run_reproduction,
    verify_strict_manifest,
    write_strict_manifest,
)
from transfer_restriction_reconstruction.state_machine import OUTPUT_COLUMNS  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestRunnerAndComparator(unittest.TestCase):
    def test_empty_test_discovery_fails_with_zero_fuzz(self) -> None:
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "empty_tests"
            out_dir = Path(tmp) / "out"
            tdir.mkdir()
            (tdir / "test_empty.py").write_text("# intentionally empty\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                info = run_reproduction(out_dir=out_dir, tests_dir=tdir, run_tests=True, enforce_required_manifest=False)
            self.assertFalse(info["overall_ok"])
            self.assertEqual(info["overall_exit_code"], 1)
            self.assertEqual(info["unittest_run"], 0)
            self.assertEqual(info["fuzz_histories_verified"], 0)
            self.assertIn("ZERO_TESTS_DISCOVERED", info["test_problems"])

    def test_skipped_test_and_missing_required_test_fail(self) -> None:
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "skip_tests"
            out_dir = Path(tmp) / "out"
            tdir.mkdir()
            (tdir / "test_skip.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('nope')\n    def test_a(self): pass\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                info = run_reproduction(
                    out_dir=out_dir,
                    tests_dir=tdir,
                    run_tests=True,
                    required_test_names=("test_must_exist",),
                    enforce_required_manifest=False,
                )
            self.assertFalse(info["overall_ok"])
            self.assertEqual(info["overall_exit_code"], 1)
            self.assertTrue(any(p.startswith("SKIPPED_TESTS") for p in info["test_problems"]))
            self.assertIn("MISSING_REQUIRED_TEST:test_must_exist", info["test_problems"])

    def test_empty_extension_datasets_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "empty.json"
            p.write_text('{"cases":[]}', encoding="utf-8")
            with self.assertRaises(ValidationError):
                evaluate_omnibus(p)
            with self.assertRaises(ValidationError):
                evaluate_finality(p)

    def test_computation_without_expected_and_swapped_01a_01b_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actual_p = Path(tmp) / "actual.csv"
            rows, _ = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
            write_csv(actual_p, rows, OUTPUT_COLUMNS)

            # Without expected -> NOT_CHECKED (never True!)
            _, nc_summary = compare_dataset(FIXTURES / "core" / "coverage.csv", actual_p, expected_path=None)
            self.assertEqual(nc_summary["verification_status"], "NOT_CHECKED")
            self.assertIsNone(nc_summary["all_rows_match_expected"])

            # Swap true_C between SEC-01A and SEC-01B in a disposable copy of expected.csv
            with (FIXTURES / "core" / "expected.csv").open("r", encoding="utf-8", newline="") as fh:
                exp_rows = list(csv.DictReader(fh))
            r_a = next(r for r in exp_rows if r["case_id"] == "SEC-01A")
            r_b = next(r for r in exp_rows if r["case_id"] == "SEC-01B")
            r_a["true_C"], r_b["true_C"] = r_b["true_C"], r_a["true_C"]
            swapped_p = Path(tmp) / "swapped_expected.csv"
            write_csv(swapped_p, exp_rows, OUTPUT_COLUMNS)

            cmp_rows, sw_summary = compare_dataset(FIXTURES / "core" / "coverage.csv", actual_p, swapped_p)
            self.assertFalse(sw_summary["all_rows_match_expected"])
            self.assertEqual(sw_summary["verification_status"], "FAIL")
            failed_ids = [r["case_id"] for r in cmp_rows if r["row_matches_expected"] == "FAIL"]
            self.assertEqual(sorted(failed_ids), ["SEC-01A", "SEC-01B"])

            # Duplicate case_id rejected
            dup_rows = list(exp_rows) + [dict(exp_rows[0])]
            dup_p = Path(tmp) / "dup_expected.csv"
            write_csv(dup_p, dup_rows, OUTPUT_COLUMNS)
            with self.assertRaises(ValidationError):
                compare_dataset(FIXTURES / "core" / "coverage.csv", actual_p, dup_p)

            # Missing case_id rejected
            miss_p = Path(tmp) / "miss_expected.csv"
            write_csv(miss_p, exp_rows[1:], OUTPUT_COLUMNS)
            with self.assertRaises(VerificationError):
                compare_dataset(FIXTURES / "core" / "coverage.csv", actual_p, miss_p)

    def test_strict_manifest_catches_missing_extra_duplicate_and_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            f1 = d / "a.txt"
            f2 = d / "b.txt"
            f1.write_text("alpha\n", encoding="utf-8")
            f2.write_text("beta\n", encoding="utf-8")
            manifest = d / "SHA256SUMS.txt"
            write_strict_manifest(d, [f1, f2], manifest)

            ok = verify_strict_manifest(manifest, d, expected_files={"a.txt", "b.txt"}, check_no_extra_in_dir=d)
            self.assertTrue(ok["verified"])

            # Extra file on disk fails
            (d / "extra.txt").write_text("sneaky\n", encoding="utf-8")
            bad_extra = verify_strict_manifest(manifest, d, expected_files={"a.txt", "b.txt"}, check_no_extra_in_dir=d)
            self.assertFalse(bad_extra["verified"])
            self.assertEqual(bad_extra["extra_on_disk"], ["extra.txt"])
            (d / "extra.txt").unlink()

            # Duplicate line in manifest fails
            lines = manifest.read_text(encoding="utf-8").splitlines()
            manifest.write_text("\n".join(lines + [lines[0]]) + "\n", encoding="utf-8")
            bad_dup = verify_strict_manifest(manifest, d, expected_files={"a.txt", "b.txt"})
            self.assertFalse(bad_dup["verified"])
            self.assertEqual(bad_dup["duplicates"], ["a.txt"])
            manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Missing expected entry fails
            bad_miss = verify_strict_manifest(manifest, d, expected_files={"a.txt", "b.txt", "c.txt"})
            self.assertFalse(bad_miss["verified"])
            self.assertIn("MISSING_EXPECTED:c.txt", bad_miss["missing"])

            # Tampered file fails
            f1.write_text("tampered\n", encoding="utf-8")
            bad_hash = verify_strict_manifest(manifest, d, expected_files={"a.txt", "b.txt"})
            self.assertFalse(bad_hash["verified"])
            self.assertEqual(bad_hash["hash_mismatches"], ["a.txt"])

    def test_clean_reproduction_refuses_nonempty_dir_and_catches_stale_artifacts(self) -> None:
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            nonempty = Path(tmp) / "existing_dir"
            biz_sub = nonempty / "business"
            biz_sub.mkdir(parents=True)
            stale = biz_sub / "stale_old.csv"
            stale_bytes = b"old,data\n1,2\n"
            stale.write_bytes(stale_bytes)

            with self.assertRaises(Exception):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    run_reproduction(out_dir=nonempty, run_tests=False, clean=True)
            # Sentinel MUST remain byte-for-byte intact!
            self.assertTrue(stale.exists())
            self.assertEqual(stale.read_bytes(), stale_bytes)

            fresh = Path(tmp) / "fresh_out"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                info = run_reproduction(out_dir=fresh, run_tests=False, clean=False)
            self.assertTrue(info["overall_ok"])
            biz_dir = fresh / "business"
            manifest = biz_dir / "business_SHA256SUMS.txt"
            ok = verify_strict_manifest(manifest, biz_dir, check_no_extra_in_dir=biz_dir)
            self.assertTrue(ok["verified"])

            # Introducing an extra/stale file causes strict manifest verification to fail
            extra = biz_dir / "stale_old.csv"
            extra.write_text("stale\n", encoding="utf-8")
            bad = verify_strict_manifest(manifest, biz_dir, check_no_extra_in_dir=biz_dir)
            self.assertFalse(bad["verified"])
            self.assertEqual(bad["extra_on_disk"], ["stale_old.csv"])

    def test_bundled_resources_match_top_level(self) -> None:
        res_root = get_resource_root()
        for sub in ("schemas", "examples", "fixtures"):
            top_dir = ROOT / sub
            pkg_dir = res_root / sub
            top_files = {p.relative_to(top_dir).as_posix(): p.read_bytes() for p in top_dir.rglob("*") if p.is_file()}
            pkg_files = {p.relative_to(pkg_dir).as_posix(): p.read_bytes() for p in pkg_dir.rglob("*") if p.is_file()}
            self.assertEqual(set(top_files.keys()), set(pkg_files.keys()), f"File list mismatch in {sub}")
            for rel in sorted(top_files):
                self.assertEqual(top_files[rel], pkg_files[rel], f"Content mismatch in {sub}/{rel}")


if __name__ == "__main__":
    unittest.main()
