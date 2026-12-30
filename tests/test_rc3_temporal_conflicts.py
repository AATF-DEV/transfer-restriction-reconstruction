"""RC3 permanent regression tests for D4 (temporal finality conflicts & prefix invariance)."""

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
    REASON_CONFLICTING_EVIDENCE,
    REASON_MISSING_CONFIRMATION_TIME,
    REASON_PENDING_FINALITY,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import load_position_input_json  # noqa: E402

EXPLAIN = ROOT / "explain.py"
TICKS = (69, 70, 71, 99, 100, 129, 130, 131, 150)


def _run_same_path(doc: dict, close_at: int, as_of: int, workdir: Path) -> tuple[dict, str, dict]:
    """Write doc to a fixed input.json path so source_label never masks real diffs."""
    fp = workdir / "input.json"
    fp.write_text(json.dumps(doc), encoding="utf-8")
    p_json = subprocess.run(
        [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", str(close_at), "--as-of", str(as_of), "--format", "json"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_json.returncode == 0, f"rc={p_json.returncode}, stderr={p_json.stderr}"
    p_txt = subprocess.run(
        [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", str(close_at), "--as-of", str(as_of), "--format", "text"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_txt.returncode == 0, f"rc={p_txt.returncode}, stderr={p_txt.stderr}"
    pos, bundle, _ = load_position_input_json(fp)
    res = reconstruct_position(pos, close_at, as_of, bundle)
    rec = build_exception_record(res, record_id="EX-D4-CHECK", source_ref="input.json")
    return json.loads(p_json.stdout), p_txt.stdout, rec


def _run_same_path_api(doc: dict, close_at: int, as_of: int, workdir: Path) -> tuple[dict, str, dict]:
    """Run exact load_position_input_json -> reconstruct_position path using fixed input.json."""
    fp = workdir / "input.json"
    fp.write_text(json.dumps(doc), encoding="utf-8")
    pos, bundle, _ = load_position_input_json(fp)
    res = reconstruct_position(pos, close_at, as_of, bundle)
    rec = build_exception_record(res, record_id="EX-D4-CHECK", source_ref="input.json")
    return res.to_json_dict(), format_text_report(res), rec


def _make_doc(event_fields: dict, *, policy: str = "event_driven", finality_assertions=None) -> dict:
    doc = {
        "schema_version": "1.0",
        "position_id": "AUDIT-D4",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "finality_policy": policy,
        "events": [
            {
                "event_id": 1,
                "restriction_id": "R-DEMO",
                "event_type": "block_out",
                "effective_tick": -15,
                "observed_tick": -10,
                "amount": None,
                **event_fields,
            }
        ],
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }
    if finality_assertions is not None:
        doc["finality_assertions"] = finality_assertions
    return doc


class TestRC3TemporalConflicts(unittest.TestCase):
    def test_d4_exact_repro_visible_finalized_plus_future_reorg_preserves_conflict(self) -> None:
        """Exact RC2 D4 repro via real explain.py CLI subprocesses across key ticks and both policies."""
        for policy in ("event_driven", "require_assertion"):
            doc1 = _make_doc({"finality_outcome": "pending", "finalized_tick": 70}, policy=policy)
            doc2 = _make_doc(
                {"finality_outcome": "pending", "finalized_tick": 70, "reorg_reverted_tick": 130},
                policy=policy,
            )
            with tempfile.TemporaryDirectory() as td:
                wd = Path(td)
                for r_tick in TICKS:
                    runner = _run_same_path if r_tick in (69, 70, 100, 129, 130, 150) else _run_same_path_api
                    j1, t1, r1 = runner(doc1, 0, r_tick, wd)
                    j2, t2, r2 = runner(doc2, 0, r_tick, wd)
                    if r_tick < 130:
                        self.assertEqual(j1, j2, f"policy={policy}, R={r_tick}: JSON drifted due to future reorg_reverted_tick=130")
                        self.assertEqual(t1, t2, f"policy={policy}, R={r_tick}: text drifted")
                        self.assertEqual(r1, r2, f"policy={policy}, R={r_tick}: exception record drifted")
                    if r_tick >= 70:
                        self.assertEqual(j2["status"], "UNKNOWN")
                        self.assertIsNone(j2["closing_transfer_capacity"])
                        self.assertEqual(j2["finality_status"], "conflicting")
                        self.assertIn(REASON_CONFLICTING_EVIDENCE, j2["reason_codes"])
                    else:
                        self.assertEqual(j2["status"], "UNKNOWN")
                        self.assertEqual(j2["finality_status"], "pending")
                        self.assertIn(REASON_PENDING_FINALITY, j2["reason_codes"])

    def test_d4_symmetric_visible_reorg_plus_future_finalized_preserves_conflict(self) -> None:
        """Case 2, 4, 7: visible reorg=70 + future finalized=130 matches single-timestamp conflict for R in [70, 129]."""
        for policy in ("event_driven", "require_assertion"):
            for outcome in ("pending", "finalized"):
                doc1 = _make_doc({"finality_outcome": outcome, "reorg_reverted_tick": 70}, policy=policy)
                doc2 = _make_doc(
                    {"finality_outcome": outcome, "reorg_reverted_tick": 70, "finalized_tick": 130},
                    policy=policy,
                )
                with tempfile.TemporaryDirectory() as td:
                    wd = Path(td)
                    for r_tick in TICKS:
                        j1, t1, r1 = _run_same_path_api(doc1, 0, r_tick, wd)
                        j2, t2, r2 = _run_same_path_api(doc2, 0, r_tick, wd)
                        if r_tick < 70:
                            # E3 (RC4): Strict prefix invariance holds unconditionally before tick 70
                            # for BOTH pending and finalized outcomes (no future-existence split!).
                            self.assertEqual(j1, j2, f"policy={policy}, outcome={outcome}, R={r_tick}")
                            self.assertEqual(t1, t2)
                            self.assertEqual(r1, r2)
                            if outcome == "pending":
                                self.assertEqual(j1["finality_status"], "pending")
                                self.assertIn(REASON_PENDING_FINALITY, j1["reason_codes"])
                            else:
                                self.assertEqual(j1["finality_status"], "missing_confirmation_time")
                                self.assertIn(REASON_MISSING_CONFIRMATION_TIME, j1["reason_codes"])
                        elif r_tick < 130:
                            # Once reorg_reverted_tick=70 is visible, future finalized_tick=130 MUST NOT change the conflict!
                            self.assertEqual(j1, j2, f"policy={policy}, outcome={outcome}, R={r_tick}")
                            self.assertEqual(t1, t2)
                            self.assertEqual(r1, r2)
                        if r_tick >= 70:
                            self.assertEqual(j2["finality_status"], "conflicting")
                            self.assertIn(REASON_CONFLICTING_EVIDENCE, j2["reason_codes"])
                            self.assertIsNone(j2["closing_transfer_capacity"])

    def test_d4_all_12_matrix_cases_across_ticks_and_policies(self) -> None:
        """Cases 3, 5, 6, 8, 9, 10, 11, 12 from RC3 specification Section 5.5."""
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            # Case 5 & 10: both timestamps in future (130, 131) -> identical at R=69,70,71,99,100,129
            for policy in ("event_driven", "require_assertion"):
                variants = {
                    "only_pending": _make_doc({"finality_outcome": "pending"}, policy=policy),
                    "future_fin_only": _make_doc({"finality_outcome": "pending", "finalized_tick": 130}, policy=policy),
                    "future_reorg_only": _make_doc({"finality_outcome": "pending", "reorg_reverted_tick": 130}, policy=policy),
                    "both_future": _make_doc({"finality_outcome": "pending", "finalized_tick": 130, "reorg_reverted_tick": 131}, policy=policy),
                }
                for r_tick in (69, 70, 71, 99, 100, 129):
                    ref_j, ref_t, ref_r = _run_same_path_api(variants["only_pending"], 0, r_tick, wd)
                    for name, doc in variants.items():
                        j, t, r = _run_same_path_api(doc, 0, r_tick, wd)
                        self.assertEqual(j, ref_j, f"policy={policy}, variant={name}, R={r_tick}")
                        self.assertEqual(t, ref_t)
                        self.assertEqual(r, ref_r)
                # Case 6: both visible at R=131 and R=150 -> conflicting
                for r_tick in (131, 150):
                    j_both, _, _ = _run_same_path_api(variants["both_future"], 0, r_tick, wd)
                    self.assertEqual(j_both["finality_status"], "conflicting")
                    self.assertIn(REASON_CONFLICTING_EVIDENCE, j_both["reason_codes"])

                # Case 7/8/9: outcome='finalized' with NO finalized_tick + future reorg_reverted_tick=130
                # MUST match outcome='finalized' with no timestamps (missing_confirmation_time), NOT pending!
                d_no_ts = _make_doc({"finality_outcome": "finalized"}, policy=policy)
                d_fut_opp = _make_doc({"finality_outcome": "finalized", "reorg_reverted_tick": 130}, policy=policy)
                for r_tick in (69, 70, 100, 129):
                    j_a, t_a, r_a = _run_same_path_api(d_no_ts, 0, r_tick, wd)
                    j_b, t_b, r_b = _run_same_path_api(d_fut_opp, 0, r_tick, wd)
                    self.assertEqual(j_a, j_b, f"policy={policy}, R={r_tick}")
                    self.assertEqual(t_a, t_b)
                    self.assertEqual(r_a, r_b)
                    self.assertEqual(j_b["finality_status"], "missing_confirmation_time")
                    self.assertIn(REASON_MISSING_CONFIRMATION_TIME, j_b["reason_codes"])

                # Case 10: identical visible prefix (finalized_tick=130) vs different future suffix (+reorg=150)
                d_fin130 = _make_doc({"finality_outcome": "finalized", "finalized_tick": 130}, policy=policy)
                d_fin130_reorg150 = _make_doc(
                    {"finality_outcome": "finalized", "finalized_tick": 130, "reorg_reverted_tick": 150},
                    policy=policy,
                )
                for r_tick in (69, 70, 71, 99, 100, 129, 130, 131):
                    ja, ta, ra = _run_same_path_api(d_fin130, 0, r_tick, wd)
                    jb, tb, rb = _run_same_path_api(d_fin130_reorg150, 0, r_tick, wd)
                    self.assertEqual(ja, jb, f"policy={policy}, R={r_tick}")
                    self.assertEqual(ta, tb)
                    self.assertEqual(ra, rb)
                j150, _, _ = _run_same_path_api(d_fin130_reorg150, 0, 150, wd)
                self.assertEqual(j150["finality_status"], "conflicting")
                self.assertIn(REASON_CONFLICTING_EVIDENCE, j150["reason_codes"])

            # Case 11: legacy plain event without finality lifecycle stays compatible
            d_legacy = _make_doc({}, policy="event_driven")
            j_leg, _, _ = _run_same_path_api(d_legacy, 0, 100, wd)
            self.assertEqual(j_leg["status"], "RESOLVED")
            self.assertEqual(j_leg["closing_transfer_capacity"], 0)
            self.assertEqual(j_leg["finality_status"], "finalized")


if __name__ == "__main__":
    unittest.main()
