"""RC5 permanent regression & invariant tests for F1 (joint shared-wallet quantity feasibility)."""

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


def _record_schema() -> dict:
    return load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _omnibus_input(tmp: Path, *, balances: dict[str, int] | None = None, events: list[dict] | None = None) -> Path:
    payload = {
        "schema_version": "1.0",
        "position_id": "DEMO-100",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "customer_balances": {"alice": 60, "bob": 40} if balances is None else balances,
        "events": (
            [
                {
                    "event_id": 1,
                    "restriction_id": "R-DEMO",
                    "event_type": "hold_on",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": 20,
                }
            ]
            if events is None
            else events
        ),
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }
    p = tmp / "omni.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _brute_force_feasible(
    *,
    bal: int,
    bounds: tuple[int, int] | None,
    aff: int | None,
    unalloc: int | None,
    cust_bounds: dict[str, tuple[int, int]] | None,
    cust_balances: dict[str, int] | None,
    coverage: str | None,
) -> bool:
    """Independent reference enumerator — never calls production feasibility logic."""
    if bounds is not None and (bounds[0] < 0 or bounds[0] > bounds[1] or bounds[1] > bal):
        return False
    if aff is not None and not (0 <= aff <= bal):
        return False
    if unalloc is not None and not (0 <= unalloc <= bal):
        return False
    if aff is not None and unalloc is not None and unalloc > aff:
        return False
    if cust_bounds is not None:
        for cid, (lo, hi) in cust_bounds.items():
            if lo < 0 or lo > hi:
                return False
            if bounds is not None and hi > bounds[1]:
                return False
            if cust_balances is not None and cid in cust_balances and hi > cust_balances[cid]:
                return False
    for c in range(0, bal + 1):
        if bounds is not None and not (bounds[0] <= c <= bounds[1]):
            continue
        if aff is not None and c != bal - aff:
            continue
        if unalloc is not None and c > bal - unalloc:
            continue
        if cust_bounds is None:
            return True
        if coverage == "complete":
            items = list(cust_bounds.values())

            def _exists(idx: int, rem: int) -> bool:
                if idx == len(items):
                    return rem == 0
                lo, hi = items[idx]
                for x in range(lo, min(hi, rem) + 1):
                    if _exists(idx + 1, rem - x):
                        return True
                return False

            if _exists(0, c):
                return True
        else:
            if cust_balances is not None:
                rem_bal = bal - sum(cust_balances[k] for k in cust_bounds if k in cust_balances)
            else:
                rem_bal = bal
            if rem_bal < 0:
                return False
            items = list(cust_bounds.values())
            if sum(lo for lo, _ in items) <= c <= sum(hi for _, hi in items) + rem_bal:
                return True
    return False


