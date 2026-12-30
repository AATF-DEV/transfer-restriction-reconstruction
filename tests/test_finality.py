"""Tests for P0-6 finality, reorganization reversion, pending benchmarks, missing timestamps, and boundaries."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction import (  # noqa: E402
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    ValidationError,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestFinalityAndReorg(unittest.TestCase):
    def _base_case(self, case_id: str = "SEC-08B"):
        data = json.loads((FIXTURES / "extensions" / "ext_finality_inputs.json").read_text(encoding="utf-8"))
        return copy.deepcopy(next(c for c in data["cases"] if c["case_id"] == case_id))

    def _run_one(self, case_obj):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fin.json"
            p.write_text(json.dumps({"cases": [case_obj]}), encoding="utf-8")
            return evaluate_finality(p)

    def test_sec08a_and_sec08b_baseline(self) -> None:
        out = evaluate_finality(
            FIXTURES / "extensions" / "ext_finality_inputs.json",
            expected_path=FIXTURES / "extensions" / "ext_finality_expected.json",
        )
        self.assertTrue(out["all_match_expected"])
        by_id = {c["case_id"]: c for c in out["cases"]}
        self.assertEqual(by_id["SEC-08A"]["true_C"], 100)
        self.assertEqual(by_id["SEC-08A"]["replay_C_at_V"], 100)
        self.assertTrue(by_id["SEC-08A"]["naive_false_positive_if_treated_final"])
        self.assertEqual(by_id["SEC-08B"]["true_C"], 0)
        self.assertEqual(by_id["SEC-08B"]["replay_C_at_V"], "UNKNOWN")
        self.assertIn("PENDING_FINALITY", by_id["SEC-08B"]["reason_codes_at_V"])
        self.assertEqual(by_id["SEC-08B"]["replay_C_at_W"], 0)
        self.assertTrue(by_id["SEC-08B"]["amended_at_W"])

    def test_always_pending_excluded_from_benchmark_and_false_positive(self) -> None:
        c = self._base_case("SEC-08B")
        c["event"]["outcome"] = "pending"
        c["event"]["finalized_tick"] = None
        c["finalized_through_C_at_V"] = "no"
        c["finalized_through_C_at_W"] = "no"
        rep = self._run_one(c)
        r = rep["cases"][0]
        self.assertEqual(r["true_C"], "UNKNOWN")
        self.assertFalse(r["benchmark_resolved"])
        self.assertIsNone(r["naive_false_positive_if_treated_final"])
        self.assertEqual(rep["unresolved_benchmarks_excluded_from_accuracy"], 1)
        self.assertEqual(rep["naive_false_positives_among_resolved"], 0)
        self.assertIsNone(rep["all_match_expected"])
        self.assertEqual(rep["verification_status"], "NOT_CHECKED")

    def test_missing_finalization_or_reorg_timestamp_returns_unknown(self) -> None:
        c_fin = self._base_case("SEC-08B")
        c_fin["event"]["finalized_tick"] = None
        c_fin["finalized_through_C_at_W"] = "yes"
        r_fin = self._run_one(c_fin)["cases"][0]
        self.assertEqual(r_fin["replay_C_at_W"], "UNKNOWN")
        self.assertIn("MISSING_CONFIRMATION_TIME", r_fin["reason_codes_at_W"])
        self.assertEqual(r_fin["true_C"], "UNKNOWN")

        c_rev = self._base_case("SEC-08A")
        c_rev["event"]["reorg_reverted_tick"] = None
        r_rev = self._run_one(c_rev)["cases"][0]
        self.assertEqual(r_rev["replay_C_at_V"], "UNKNOWN")
        self.assertIn("MISSING_CONFIRMATION_TIME", r_rev["reason_codes_at_V"])

    def test_conflicting_finality_evidence(self) -> None:
        c = self._base_case("SEC-08B")
        c["event"]["finalized_tick"] = 120
        c["event"]["reorg_reverted_tick"] = 125
        r_v = self._run_one(c)["cases"][0]
        self.assertEqual(r_v["replay_C_at_W"], "UNKNOWN")
        self.assertIn("CONFLICTING_EVIDENCE", r_v["reason_codes_at_W"])

    def test_exact_finalization_boundary_ticks(self) -> None:
        pos = PositionSpec("POS-FBND", "SYNTH", "W", 100)
        ev = EventRecord(
            1, "R2", "block_out", -8, -6,
            finality_outcome="finalized", finalized_tick=100, requires_explicit_finality_time=True,
        )
        bundle = EvidenceBundle(
            events=(ev,),
            coverage=(CoverageAssertion(0, 99, True), CoverageAssertion(0, 100, True)),
            finality_assertions=(CoverageAssertion(0, 99, False, scope="finality"), CoverageAssertion(0, 100, True, scope="finality")),
        )
        r99 = reconstruct_position(pos, 0, 99, bundle)
        self.assertIsNone(r99.closing_transfer_capacity)
        self.assertIn("PENDING_FINALITY", r99.reason_codes)

        r100 = reconstruct_position(pos, 0, 100, bundle)
        self.assertEqual(r100.closing_transfer_capacity, 0)

    def test_invalid_finality_flag_rejected(self) -> None:
        c = self._base_case("SEC-08A")
        c["finalized_through_C_at_V"] = "maybe"
        with self.assertRaises(ValidationError):
            self._run_one(c)


if __name__ == "__main__":
    unittest.main()
