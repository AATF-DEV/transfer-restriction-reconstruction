"""Tests for P0-1 strict bitemporal visibility, future-evidence isolation, and CHECK-PRE/POST."""

from __future__ import annotations

import json
import sys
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
    SnapshotReading,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import evaluate_csv_dataset, get_resource_root  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestVisibilityAndCausality(unittest.TestCase):
    def test_sec06c_initial_record_contains_zero_future_metadata(self) -> None:
        _, audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        from transfer_restriction_reconstruction.records import generate_exception_records
        from transfer_restriction_reconstruction.finality import evaluate_finality
        from transfer_restriction_reconstruction.omnibus import evaluate_omnibus

        omni = evaluate_omnibus(FIXTURES / "extensions" / "ext_omnibus_inputs.json")
        fin = evaluate_finality(FIXTURES / "extensions" / "ext_finality_inputs.json")
        recs = generate_exception_records(audit, omni, fin)
        by_id = {r["disposition_and_corrections"]["record_id"]: r for r in recs}

        v = by_id["EX-SEC-06C-V"]
        w = by_id["EX-SEC-06C-W"]
        self.assertIsNone(v["effective_time"]["effective_tick"])
        self.assertIsNone(v["observation_time"]["observed_tick"])
        self.assertEqual(v["effective_time"]["finality_status"], "unknown")
        self.assertIsNone(v["quantity_and_scope"]["affected_quantity"])
        self.assertEqual(v["quantity_and_scope"]["quantity_under_review"], 100)
        self.assertIsNone(v["quantity_and_scope"]["capacity_bounds"])
        self.assertEqual(v["evidence_provenance"]["event_references"], [])
        self.assertTrue(v["disposition_and_corrections"]["escalation_required"])
        # Ensure neither 130 nor -15 nor W1 leaked anywhere inside v
        v_text = json.dumps(v)
        self.assertNotIn("130", v_text)
        self.assertNotIn("-15", v_text)
        self.assertNotIn('"W1"', v_text)

        self.assertEqual(w["effective_time"]["effective_tick"], -15)
        self.assertEqual(w["observation_time"]["observed_tick"], 130)
        self.assertEqual(w["observation_time"]["review_tick"], 150)
        self.assertEqual(w["quantity_and_scope"]["affected_quantity"], 100)
        self.assertEqual(w["quantity_and_scope"]["quantity_under_review"], 0)
        self.assertEqual(w["quantity_and_scope"]["capacity_bounds"], [0, 0])
        self.assertEqual(w["disposition_and_corrections"]["prior_record_id"], "EX-SEC-06C-V")
        self.assertEqual(w["disposition_and_corrections"]["status"], "AMENDED")
        self.assertEqual(w["disposition_and_corrections"]["amended_determination"], 0)

    def test_check_pre_and_check_post_extra_fixture(self) -> None:
        rows, audit = evaluate_csv_dataset(FIXTURES / "extra" / "events.csv", FIXTURES / "extra" / "coverage.csv")
        by_id = {r["case_id"]: r for r in rows}
        self.assertEqual(by_id["CHECK-PRE"]["replay_C_at_V"], "UNKNOWN")
        self.assertEqual(by_id["CHECK-PRE"]["replay_C_at_W"], 0)
        self.assertEqual(by_id["CHECK-POST"]["replay_C_at_V"], "UNKNOWN")
        self.assertEqual(by_id["CHECK-POST"]["replay_C_at_W"], 100)
        self.assertEqual(audit["cases"]["CHECK-PRE"]["method_C_replay"]["pre_close_event_ids_at_V"], [])
        self.assertEqual(audit["cases"]["CHECK-POST"]["method_C_replay"]["pre_close_event_ids_at_V"], [])

    def test_identical_visible_prefix_different_and_removed_future_suffix(self) -> None:
        pos = PositionSpec("POS-PREFIX", "SYNTH", "W-PFX", 100)
        base_cov = (CoverageAssertion(0, 100, False),)
        base_snap = (SnapshotReading(100, 100, 100, 0, "snap-100"),)
        known_ev = EventRecord(1, "KNOWN-1", "hold_on", -20, 50, amount=10)

        b_none = EvidenceBundle(events=(known_ev,), coverage=base_cov, snapshots=base_snap)
        b_pre = EvidenceBundle(
            events=(known_ev, EventRecord(2, "FUT-PRE-SECRET", "block_out", -15, 130)),
            coverage=base_cov + (CoverageAssertion(0, 150, True),),
            snapshots=base_snap,
        )
        b_post = EvidenceBundle(
            events=(known_ev, EventRecord(2, "FUT-POST-SECRET", "block_out", 15, 130)),
            coverage=base_cov + (CoverageAssertion(0, 150, True),),
            snapshots=base_snap,
        )

        r_none = reconstruct_position(pos, 0, 100, b_none)
        r_pre = reconstruct_position(pos, 0, 100, b_pre)
        r_post = reconstruct_position(pos, 0, 100, b_post)

        # JSON, text, and exception records MUST be byte-for-byte identical at R=100!
        self.assertEqual(r_none.to_json_dict(), r_pre.to_json_dict())
        self.assertEqual(r_none.to_json_dict(), r_post.to_json_dict())
        self.assertEqual(format_text_report(r_none), format_text_report(r_pre))
        self.assertEqual(format_text_report(r_none), format_text_report(r_post))
        self.assertEqual(build_exception_record(r_none), build_exception_record(r_pre))
        self.assertEqual(build_exception_record(r_none), build_exception_record(r_post))
        self.assertNotIn("FUT-", format_text_report(r_pre))
        self.assertNotIn("FUT-", json.dumps(r_pre.to_json_dict()))

        # Confirm divergence appears only at W=150
        self.assertEqual(reconstruct_position(pos, 0, 150, b_pre).closing_transfer_capacity, 0)
        self.assertEqual(reconstruct_position(pos, 0, 150, b_post).closing_transfer_capacity, 90)

    def test_never_reuses_old_snapshot_for_later_review_tick(self) -> None:
        pos = PositionSpec("POS-SNAP", "SYNTH", "W", 100)
        bundle = EvidenceBundle(
            events=(),
            coverage=(CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True)),
            snapshots=(SnapshotReading(100, 100, 100, 40, "snap-100"),),
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        self.assertEqual(r100.current_transfer_capacity, 40)
        r120 = reconstruct_position(pos, 0, 120, bundle)
        self.assertIsNone(r120.current_transfer_capacity)
        self.assertIsNone(r120.current_snapshot)


if __name__ == "__main__":
    unittest.main()