class TestRC5QuantityFeasibility(unittest.TestCase):
    def _build_valid_omni_record(self, tmp: Path) -> tuple[Path, dict]:
        pos_path = _omnibus_input(tmp)
        pos, ev, _ = load_position_input_json(pos_path)
        res = reconstruct_position(pos, 0, 100, ev)
        rec = build_exception_record(res, record_id="EX-F1-100")
        self.assertEqual(rec["quantity_and_scope"]["capacity_bounds"], [80, 80])
        self.assertEqual(rec["quantity_and_scope"]["customer_bounds_coverage"], "complete")
        self.assertEqual(rec["quantity_and_scope"]["customer_balances"], {"alice": 60, "bob": 40})
        return pos_path, rec

    def _assert_rejected_all_entrypoints(self, pos_path: Path, tampered: dict, expected_substr: str) -> None:
        pos, ev, _ = load_position_input_json(pos_path)
        schema = _record_schema()
        scope = record_scope_key(tampered)
        cb_map = {scope: pos.customer_balances} if pos.customer_balances is not None else None

        with self.assertRaises(ValidationError) as ctx1:
            validate_record_semantics(tampered, position_customer_balances=pos.customer_balances)
        self.assertIn(expected_substr, str(ctx1.exception).lower())

        # Record-intrinsic checks (no external position_customer_balances) must also reject
        with self.assertRaises(ValidationError) as ctx2:
            validate_record_set([tampered], schema, position_customer_balances_by_scope=None)
        self.assertIn(expected_substr, str(ctx2.exception).lower())

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hist = td_p / "history.jsonl"
            orig_bytes = (json.dumps(tampered) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)

            prior_p = td_p / "prior.json"
            prior_p.write_text(json.dumps(tampered), encoding="utf-8")

            res_150 = reconstruct_position(pos, 0, 150, ev, prior_record=None)
            rec_150 = build_exception_record(res_150, record_id="EX-F1-150")
            with self.assertRaises((ValidationError, ChainIntegrityError)):
                append_exception_record(hist, rec_150, schema, position_customer_balances_by_scope=cb_map)
            self.assertEqual(hist.read_bytes(), orig_bytes)

            with self.assertRaises((ValidationError, ChainIntegrityError)):
                reconstruct_position(pos, 0, 150, ev, prior_record=tampered)

            proc1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc1.returncode, 2, msg=proc1.stderr)
            self.assertIn(expected_substr, proc1.stderr.lower())

            proc2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist), "--record-id", "EX-F1-150"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc2.returncode, 2, msg=proc2.stderr)
            self.assertIn(expected_substr, proc2.stderr.lower())
            self.assertEqual(hist.read_bytes(), orig_bytes)

    def test_f1_exact_repro_a_b_c_rejected_across_all_6_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pos_path, base = self._build_valid_omni_record(Path(td))

            f1a = copy.deepcopy(base)
            f1a["quantity_and_scope"]["capacity_bounds"] = [81, 82]
            self._assert_rejected_all_entrypoints(pos_path, f1a, "infeasible")

            f1b = copy.deepcopy(base)
            f1b["quantity_and_scope"]["affected_quantity"] = None
            f1b["quantity_and_scope"]["unallocated_portion"] = 99
            f1b["quantity_and_scope"]["quantity_under_review"] = 99
            self._assert_rejected_all_entrypoints(pos_path, f1b, "infeasible")

            f1c = copy.deepcopy(base)
            f1c["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 0], "bob": [0, 0]}
            self._assert_rejected_all_entrypoints(pos_path, f1c, "infeasible")

    def test_f1_interval_table_and_null_affected_legitimate_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pos_path, base = self._build_valid_omni_record(Path(td))
            pos, _ev, _ = load_position_input_json(pos_path)

            for bounds, expected_ok in (
                ([80, 80], True),
                ([79, 80], True),
                ([80, 81], True),
                ([0, 100], True),
                ([81, 81], False),
                ([81, 82], False),
                ([0, 79], False),
            ):
                rec = copy.deepcopy(base)
                rec["quantity_and_scope"]["capacity_bounds"] = bounds
                if expected_ok:
                    validate_record_semantics(rec, position_customer_balances=pos.customer_balances)
                else:
                    with self.assertRaises(ValidationError):
                        validate_record_semantics(rec, position_customer_balances=pos.customer_balances)

            ok_null = copy.deepcopy(base)
            ok_null["quantity_and_scope"]["affected_quantity"] = None
            ok_null["quantity_and_scope"]["unallocated_portion"] = 20
            ok_null["quantity_and_scope"]["quantity_under_review"] = 20
            ok_null["quantity_and_scope"]["capacity_bounds"] = [80, 80]
            validate_record_semantics(ok_null, position_customer_balances=pos.customer_balances)

            amended_bad = copy.deepcopy(base)
            amended_bad["disposition_and_corrections"]["status"] = "AMENDED"
            amended_bad["disposition_and_corrections"]["prior_record_id"] = "EX-PREV"
            amended_bad["disposition_and_corrections"]["amended_determination"] = "UNALLOCATED"
            amended_bad["disposition_and_corrections"]["amendment_reason"] = "test"
            amended_bad["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 0], "bob": [0, 0]}
            with self.assertRaises(ValidationError):
                validate_record_semantics(amended_bad, position_customer_balances=pos.customer_balances)

    def test_f1_partial_customer_coverage_and_forged_flag_cross_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pos_path, base = self._build_valid_omni_record(Path(td))
            pos, _ev, _ = load_position_input_json(pos_path)

            forged_partial = copy.deepcopy(base)
            forged_partial["quantity_and_scope"]["customer_bounds_coverage"] = "partial"
            forged_partial["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 0], "bob": [0, 0]}
            with self.assertRaises(ValidationError):
                validate_record_semantics(forged_partial, position_customer_balances=pos.customer_balances)

            forged_complete = copy.deepcopy(base)
            forged_complete["quantity_and_scope"]["customer_bounds"] = {"alice": [40, 60]}
            forged_complete["quantity_and_scope"]["customer_balances"] = {"alice": 60}
            forged_complete["quantity_and_scope"]["customer_bounds_coverage"] = "complete"
            with self.assertRaises(ValidationError):
                validate_record_semantics(forged_complete, position_customer_balances=pos.customer_balances)

            legit_partial = copy.deepcopy(base)
            legit_partial["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 40]}
            legit_partial["quantity_and_scope"]["customer_balances"] = {"alice": 60, "bob": 40}
            legit_partial["quantity_and_scope"]["customer_bounds_coverage"] = "partial"
            validate_record_semantics(legit_partial, position_customer_balances=pos.customer_balances)

            legit_partial_no_pos = copy.deepcopy(base)
            legit_partial_no_pos["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 40]}
            legit_partial_no_pos["quantity_and_scope"]["customer_balances"] = {"alice": 60}
            legit_partial_no_pos["quantity_and_scope"]["customer_bounds_coverage"] = "partial"
            validate_record_semantics(legit_partial_no_pos, position_customer_balances=None)

            bad_cbal = copy.deepcopy(base)
            bad_cbal["quantity_and_scope"]["customer_balances"] = {"alice": 50, "bob": 50}
            with self.assertRaises(ValidationError):
                validate_record_semantics(bad_cbal, position_customer_balances=pos.customer_balances)

            legacy_no_cov = copy.deepcopy(base)
            legacy_no_cov["quantity_and_scope"].pop("customer_bounds_coverage", None)
            legacy_no_cov["quantity_and_scope"].pop("customer_balances", None)
            legacy_no_cov["quantity_and_scope"]["customer_bounds"] = {"alice": [0, 0], "bob": [0, 0]}
            with self.assertRaises(ValidationError):
                validate_record_semantics(legacy_no_cov, position_customer_balances=pos.customer_balances)

    def test_f1_independent_small_scale_brute_force_enumerator(self) -> None:
        bal = 4
        cust_balances = {"a": 2, "b": 2}
        checked = 0
        false_accepts = 0
        false_rejects = 0
        bounds_opts = [(lo, hi) for lo in range(bal + 1) for hi in range(lo, bal + 1)]
        for bounds in bounds_opts:
            for aff in (None, 0, 1, 2, 3, 4):
                for unalloc in (None, 0, 1, 2):
                    if aff is not None and unalloc is not None and unalloc > aff:
                        continue
                    for a_hi in (0, 1, 2):
                        for b_hi in (0, 1, 2):
                            cb = {"a": (0, a_hi), "b": (0, b_hi)}
                            for cov in ("complete", "partial"):
                                if bounds[1] < a_hi or bounds[1] < b_hi:
                                    continue
                                checked += 1
                                expected = _brute_force_feasible(
                                    bal=bal,
                                    bounds=bounds,
                                    aff=aff,
                                    unalloc=unalloc,
                                    cust_bounds=cb if cov == "complete" else {"a": (0, a_hi)},
                                    cust_balances=cust_balances if cov == "complete" else {"a": 2},
                                    coverage=cov,
                                )
                                try:
                                    validate_quantity_feasibility(
                                        rec_id="BF",
                                        bal=bal,
                                        aff=aff,
                                        unalloc=unalloc,
                                        bounds=bounds,
                                        eff_det="UNALLOCATED",
                                        cust_bounds=cb if cov == "complete" else {"a": (0, a_hi)},
                                        cust_bounds_coverage=cov,
                                        record_customer_balances=cust_balances if cov == "complete" else {"a": 2},
                                        position_customer_balances=cust_balances if cov == "complete" else None,
                                    )
                                    actual = True
                                except ValidationError:
                                    actual = False
                                if actual and not expected:
                                    false_accepts += 1
                                elif not actual and expected:
                                    false_rejects += 1
        self.assertGreater(checked, 1000)
        self.assertEqual(false_accepts, 0)
        self.assertEqual(false_rejects, 0)


if __name__ == "__main__":
    unittest.main()
