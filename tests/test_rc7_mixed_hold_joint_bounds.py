"""RC7 permanent regression tests for H3 (joint attributed + unallocated hold capacity bound)."""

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
    append_exception_record,
    build_exception_record,
    reconstruct_position,
    record_scope_key,
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.errors import ChainIntegrityError, ValidationError  # noqa: E402
from transfer_restriction_reconstruction.quantities import validate_quantity_feasibility  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402


def _mixed_payload() -> dict:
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
            },
            {
                "event_id": 2,
                "restriction_id": "other",
                "event_type": "hold_on",
                "effective_tick": -11,
                "observed_tick": -9,
                "amount": 10,
                "attributed_customer": None,
                "attribution_observed_tick": None,
            },
        ],
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }


def _independent_joint_feasible(
    *,
    bal: int,
    cust_balances: dict[str, int],
    attr_holds: dict[str, int],
    unattr_holds: int,
    unalloc: int | None,
    bounds: tuple[int, int] | None,
    cust_bounds: dict[str, tuple[int, int]],
) -> bool:
    h_attr = sum(attr_holds.values())
    if h_attr + unattr_holds > bal:
        return False
    if unalloc is not None and unattr_holds > unalloc:
        return False
    if unalloc is not None and h_attr + unalloc > bal:
        return False
    lo_b, hi_b = bounds if bounds is not None else (0, bal)
    if lo_b < 0 or lo_b > hi_b or hi_b > bal:
        return False
    for cid, (clo, chi) in cust_bounds.items():
        if clo < 0 or clo > chi or chi > hi_b or chi > cust_balances[cid] - attr_holds.get(cid, 0):
            return False
    cap_hi = bal - h_attr - (max(unattr_holds, unalloc) if unalloc is not None else unattr_holds)
    for c in range(lo_b, min(hi_b, cap_hi) + 1):
        a_lo, a_hi = cust_bounds["a"]
        b_lo, b_hi = cust_bounds["b"]
        for xa in range(a_lo, min(a_hi, c) + 1):
            xb = c - xa
            if b_lo <= xb <= b_hi:
                return True
    return False


