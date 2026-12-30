"""RC2 regression tests for A5 (CSV authentic timestamps), Section 5.3 cross-entry consistency, and A9 (prior-record validation)."""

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
    ChainIntegrityError,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    build_exception_record,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import load_named_case  # noqa: E402

EXPLAIN = ROOT / "explain.py"
EXAMPLES = ROOT / "examples"
CORE_EVENTS = ROOT / "fixtures" / "core" / "events.csv"
CORE_COV = ROOT / "fixtures" / "core" / "coverage.csv"


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EXPLAIN), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=30,
    )


def _semantic_slice(rep: dict) -> dict:
    return {
        "status": rep["status"],
        "closing_transfer_capacity": rep["closing_transfer_capacity"],
        "confirmed_restricted_quantity": rep["confirmed_restricted_quantity"],
        "quantity_under_review": rep["quantity_under_review"],
        "capacity_bounds": rep["capacity_bounds"],
        "coverage_complete": rep["coverage_complete"],
        "coverage_status": rep["coverage_status"],
        "coverage_observed_tick": rep["coverage_observed_tick"],
        "finality_status": rep["finality_status"],
        "reason_codes": rep["reason_codes"],
        "included_event_ids": [e["event_id"] for e in rep["included_events"]],
        "excluded_event_ids": [e["event_id"] for e in rep["excluded_events"]],
    }


