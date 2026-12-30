"""RC5 permanent regression tests for F4 (conflict lifecycle: detected, persistent, resolved, out_of_scope, scope_limited)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction import (  # noqa: E402
    CONFLICT_ATTRIBUTION,
    CONFLICT_EVENT_FINALITY,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_SNAPSHOT,
    CoverageAssertion,
    EventRecord,
    EvidenceBundle,
    PositionSpec,
    SnapshotReading,
    build_exception_record,
    reconstruct_position,
)
from transfer_restriction_reconstruction.evidence_deltas import (  # noqa: E402
    VisibleEvidenceSnapshot,
    compare_visible_evidence,
)


def _pos() -> PositionSpec:
    return PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)


class TestRC5ConflictLifecycle(unittest.TestCase):
    def test_f4_snapshot_conflict_leaving_window_reports_out_of_scope(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 40, "s1"),
                SnapshotReading(100, 100, 100, 80, "s2"),
                SnapshotReading(150, 150, 100, 100, "s3"),
            ),
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        self.assertEqual([c["conflict_type"] for c in r100.conflicts], [CONFLICT_SNAPSHOT])
        rec100 = build_exception_record(r100, record_id="EX-S-100")

        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        self.assertEqual(r150.current_transfer_capacity, 100)
        self.assertEqual(r150.closing_transfer_capacity, 100)
        self.assertEqual(r150.conflicts, ())
        self.assertIn("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", r150.amendment.amendment_reason)
        self.assertNotIn("SNAPSHOT_CONFLICT_RESOLVED", r150.amendment.amendment_reason)
        oos = [c for c in r150.amendment.evidence_changes if c["change_type"] == "SNAPSHOT_CONFLICT_OUT_OF_SCOPE"]
        self.assertEqual(len(oos), 1)
        self.assertEqual(oos[0]["current_status"], "out_of_scope")

        rec150 = build_exception_record(r150, record_id="EX-S-150")
        r160 = reconstruct_position(pos, 0, 160, bundle, prior_record=rec150)
        self.assertEqual(r160.amendment.amendment_reason, "none")

    def test_f4_snapshot_conflict_genuinely_resolved_by_superseding_reading(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 40, "s1"),
                SnapshotReading(100, 100, 100, 80, "s2"),
                SnapshotReading(100, 120, 100, 100, "s_corr"),
                SnapshotReading(150, 150, 100, 100, "s3"),
            ),
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-SR-100")

        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        self.assertIn("SNAPSHOT_CONFLICT_RESOLVED", r150.amendment.amendment_reason)
        self.assertNotIn("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", r150.amendment.amendment_reason)
        res_ev = [c for c in r150.amendment.evidence_changes if c["change_type"] == "SNAPSHOT_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_ev), 1)
        self.assertEqual(res_ev[0]["current_status"], "resolved")
        self.assertEqual(res_ev[0]["evidence_observed_tick"], 120)

    def test_f4_all_five_conflict_types_scope_limited_without_superseding_evidence(self) -> None:
        cases = [
            (CONFLICT_HISTORY_COVERAGE, "history", "close:0", "HISTORY_COVERAGE_CONFLICT_COMPARISON_SCOPE_LIMITED", "comparison_scope_limited"),
            (CONFLICT_FINALITY_COVERAGE, "finality", "close:0", "FINALITY_COVERAGE_CONFLICT_COMPARISON_SCOPE_LIMITED", "comparison_scope_limited"),
            (CONFLICT_EVENT_FINALITY, "event_finality", "event:1", "EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED", "comparison_scope_limited"),
            (CONFLICT_SNAPSHOT, "snapshot", "snapshot:100", "SNAPSHOT_CONFLICT_OUT_OF_SCOPE", "out_of_scope"),
            (CONFLICT_ATTRIBUTION, "attribution", "event:1", "ATTRIBUTION_CONFLICT_COMPARISON_SCOPE_LIMITED", "comparison_scope_limited"),
        ]
        for ctype, scope, subj, exp_code, exp_status in cases:
            prev = VisibleEvidenceSnapshot(
                coverage_complete=False,
                coverage_status="conflicting" if ctype == CONFLICT_HISTORY_COVERAGE else "incomplete",
                coverage_observed_tick=50,
                finality_coverage_complete=False,
                finality_coverage_status="conflicting" if ctype == CONFLICT_FINALITY_COVERAGE else "missing",
                finality_observed_tick=50,
                finality_status="unknown",
                effective_determination="UNKNOWN",
                status="UNKNOWN",
                capacity_bounds=None,
                pre_close_events={},
                active_conflicts={
                    (ctype, scope, subj): {
                        "conflict_type": ctype,
                        "scope": scope,
                        "subject_id": subj,
                        "observed_tick": 100,
                        "detail": "test conflict",
                    }
                },
                review_tick=100,
            )
            curr = VisibleEvidenceSnapshot(
                coverage_complete=True,
                coverage_status="complete",
                coverage_observed_tick=None,
                finality_coverage_complete=True,
                finality_coverage_status="complete",
                finality_observed_tick=None,
                finality_status="finalized",
                effective_determination=100,
                status="RESOLVED",
                capacity_bounds=(100, 100),
                pre_close_events={},
                active_conflicts={},
                review_tick=150,
                resolved_snapshot_conflicts=(),
            )
            rep = compare_visible_evidence(prev, curr)
            ev = [c for c in rep.evidence_changes if c["change_type"] == exp_code]
            self.assertEqual(len(ev), 1, msg=f"Missing {exp_code} in {rep.evidence_changes}")
            self.assertEqual(ev[0]["current_status"], exp_status)
            self.assertNotIn("_RESOLVED", exp_code)

    def test_f4_persistent_conflict_and_genuine_history_finality_resolution(self) -> None:
        pos = _pos()
        bundle = EvidenceBundle(
            events=(
                EventRecord(1, "R1", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, requires_explicit_finality_time=True),
            ),
            coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 50, False), CoverageAssertion(0, 140, True)),
            finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"), CoverageAssertion(0, 50, False, scope="finality"), CoverageAssertion(0, 140, True, scope="finality")),
            finality_policy="require_assertion",
        )
        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-P-100")
        r120 = reconstruct_position(pos, 0, 120, bundle, prior_record=rec100)
        self.assertEqual(r120.amendment.amendment_reason, "none")

        r150 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec100)
        types = {c["change_type"] for c in r150.amendment.evidence_changes}
        self.assertIn("HISTORY_COVERAGE_CONFLICT_RESOLVED", types)
        self.assertIn("FINALITY_COVERAGE_CONFLICT_RESOLVED", types)
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", types)
        self.assertIn(CONFLICT_EVENT_FINALITY, {c["conflict_type"] for c in r150.conflicts})


if __name__ == "__main__":
    unittest.main()