class TestRC7MixedHoldJointBounds(unittest.TestCase):
    def test_h3_exact_mixed_null_rejected_across_all_6_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            inp = base / "mixed.json"
            inp.write_text(json.dumps(_mixed_payload()), encoding="utf-8")
            pos, ev, _ = load_position_input_json(inp)
            schema = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
            root = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-H3-100")

            tampered = copy.deepcopy(root)
            tampered["quantity_and_scope"].update(
                affected_quantity=None,
                unallocated_portion=20,
                quantity_under_review=20,
                capacity_bounds=[70, 70],
            )
            cb_map = {record_scope_key(tampered): pos.customer_balances}

            with self.assertRaises(ValidationError):
                validate_record_semantics(tampered, position_customer_balances=pos.customer_balances)
            with self.assertRaises(ValidationError):
                validate_record_semantics(tampered)
            with self.assertRaises(ValidationError):
                validate_record_set([tampered], schema, position_customer_balances_by_scope=cb_map)
            with self.assertRaises(ValidationError):
                reconstruct_position(pos, 0, 150, ev, prior_record=tampered)

            hist = base / "hist.jsonl"
            orig_bytes = (json.dumps(tampered) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)
            rec150 = build_exception_record(reconstruct_position(pos, 0, 150, ev), record_id="EX-H3-150")
            with self.assertRaises((ValidationError, ChainIntegrityError)):
                append_exception_record(hist, rec150, schema, position_customer_balances_by_scope=cb_map)
            self.assertEqual(hist.read_bytes(), orig_bytes)

            prior_p = base / "prior.json"
            prior_p.write_text(json.dumps(tampered), encoding="utf-8")
            p1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 2, p1.stderr)
            self.assertIn("infeasible", p1.stderr.lower())

            p2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist), "--record-id", "EX-H3-150"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 2, p2.stderr)
            self.assertEqual(hist.read_bytes(), orig_bytes)

    def test_h3_no_double_counting_and_legitimate_mixed_null_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "mixed.json"
            inp.write_text(json.dumps(_mixed_payload()), encoding="utf-8")
            pos, ev, _ = load_position_input_json(inp)
            root = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-H3-OK")

            # B=100, H_attr=20, H_unattr=10, U=10 -> max C = 100 - 20 - 10 = 70 (NOT 60!).
            ok_exact = copy.deepcopy(root)
            ok_exact["quantity_and_scope"].update(affected_quantity=None, unallocated_portion=10, quantity_under_review=10, capacity_bounds=[70, 70])
            validate_record_semantics(ok_exact, position_customer_balances=pos.customer_balances)

            # B=100, H_attr=20, H_unattr=10, U=20, A=null -> max C = 60. [60, 60] and [60, 70] accepted.
            ok_60 = copy.deepcopy(root)
            ok_60["quantity_and_scope"].update(
                affected_quantity=None,
                unallocated_portion=20,
                quantity_under_review=20,
                capacity_bounds=[60, 60],
                customer_bounds={"alice": [20, 40], "bob": [20, 40]},
            )
            validate_record_semantics(ok_60, position_customer_balances=pos.customer_balances)

            ok_wide = copy.deepcopy(ok_60)
            ok_wide["quantity_and_scope"]["capacity_bounds"] = [60, 70]
            validate_record_semantics(ok_wide, position_customer_balances=pos.customer_balances)

            # Loose bounds [50, 70] with customer lower bounds summing to 65 > 60 MUST fail!
            bad_sum_l = copy.deepcopy(ok_60)
            bad_sum_l["quantity_and_scope"].update(
                capacity_bounds=[50, 70],
                customer_bounds={"alice": [35, 40], "bob": [30, 40]},
            )
            with self.assertRaises(ValidationError):
                validate_record_semantics(bad_sum_l, position_customer_balances=pos.customer_balances)

    def test_h3_independent_brute_force_enumerator_zero_errors(self) -> None:
        bal = 6
        cbals = {"a": 3, "b": 3}
        checked = 0
        false_accepts = 0
        false_rejects = 0
        for ha in (0, 1, 2):
            for hu in (0, 1):
                for u in (None, hu, hu + 1):
                    if u is not None and u > bal:
                        continue
                    for lo in range(bal + 1):
                        for hi in range(lo, bal + 1):
                            for a_lo in (0, 1, 2):
                                for b_lo in (0, 1, 2):
                                    cbounds = {"a": (a_lo, min(3, hi)), "b": (b_lo, min(3, hi))}
                                    if cbounds["a"][0] > cbounds["a"][1] or cbounds["b"][0] > cbounds["b"][1]:
                                        continue
                                    checked += 1
                                    expected = _independent_joint_feasible(
                                        bal=bal,
                                        cust_balances=cbals,
                                        attr_holds={"a": ha},
                                        unattr_holds=hu,
                                        unalloc=u,
                                        bounds=(lo, hi),
                                        cust_bounds=cbounds,
                                    )
                                    try:
                                        validate_quantity_feasibility(
                                            rec_id="BF-H3",
                                            bal=bal,
                                            aff=None,
                                            unalloc=u,
                                            bounds=(lo, hi),
                                            eff_det="UNALLOCATED" if (u is not None and u > 0) else "UNKNOWN",
                                            cust_bounds=cbounds,
                                            cust_bounds_coverage="complete",
                                            record_customer_balances=cbals,
                                            position_customer_balances=cbals,
                                            attributed_holds_by_customer={"a": ha},
                                            unattributed_holds_total=hu,
                                        )
                                        actual = True
                                    except ValidationError:
                                        actual = False
                                    if actual and not expected:
                                        false_accepts += 1
                                    elif expected and not actual:
                                        false_rejects += 1
        self.assertGreater(checked, 1000)
        self.assertEqual(false_accepts, 0)
        self.assertEqual(false_rejects, 0)


if __name__ == "__main__":
    unittest.main()
