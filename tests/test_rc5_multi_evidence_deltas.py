"""RC5 permanent regression tests for F3 (non-suppressed multi-evidence delta reporting)."""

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
    EventRecord,
    EvidenceBundle,
    PositionSpec,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)
from transfer_restriction_reconstruction.evidence_deltas import (  # noqa: E402
    compare_visible_evidence,
    snapshot_from_prior_record,
    snapshot_from_result,
)


def _pos() -> PositionSpec:
    return PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)


class TestRC5MultiEvidenceDeltas(unittest.TestCase):
    def test_f3_exact_repro_path_a_emits_both_event_finality_and_coverage_completion(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            events=(
                EventRecord(
                    1,
                    "R-DEMO",
                    "block_out",
                    -15,
                    -10,
                    finality_outcome="finalized",
                    finalized_tick=120,
                    requires_explicit_finality_time=True,
                ),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
            finality_assertions=(CoverageAssertion(0, 130, True, scope="finality"),),
            finality_policy="require_assertion",
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-F3-100")

        r150_a = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        types_a = {c["change_type"] for c in r150_a.amendment.evidence_changes}
        self.assertIn("FINALITY_CONFIRMED", types_a)
        self.assertIn("FINALITY_COVERAGE_COMPLETED", types_a)
        self.assertIn(
            "FINALITY_CONFIRMED:event_id=1,restriction_id=R-DEMO,missing_confirmation_time->finalized@tick=120",
            r150_a.amendment.evidence_delta,
        )
        self.assertIn("FINALITY_COVERAGE_COMPLETED@tick=130", r150_a.amendment.evidence_delta)
        for ch in r150_a.amendment.evidence_changes:
            self.assertIn("evidence_scope", ch)
            self.assertIn("subject_id", ch)

        txt = format_text_report(r150_a)
        self.assertIn("FINALITY_CONFIRMED", txt)
        self.assertIn("FINALITY_COVERAGE_COMPLETED", txt)

        rec150 = build_exception_record(r150_a, record_id="EX-F3-150", prior_record=rec100)
        self.assertIn("FINALITY_CONFIRMED", rec150["disposition_and_corrections"]["amendment_reason"])
        self.assertIn("FINALITY_COVERAGE_COMPLETED", rec150["disposition_and_corrections"]["amendment_reason"])
        rep_dict = r150_a.to_json_dict()
        self.assertEqual(rep_dict.get("finality_coverage_status"), "complete")
        self.assertEqual(rep_dict.get("finality_observed_tick"), 130)

        r125 = reconstruct_position(pos, 0, 125, bundle, prior_record=rec100)
        rec125 = build_exception_record(r125, record_id="EX-F3-125", prior_record=rec100)
        r150_b = reconstruct_position(pos, 0, 150, bundle, prior_record=rec125)
        cum_b = {c["change_type"] for c in r125.amendment.evidence_changes} | {
            c["change_type"] for c in r150_b.amendment.evidence_changes
        }
        self.assertEqual(types_a, cum_b)

        r160 = reconstruct_position(pos, 0, 160, bundle, prior_record=rec150)
        self.assertEqual(r160.amendment.amendment_reason, "none")
        self.assertEqual(r160.amendment.evidence_changes, ())

    def test_f3_multi_event_simultaneous_confirm_revert_late_and_coverage(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            events=(
                EventRecord(1, "R1", "hold_on", -20, -10, amount=10, finality_outcome="finalized", finalized_tick=120, requires_explicit_finality_time=True),
                EventRecord(2, "R2", "hold_on", -15, -10, amount=15, finality_outcome="reverted", reorg_reverted_tick=125, requires_explicit_finality_time=True),
                EventRecord(3, "R3", "hold_on", -5, 135, amount=20, finality_outcome="finalized", finalized_tick=140, requires_explicit_finality_time=True),
            ),
            coverage=(
                CoverageAssertion(0, 50, False),
                CoverageAssertion(0, 145, True),
            ),
            finality_assertions=(CoverageAssertion(0, 142, True, scope="finality"),),
            finality_policy="require_assertion",
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-M-100")
        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        types = {c["change_type"] for c in r150.amendment.evidence_changes}
        self.assertTrue(
            {
                "FINALITY_CONFIRMED",
                "FINALITY_REVERTED",
                "LATE_PRE_CLOSE_EVENT_OBSERVED",
                "HISTORY_COVERAGE_COMPLETED",
                "FINALITY_COVERAGE_COMPLETED",
            }.issubset(types)
        )
        encoded = json.dumps(r150.to_json_dict())
        decoded = json.loads(encoded)
        for ch in decoded["amendment"]["evidence_changes"]:
            self.assertIn("evidence_scope", ch)
            self.assertIn("subject_id", ch)

        delta = compare_visible_evidence(
            snapshot_from_prior_record(rec100, 0),
            snapshot_from_result(r150),
        )
        delta_types = {c["change_type"] for c in delta.evidence_changes}
        self.assertTrue(
            {
                "FINALITY_CONFIRMED",
                "FINALITY_REVERTED",
                "LATE_PRE_CLOSE_EVENT_OBSERVED",
                "HISTORY_COVERAGE_COMPLETED",
                "FINALITY_COVERAGE_COMPLETED",
            }.issubset(delta_types)
        )

    def test_f3_simultaneous_conflict_detected_and_resolved_plus_same_tick_sources(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            coverage=(
                CoverageAssertion(0, 50, True),
                CoverageAssertion(0, 50, False),
                CoverageAssertion(0, 130, True),
            ),
            finality_assertions=(
                CoverageAssertion(0, 140, True, scope="finality"),
                CoverageAssertion(0, 140, False, scope="finality"),
            ),
            finality_policy="require_assertion",
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-MIX-100")
        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        types = {c["change_type"] for c in r150.amendment.evidence_changes}
        self.assertIn("HISTORY_COVERAGE_CONFLICT_RESOLVED", types)
        self.assertIn("FINALITY_COVERAGE_CONFLICT_DETECTED", types)

        b_same = EvidenceBundle(
            events=(
                EventRecord(1, "R1", "hold_on", -10, 120, amount=5, source="src_a"),
                EventRecord(2, "R2", "hold_on", -10, 120, amount=7, source="src_b"),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        rs100 = build_exception_record(reconstruct_position(pos, 0, 100, b_same), record_id="EX-ST-100")
        rs150 = reconstruct_position(pos, 0, 150, b_same, prior_record=rs100)
        late = [c for c in rs150.amendment.evidence_changes if c["change_type"] == "LATE_PRE_CLOSE_EVENT_OBSERVED"]
        self.assertEqual({c["subject_id"] for c in late}, {"event:1", "event:2"})

    def test_f3_omnibus_attribution_and_coverage_completion_both_reported(self) -> None:
        pos = PositionSpec("OMNI-100", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        bundle = EvidenceBundle(
            events=(
                EventRecord(1, "R1", "hold_on", -15, -10, amount=20, attributed_customer="alice", attribution_observed_tick=130),
            ),
            coverage=(
                CoverageAssertion(0, 50, False),
                CoverageAssertion(0, 140, True),
            ),
        )
        r100 = build_exception_record(reconstruct_position(pos, 0, 100, bundle), record_id="EX-OA-100")
        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=r100)
        types = {c["change_type"] for c in r150.amendment.evidence_changes}
        self.assertIn("CUSTOMER_ATTRIBUTION_RECEIVED", types)
        self.assertIn("HISTORY_COVERAGE_COMPLETED", types)


if __name__ == "__main__":
    unittest.main()
