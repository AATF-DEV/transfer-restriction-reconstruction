"""RC6 permanent regression & independent reference tests for G1 (attributed active hold feasibility)."""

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
    append_exception_record,
    build_exception_record,
    derive_active_restrictions_from_event_refs,
    reconstruct_position,
    record_scope_key,
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.errors import ChainIntegrityError, ValidationError  # noqa: E402
from transfer_restriction_reconstruction.quantities import validate_quantity_feasibility  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402


def _record_schema() -> dict:
    return load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _independent_attributed_feasible(
    *,
    bal: int,
    cust_balances: dict[str, int],
    attr_holds: dict[str, int],
    unattr_holds: int,
    wallet_cap: int,
    cust_bounds: dict[str, tuple[int, int]],
    coverage: str,
) -> bool:
    """Completely independent brute-force enumerator over per-customer integer capacities.

    Never calls production feasibility code.
    """
    if wallet_cap < 0 or wallet_cap > bal:
        return False
    total_active = sum(attr_holds.values()) + unattr_holds
    if total_active > bal or wallet_cap != bal - total_active:
        return False
    for cid, h_val in attr_holds.items():
        if cid not in cust_balances or h_val < 0 or h_val > cust_balances[cid]:
            return False
    for cid, (lo, hi) in cust_bounds.items():
        if cid not in cust_balances or lo < 0 or lo > hi:
            return False
        if hi > wallet_cap or hi > cust_balances[cid] - attr_holds.get(cid, 0):
            return False

    listed = sorted(cust_bounds.keys())
    omitted = [cid for cid in sorted(cust_balances.keys()) if cid not in cust_bounds]
    if coverage == "complete" and omitted:
        return False
    if coverage == "partial" and not omitted:
        return False

    omitted_cap_max = sum(cust_balances[cid] - attr_holds.get(cid, 0) for cid in omitted)

    def _search(idx: int, rem: int) -> bool:
        if idx == len(listed):
            return 0 <= rem <= omitted_cap_max
        lo, hi = cust_bounds[listed[idx]]
        upper = min(hi, rem)
        for x in range(lo, upper + 1):
            if _search(idx + 1, rem - x):
                return True
        return False

    return _search(0, wallet_cap)


