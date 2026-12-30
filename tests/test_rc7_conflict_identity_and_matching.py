"""RC7 permanent regression tests for H4 (conflict object identity consistency and cross-restriction guard)."""

from __future__ import annotations

import copy
import json
import subprocess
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
    EventRecord,
    EvidenceBundle,
    PositionSpec,
    build_exception_record,
    reconstruct_position,
    validate_record_semantics,
)
from transfer_restriction_reconstruction.errors import ValidationError  # noqa: E402


def _asserted_doc() -> dict:
    return {
        "schema_version": "1.0",
        "position_id": "DEMO-100",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "events": [
            {
                "event_id": 1,
                "restriction_id": "R-DEMO",
                "event_type": "block_out",
                "effective_tick": -15,
                "observed_tick": -10,
                "amount": None,
                "finality_outcome": "pending",
            }
        ],
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "finality_assertions": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }


class TestRC7ConflictIdentityAndMatching(unittest.TestCase):
    def test_h4_wrong_subject_and_identity_contradictions_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            inp = base / "asserted.json"
            inp.write_text(json.dumps(_asserted_doc()), encoding="utf-8")
            hist = base / "root.jsonl"
            p0 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hist)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p0.returncode, 0, p0.stderr)
            root = json.loads(hist.read_text(encoding="utf-8").strip())

            # 1. subject_id="event:999" with event_id=1
            wrong_subj = copy.deepcopy(root)
            wrong_subj["evidence_provenance"]["active_conflicts"][0]["subject_id"] = "event:999"
            with self.assertRaises(ValidationError):
                validate_record_semantics(wrong_subj)

            prior_p = base / "prior.json"
            prior_p.write_text(json.dumps(wrong_subj), encoding="utf-8")
            p1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 2, p1.stderr)
            bad_h = base / "bad.jsonl"
            orig_bytes = (json.dumps(wrong_subj) + "\n").encode("utf-8")
            bad_h.write_bytes(orig_bytes)
            p2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(bad_h)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 2, p2.stderr)
            self.assertEqual(bad_h.read_bytes(), orig_bytes)

            # 2. restriction_id mismatch against event_references
            wrong_rid = copy.deepcopy(root)
            wrong_rid["evidence_provenance"]["active_conflicts"][0]["restriction_id"] = "OTHER"
            with self.assertRaises(ValidationError):
                validate_record_semantics(wrong_rid)

            # 3. Malformed subject_id
            bad_fmt = copy.deepcopy(root)
            bad_fmt["evidence_provenance"]["active_conflicts"][0]["subject_id"] = "event:notanint"
            with self.assertRaises(ValidationError):
                validate_record_semantics(bad_fmt)

            # 4. Duplicate conflict entry rejected
            dup_conf = copy.deepcopy(root)
            dup_conf["evidence_provenance"]["active_conflicts"].append(
                copy.deepcopy(dup_conf["evidence_provenance"]["active_conflicts"][0])
            )
            with self.assertRaises(ValidationError):
                validate_record_semantics(dup_conf)

            # 5. Coverage conflict carrying non-null event_id rejected
            pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
            cov_conf_rec = build_exception_record(
                reconstruct_position(
                    pos, 0, 100, EvidenceBundle(coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 50, False)))
                ),
                record_id="EX-H4-COV",
            )
            cov_conf_rec["evidence_provenance"]["active_conflicts"][0]["event_id"] = 1
            with self.assertRaises(ValidationError):
                validate_record_semantics(cov_conf_rec)

    def test_h4_other_restriction_never_resolves_original_conflict(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
        cov = CoverageAssertion(0, 50, True)
        b100 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"),),
        )
        b_other = EvidenceBundle(
            events=(EventRecord(1, "OTHER", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=130, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        b_real_fix = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=140, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        rec100 = build_exception_record(reconstruct_position(pos, 0, 100, b100), record_id="EX-H4-100")
        r150 = reconstruct_position(pos, 0, 150, b_other, prior_record=rec100)
        changes_150 = [c["change_type"] for c in r150.amendment.evidence_changes]
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", changes_150)
        self.assertIn("EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED", changes_150)
        self.assertEqual(len(r150.unresolved_historical_conflicts), 1)
        self.assertEqual(r150.unresolved_historical_conflicts[0]["restriction_id"], "R-DEMO")

        # Even if event_type or effective_tick changes under same restriction_id, do NOT resolve!
        b_diff_type = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "hold_on", -15, -10, amount=10, finality_outcome="finalized", finalized_tick=140, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        r150_type = reconstruct_position(pos, 0, 150, b_diff_type, prior_record=rec100)
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", [c["change_type"] for c in r150_type.amendment.evidence_changes])

        b_diff_eff = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -20, -10, finality_outcome="finalized", finalized_tick=140, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        r150_eff = reconstruct_position(pos, 0, 150, b_diff_eff, prior_record=rec100)
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", [c["change_type"] for c in r150_eff.amendment.evidence_changes])

        # Genuine later confirmation for the exact R-DEMO object resolves once.
        rec150 = build_exception_record(r150, record_id="EX-H4-150", prior_record=rec100)
        r160 = reconstruct_position(pos, 0, 160, b_real_fix, prior_record=rec150, prior_history=[rec100, rec150])
        res_ev = [c for c in r160.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_ev), 1)
        self.assertEqual(res_ev[0]["restriction_id"], "R-DEMO")
        self.assertEqual(res_ev[0]["evidence_observed_tick"], 140)
        self.assertEqual(r160.unresolved_historical_conflicts, ())


if __name__ == "__main__":
    unittest.main()
