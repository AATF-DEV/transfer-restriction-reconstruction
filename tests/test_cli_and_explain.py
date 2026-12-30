"""Tests for CLI-1..4: CWD independence, JSON/text parity, exit codes, CSV, prior-record, and append-only history."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPLAIN = ROOT / "explain.py"
EXAMPLES = ROOT / "examples"


class TestCLIAndExplain(unittest.TestCase):
    def _run_cli(self, args, cwd: Path):
        return subprocess.run(
            [sys.executable, str(EXPLAIN), *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_arbitrary_cwd_json_and_text_same_source_and_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            p1 = self._run_cli(["--case", "SEC-06C", "--close", "0", "--as-of", "100", "--format", "json"], cwd)
            p2 = self._run_cli(["--case", "SEC-06C", "--close", "0", "--as-of", "100", "--format", "json"], cwd)
            self.assertEqual(p1.returncode, 0)
            self.assertEqual(p1.stdout, p2.stdout)  # byte-for-byte deterministic
            o = json.loads(p1.stdout)
            self.assertEqual(o["status"], "UNKNOWN")
            self.assertIsNone(o["closing_transfer_capacity"])
            self.assertEqual(o["current_transfer_capacity"], 0)
            self.assertNotIn(str(ROOT), p1.stdout)  # no absolute paths leaked

            pt = self._run_cli(["--case", "SEC-06C", "--close", "0", "--as-of", "100", "--format", "text"], cwd)
            self.assertEqual(pt.returncode, 0)
            self.assertIn("UNKNOWN", pt.stdout)
            self.assertIn("MISSING_HISTORY", pt.stdout)
            self.assertNotIn("130", pt.stdout)
            self.assertNotIn("-15", pt.stdout)

            p150 = self._run_cli(["--case", "SEC-06C", "--close", "0", "--as-of", "150", "--format", "text"], cwd)
            self.assertEqual(p150.returncode, 0)
            self.assertIn("Closing Transfer Capacity : 0", p150.stdout)
            self.assertIn("observed=130", p150.stdout)

    def test_error_exit_codes_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            # R < C
            r1 = self._run_cli(["--case", "SEC-01A", "--close", "10", "--as-of", "5", "--format", "json"], cwd)
            self.assertNotEqual(r1.returncode, 0)
            # Unknown case
            r2 = self._run_cli(["--case", "NO-SUCH-CASE", "--close", "0", "--as-of", "100", "--format", "json"], cwd)
            self.assertNotEqual(r2.returncode, 0)
            # Both --case and --input
            r3 = self._run_cli(["--case", "SEC-01A", "--input", str(EXAMPLES / "example-input.json"), "--close", "0", "--as-of", "100"], cwd)
            self.assertNotEqual(r3.returncode, 0)

    def test_custom_json_and_csv_plus_append_only_history_and_prior_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            hp = cwd / "amendment_history.jsonl"

            # 3-step custom position timeline: close=10, reviews=30 (UNKNOWN), 45 (event observed, still incomplete), 50 (RESOLVED 150)
            r30 = self._run_cli(
                ["--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "30",
                 "--format", "json", "--history-file", str(hp), "--record-id", "EX-ALPHA-30", "--save-dir", str(cwd / "s30"), "--emit-exception-record"],
                cwd,
            )
            self.assertEqual(r30.returncode, 0, r30.stderr)
            o30 = json.loads(r30.stdout)
            self.assertEqual(o30["status"], "UNKNOWN")
            self.assertEqual(o30["current_transfer_capacity"], 250)
            self.assertNotIn("HOLD-A2", r30.stdout)
            b30 = hp.read_bytes()

            r45 = self._run_cli(
                ["--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "45",
                 "--format", "json", "--history-file", str(hp), "--record-id", "EX-ALPHA-45"],
                cwd,
            )
            self.assertEqual(r45.returncode, 0, r45.stderr)
            o45 = json.loads(r45.stdout)
            self.assertEqual(o45["status"], "AMENDED")
            self.assertIsNone(o45["closing_transfer_capacity"])
            self.assertIsNone(o45["current_transfer_capacity"])  # snapshot at 30 NOT reused at 45!
            self.assertIn("HOLD-A2", json.dumps(o45["included_events"]))
            b45 = hp.read_bytes()
            self.assertTrue(b45.startswith(b30))

            r50 = self._run_cli(
                ["--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "50",
                 "--format", "json", "--history-file", str(hp), "--record-id", "EX-ALPHA-50"],
                cwd,
            )
            self.assertEqual(r50.returncode, 0, r50.stderr)
            o50 = json.loads(r50.stdout)
            self.assertEqual(o50["status"], "AMENDED")
            self.assertEqual(o50["closing_transfer_capacity"], 150)  # 250 - 60 - 40; HOLD-A1 release at 20 excluded!
            b50 = hp.read_bytes()
            self.assertTrue(b50.startswith(b45))
            self.assertEqual(len(hp.read_text(encoding="utf-8").splitlines()), 3)

            # Re-running r50 is idempotent (no duplicate line)
            r50_dup = self._run_cli(
                ["--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "50",
                 "--format", "json", "--history-file", str(hp), "--record-id", "EX-ALPHA-50"],
                cwd,
            )
            self.assertEqual(r50_dup.returncode, 0, r50_dup.stderr)
            self.assertEqual(hp.read_bytes(), b50)

            # Explicit --prior-record
            r_prior = self._run_cli(
                ["--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "50",
                 "--prior-record", str(cwd / "s30" / "exception_record.json"), "--format", "json"],
                cwd,
            )
            self.assertEqual(r_prior.returncode, 0, r_prior.stderr)
            op = json.loads(r_prior.stdout)
            self.assertEqual(op["amendment"]["prior_record_id"], "EX-ALPHA-30")

            # Custom CSV with order keys
            rcsv = self._run_cli(
                ["--input", str(EXAMPLES / "custom-events.csv"), "--coverage", str(EXAMPLES / "custom-coverage.csv"),
                 "--initial-balance", "100", "--close", "0", "--as-of", "10", "--format", "json"],
                cwd,
            )
            self.assertEqual(rcsv.returncode, 0, rcsv.stderr)
            self.assertEqual(json.loads(rcsv.stdout)["closing_transfer_capacity"], 80)  # H-CSV-1 released, H-CSV-2 (20) active


if __name__ == "__main__":
    unittest.main()