class TestRC6AttributedHoldFeasibility(unittest.TestCase):
    def _alice_hold_payload(self) -> dict:
        return {
            "schema_version": "1.0",
            "position_id": "DEMO-100",
            "asset_id": "SYNTH",
            "custody_ref": "WALLET-X",
            "initial_balance": 100,
            "customer_balances": {"alice": 60, "bob": 40},
            "events": [
                {
                    "event_id": 1,
                    "restriction_id": "R-DEMO",
                    "event_type": "hold_on",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": 20,
                    "attributed_customer": "alice",
                    "attribution_observed_tick": 50,
                }
            ],
            "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
            "snapshots": [],
        }

    def test_g1_exact_repro_wrong_customer_rejected_all_6_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            pos_path = _write_json(td_p / "alice.json", self._alice_hold_payload())
            pos, ev, _ = load_position_input_json(pos_path)
            schema = _record_schema()
            base = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-G1-100")
            self.assertEqual(base["quantity_and_scope"]["customer_bounds"], {"alice": [40, 40], "bob": [40, 40]})

            tampered = copy.deepcopy(base)
            tampered["quantity_and_scope"]["customer_bounds"] = {"alice": [60, 60], "bob": [20, 20]}
            scope = record_scope_key(tampered)
            cb_map = {scope: pos.customer_balances}

            # 1. validate_record_semantics (with and without external position balances)
            with self.assertRaises(ValidationError) as c1:
                validate_record_semantics(tampered, position_customer_balances=pos.customer_balances)
            self.assertIn("post-attributed-hold", str(c1.exception).lower())

            with self.assertRaises(ValidationError) as c1b:
                validate_record_semantics(tampered)
            self.assertIn("post-attributed-hold", str(c1b.exception).lower())

            # 2. validate_record_set
            with self.assertRaises(ValidationError) as c2:
                validate_record_set([tampered], schema, position_customer_balances_by_scope=cb_map)
            self.assertIn("post-attributed-hold", str(c2.exception).lower())

            # 3. append_exception_record
            hist = td_p / "hist.jsonl"
            orig_bytes = (json.dumps(tampered) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)
            rec150 = build_exception_record(reconstruct_position(pos, 0, 150, ev), record_id="EX-G1-150")
            with self.assertRaises((ValidationError, ChainIntegrityError)):
                append_exception_record(hist, rec150, schema, position_customer_balances_by_scope=cb_map)
            self.assertEqual(hist.read_bytes(), orig_bytes)

            # 4. reconstruct_position(prior_record=...)
            with self.assertRaises(ValidationError):
                reconstruct_position(pos, 0, 150, ev, prior_record=tampered)

            # 5. CLI --prior-record
            prior_p = _write_json(td_p / "prior.json", tampered)
            p1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 2, msg=p1.stderr)
            self.assertIn("post-attributed-hold", p1.stderr.lower())

            # 6. CLI --history-file (history bytes unchanged)
            p2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist), "--record-id", "EX-G1-150"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 2, msg=p2.stderr)
            self.assertIn("post-attributed-hold", p2.stderr.lower())
            self.assertEqual(hist.read_bytes(), orig_bytes)

    def test_g1_all_21_assignments_only_40_40_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pos_path = _write_json(Path(td) / "alice.json", self._alice_hold_payload())
            pos, ev, _ = load_position_input_json(pos_path)
            base = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-G1-21")

            accepted = []
            rejected = []
            for a in range(40, 61):
                b = 80 - a
                cand = copy.deepcopy(base)
                cand["quantity_and_scope"]["customer_bounds"] = {"alice": [a, a], "bob": [b, b]}
                try:
                    validate_record_semantics(cand, position_customer_balances=pos.customer_balances)
                    accepted.append((a, b))
                except ValidationError:
                    rejected.append((a, b))

            self.assertEqual(accepted, [(40, 40)])
            self.assertEqual(len(rejected), 20)

    def test_g1_released_reverted_and_post_close_holds_not_naively_summed(self) -> None:
        pos = PositionSpec("POS-REL", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        bundle = EvidenceBundle(
            events=(
                EventRecord(1, "H-REL", "hold_on", -20, -15, amount=20, attributed_customer="alice", attribution_observed_tick=-10),
                EventRecord(2, "H-REL", "release", -10, -5),
                EventRecord(3, "H-REV", "hold_on", -15, -12, amount=15, attributed_customer="alice", attribution_observed_tick=-10, finality_outcome="reverted", reorg_reverted_tick=50, requires_explicit_finality_time=True),
                EventRecord(4, "H-POST", "hold_on", 10, 20, amount=10, attributed_customer="bob", attribution_observed_tick=25),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        res = reconstruct_position(pos, 0, 100, bundle)
        rec = build_exception_record(res, record_id="EX-G1-REL")
        self.assertEqual(rec["quantity_and_scope"]["customer_bounds"], {"alice": [60, 60], "bob": [40, 40]})
        validate_record_semantics(rec, position_customer_balances=pos.customer_balances)

        summary = derive_active_restrictions_from_event_refs(
            rec["evidence_provenance"]["event_references"], 0, 100, "EX-G1-REL"
        )
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary.attributed_holds_by_customer, {})
        self.assertEqual(summary.unattributed_holds_total, 0)

    def test_g1_multiple_mixed_holds_partial_coverage_and_independent_enumerator(self) -> None:
        # Mixed attributed + unattributed holds on 3-customer wallet (partial coverage with omitted hold)
        pos = PositionSpec("POS-3C", "SYNTH", "WALLET-3C", 100, customer_balances={"alice": 60, "bob": 30, "carol": 10})
        bundle = EvidenceBundle(
            events=(
                EventRecord(1, "H1", "hold_on", -20, -15, amount=10, attributed_customer="alice", attribution_observed_tick=50),
                EventRecord(2, "H2", "hold_on", -18, -14, amount=10, attributed_customer="alice", attribution_observed_tick=50),
                EventRecord(3, "H3", "hold_on", -16, -12, amount=10, attributed_customer="carol", attribution_observed_tick=50),
                EventRecord(4, "H4", "hold_on", -14, -10, amount=10),  # unattributed
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        rec = build_exception_record(reconstruct_position(pos, 0, 100, bundle), record_id="EX-G1-3C")
        validate_record_semantics(rec, position_customer_balances=pos.customer_balances)

        # Partial view listing only alice & bob: carol holds 10 of her 10 balance -> rem_r == 0.
        part_ok = copy.deepcopy(rec)
        part_ok["quantity_and_scope"]["customer_bounds"] = {"alice": [30, 40], "bob": [20, 30]}
        part_ok["quantity_and_scope"]["customer_bounds_coverage"] = "partial"
        validate_record_semantics(part_ok, position_customer_balances=pos.customer_balances)

        part_bad = copy.deepcopy(part_ok)
        part_bad["quantity_and_scope"]["customer_bounds"] = {"alice": [30, 35], "bob": [20, 24]}
        # max_sum = 35 + 24 + 0 = 59 < wallet capacity 60
        with self.assertRaises(ValidationError):
            validate_record_semantics(part_bad, position_customer_balances=pos.customer_balances)

        # Small-scale independent brute-force check against validate_quantity_feasibility
        cbals = {"a": 4, "b": 3}
        bal = 7
        false_accepts = 0
        false_rejects = 0
        total = 0
        for ha in range(0, 3):
            for hb in range(0, 3):
                for hu in range(0, 2):
                    if ha + hb + hu > bal:
                        continue
                    cap = bal - (ha + hb + hu)
                    for a_hi in range(0, 5):
                        for b_hi in range(0, 4):
                            for a_lo in range(0, a_hi + 1):
                                for b_lo in range(0, b_hi + 1):
                                    total += 1
                                    cbounds = {"a": (a_lo, a_hi), "b": (b_lo, b_hi)}
                                    expected = _independent_attributed_feasible(
                                        bal=bal,
                                        cust_balances=cbals,
                                        attr_holds={"a": ha, "b": hb},
                                        unattr_holds=hu,
                                        wallet_cap=cap,
                                        cust_bounds=cbounds,
                                        coverage="complete",
                                    )
                                    try:
                                        validate_quantity_feasibility(
                                            rec_id="BF",
                                            bal=bal,
                                            aff=ha + hb + hu,
                                            unalloc=hu,
                                            bounds=(cap, cap),
                                            eff_det="UNALLOCATED" if hu > 0 else cap,
                                            cust_bounds=cbounds,
                                            cust_bounds_coverage="complete",
                                            record_customer_balances=cbals,
                                            position_customer_balances=cbals,
                                            attributed_holds_by_customer={"a": ha, "b": hb},
                                            unattributed_holds_total=hu,
                                        )
                                        actual = True
                                    except ValidationError:
                                        actual = False
                                    if actual and not expected:
                                        false_accepts += 1
                                    elif expected and not actual:
                                        false_rejects += 1
        self.assertGreater(total, 1000)
        self.assertEqual(false_accepts, 0)
        self.assertEqual(false_rejects, 0)


if __name__ == "__main__":
    unittest.main()
