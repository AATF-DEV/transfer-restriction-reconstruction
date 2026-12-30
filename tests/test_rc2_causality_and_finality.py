"""RC2 regression tests for A2, A3, A4, A6, and systematic 11-suffix prefix invariance (Section 5.2)."""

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
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    REASON_CONFLICTING_EVIDENCE,
    REASON_MISSING_CONFIRMATION_TIME,
    REASON_MISSING_HISTORY,
    REASON_PENDING_FINALITY,
    REASON_UNRESOLVED_ALLOCATION,
    build_exception_record,
    format_text_report,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.visibility import NEUTRAL_PENDING_FINALITY_DETAIL  # noqa: E402

EXPLAIN = ROOT / "explain.py"


def _cli_json(doc: dict, close_at: int, as_of: int) -> dict:
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "in.json"
        fp.write_text(json.dumps(doc), encoding="utf-8")
        p = subprocess.run(
            [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", str(close_at), "--as-of", str(as_of), "--format", "json"],
            cwd=td,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert p.returncode == 0, f"rc={p.returncode}, stderr={p.stderr}"
        return json.loads(p.stdout)


def _strip_source_label(rep: dict) -> dict:
    out = json.loads(json.dumps(rep))
    out["provenance"].pop("source_label", None)
    return out


class TestRC2CausalityAndFinality(unittest.TestCase):
    # --- A2: Future finality assertions must not alter past decisions ---
    def test_a2_future_finality_assertions_do_not_change_past_under_either_policy(self) -> None:
        base = {
            "schema_version": "1.0",
            "position_id": "AUDIT-100",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [],
            "coverage": [{"through_tick": 0, "observed_tick": 100, "complete": True}],
            "snapshots": [],
        }
        variants = {
            "none": [],
            "future_complete": [{"through_tick": 0, "observed_tick": 150, "complete": True}],
            "future_incomplete": [{"through_tick": 0, "observed_tick": 150, "complete": False}],
            "future_conflicting": [
                {"through_tick": 0, "observed_tick": 150, "complete": True},
                {"through_tick": 0, "observed_tick": 150, "complete": False},
            ],
            "multiple_future": [
                {"through_tick": 0, "observed_tick": 130, "complete": False},
                {"through_tick": 0, "observed_tick": 150, "complete": True},
            ],
        }
        for policy in ("event_driven", "require_assertion"):
            early_jsons = {}
            early_texts = {}
            early_recs = {}
            with tempfile.TemporaryDirectory() as td:
                for name, fins in variants.items():
                    doc = dict(base, finality_policy=policy)
                    if fins:
                        doc["finality_assertions"] = fins
                    fp = Path(td) / f"{name}.json"
                    fp.write_text(json.dumps(doc), encoding="utf-8")
                    pos, bundle, _ = load_position_input_json(fp)
                    res = reconstruct_position(pos, 0, 100, bundle)
                    j = _strip_source_label(res.to_json_dict())
                    early_jsons[name] = j
                    early_texts[name] = format_text_report(res)
                    rec = build_exception_record(res, record_id="EX-A2-100", source_ref="normalized")
                    early_recs[name] = rec

            ref_name = "none"
            for name in variants:
                self.assertEqual(early_jsons[name], early_jsons[ref_name], f"policy={policy}, variant={name}")
                self.assertEqual(early_texts[name], early_texts[ref_name], f"policy={policy}, variant={name}")
                self.assertEqual(early_recs[name], early_recs[ref_name], f"policy={policy}, variant={name}")

            if policy == "event_driven":
                self.assertEqual(early_jsons[ref_name]["status"], "RESOLVED")
                self.assertEqual(early_jsons[ref_name]["closing_transfer_capacity"], 100)
            else:
                self.assertEqual(early_jsons[ref_name]["status"], "UNKNOWN")
                self.assertIsNone(early_jsons[ref_name]["closing_transfer_capacity"])
                self.assertIn(REASON_PENDING_FINALITY, early_jsons[ref_name]["reason_codes"])

        # Once R reaches 150, future assertions legitimately take effect
        j_inc_150 = _cli_json(dict(base, finality_assertions=variants["future_incomplete"]), 0, 150)
        self.assertEqual(j_inc_150["status"], "UNKNOWN")
        j_conf_150 = _cli_json(dict(base, finality_assertions=variants["future_conflicting"]), 0, 150)
        self.assertIn(REASON_CONFLICTING_EVIDENCE, j_conf_150["reason_codes"])
        j_req_150 = _cli_json(
            dict(base, finality_policy="require_assertion", finality_assertions=variants["future_complete"]),
            0, 150,
        )
        self.assertEqual(j_req_150["status"], "RESOLVED")
        self.assertEqual(j_req_150["closing_transfer_capacity"], 100)

    # --- A3: Neutral pending & missing-confirmation finality explanations before confirmation/reversion tick ---
    def test_a3_pending_finality_does_not_leak_future_outcome_before_tick_130(self) -> None:
        from transfer_restriction_reconstruction.visibility import NEUTRAL_MISSING_FINALITY_TIME_DETAIL

        base = {
            "schema_version": "1.0",
            "position_id": "AUDIT-A3",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "finality_policy": "require_assertion",
            "coverage": [{"through_tick": 0, "observed_tick": 100, "complete": True}],
            "snapshots": [],
        }
        ev_common = {
            "event_id": 1,
            "restriction_id": "R-DEMO",
            "event_type": "block_out",
            "effective_tick": -15,
            "observed_tick": -10,
            "amount": None,
        }
        explicit_suffixes = {
            "future_finalized": dict(ev_common, finality_outcome="finalized", finalized_tick=130),
            "future_reverted": dict(ev_common, finality_outcome="reverted", reorg_reverted_tick=130),
            "no_ts_finalized": dict(ev_common, finality_outcome="finalized"),
            "no_ts_reverted": dict(ev_common, finality_outcome="reverted"),
        }
        pending_suffixes = {
            "stays_pending": dict(ev_common, finality_outcome="pending"),
            "pending_future_fin": dict(ev_common, finality_outcome="pending", finalized_tick=130),
            "pending_future_reorg": dict(ev_common, finality_outcome="pending", reorg_reverted_tick=130),
        }

        with tempfile.TemporaryDirectory() as td:
            for r_tick in (100, 129):
                exp_j, exp_t, exp_r = {}, {}, {}
                for name, ev in explicit_suffixes.items():
                    fp = Path(td) / f"{name}.json"
                    fp.write_text(json.dumps(dict(base, events=[ev])), encoding="utf-8")
                    pos, bundle, _ = load_position_input_json(fp)
                    res = reconstruct_position(pos, 0, r_tick, bundle)
                    exp_j[name] = _strip_source_label(res.to_json_dict())
                    exp_t[name] = format_text_report(res)
                    exp_r[name] = build_exception_record(res, record_id="EX-A3", source_ref="norm")
                    self.assertEqual(res.included_events[0]["finality_detail"], NEUTRAL_MISSING_FINALITY_TIME_DETAIL)
                ref = "future_finalized"
                for name in explicit_suffixes:
                    self.assertEqual(exp_j[name], exp_j[ref], f"R={r_tick}, {name}")
                    self.assertEqual(exp_t[name], exp_t[ref], f"R={r_tick}, {name}")
                    self.assertEqual(exp_r[name], exp_r[ref], f"R={r_tick}, {name}")

                pnd_j, pnd_t, pnd_r = {}, {}, {}
                for name, ev in pending_suffixes.items():
                    fp = Path(td) / f"{name}.json"
                    fp.write_text(json.dumps(dict(base, events=[ev])), encoding="utf-8")
                    pos, bundle, _ = load_position_input_json(fp)
                    res = reconstruct_position(pos, 0, r_tick, bundle)
                    pnd_j[name] = _strip_source_label(res.to_json_dict())
                    pnd_t[name] = format_text_report(res)
                    pnd_r[name] = build_exception_record(res, record_id="EX-A3", source_ref="norm")
                    self.assertEqual(res.included_events[0]["finality_detail"], NEUTRAL_PENDING_FINALITY_DETAIL)
                pref = "stays_pending"
                for name in pending_suffixes:
                    self.assertEqual(pnd_j[name], pnd_j[pref], f"R={r_tick}, {name}")
                    self.assertEqual(pnd_t[name], pnd_t[pref], f"R={r_tick}, {name}")
                    self.assertEqual(pnd_r[name], pnd_r[pref], f"R={r_tick}, {name}")

            # At R=130 and R=150 with finality assertion arriving at 130, real differences emerge
            for r_tick in (130, 150):
                b130 = dict(base, finality_assertions=[{"through_tick": 0, "observed_tick": 130, "complete": True}])
                j_fin = _cli_json(dict(b130, events=[explicit_suffixes["future_finalized"]]), 0, r_tick)
                j_rev = _cli_json(dict(b130, events=[explicit_suffixes["future_reverted"]]), 0, r_tick)
                j_pnd = _cli_json(dict(b130, events=[pending_suffixes["stays_pending"]]), 0, r_tick)
                self.assertEqual(j_fin["closing_transfer_capacity"], 0)
                self.assertEqual(j_rev["closing_transfer_capacity"], 100)
                self.assertIsNone(j_pnd["closing_transfer_capacity"])

    # --- A4: Strict separation of history coverage, ledger finality, and customer attribution ---
    def test_a4_scope_separation_history_finality_and_attribution(self) -> None:
        base = {
            "schema_version": "1.0",
            "position_id": "AUDIT-A4",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "events": [],
            "snapshots": [],
        }
        # Only finality assertion in coverage[] must NOT satisfy history coverage!
        j_fin_only = _cli_json(
            dict(base, coverage=[{"through_tick": 0, "observed_tick": 100, "complete": True, "scope": "finality"}]),
            0, 100,
        )
        self.assertEqual(j_fin_only["status"], "UNKNOWN")
        self.assertIsNone(j_fin_only["closing_transfer_capacity"])
        self.assertFalse(j_fin_only["coverage_complete"])
        self.assertIn(REASON_MISSING_HISTORY, j_fin_only["reason_codes"])

        # Only history declaration under explicit finality_policy="require_assertion" stays pending finality
        j_hist_req = _cli_json(
            dict(base, finality_policy="require_assertion", coverage=[{"through_tick": 0, "observed_tick": 100, "complete": True, "scope": "history"}]),
            0, 100,
        )
        self.assertEqual(j_hist_req["status"], "UNKNOWN")
        self.assertTrue(j_hist_req["coverage_complete"])
        self.assertIn(REASON_PENDING_FINALITY, j_hist_req["reason_codes"])

        # Complete customer attribution does NOT substitute for missing history
        j_attr_no_hist = _cli_json(
            {
                "schema_version": "1.0",
                "position_id": "AUDIT-A4-OMNI",
                "asset_id": "SYNTH",
                "custody_ref": "OMNI-W",
                "initial_balance": 500,
                "customer_balances": {"C1": 300, "C2": 200},
                "events": [{
                    "event_id": 1, "restriction_id": "H1", "event_type": "hold_on",
                    "effective_tick": -10, "observed_tick": -5, "amount": 120,
                    "attributed_customer": "C1", "attribution_observed_tick": -5,
                }],
                "coverage": [],
            },
            0, 100,
        )
        self.assertEqual(j_attr_no_hist["status"], "UNKNOWN")
        self.assertIsNone(j_attr_no_hist["closing_transfer_capacity"])
        self.assertIn(REASON_MISSING_HISTORY, j_attr_no_hist["reason_codes"])

        # Wallet total resolved with unallocated customer attribution reported separately
        j_unalloc = _cli_json(
            {
                "schema_version": "1.0",
                "position_id": "AUDIT-A4-OMNI2",
                "asset_id": "SYNTH",
                "custody_ref": "OMNI-W",
                "initial_balance": 500,
                "customer_balances": {"C1": 300, "C2": 200},
                "events": [{
                    "event_id": 1, "restriction_id": "H1", "event_type": "hold_on",
                    "effective_tick": -10, "observed_tick": -5, "amount": 120,
                }],
                "coverage": [{"through_tick": 0, "observed_tick": 100, "complete": True, "scope": "history"}],
            },
            0, 100,
        )
        self.assertEqual(j_unalloc["closing_transfer_capacity"], 380)
        self.assertEqual(j_unalloc["omnibus"]["omnibus_status"], "UNALLOCATED")
        self.assertIn(REASON_UNRESOLVED_ALLOCATION, j_unalloc["reason_codes"])

        # Conflicting declarations within the SAME scope -> CONFLICTING_EVIDENCE
        j_conf = _cli_json(
            dict(
                base,
                coverage=[
                    {"through_tick": 0, "observed_tick": 100, "complete": True, "scope": "history"},
                    {"through_tick": 0, "observed_tick": 100, "complete": False, "scope": "history"},
                ],
            ),
            0, 100,
        )
        self.assertIn(REASON_CONFLICTING_EVIDENCE, j_conf["reason_codes"])

        # Valid history=true and finality=false are kept separate (not merged into conflict)
        j_sep = _cli_json(
            dict(
                base,
                coverage=[
                    {"through_tick": 0, "observed_tick": 100, "complete": True, "scope": "history"},
                    {"through_tick": 0, "observed_tick": 100, "complete": False, "scope": "finality"},
                ],
            ),
            0, 100,
        )
        self.assertTrue(j_sep["coverage_complete"])
        self.assertFalse(j_sep["finality_coverage_complete"])
        self.assertIn(REASON_PENDING_FINALITY, j_sep["reason_codes"])
        self.assertNotIn(REASON_CONFLICTING_EVIDENCE, j_sep["reason_codes"])

    # --- A6: Explicit finality outcome without confirmation/reversion timestamp ---
    def test_a6_explicit_finality_without_timestamp_returns_missing_confirmation_time(self) -> None:
        base = {
            "schema_version": "1.0",
            "position_id": "AUDIT-A6",
            "asset_id": "SYNTH",
            "custody_ref": "W",
            "initial_balance": 100,
            "coverage": [{"through_tick": 0, "observed_tick": 100, "complete": True}],
        }
        ev_base = {"event_id": 1, "restriction_id": "R1", "event_type": "block_out", "effective_tick": -10, "observed_tick": -5, "amount": None}

        # Both omitted finalized_tick and explicit null MUST return UNKNOWN / MISSING_CONFIRMATION_TIME
        j_omit = _cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized")]), 0, 100)
        j_null = _cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick=None)]), 0, 100)
        for j in (j_omit, j_null):
            self.assertEqual(j["status"], "UNKNOWN")
            self.assertIsNone(j["closing_transfer_capacity"])
            self.assertIn(REASON_MISSING_CONFIRMATION_TIME, j["reason_codes"])

        # Reverted without timestamp
        j_rev_omit = _cli_json(dict(base, events=[dict(ev_base, finality_outcome="reverted")]), 0, 100)
        self.assertIn(REASON_MISSING_CONFIRMATION_TIME, j_rev_omit["reason_codes"])

        # Timestamp < R, == R, > R
        self.assertEqual(_cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick=99)]), 0, 100)["closing_transfer_capacity"], 0)
        self.assertEqual(_cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick=100)]), 0, 100)["closing_transfer_capacity"], 0)
        self.assertIsNone(_cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick=101)]), 0, 100)["closing_transfer_capacity"])

        # Conflicting timestamps both <= R
        j_both = _cli_json(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick=50, reorg_reverted_tick=60)]), 0, 100)
        self.assertIn(REASON_CONFLICTING_EVIDENCE, j_both["reason_codes"])

        # Legacy plain event (no finality keys) stays compatible!
        j_legacy = _cli_json(dict(base, events=[ev_base]), 0, 100)
        self.assertEqual(j_legacy["status"], "RESOLVED")
        self.assertEqual(j_legacy["closing_transfer_capacity"], 0)

        # Invalid type rejected
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "bad_t.json"
            fp.write_text(json.dumps(dict(base, events=[dict(ev_base, finality_outcome="finalized", finalized_tick="100")])), encoding="utf-8")
            p = subprocess.run([sys.executable, str(EXPLAIN), "--input", str(fp), "--close", "0", "--as-of", "100"], cwd=td, capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)

    # --- Section 5.2: Systematic 11-suffix prefix invariance ---
    def test_section_5_2_prefix_invariance_across_11_future_suffixes(self) -> None:
        pos = PositionSpec("POS-INV", "SYNTH", "OMNI-W", 500, customer_balances={"A": 300, "B": 200})
        prefix_ev = EventRecord(
            event_id=1, restriction_id="H-PRE", event_type="hold_on",
            effective_tick=-10, observed_tick=-5, amount=100,
            finality_outcome="finalized", finalized_tick=130,
            requires_explicit_finality_time=True,
        )
        prefix_cov = (CoverageAssertion(0, 100, True, "hist_src", scope="history"),)

        def _make_bundle(
            extra_evs=(), extra_cov=(), extra_fin=(), extra_snaps=(), ev_override=None,
        ) -> EvidenceBundle:
            return EvidenceBundle(
                events=((ev_override or prefix_ev),) + tuple(extra_evs),
                coverage=prefix_cov + tuple(extra_cov),
                finality_assertions=tuple(extra_fin),
                snapshots=tuple(extra_snaps),
                finality_policy="event_driven",
            )

        suffix_bundles = {
            "01_no_suffix": _make_bundle(),
            "02_future_restriction": _make_bundle(extra_evs=(EventRecord(2, "B-FUT", "block_out", -2, 140),)),
            "03_future_release": _make_bundle(extra_evs=(EventRecord(2, "H-PRE", "release", -1, 140),)),
            "04_future_wallet_freeze": _make_bundle(extra_evs=(EventRecord(2, "WF-FUT", "block_out", 0, 135),)),
            "05_future_partial_hold": _make_bundle(extra_evs=(EventRecord(2, "H-FUT", "hold_on", -3, 145, amount=50),)),
            "06_future_attribution": _make_bundle(
                ev_override=EventRecord(
                    1, "H-PRE", "hold_on", -10, -5, amount=100,
                    attributed_customer="A", attribution_observed_tick=140,
                    finality_outcome="finalized", finalized_tick=130,
                    requires_explicit_finality_time=True,
                )
            ),
            "07_future_finalization": _make_bundle(extra_fin=(CoverageAssertion(0, 140, True, "fin_src", scope="finality"),)),
            "08_future_reversion": _make_bundle(
                ev_override=EventRecord(
                    1, "H-PRE", "hold_on", -10, -5, amount=100,
                    finality_outcome="reverted", reorg_reverted_tick=130,
                    requires_explicit_finality_time=True,
                )
            ),
            "09_future_coverage_change": _make_bundle(extra_cov=(CoverageAssertion(0, 140, False, "hist_src2", scope="history"),)),
            "10_future_conflict": _make_bundle(
                extra_cov=(
                    CoverageAssertion(0, 140, True, "c1", scope="history"),
                    CoverageAssertion(0, 140, False, "c2", scope="history"),
                )
            ),
            "11_future_snapshot": _make_bundle(
                extra_snaps=(
                    # At_tick=140, observed_tick=140
                    __import__("transfer_restriction_reconstruction").SnapshotReading(140, 140, 500, 0, "snap_fut"),
                )
            ),
        }

        ref_r = reconstruct_position(pos, 0, 100, suffix_bundles["01_no_suffix"])
        ref_j = ref_r.to_json_dict()
        ref_t = format_text_report(ref_r)
        ref_rec = build_exception_record(ref_r, record_id="EX-INV-100", source_ref="norm")

        for name, bundle in suffix_bundles.items():
            cur = reconstruct_position(pos, 0, 100, bundle)
            self.assertEqual(cur.to_json_dict(), ref_j, f"Early R=100 JSON drifted for {name}")
            self.assertEqual(format_text_report(cur), ref_t, f"Early R=100 text drifted for {name}")
            self.assertEqual(
                build_exception_record(cur, record_id="EX-INV-100", source_ref="norm"),
                ref_rec,
                f"Early R=100 exception record drifted for {name}",
            )

        # Verify arrival at R=150 DOES reflect the real new evidence
        r_rel = reconstruct_position(pos, 0, 150, suffix_bundles["03_future_release"])
        self.assertEqual(r_rel.closing_transfer_capacity, 500)
        r_rev = reconstruct_position(pos, 0, 150, suffix_bundles["08_future_reversion"])
        self.assertEqual(r_rev.closing_transfer_capacity, 500)
        r_frz = reconstruct_position(pos, 0, 150, suffix_bundles["04_future_wallet_freeze"])
        self.assertEqual(r_frz.closing_transfer_capacity, 0)
        r_cov = reconstruct_position(pos, 0, 150, suffix_bundles["09_future_coverage_change"])
        self.assertIsNone(r_cov.closing_transfer_capacity)


if __name__ == "__main__":
    unittest.main()
