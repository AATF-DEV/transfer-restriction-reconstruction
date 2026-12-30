"""RC6 permanent regression tests for G5 (cross-review unresolved historical conflict persistence)."""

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
    SnapshotReading,
    build_exception_record,
    reconstruct_position,
)


def _pos() -> PositionSpec:
    return PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)


def _snapshot_bundle() -> EvidenceBundle:
    return EvidenceBundle(
        coverage=(CoverageAssertion(0, 50, True),),
        snapshots=(
            SnapshotReading(100, 100, 100, 0, "0"),
            SnapshotReading(100, 100, 100, 100, "100"),
            SnapshotReading(100, 130, 100, 0, "0"),
        ),
    )


class TestRC6MultistageConflictTracking(unittest.TestCase):
    def test_g5_exact_repro_direct_split_and_multihop_cli(self) -> None:
        doc = {
            "schema_version": "1.0",
            "position_id": "DEMO-100",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [],
            "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "snapshots": [
                {"at_tick": 100, "observed_tick": 100, "balance": 100, "transfer_capacity": 0, "source": "0"},
                {"at_tick": 100, "observed_tick": 100, "balance": 100, "transfer_capacity": 100, "source": "100"},
                {"at_tick": 100, "observed_tick": 130, "balance": 100, "transfer_capacity": 0, "source": "0"},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            inp = td_p / "snap.json"
            inp.write_text(json.dumps(doc), encoding="utf-8")

            for label, ticks, expect_oos in (
                ("direct", [100, 150, 160], False),
                ("split", [100, 120, 150, 160], True),
                ("multihop", [100, 110, 120, 150, 160], True),
            ):
                hist = td_p / f"{label}.jsonl"
                facts = []
                for tick in ticks:
                    proc = subprocess.run(
                        [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", str(tick), "--format", "json", "--history-file", str(hist)],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, f"{label}@{tick}: {proc.stderr}")
                    rep = json.loads(proc.stdout)
                    for ch in (rep.get("amendment") or {}).get("evidence_changes", []):
                        facts.append((tick, ch["change_type"], ch.get("evidence_observed_tick")))
                    if tick == 160:
                        self.assertEqual(rep["amendment"]["amendment_reason"], "none")
                        self.assertNotIn("unresolved_historical_conflicts", rep)

                resolved = [f for f in facts if f[1] == "SNAPSHOT_CONFLICT_RESOLVED"]
                self.assertEqual(resolved, [(150, "SNAPSHOT_CONFLICT_RESOLVED", 130)], f"{label}: {facts}")
                if expect_oos:
                    self.assertTrue(any(f[1] == "SNAPSHOT_CONFLICT_OUT_OF_SCOPE" for f in facts), f"{label}: {facts}")

    def test_g5_single_prior_and_legacy_rc5_history_recovery(self) -> None:
        pos = _pos()
        bundle = _snapshot_bundle()

        r100 = reconstruct_position(pos, 0, 100, bundle)
        rec100 = build_exception_record(r100, record_id="EX-G5-100")
        r120 = reconstruct_position(pos, 0, 120, bundle, prior_record=rec100)
        rec120 = build_exception_record(r120, record_id="EX-G5-120", prior_record=rec100)
        self.assertEqual(len(rec120["evidence_provenance"]["unresolved_historical_conflicts"]), 1)

        # Single --prior-record rec120 (without prior_history) still resolves at 150!
        r150_single = reconstruct_position(pos, 0, 150, bundle, prior_record=rec120)
        res_single = [c for c in r150_single.amendment.evidence_changes if c["change_type"] == "SNAPSHOT_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_single), 1)
        self.assertEqual(res_single[0]["evidence_observed_tick"], 130)
        self.assertEqual(r150_single.unresolved_historical_conflicts, ())

        # Legacy RC5 JSONL ancestor chain lacking unresolved_historical_conflicts on rec120
        rec120_rc5 = copy.deepcopy(rec120)
        rec120_rc5["evidence_provenance"].pop("unresolved_historical_conflicts", None)
        r150_anc = reconstruct_position(
            pos, 0, 150, bundle, prior_record=rec120_rc5, prior_history=[rec100, rec120_rc5]
        )
        res_anc = [c for c in r150_anc.amendment.evidence_changes if c["change_type"] == "SNAPSHOT_CONFLICT_RESOLVED"]
        self.assertEqual(len(res_anc), 1)
        self.assertEqual(res_anc[0]["evidence_observed_tick"], 130)

        rec150 = build_exception_record(r150_anc, record_id="EX-G5-150", prior_record=rec120_rc5)
        r160 = reconstruct_position(
            pos, 0, 160, bundle, prior_record=rec150, prior_history=[rec100, rec120_rc5, rec150]
        )
        self.assertEqual(r160.amendment.amendment_reason, "none")

    def test_g5_multiple_snapshots_never_resolved_and_late_g4_resolution(self) -> None:
        pos = _pos()
        # No correction ever: OUT_OF_SCOPE once at 120, none at 150 and 160
        b_never = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 0, "a"),
                SnapshotReading(100, 100, 100, 100, "b"),
            ),
        )
        r100 = build_exception_record(reconstruct_position(pos, 0, 100, b_never), record_id="EX-N-100")
        r120_res = reconstruct_position(pos, 0, 120, b_never, prior_record=r100)
        self.assertIn("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", r120_res.amendment.amendment_reason)
        r120 = build_exception_record(r120_res, record_id="EX-N-120", prior_record=r100)
        r150_res = reconstruct_position(pos, 0, 150, b_never, prior_record=r120)
        self.assertEqual(r150_res.amendment.amendment_reason, "none")
        self.assertEqual(len(r150_res.unresolved_historical_conflicts), 1)

        # Two distinct snapshot conflicts resolved at different ticks
        b_two = EvidenceBundle(
            coverage=(CoverageAssertion(0, 50, True),),
            snapshots=(
                SnapshotReading(100, 100, 100, 0, "a"),
                SnapshotReading(100, 100, 100, 100, "b"),
                SnapshotReading(120, 120, 100, 10, "c"),
                SnapshotReading(120, 120, 100, 90, "d"),
                SnapshotReading(100, 130, 100, 50, "fix100"),
                SnapshotReading(120, 145, 100, 50, "fix120"),
            ),
        )
        t100 = build_exception_record(reconstruct_position(pos, 0, 100, b_two), record_id="EX-T-100")
        t120 = build_exception_record(reconstruct_position(pos, 0, 120, b_two, prior_record=t100), record_id="EX-T-120", prior_record=t100)
        t140_r = reconstruct_position(pos, 0, 140, b_two, prior_record=t120)
        t140_types = [(c["change_type"], c.get("subject_id"), c.get("evidence_observed_tick")) for c in t140_r.amendment.evidence_changes]
        self.assertIn(("SNAPSHOT_CONFLICT_RESOLVED", "snapshot:100", 130), t140_types)
        self.assertIn(("SNAPSHOT_CONFLICT_OUT_OF_SCOPE", "snapshot:120", None), t140_types)
        t140 = build_exception_record(t140_r, record_id="EX-T-140", prior_record=t120)
        t150_r = reconstruct_position(pos, 0, 150, b_two, prior_record=t140)
        t150_types = [(c["change_type"], c.get("subject_id"), c.get("evidence_observed_tick")) for c in t150_r.amendment.evidence_changes]
        self.assertEqual(t150_types, [("SNAPSHOT_CONFLICT_RESOLVED", "snapshot:120", 145)])
        self.assertEqual(t150_r.unresolved_historical_conflicts, ())

        # G4-withdrawn event finality conflict genuinely resolved later at tick 170
        b_w0 = EvidenceBundle(
            events=(EventRecord(1, "R-W", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        b_w1 = EvidenceBundle(
            events=(EventRecord(1, "R-W", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        b_w2 = EvidenceBundle(
            events=(EventRecord(1, "R-W", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=165, requires_explicit_finality_time=True),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        w100 = build_exception_record(reconstruct_position(pos, 0, 100, b_w0), record_id="EX-W-100")
        w120_r = reconstruct_position(pos, 0, 120, b_w1, prior_record=w100)
        w120 = build_exception_record(w120_r, record_id="EX-W-120", prior_record=w100)
        self.assertEqual(len(w120["evidence_provenance"]["unresolved_historical_conflicts"]), 1)
        w170_r = reconstruct_position(pos, 0, 170, b_w2, prior_record=w120)
        w170_res = [c for c in w170_r.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
        self.assertEqual(len(w170_res), 1)
        self.assertEqual(w170_res[0]["evidence_observed_tick"], 165)
        self.assertEqual(w170_r.unresolved_historical_conflicts, ())


if __name__ == "__main__":
    unittest.main()
