"""RC7 permanent regression tests for H5 (cross-stage event conflict origin context and reappearing events)."""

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
from transfer_restriction_reconstruction.errors import ChainIntegrityError  # noqa: E402


def _run_cli_sequence(docs: list[dict], times: list[int], hist_path: Path) -> tuple[list[dict], list[dict]]:
    reports = []
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "in.json"
        for doc, t in zip(docs, times):
            f.write_text(json.dumps(doc), encoding="utf-8")
            p = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(f), "--close", "0", "--as-of", str(t), "--format", "json", "--history-file", str(hist_path)],
                capture_output=True, text=True, check=False,
            )
            assert p.returncode == 0, f"tick={t}: {p.stderr}"
            reports.append(json.loads(p.stdout))
    rows = [json.loads(ln) for ln in hist_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for row in rows:
        validate_record_semantics(row)
    return reports, rows


class TestRC7MultistageEventConflictContext(unittest.TestCase):
    def _docs(self) -> dict[str, dict]:
        base = {
            "schema_version": "1.0",
            "position_id": "DEMO-100",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [],
            "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "snapshots": [],
        }
        ev_pend = {
            "event_id": 1,
            "restriction_id": "R-DEMO",
            "event_type": "block_out",
            "effective_tick": -15,
            "observed_tick": -10,
            "amount": None,
            "finality_outcome": "pending",
        }
        cov = {"through_tick": 0, "observed_tick": 50, "complete": True}
        return {
            "empty": dict(base),
            "asserted": dict(base, events=[ev_pend], finality_assertions=[cov]),
            "corr": dict(base, events=[dict(ev_pend, finality_outcome="finalized", finalized_tick=130)]),
            "noassert": dict(base, events=[ev_pend]),
            "newer_inc": dict(base, events=[ev_pend], finality_assertions=[cov, dict(cov, observed_tick=130, complete=False)]),
        }

    def test_h5_event_reappears_direct_and_split_cli_and_single_prior(self) -> None:
        docs = self._docs()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for label, seq, times in (
                ("direct", [docs["asserted"], docs["corr"], docs["corr"]], [100, 150, 160]),
                ("split", [docs["asserted"], docs["empty"], docs["corr"], docs["corr"]], [100, 120, 150, 160]),
            ):
                reps, rows = _run_cli_sequence(seq, times, base / f"ev_{label}.jsonl")
                facts = [
                    (t, ch["change_type"], ch.get("evidence_observed_tick"))
                    for t, r in zip(times, reps)
                    for ch in (r.get("amendment") or {}).get("evidence_changes", [])
                ]
                resolutions = [(t, when) for t, name, when in facts if name == "EVENT_FINALITY_CONFLICT_RESOLVED"]
                self.assertEqual(resolutions, [(150, 130)], f"{label}: {facts}")
                self.assertFalse(any(name == "LATE_PRE_CLOSE_EVENT_OBSERVED" for _, name, _ in facts), f"{label}: {facts}")
                if label == "split":
                    self.assertIn("origin_context", rows[1]["evidence_provenance"]["unresolved_historical_conflicts"][0])
                    # Single --prior-record rec120 (without prior_history) also resolves at 150 without late misreport!
                    p_rec = base / "p120.json"
                    p_rec.write_text(json.dumps(rows[1]), encoding="utf-8")
                    corr_f = base / "corr.json"
                    corr_f.write_text(json.dumps(docs["corr"]), encoding="utf-8")
                    p_single = subprocess.run(
                        [sys.executable, str(ROOT / "explain.py"), "--input", str(corr_f), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(p_rec)],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(p_single.returncode, 0, p_single.stderr)
                    rep_single = json.loads(p_single.stdout)
                    s_types = [c["change_type"] for c in rep_single["amendment"]["evidence_changes"]]
                    self.assertIn("EVENT_FINALITY_CONFLICT_RESOLVED", s_types)
                    self.assertIn("PRIOR_PRE_CLOSE_EVENT_REAPPEARED", s_types)
                    self.assertNotIn("LATE_PRE_CLOSE_EVENT_OBSERVED", s_types)

    def test_h5_assertion_split_and_legacy_rc6_recovery(self) -> None:
        docs = self._docs()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for label, seq, times in (
                ("direct", [docs["asserted"], docs["newer_inc"], docs["newer_inc"]], [100, 150, 160]),
                ("split", [docs["asserted"], docs["noassert"], docs["newer_inc"], docs["newer_inc"]], [100, 120, 150, 160]),
            ):
                reps, rows = _run_cli_sequence(seq, times, base / f"as_{label}.jsonl")
                facts = [
                    (t, ch["change_type"], ch.get("evidence_observed_tick"))
                    for t, r in zip(times, reps)
                    for ch in (r.get("amendment") or {}).get("evidence_changes", [])
                ]
                resolutions = [(t, when) for t, name, when in facts if name == "EVENT_FINALITY_CONFLICT_RESOLVED"]
                self.assertEqual(resolutions, [(150, 130)], f"{label}: {facts}")

                if label == "split":
                    # Single --prior-record rec120 (with origin_context) resolves at 150
                    pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
                    b_newer = EvidenceBundle(
                        events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
                        coverage=(CoverageAssertion(0, 50, True),),
                        finality_assertions=(CoverageAssertion(0, 50, True, scope="finality"), CoverageAssertion(0, 130, False, scope="finality")),
                    )
                    r150_single = reconstruct_position(pos, 0, 150, b_newer, prior_record=rows[1])
                    s_res = [c for c in r150_single.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
                    self.assertEqual(len(s_res), 1)
                    self.assertEqual(s_res[0]["evidence_observed_tick"], 130)

                    # Legacy RC6 record at 120 lacking origin_context recovers cleanly via validated prior_history!
                    rec120_rc6 = copy.deepcopy(rows[1])
                    for uc in rec120_rc6["evidence_provenance"]["unresolved_historical_conflicts"]:
                        uc.pop("origin_context", None)
                    r150_leg = reconstruct_position(pos, 0, 150, b_newer, prior_record=rec120_rc6, prior_history=[rows[0], rec120_rc6])
                    l_res = [c for c in r150_leg.amendment.evidence_changes if c["change_type"] == "EVENT_FINALITY_CONFLICT_RESOLVED"]
                    self.assertEqual(len(l_res), 1)
                    self.assertEqual(l_res[0]["evidence_observed_tick"], 130)

    def test_h5_timestamp_conflict_not_resolved_by_incomplete_assertion_and_future_origin_ctx_rejected(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
        cov = CoverageAssertion(0, 50, True)
        b_ts0 = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", finalized_tick=70, requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        b_gap = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
        )
        b_inc = EvidenceBundle(
            events=(EventRecord(1, "R-DEMO", "block_out", -15, -10, finality_outcome="pending", requires_explicit_finality_time=True),),
            coverage=(cov,),
            finality_assertions=(CoverageAssertion(0, 130, False, scope="finality"),),
        )
        rec100 = build_exception_record(reconstruct_position(pos, 0, 100, b_ts0), record_id="EX-H5-100")
        r120 = reconstruct_position(pos, 0, 120, b_gap, prior_record=rec100)
        rec120 = build_exception_record(r120, record_id="EX-H5-120", prior_record=rec100)
        r150 = reconstruct_position(pos, 0, 150, b_inc, prior_record=rec120, prior_history=[rec100, rec120])
        self.assertNotIn("EVENT_FINALITY_CONFLICT_RESOLVED", [c["change_type"] for c in r150.amendment.evidence_changes])
        self.assertEqual(len(r150.unresolved_historical_conflicts), 1)

        # Future timestamp inside origin_context MUST be rejected
        bad_ctx = copy.deepcopy(rec120)
        bad_ctx["evidence_provenance"]["unresolved_historical_conflicts"][0]["origin_context"]["finality_timestamp_observed"] = 999
        with self.assertRaises(ChainIntegrityError):
            validate_record_semantics(bad_ctx)


if __name__ == "__main__":
    unittest.main()