class TestRC2EntryConsistencyAndPrior(unittest.TestCase):
    # --- A5 + Section 5.3: Consistency across API, Built-in, JSON CLI, CSV CLI, Exception Record ---
    def test_a5_sec01a_consistent_across_api_builtin_json_legacy_csv_and_records(self) -> None:
        pos_b, bundle_b, default_c = load_named_case("SEC-01A")
        self.assertEqual(default_c, 0)
        # Construct matching external JSON (without simulated snapshot so snapshot-neutral comparison matches CSV)
        json_doc = {
            "schema_version": "1.0",
            "position_id": pos_b.position_id,
            "asset_id": pos_b.asset_id,
            "custody_ref": pos_b.custody_ref,
            "wallet_address": pos_b.wallet_address,
            "network": pos_b.network,
            "timezone": pos_b.timezone,
            "initial_balance": pos_b.initial_balance,
            "events": [
                {
                    "event_id": e.event_id,
                    "restriction_id": e.restriction_id,
                    "event_type": e.event_type,
                    "effective_tick": e.effective_tick,
                    "observed_tick": e.observed_tick,
                    "amount": e.amount,
                    "source": e.source,
                }
                for e in bundle_b.events
            ],
            "coverage": [
                {
                    "through_tick": c.through_tick,
                    "observed_tick": c.observed_tick,
                    "complete": c.complete,
                    "scope": c.scope,
                    "source": c.source,
                }
                for c in bundle_b.coverage
            ],
            "snapshots": [],
        }
        ticks = (0, 1, 50, 99, 100, 101, 120, 129, 130, 149, 150, 151)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jpath = base / "sec01a.json"
            jpath.write_text(json.dumps(json_doc), encoding="utf-8")

            for r in ticks:
                api_res = reconstruct_position(pos_b, 0, r, bundle_b, ordering_mode="legacy_event_id")
                api_slice = _semantic_slice(api_res.to_json_dict())

                pb = _cli(["--case", "SEC-01A", "--close", "0", "--as-of", str(r), "--format", "json"], base)
                pj = _cli(["--input", str(jpath), "--close", "0", "--as-of", str(r), "--ordering-mode", "legacy_event_id", "--format", "json"], base)
                pc = _cli([
                    "--input", str(CORE_EVENTS), "--coverage", str(CORE_COV),
                    "--position-id", "SEC-01A", "--close", "0", "--as-of", str(r),
                    "--ordering-mode", "legacy_event_id", "--format", "json",
                ], base)
                self.assertEqual(pb.returncode, 0, pb.stderr)
                self.assertEqual(pj.returncode, 0, pj.stderr)
                self.assertEqual(pc.returncode, 0, pc.stderr)

                b_slice = _semantic_slice(json.loads(pb.stdout))
                j_slice = _semantic_slice(json.loads(pj.stdout))
                c_slice = _semantic_slice(json.loads(pc.stdout))
                self.assertEqual(api_slice, b_slice, f"API vs Built-in mismatch at R={r}")
                self.assertEqual(b_slice, j_slice, f"Built-in vs JSON mismatch at R={r}")
                self.assertEqual(b_slice, c_slice, f"Built-in vs CSV mismatch at R={r}")

                rec = build_exception_record(api_res, record_id=f"EX-01A-{r}")
                exp_det = "UNKNOWN" if b_slice["closing_transfer_capacity"] is None else b_slice["closing_transfer_capacity"]
                self.assertEqual(rec["disposition_and_corrections"]["initial_determination"], exp_det)
                self.assertEqual(rec["disposition_and_corrections"]["status"], b_slice["status"])

                if r < 100:
                    self.assertEqual(c_slice["status"], "UNKNOWN", f"Legacy CSV leaked future coverage at R={r}")
                    self.assertIsNone(c_slice["coverage_observed_tick"])
                elif r < 150:
                    self.assertEqual(c_slice["coverage_observed_tick"], 100, f"Legacy CSV shifted coverage timestamp at R={r}")
                else:
                    self.assertEqual(c_slice["coverage_observed_tick"], 150)

            # Querying legacy CSV for C=5 > fixed legacy C=0 MUST remain UNKNOWN!
            p_c5 = _cli([
                "--input", str(CORE_EVENTS), "--coverage", str(CORE_COV),
                "--position-id", "SEC-01A", "--close", "5", "--as-of", "100", "--format", "json",
            ], base)
            self.assertEqual(p_c5.returncode, 0, p_c5.stderr)
            j_c5 = json.loads(p_c5.stdout)
            self.assertEqual(j_c5["status"], "UNKNOWN")
            self.assertIsNone(j_c5["closing_transfer_capacity"])

    def test_a5_explicit_bitemporal_csv_non_default_close_balance_and_negative_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ev_csv = base / "events.csv"
            cov_csv = base / "cov.csv"
            j_file = base / "pos.json"
            ev_csv.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount,block_number,transaction_index,log_index\n"
                "NEG-1,1,-50,-30,hold_on,H1,120,10,0,0\n"
                "NEG-1,2,-10,5,block_out,B1,,12,0,0\n",
                encoding="utf-8",
            )
            cov_csv.write_text(
                "case_id,through_tick,observed_tick,complete,scope,source,assertion_id\n"
                "NEG-1,-20,-10,false,history,idx,C1\n"
                "NEG-1,-20,20,true,history,idx,C2\n",
                encoding="utf-8",
            )
            j_file.write_text(
                json.dumps({
                    "schema_version": "1.0",
                    "position_id": "POS-NEG-1",
                    "asset_id": "SYNTH",
                    "custody_ref": "LOC-NEG-1",
                    "wallet_address": "W-NEG-1",
                    "network": "synthetic-evm",
                    "timezone": "UTC (abstract tick)",
                    "initial_balance": 350,
                    "events": [
                        {"event_id": 1, "restriction_id": "H1", "event_type": "hold_on", "effective_tick": -50, "observed_tick": -30, "amount": 120, "block_number": 10, "transaction_index": 0, "log_index": 0},
                        {"event_id": 2, "restriction_id": "B1", "event_type": "block_out", "effective_tick": -10, "observed_tick": 5, "amount": None, "block_number": 12, "transaction_index": 0, "log_index": 0},
                    ],
                    "coverage": [
                        {"through_tick": -20, "observed_tick": -10, "complete": False, "scope": "history", "source": "idx", "assertion_id": "C1"},
                        {"through_tick": -20, "observed_tick": 20, "complete": True, "scope": "history", "source": "idx", "assertion_id": "C2"},
                    ],
                }),
                encoding="utf-8",
            )
            for r in (-15, -10, 0, 19, 20, 40):
                pc = _cli([
                    "--input", str(ev_csv), "--coverage", str(cov_csv),
                    "--initial-balance", "350", "--close", "-20", "--as-of", str(r), "--format", "json",
                ], base)
                pj = _cli(["--input", str(j_file), "--close", "-20", "--as-of", str(r), "--format", "json"], base)
                self.assertEqual(pc.returncode, 0, pc.stderr)
                self.assertEqual(pj.returncode, 0, pj.stderr)
                sc, sj = _semantic_slice(json.loads(pc.stdout)), _semantic_slice(json.loads(pj.stdout))
                self.assertEqual(sc, sj, f"Explicit CSV vs JSON mismatch at R={r}")
                if r < 20:
                    self.assertIsNone(sc["closing_transfer_capacity"])
                else:
                    self.assertEqual(sc["closing_transfer_capacity"], 230)
                    self.assertEqual(sc["coverage_observed_tick"], 20)

    # --- A9: Explicit --prior-record must undergo full structural, temporal & semantic validation ---
    def test_a9_tampered_prior_record_rejected_via_cli_and_api_and_scope_disclosed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sd30 = base / "s30"
            p30 = _cli([
                "--input", str(EXAMPLES / "custom-position.json"),
                "--close", "10", "--as-of", "30",
                "--emit-exception-record", "--save-dir", str(sd30), "--record-id", "EX-A9-30", "--format", "json",
            ], base)
            self.assertEqual(p30.returncode, 0, p30.stderr)
            good_rec = json.loads((sd30 / "exception_record.json").read_text(encoding="utf-8"))

            def _assert_rejected(label: str, mutated: dict) -> None:
                tp = base / f"bad_{label}.json"
                hp = base / f"hist_{label}.jsonl"
                tp.write_text(json.dumps(mutated), encoding="utf-8")
                pr = _cli([
                    "--input", str(EXAMPLES / "custom-position.json"),
                    "--close", "10", "--as-of", "45",
                    "--prior-record", str(tp), "--history-file", str(hp), "--format", "json",
                ], base)
                self.assertEqual(pr.returncode, 2, f"{label}: expected exit 2, got {pr.returncode}, out={pr.stdout}")
                self.assertEqual(pr.stdout, "")
                self.assertFalse(hp.exists(), f"{label}: must not write history on rejected prior record")

            # Exact RC1 A9 repro: observed_tick=999 > review_tick=30
            m_future_obs = json.loads(json.dumps(good_rec))
            m_future_obs["observation_time"]["observed_tick"] = 999
            _assert_rejected("obs_999", m_future_obs)

            # Wrong custody / wallet / network
            m_cust = json.loads(json.dumps(good_rec))
            m_cust["position_and_custody_ref"]["custody_location_ref"] = "WRONG-CUSTODY"
            _assert_rejected("custody", m_cust)
            m_wallet = json.loads(json.dumps(good_rec))
            m_wallet["position_and_custody_ref"]["wallet_address"] = "0xWRONG"
            _assert_rejected("wallet", m_wallet)
            m_net = json.loads(json.dumps(good_rec))
            m_net["position_and_custody_ref"]["network"] = "other-chain"
            _assert_rejected("network", m_net)

            # Self-reference
            m_self = json.loads(json.dumps(good_rec))
            m_self["disposition_and_corrections"]["prior_record_id"] = m_self["disposition_and_corrections"]["record_id"]
            _assert_rejected("self_ref", m_self)

            # Status/bounds inconsistency
            m_incons = json.loads(json.dumps(good_rec))
            m_incons["quantity_and_scope"]["capacity_bounds"] = [100, 100]
            _assert_rejected("unknown_with_bounds", m_incons)

            # Non-monotonic review_tick
            pr_rev = _cli([
                "--input", str(EXAMPLES / "custom-position.json"),
                "--close", "10", "--as-of", "30",
                "--prior-record", str(sd30 / "exception_record.json"), "--format", "json",
            ], base)
            self.assertEqual(pr_rev.returncode, 2)

            # Direct Python API also rejects tampered prior record
            pos = PositionSpec("POS-CUSTOM-ALPHA", "SYNTH-ALPHA", "LOC-ALPHA-01", 250, wallet_address="W-ALPHA-01", network="synthetic-evm")
            bundle = EvidenceBundle(coverage=(CoverageAssertion(10, 45, False),))
            with self.assertRaises(ChainIntegrityError):
                reconstruct_position(pos, 10, 45, bundle, prior_record=m_future_obs)

            # Scope disclosure: single --prior-record vs validated --history-file
            p_single = _cli([
                "--input", str(EXAMPLES / "custom-position.json"),
                "--close", "10", "--as-of", "45",
                "--prior-record", str(sd30 / "exception_record.json"), "--format", "json",
            ], base)
            self.assertEqual(p_single.returncode, 0, p_single.stderr)
            self.assertEqual(
                json.loads(p_single.stdout)["amendment"]["prior_verification_scope"],
                "single_prior_record_only_ancestors_not_verified",
            )

            hp_full = base / "full_chain.jsonl"
            hp_full.write_text(json.dumps(good_rec) + "\n", encoding="utf-8")
            p_full = _cli([
                "--input", str(EXAMPLES / "custom-position.json"),
                "--close", "10", "--as-of", "45",
                "--history-file", str(hp_full), "--format", "json",
            ], base)
            self.assertEqual(p_full.returncode, 0, p_full.stderr)
            self.assertEqual(
                json.loads(p_full.stdout)["amendment"]["prior_verification_scope"],
                "full_history_chain_verified",
            )


if __name__ == "__main__":
    unittest.main()
