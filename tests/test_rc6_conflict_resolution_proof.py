"""RC6 permanent regression tests for G4 (strict superseding-evidence proof condition for conflict resolution)."""

from __future__ import annotations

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
    reconstruct_position,
)


def _pos() -> PositionSpec:
    return PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)


class TestRC6ConflictResolutionProof(unittest.TestCase):
    def test_g4_withdrawn_assertion_and_removed_timestamp_never_report_resolved(self) -> None:
        pos = _pos()
        cov = CoverageAssertion(0, 50, True)

        # Case 1: pending event vs complete finality assertion, then assertion withdrawn
        b0 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"),),
        )
        b1 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(),
        )
        rec100 = build_exception_record(reconstruct_position(pos, 0, 100, b0), record_id="EX-G4W-100")
        r150 = reconstruct_position(pos, 0, 150, b1, prior_record=rec100)
        types = [c["change_type"] for c in r150.amendment.evidence_changes]
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", types)
        self.assertIn("EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED", types)
        self.assertIn("PRIOR_FINALITY_ASSERTION_MISSING", types)
        lim = next(c for c in r150.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED")
        self.assertEqual(lim["current_status"], "prior_evidence_missing")
        self.assertIsNone(lim.get("evidence_observed_tick"))
        self.assertEqual(len(r150.unresolved_historical_conflicts), 1)

        # Case 2: pending event + finalized_tick=70 conflict, then finalized_tick removed
        bt0 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        bt1 = b1
        rect100 = build_exception_record(reconstruct_position(pos, 0, 100, bt0), record_id="EX-G4T-100")
        rt150 = reconstruct_position(pos, 0, 150, bt1, prior_record=rect100)
        ttypes = [c["change_type"] for c in rt150.amendment.evidence_changes]
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", ttypes)
        self.assertIn("EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED", ttypes)
        tlim = next(c for c in rt150.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED")
        self.assertEqual(tlim["current_status"], "prior_evidence_missing")
        self.assertIsNone(tlim.get("evidence_observed_tick"))
        self.assertEqual(len(rt150.unresolved_historical_conflicts), 1)

    def test_g4_same_tick_flip_rejected_and_genuine_superseding_evidence_resolves(self) -> None:
        pos = _pos()
        cov = CoverageAssertion(0, 50, True)

        bt0 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        rec100 = build_exception_record(reconstruct_position(pos, 0, 100, bt0), record_id="EX-G4P-100")

        # Same timestamp (70 == prior_obs 70) -> NOT superseding
        b_same_t = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=70, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        rs = reconstruct_position(pos, 0, 150, b_same_t, prior_record=rec100)
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", [c["change_type"] for c in rs.amendment.evidence_changes])

        # Positive control 1: superseding finalized_tick=130 > 70
        b_fin = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=130, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        rf = reconstruct_position(pos, 0, 150, b_fin, prior_record=rec100)
        res_f = [c for c in rf.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_f), 1)
        self.assertEqual(res_f[0]["evidence_observed_tick"], 130)
        self.assertEqual(res_f[0]["current_status"], "resolved")
        self.assertEqual(rf.unresolved_historical_conflicts, ())

        # Positive control 2: superseding reorg_reverted_tick=130 > 70
        b_rev = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="reverted", reorg_reverted_tick=130, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        rr = reconstruct_position(pos, 0, 150, b_rev, prior_record=rec100)
        res_r = [c for c in rr.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_r), 1)
        self.assertEqual(res_r[0]["evidence_observed_tick"], 130)
        self.assertEqual(rr.unresolved_historical_conflicts, ())

        # Positive control 3: pending vs complete@50 reconciled by superseding incomplete@130
        bp0 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"),),
        )
        recp100 = build_exception_record(reconstruct_position(pos, 0, 100, bp0), record_id="EX-G4PC-100")
        bp_rec = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(CoverageAssertion(0, 130, False, scope="finality"),),
        )
        rp = reconstruct_position(pos, 0, 150, bp_rec, prior_record=recp100)
        res_p = [c for c in rp.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_p), 1)
        self.assertEqual(res_p[0]["evidence_observed_tick"], 130)
        self.assertEqual(rp.unresolved_historical_conflicts, ())

    def test_g4_withdrawn_coverage_conflicts_never_report_resolved(self) -> None:
        pos = _pos()
        b_h0 = EvidenceBundle(coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 50, False)))
        rec_h = build_exception_record(reconstruct_position(pos, 0, 100, b_h0), record_id="EX-G4H-100")
        b_h1 = EvidenceBundle(coverage=())
        rh = reconstruct_position(pos, 0, 150, b_h1, prior_record=rec_h)
        self.assertNotIn("HISTORY_COVERAGE_CONFLICT_RESOLVED", [c["change_type"] for c in rh.amendment.evidence_changes])
        self.assertIn("HISTORY_COVERAGE_CONFLICT_COMPARISON_SCOPE_LIMITED", [c["change_type"] for c in rh.amendment.evidence_changes])


if __name__ == "__main__":
    unittest.main()
