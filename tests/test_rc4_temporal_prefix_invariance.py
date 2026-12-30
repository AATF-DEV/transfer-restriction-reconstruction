"""RC4 permanent regression tests for E3 (D4 RC4) strict causal prefix invariance."""

from __future__ import annotations

import itertools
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
    InputContractError,
    REASON_CONFLICTING_EVIDENCE,
    REASON_MISSING_CONFIRMATION_TIME,
    REASON_PENDING_FINALITY,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.visibility import (  # noqa: E402
    NEUTRAL_MISSING_FINALITY_TIME_DETAIL,
    NEUTRAL_PENDING_FINALITY_DETAIL,
    project_event_finality_at_as_of,
)

EXPLAIN = ROOT / "explain.py"
ALL_TICKS = (0, 49, 50, 69, 70, 71, 99, 100, 129, 130, 131, 149, 150)


def _eval_same_file(doc: dict, close_at: int, as_of: int, wd: Path) -> tuple[dict, str, dict]:
    fp = wd / "same.json"
    fp.write_text(json.dumps(doc), encoding="utf-8")
    pos, bundle, _ = load_position_input_json(fp)
    res = reconstruct_position(pos, close_at, as_of, bundle)
    rec = build_exception_record(res, record_id="EX-E3-CHECK", source_ref="same.json")
    return res.to_json_dict(), format_text_report(res), rec


