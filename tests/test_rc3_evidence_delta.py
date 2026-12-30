"""RC3 permanent regression tests for D5 (attribute-level evidence deltas across finality/attribution/coverage)."""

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
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)

EXPLAIN = ROOT / "explain.py"


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


class TestRC3EvidenceDelta(unittest.TestCase):
    def test_d5_exact_repro_finality_confirmed_explained_consistently(self) -> None:
        doc = {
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
                    "finality_outcome": "finalized",
                    "finalized_tick": 130,
                }
            ],
            "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "snapshots": [],
        }
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fp = base / "demo.json"
            fp.write_text(json.dumps(doc), encoding="utf-8")
            hp = base / "history.jsonl"

            p100 = _cli(["--input", str(fp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p100.returncode, 0, p100.stderr)
            j100 = json.loads(p100.stdout)
            self.assertEqual(j100["status"], "UNKNOWN")
            self.assertIn("MISSING_CONFIRMATION_TIME", j100["reason_codes"])

            p150 = _cli(["--input", str(fp), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p150.returncode, 0, p150.stderr)
            j150 = json.loads(p150.stdout)
            self.assertEqual(j150["status"], "AMENDED")
            self.assertEqual(j150["closing_transfer_capacity"], 0)
            self.assertEqual(j150["finality_status"], "finalized")

            am = j150["amendment"]
            self.assertIn("FINALITY_CONFIRMED", am["amendment_reason"])
            self.assertNotIn("review_reconfirmed_no_new_pre_close_delta", am["evidence_delta"])
            self.assertTrue(any("FINALITY_CONFIRMED" in d and "130" in d for d in am["evidence_delta"]))
            fin_changes = [c for c in am["evidence_changes"] if c["change_type"] == "FINALITY_CONFIRMED"]
            self.assertEqual(len(fin_changes), 1)
            self.assertEqual(fin_changes[0]["event_id"], 1)
            self.assertEqual(fin_changes[0]["restriction_id"], "R-DEMO")
            self.assertEqual(fin_changes[0]["previous_status"], "missing_confirmation_time")
            self.assertEqual(fin_changes[0]["current_status"], "finalized")
            self.assertEqual(fin_changes[0]["evidence_observed_tick"], 130)

            # Persisted JSONL agrees
            lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[1]["disposition_and_corrections"]["amendment_reason"], am["amendment_reason"])
            self.assertEqual(lines[1]["disposition_and_corrections"]["evidence_delta"], am["evidence_delta"])

            # English text report agrees
            (base / "p100.json").write_text(json.dumps(lines[0]), encoding="utf-8")
            p_txt = _cli(["--input", str(fp), "--close", "0", "--as-of", "150", "--format", "text", "--prior-record", str(base / "p100.json")], base)
            self.assertEqual(p_txt.returncode, 0, p_txt.stderr)
            self.assertIn("FINALITY_CONFIRMED", p_txt.stdout)
            self.assertIn("observed_tick=130", p_txt.stdout)
            self.assertIn("Current Determination : 0 (AMENDED)", p_txt.stdout)

            # Sibling pending -> finalized assertion coverage completion (zero-event require_assertion)
            doc_pnd = {
                "schema_version": "1.0",
                "position_id": "DEMO-100-PENDING-COV",
                "asset_id": "SYNTH",
                "custody_ref": "WALLET-X",
                "initial_balance": 100,
                "finality_policy": "require_assertion",
                "events": [],
                "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
                "finality_assertions": [{"through_tick": 0, "observed_tick": 130, "complete": True}],
                "snapshots": [],
            }
            fp_pnd = base / "demo_pnd.json"
            fp_pnd.write_text(json.dumps(doc_pnd), encoding="utf-8")
            hp_pnd = base / "history_pnd.jsonl"
            pp100 = _cli(["--input", str(fp_pnd), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hp_pnd)], base)
            self.assertEqual(pp100.returncode, 0, pp100.stderr)
            jp100 = json.loads(pp100.stdout)
            self.assertIn("PENDING_FINALITY", jp100["reason_codes"])
            pp150 = _cli(["--input", str(fp_pnd), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hp_pnd)], base)
            self.assertEqual(pp150.returncode, 0, pp150.stderr)
            jp150 = json.loads(pp150.stdout)
            self.assertEqual(jp150["closing_transfer_capacity"], 100)
            self.assertIn("FINALITY_COVERAGE_COMPLETED", jp150["amendment"]["amendment_reason"])

    def test_d5_reversion_conflicts_attribution_coverage_nochange_and_limited_scope(self) -> None:
        pos = PositionSpec("POS-D5", "SYNTH", "W", 100)

        # 1. Reversion (missing_confirmation_time -> reverted @ 130)
        b_rev = EvidenceBundle(
            events=(EventRecord(1, "R-REV", "block_out", -15, -10, finality_outcome="reverted", reorg_reverted_tick=130, requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        r1 = reconstruct_position(pos, 0, 100, b_rev)
        rec1 = build_exception_record(r1, record_id="EX-D5-100")
        r2 = reconstruct_position(pos, 0, 150, b_rev, prior_record=rec1)
        self.assertEqual(r2.closing_transfer_capacity, 100)
        self.assertIn("FINALITY_REVERTED", r2.amendment.amendment_reason)
        self.assertEqual(r2.amendment.evidence_changes[0]["evidence_observed_tick"], 130)

        # 2. Conflict detected (finalized@100 -> conflicting@130)
        b_conf = EvidenceBundle(
            events=(EventRecord(1, "R-C", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=90, reorg_reverted_tick=130, requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        rc1 = reconstruct_position(pos, 0, 100, b_conf)
        recc1 = build_exception_record(rc1, record_id="EX-D5-C1")
        rc2 = reconstruct_position(pos, 0, 150, b_conf, prior_record=recc1)
        self.assertIn("EVENT_FINALITY_CONFLICT_DETECTED", rc2.amendment.amendment_reason)
        self.assertIsNone(rc2.closing_transfer_capacity)

        # 3. Multiple simultaneous changes (coverage completed + late event + finality confirmed)
        b_multi = EvidenceBundle(
            events=(
                EventRecord(1, "R-1", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=130, requires_explicit_finality_time=True),
                EventRecord(2, "R-2", "hold_on", -5, 120, amount=20),
            ),
            coverage=(CoverageAssertion(0, 100, False), CoverageAssertion(0, 140, True)),
        )
        rm1 = reconstruct_position(pos, 0, 100, b_multi)
        recm1 = build_exception_record(rm1, record_id="EX-D5-M1")
        rm2 = reconstruct_position(pos, 0, 150, b_multi, prior_record=recm1)
        ctypes = {c["change_type"] for c in rm2.amendment.evidence_changes}
        self.assertTrue({"HISTORY_COVERAGE_COMPLETED", "LATE_PRE_CLOSE_EVENT_OBSERVED", "FINALITY_CONFIRMED"}.issubset(ctypes))

        # 4. Customer attribution received
        opos = PositionSpec("POS-D5-O", "SYNTH", "OW", 500, customer_balances={"A": 300, "B": 200})
        b_attr = EvidenceBundle(
            events=(EventRecord(1, "H1", "hold_on", -10, -5, amount=100, attributed_customer="A", attribution_observed_tick=120),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        ra1 = reconstruct_position(opos, 0, 100, b_attr)
        reca1 = build_exception_record(ra1, record_id="EX-D5-A1")
        ra2 = reconstruct_position(opos, 0, 130, b_attr, prior_record=reca1)
        self.assertIn("CUSTOMER_ATTRIBUTION_RECEIVED", ra2.amendment.amendment_reason)
        self.assertEqual(ra2.amendment.evidence_changes[0]["evidence_observed_tick"], 120)

        # 5. True no-change reconfirmation
        b_same = EvidenceBundle(coverage=(CoverageAssertion(0, 50, True),))
        rs1 = reconstruct_position(pos, 0, 100, b_same)
        recs1 = build_exception_record(rs1, record_id="EX-D5-S1")
        rs2 = reconstruct_position(pos, 0, 150, b_same, prior_record=recs1)
        self.assertEqual(rs2.status, "RESOLVED")
        self.assertEqual(rs2.amendment.amendment_reason, "none")
        self.assertEqual(rs2.amendment.evidence_delta, ("review_reconfirmed_no_new_pre_close_delta",))

        # 6. Sparse prior record where determination changed without event diff -> honest scope-limited message
        r_sparse = copy.deepcopy(recs1)
        r_sparse["disposition_and_corrections"]["status"] = "UNKNOWN"
        r_sparse["disposition_and_corrections"]["initial_determination"] = "UNKNOWN"
        r_sparse["disposition_and_corrections"]["escalation_required"] = True
        r_sparse["quantity_and_scope"]["capacity_bounds"] = None
        r_sparse["quantity_and_scope"]["affected_quantity"] = None
        r_sparse["evidence_provenance"]["coverage_complete_through_C"] = "yes"
        rs_lim = reconstruct_position(pos, 0, 150, b_same, prior_record=r_sparse)
        self.assertEqual(rs_lim.amendment.amendment_reason, "determination_updated_comparison_scope_limited")
        self.assertIn("comparison_scope_limited_prior_record_lacks_detailed_evidence_delta", rs_lim.amendment.evidence_delta)
        self.assertIn("comparison_scope_limited", format_text_report(rs_lim))

        # 7. Re-reviewing an UNALLOCATED omnibus position with no new evidence reports no-change ("none")
        ra_same = reconstruct_position(opos, 0, 110, b_attr, prior_record=reca1)
        self.assertEqual(ra_same.omnibus.omnibus_status, "UNALLOCATED")
        self.assertEqual(ra_same.amendment.amendment_reason, "none")
        self.assertEqual(ra_same.amendment.evidence_delta, ("review_reconfirmed_no_new_pre_close_delta",))


if __name__ == "__main__":
    unittest.main()
