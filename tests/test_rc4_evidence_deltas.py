"""RC4 permanent regression tests for E4/E5 (D5-A/D5-B) typed conflicts, reverted-event retention, and evidence deltas."""

from __future__ import annotations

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
    CONFLICT_EVENT_FINALITY,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_SNAPSHOT,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    SnapshotReading,
    build_exception_record,
    compare_visible_evidence,
    format_text_report,
    reconstruct_position,
    snapshot_from_prior_record,
    snapshot_from_view,
)

EXPLAIN = ROOT / "explain.py"


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


class TestRC4EvidenceDeltas(unittest.TestCase):
    def test_e4_exact_repro_history_coverage_conflict_never_reports_finality_resolved(self) -> None:
        doc = {
            "schema_version": "1.0",
            "position_id": "AUDIT-D5-CONFLICT",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [],
            "coverage": [
                {"through_tick": 0, "observed_tick": 50, "complete": True},
                {"through_tick": 0, "observed_tick": 50, "complete": False},
            ],
            "snapshots": [],
        }
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fp = base / "e4.json"
            fp.write_text(json.dumps(doc), encoding="utf-8")
            hp = base / "e4.jsonl"

            p100 = _cli(["--input", str(fp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p100.returncode, 0, p100.stderr)
            j100 = json.loads(p100.stdout)
            self.assertEqual(j100["coverage_status"], "conflicting")
            self.assertEqual(j100["finality_status"], "unknown")
            self.assertIsNone(j100["closing_transfer_capacity"])
            self.assertEqual(j100["reason_codes"], ["CONFLICTING_EVIDENCE"])
            self.assertEqual([c["conflict_type"] for c in j100["conflicts"]], [CONFLICT_HISTORY_COVERAGE])

            for r_tick in (150, 160):
                pr = _cli(["--input", str(fp), "--close", "0", "--as-of", str(r_tick), "--format", "json", "--history-file", str(hp)], base)
                self.assertEqual(pr.returncode, 0, pr.stderr)
                jr = json.loads(pr.stdout)
                self.assertEqual(jr["coverage_status"], "conflicting")
                self.assertEqual(jr["finality_status"], "unknown")
                self.assertIsNone(jr["closing_transfer_capacity"])
                self.assertEqual(jr["amendment"]["amendment_reason"], "none")
                self.assertEqual(jr["amendment"]["evidence_delta"], ["review_reconfirmed_no_new_pre_close_delta"])
                self.assertNotIn("FINALITY_CONFLICT_RESOLVED", pr.stdout)
                self.assertNotIn("CONFLICT_RESOLVED", pr.stdout)

            # Verify persisted JSONL and text output match
            lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["evidence_provenance"]["active_conflicts"][0]["conflict_type"], CONFLICT_HISTORY_COVERAGE)
            self.assertEqual(lines[1]["disposition_and_corrections"]["amendment_reason"], "none")
            self.assertEqual(lines[2]["disposition_and_corrections"]["amendment_reason"], "none")

            (base / "p100.json").write_text(json.dumps(lines[0]), encoding="utf-8")
            pt = _cli(["--input", str(fp), "--close", "0", "--as-of", "150", "--format", "text", "--prior-record", str(base / "p100.json")], base)
            self.assertEqual(pt.returncode, 0, pt.stderr)
            self.assertIn(CONFLICT_HISTORY_COVERAGE, pt.stdout)
            self.assertNotIn("FINALITY_CONFLICT_RESOLVED", pt.stdout)

    def test_e5_exact_repro_reverted_event_retained_and_never_rereported_late(self) -> None:
        doc = {
            "schema_version": "1.0",
            "position_id": "AUDIT-D5-MIXED",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [
                {
                    "event_id": 1,
                    "restriction_id": "R-REV",
                    "event_type": "block_out",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": None,
                    "finality_outcome": "reverted",
                    "reorg_reverted_tick": 150,
                },
                {
                    "event_id": 2,
                    "restriction_id": "R-HOLD",
                    "event_type": "hold_on",
                    "effective_tick": -10,
                    "observed_tick": 120,
                    "amount": 40,
                    "finality_outcome": "finalized",
                    "finalized_tick": 120,
                },
            ],
            "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "snapshots": [],
        }
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fp = base / "e5.json"
            fp.write_text(json.dumps(doc), encoding="utf-8")
            hp = base / "e5.jsonl"

            p100 = _cli(["--input", str(fp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p100.returncode, 0, p100.stderr)
            j100 = json.loads(p100.stdout)
            self.assertEqual(j100["status"], "UNKNOWN")

            p150 = _cli(["--input", str(fp), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p150.returncode, 0, p150.stderr)
            j150 = json.loads(p150.stdout)
            self.assertEqual(j150["closing_transfer_capacity"], 60)
            self.assertIn("FINALITY_REVERTED", j150["amendment"]["amendment_reason"])
            self.assertIn("LATE_PRE_CLOSE_EVENT_OBSERVED", j150["amendment"]["amendment_reason"])

            # Verify subsequent reviews across 160, 170, 180, 200 emit ZERO fabricated deltas
            for r_tick in (160, 170, 180, 200):
                pr = _cli(["--input", str(fp), "--close", "0", "--as-of", str(r_tick), "--format", "json", "--history-file", str(hp)], base)
                self.assertEqual(pr.returncode, 0, pr.stderr)
                jr = json.loads(pr.stdout)
                self.assertEqual(jr["closing_transfer_capacity"], 60)
                self.assertEqual(jr["amendment"]["amendment_reason"], "none", f"R={r_tick}")
                self.assertEqual(jr["amendment"]["evidence_delta"], ["review_reconfirmed_no_new_pre_close_delta"], f"R={r_tick}")
                self.assertNotIn("LATE_PRE_CLOSE_EVENT_OBSERVED", pr.stdout, f"R={r_tick}")

            lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 6)
            for idx in range(1, 6):
                refs = {r["event_id"]: r for r in lines[idx]["evidence_provenance"]["event_references"]}
                self.assertEqual(sorted(refs.keys()), [1, 2], f"record[{idx}] dropped reverted event 1")
                self.assertTrue(refs[1]["excluded_from_replay"])
                self.assertEqual(refs[1]["exclusion_reason"], "reverted_by_reorg")
                self.assertFalse(refs[2]["excluded_from_replay"])

    def test_section_6_6_all_typed_conflict_and_delta_transitions(self) -> None:
        pos = PositionSpec("POS-DELTA-ALL", "SYNTH", "W", 100)

        # 1. History conflict persists -> none; resolves at tick 120 -> HISTORY_COVERAGE_CONFLICT_RESOLVED + HISTORY_COVERAGE_COMPLETED
        b_hconf = EvidenceBundle(
            coverage=(
                CoverageAssertion(0, 50, True),
                CoverageAssertion(0, 50, False),
                CoverageAssertion(0, 120, True),
            )
        )
        r1 = reconstruct_position(pos, 0, 100, b_hconf)
        rec1 = build_exception_record(r1)
        r2 = reconstruct_position(pos, 0, 150, b_hconf, prior_record=rec1)
        self.assertIn("HISTORY_COVERAGE_CONFLICT_RESOLVED", r2.amendment.amendment_reason)
        self.assertIn("HISTORY_COVERAGE_COMPLETED", r2.amendment.amendment_reason)
        self.assertNotIn("FINALITY_CONFLICT_RESOLVED", r2.amendment.amendment_reason)

        # 2. Finality coverage conflict persists -> none; resolves -> FINALITY_COVERAGE_CONFLICT_RESOLVED
        b_fconf = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            finality_assertions=(
                CoverageAssertion(0, 50, True, scope="finality"),
                CoverageAssertion(0, 50, False, scope="finality"),
                CoverageAssertion(0, 140, True, scope="finality"),
            ),
            finality_policy="require_assertion",
        )
        rf1 = reconstruct_position(pos, 0, 100, b_fconf)
        self.assertEqual([c["conflict_type"] for c in rf1.conflicts], [CONFLICT_FINALITY_COVERAGE])
        recf1 = build_exception_record(rf1)
        rf_same = reconstruct_position(pos, 0, 120, b_fconf, prior_record=recf1)
        self.assertEqual(rf_same.amendment.amendment_reason, "none")
        rf2 = reconstruct_position(pos, 0, 150, b_fconf, prior_record=recf1)
        self.assertIn("FINALITY_COVERAGE_CONFLICT_RESOLVED", rf2.amendment.amendment_reason)
        self.assertNotIn("HISTORY_COVERAGE_CONFLICT_RESOLVED", rf2.amendment.amendment_reason)

        # 3a. Snapshot conflict leaving direct-snapshot window reports out_of_scope (F4), never falsely resolved
        b_snap = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 40, "s1"),
                SnapshotReading(100, 100, 100, 80, "s2"),
                SnapshotReading(150, 150, 100, 100, "s3"),
            ),
        )
        rs1 = reconstruct_position(pos, 0, 100, b_snap)
        self.assertEqual([c["conflict_type"] for c in rs1.conflicts], [CONFLICT_SNAPSHOT])
        recs1 = build_exception_record(rs1)
        rs2 = reconstruct_position(pos, 0, 150, b_snap, prior_record=recs1)
        self.assertIn("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", rs2.amendment.amendment_reason)
        self.assertNotIn("SNAPSHOT_CONFLICT_RESOLVED", rs2.amendment.amendment_reason)
        self.assertNotIn("FINALITY_CONFLICT_RESOLVED", rs2.amendment.amendment_reason)
        out_of_scope_ev = [c for c in rs2.amendment.evidence_changes if c["change_type"] == "SNAPSHOT_CONFLICT_OUT_OF_SCOPE"]
        self.assertEqual(len(out_of_scope_ev), 1)
        self.assertEqual(out_of_scope_ev[0]["current_status"], "out_of_scope")

        # 3b. Snapshot conflict genuinely superseded by later corrective snapshot for the same at_tick=100
        b_snap_resolved = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 40, "s1"),
                SnapshotReading(100, 100, 100, 80, "s2"),
                SnapshotReading(100, 120, 100, 100, "s_corr"),
                SnapshotReading(150, 150, 100, 100, "s3"),
            ),
        )
        rs_res = reconstruct_position(pos, 0, 150, b_snap_resolved, prior_record=recs1)
        self.assertIn("SNAPSHOT_CONFLICT_RESOLVED", rs_res.amendment.amendment_reason)
        self.assertNotIn("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", rs_res.amendment.amendment_reason)
        self.assertNotIn("FINALITY_CONFLICT_RESOLVED", rs_res.amendment.amendment_reason)

        # 4. Event finality conflict persists vs late event added
        b_evc = EvidenceBundle(
            events=(
                EventRecord(1, "R1", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, reorg_reverted_tick=130, requires_explicit_finality_time=True),
                EventRecord(2, "R2", "hold_on", -5, 140, amount=10),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        re1 = reconstruct_position(pos, 0, 100, b_evc)
        self.assertEqual([c["conflict_type"] for c in re1.conflicts], [CONFLICT_EVENT_FINALITY])
        rece1 = build_exception_record(re1)
        re_same = reconstruct_position(pos, 0, 120, b_evc, prior_record=rece1)
        self.assertEqual(re_same.amendment.amendment_reason, "none")
        re_late = reconstruct_position(pos, 0, 150, b_evc, prior_record=rece1)
        self.assertIn("LATE_PRE_CLOSE_EVENT_OBSERVED", re_late.amendment.amendment_reason)
        self.assertNotIn("CONFLICT_RESOLVED", re_late.amendment.amendment_reason)

        # 5. Sparse legacy prior record with untyped CONFLICTING_EVIDENCE cleared -> honest scope-limited message
        legacy_sparse = build_exception_record(reconstruct_position(pos, 0, 100, EvidenceBundle(coverage=(CoverageAssertion(0, 50, True),))))
        legacy_sparse["evidence_provenance"].pop("active_conflicts", None)
        legacy_sparse["evidence_provenance"].pop("finality_coverage_status", None)
        legacy_sparse["evidence_provenance"].pop("finality_observed_tick", None)
        legacy_sparse["evidence_provenance"]["reason_codes"] = ["CONFLICTING_EVIDENCE"]
        legacy_sparse["disposition_and_corrections"]["status"] = "UNKNOWN"
        legacy_sparse["disposition_and_corrections"]["initial_determination"] = "UNKNOWN"
        legacy_sparse["disposition_and_corrections"]["escalation_required"] = True
        legacy_sparse["quantity_and_scope"]["capacity_bounds"] = None
        legacy_sparse["quantity_and_scope"]["affected_quantity"] = None
        r_leg = reconstruct_position(pos, 0, 150, EvidenceBundle(coverage=(CoverageAssertion(0, 50, True),)), prior_record=legacy_sparse)
        self.assertIn("PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED", r_leg.amendment.amendment_reason)
        self.assertNotIn("FINALITY_CONFLICT_RESOLVED", r_leg.amendment.amendment_reason)

        # 6. Pending event vs complete finality assertion detected cleanly and distinct from history conflict
        b_mix = EvidenceBundle(
            events=(EventRecord(1, "R1", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 50, False)),
            finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"),),
            finality_policy="require_assertion",
        )
        rm = reconstruct_position(pos, 0, 100, b_mix)
        ctypes = {c["conflict_type"] for c in rm.conflicts}
        self.assertEqual(ctypes, {CONFLICT_HISTORY_COVERAGE, CONFLICT_EVENT_FINALITY})
        recm = build_exception_record(rm)
        rm_same = reconstruct_position(pos, 0, 150, b_mix, prior_record=recm)
        self.assertEqual(rm_same.amendment.amendment_reason, "none")

        # 7. Coverage superseded & reverted-event-only no-change check
        b_sup = EvidenceBundle(coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 120, False)))
        ru1 = reconstruct_position(pos, 0, 100, b_sup)
        recu1 = build_exception_record(ru1)
        ru2 = reconstruct_position(pos, 0, 150, b_sup, prior_record=recu1)
        self.assertIn("PRIOR_COVERAGE_SUPERSEDED", ru2.amendment.amendment_reason)

        # 8. Text report renders Active Conflicts clearly
        self.assertIn("Active Conflicts", format_text_report(rm))

        # 9. Customer attribution updated + restriction amount updated via direct snapshot compare
        prev_s = snapshot_from_prior_record(rec_leg_base := build_exception_record(
            reconstruct_position(
                PositionSpec("POS-UPD", "SYNTH", "OW", 500, customer_balances={"A": 300, "B": 200}),
                0, 100,
                EvidenceBundle(events=(EventRecord(1, "H1", "hold_on", -5, -1, amount=100, attributed_customer="A", attribution_observed_tick=10),), coverage=(CoverageAssertion(0, 50, True),)),
            )
        ), 0)
        from transfer_restriction_reconstruction.visibility import build_visible_view
        v_upd = build_visible_view(
            PositionSpec("POS-UPD", "SYNTH", "OW", 500, customer_balances={"A": 300, "B": 200}),
            0, 150,
            EvidenceBundle(events=(EventRecord(1, "H1", "hold_on", -5, -1, amount=150, attributed_customer="B", attribution_observed_tick=120),), coverage=(CoverageAssertion(0, 50, True),)),
        )
        curr_s = snapshot_from_view(view=v_upd, finality_status="finalized", closing_capacity=350, base_status="RESOLVED", cap_bounds=(350, 350), omnibus=None)
        d_upd = compare_visible_evidence(prev_s, curr_s)
        self.assertIn("CUSTOMER_ATTRIBUTION_UPDATED", d_upd.amendment_reason)
        self.assertIn("RESTRICTION_AMOUNT_UPDATED", d_upd.amendment_reason)


if __name__ == "__main__":
    unittest.main()