def _cli_same_file(doc: dict, close_at: int, as_of: int, wd: Path) -> dict:
    fp = wd / "same.json"
    fp.write_text(json.dumps(doc), encoding="utf-8")
    p = subprocess.run(
        [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", str(close_at), "--as-of", str(as_of), "--format", "json"],
        cwd=wd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p.returncode == 0, f"rc={p.returncode}, stderr={p.stderr}"
    return json.loads(p.stdout)


def _visible_signature(doc: dict, as_of: int) -> tuple:
    """Compute the strictly causal visible input signature at tick as_of from raw doc."""
    ev = doc["events"][0]
    fin_t = ev.get("finalized_tick")
    reorg_t = ev.get("reorg_reverted_tick")
    vis_fin = fin_t if (fin_t is not None and fin_t <= as_of) else None
    vis_reorg = reorg_t if (reorg_t is not None and reorg_t <= as_of) else None
    vis_cov = tuple(sorted((c["through_tick"], c["observed_tick"], c["complete"], c.get("scope", "history")) for c in doc.get("coverage", []) if c["observed_tick"] <= as_of))
    vis_fa = tuple(sorted((a["through_tick"], a["observed_tick"], a["complete"]) for a in doc.get("finality_assertions", []) if a["observed_tick"] <= as_of))
    return (
        doc["finality_policy"],
        ev.get("finality_outcome"),
        ev.get("requires_explicit_finality_time", False),
        vis_fin,
        vis_reorg,
        vis_cov,
        vis_fa,
    )


class TestRC4TemporalPrefixInvariance(unittest.TestCase):
    def test_e3_exact_repro_all_4_combos_identical_via_cli(self) -> None:
        """Exact RC3 E3 repro across all 4 (outcome x policy) combinations via real explain.py CLI."""
        combos = [
            ("finalized", "finalized_tick", "event_driven"),
            ("finalized", "finalized_tick", "require_assertion"),
            ("reverted", "reorg_reverted_tick", "event_driven"),
            ("reverted", "reorg_reverted_tick", "require_assertion"),
        ]
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            for outcome, ts_field, policy in combos:
                base_ev = {
                    "event_id": 1,
                    "restriction_id": "R-DEMO",
                    "event_type": "block_out",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": None,
                    "requires_explicit_finality_time": True,
                    "finality_outcome": outcome,
                }
                doc_a = {
                    "schema_version": "1.0",
                    "position_id": "AUDIT-D4-RC4",
                    "asset_id": "SYNTH",
                    "custody_ref": "WALLET-X",
                    "initial_balance": 100,
                    "finality_policy": policy,
                    "events": [base_ev],
                    "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
                    "finality_assertions": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
                    "snapshots": [],
                }
                doc_b = json.loads(json.dumps(doc_a))
                doc_b["events"][0][ts_field] = 130

                ja = _cli_same_file(doc_a, 0, 100, wd)
                jb = _cli_same_file(doc_b, 0, 100, wd)
                self.assertEqual(ja, jb, f"{outcome}/{policy}: future {ts_field}=130 changed R=100 output")
                self.assertEqual(ja["status"], "UNKNOWN")
                self.assertIsNone(ja["closing_transfer_capacity"])
                self.assertEqual(ja["finality_status"], "missing_confirmation_time")
                self.assertEqual(ja["reason_codes"], [REASON_MISSING_CONFIRMATION_TIME])
                self.assertNotIn(REASON_CONFLICTING_EVIDENCE, ja["reason_codes"])
                self.assertEqual(ja["conflicts"], [])
                self.assertEqual(ja["included_events"][0]["finality_detail"], NEUTRAL_MISSING_FINALITY_TIME_DETAIL)

                # Once tick 130 arrives, doc_b legitimately resolves!
                jb_130 = _cli_same_file(doc_b, 0, 130, wd)
                self.assertEqual(jb_130["status"], "RESOLVED")
                self.assertEqual(jb_130["closing_transfer_capacity"], 0 if outcome == "finalized" else 100)

    def test_e3_projected_finality_structure_has_zero_future_flags(self) -> None:
        from transfer_restriction_reconstruction import EventRecord

        ev_no = EventRecord(1, "R", "block_out", -15, -10, finality_outcome="finalized", requires_explicit_finality_time=True)
        ev_fut = EventRecord(1, "R", "block_out", -15, -10, finality_outcome="finalized", finalized_tick=130, requires_explicit_finality_time=True)
        v1 = project_event_finality_at_as_of(ev_no, 100)
        v2 = project_event_finality_at_as_of(ev_fut, 100)
        self.assertEqual(v1, v2)
        for forbidden in ("has_future_fin", "has_future_reorg", "future_finalized_tick", "future_reorg_reverted_tick"):
            self.assertFalse(hasattr(v2, forbidden))

    def test_e3_legacy_event_rejects_bare_non_null_finality_timestamp(self) -> None:
        """Non-lifecycle legacy event supplying bare non-null finalized_tick/reorg_reverted_tick must be rejected."""
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            for ts_field in ("finalized_tick", "reorg_reverted_tick"):
                doc = {
                    "schema_version": "1.0",
                    "position_id": "AUDIT-BARE-TS",
                    "asset_id": "SYNTH",
                    "custody_ref": "W",
                    "initial_balance": 100,
                    "events": [
                        {
                            "event_id": 1,
                            "restriction_id": "R1",
                            "event_type": "block_out",
                            "effective_tick": -10,
                            "observed_tick": -5,
                            "amount": None,
                            ts_field: 130,
                        }
                    ],
                    "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
                }
                fp = wd / f"bare_{ts_field}.json"
                fp.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(InputContractError, msg=ts_field):
                    load_position_input_json(fp)
                p = subprocess.run(
                    [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", "0", "--as-of", "100"],
                    cwd=wd, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(p.returncode, 2, p.stderr)

    def test_e3_six_dimension_combinatorial_prefix_invariance_across_13_ticks(self) -> None:
        """Verify strict prefix invariance across all 6 dimensions and all 13 ticks (0..150)."""
        outcomes = ("pending", "finalized", "reverted")
        ts_states = ("omitted", "null", "at_70", "at_130")
        policies = ("event_driven", "require_assertion")
        fin_cov_modes = {
            "none": [],
            "complete": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "incomplete": [{"through_tick": 0, "observed_tick": 50, "complete": False}],
            "conflicting": [
                {"through_tick": 0, "observed_tick": 50, "complete": True},
                {"through_tick": 0, "observed_tick": 50, "complete": False},
            ],
            "future_only": [{"through_tick": 0, "observed_tick": 149, "complete": True}],
        }
        hist_cov_modes = {
            "missing": [],
            "complete": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "incomplete": [{"through_tick": 0, "observed_tick": 50, "complete": False}],
            "conflicting": [
                {"through_tick": 0, "observed_tick": 50, "complete": True},
                {"through_tick": 0, "observed_tick": 50, "complete": False},
            ],
        }

        buckets: dict[tuple, tuple[dict, str, dict]] = {}
        total_evals = 0
        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            # Full 3 x 4 x 4 x 2 x 5 x 4 would be 1920 docs x 13 ticks; run key full cross-product on
            # representative balanced subset inside unittest (full 1920+ sweep lives in invariant-tests/).
            selected_fin_ts = ("omitted", "null", "at_70", "at_130")
            selected_reorg_ts = ("omitted", "at_70", "at_130")
            for outcome, fin_s, reorg_s, policy, fmode, hmode in itertools.product(
                outcomes, selected_fin_ts, selected_reorg_ts, policies, ("none", "complete", "future_only"), ("complete", "conflicting")
            ):
                ev: dict = {
                    "event_id": 1,
                    "restriction_id": "R-GRID",
                    "event_type": "block_out",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": None,
                    "requires_explicit_finality_time": True,
                    "finality_outcome": outcome,
                }
                if fin_s == "null":
                    ev["finalized_tick"] = None
                elif fin_s == "at_70":
                    ev["finalized_tick"] = 70
                elif fin_s == "at_130":
                    ev["finalized_tick"] = 130
                if reorg_s == "at_70":
                    ev["reorg_reverted_tick"] = 70
                elif reorg_s == "at_130":
                    ev["reorg_reverted_tick"] = 130

                doc = {
                    "schema_version": "1.0",
                    "position_id": "AUDIT-GRID",
                    "asset_id": "SYNTH",
                    "custody_ref": "W",
                    "initial_balance": 100,
                    "finality_policy": policy,
                    "events": [ev],
                    "coverage": hist_cov_modes[hmode],
                    "finality_assertions": fin_cov_modes[fmode],
                    "snapshots": [],
                }
                for r_tick in ALL_TICKS:
                    sig = (r_tick,) + _visible_signature(doc, r_tick)
                    out = _eval_same_file(doc, 0, r_tick, wd)
                    total_evals += 1
                    if sig in buckets:
                        self.assertEqual(out[0], buckets[sig][0], f"JSON drift for sig={sig}")
                        self.assertEqual(out[1], buckets[sig][1], f"text drift for sig={sig}")
                        self.assertEqual(out[2], buckets[sig][2], f"record drift for sig={sig}")
                    else:
                        buckets[sig] = out
                    # Neutral wording check whenever neither timestamp is visible
                    j = out[0]
                    if sig[4] is None and sig[5] is None:
                        if outcome == "pending":
                            self.assertEqual(j["included_events"][0]["finality_detail"], NEUTRAL_PENDING_FINALITY_DETAIL)
                        else:
                            self.assertEqual(j["included_events"][0]["finality_detail"], NEUTRAL_MISSING_FINALITY_TIME_DETAIL)
                    # Visible pending + complete finality assertion MUST stay conflicting!
                    if (
                        outcome == "pending"
                        and sig[4] is None
                        and sig[5] is None
                        and fmode == "complete"
                        and r_tick >= 50
                    ):
                        self.assertIn(REASON_CONFLICTING_EVIDENCE, j["reason_codes"])
        self.assertGreater(total_evals, 5000)


if __name__ == "__main__":
    unittest.main()
