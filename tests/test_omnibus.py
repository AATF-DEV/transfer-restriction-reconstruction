"""Tests for P0-4 and P0-5 shared-wallet (omnibus) timing, late evidence, bounds, and wallet blocks."""

from __future__ import annotations

import json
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
    ValidationError,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestOmnibusSharedWallet(unittest.TestCase):
    def test_sec07a_and_sec07b_baseline_variants(self) -> None:
        out = evaluate_omnibus(
            FIXTURES / "extensions" / "ext_omnibus_inputs.json",
            expected_path=FIXTURES / "extensions" / "ext_omnibus_expected.json",
        )
        self.assertTrue(out["all_match_expected"])
        by_id = {c["case_id"]: c for c in out["cases"]}

        c7a = by_id["SEC-07A"]
        self.assertEqual(c7a["at_V"]["wallet_capacity_C"], 380)
        self.assertEqual(c7a["at_V"]["wallet_restricted_total"], 120)
        self.assertEqual(c7a["at_V"]["unallocated_restricted_qty"], 120)
        self.assertEqual(c7a["at_V"]["customer_bounds"], {"CUST_A": [80, 200], "CUST_B": [60, 180], "CUST_C": [0, 120]})
        self.assertFalse(c7a["at_V"]["upper_bounds_additive"])
        self.assertIn("UNRESOLVED_ALLOCATION", c7a["at_V"]["reason_codes"])

        self.assertEqual(c7a["at_W"]["status"], "RESOLVED")
        self.assertEqual(c7a["at_W"]["unallocated_restricted_qty"], 0)
        self.assertEqual(c7a["at_W"]["customer_bounds"], {"CUST_A": [200, 200], "CUST_B": [180, 180], "CUST_C": [0, 0]})

        c7b = by_id["SEC-07B"]
        self.assertEqual(c7b["at_V"]["wallet_capacity_C"], 0)
        self.assertEqual(c7b["at_V"]["wallet_restricted_total"], 500)
        self.assertEqual(c7b["at_V"]["unallocated_restricted_qty"], 500)
        self.assertEqual(c7b["at_V"]["customer_bounds"], {"CUST_A": [0, 0], "CUST_B": [0, 0], "CUST_C": [0, 0]})
        self.assertTrue(c7b["at_V"]["mapping_escalation_required"])

    def test_p0_4_post_close_hold_leaves_capacity_500(self) -> None:
        raw = json.loads((FIXTURES / "extensions" / "ext_omnibus_inputs.json").read_text(encoding="utf-8"))
        item = raw["cases"][0]
        item["restriction"].update(effective_tick=10, observed_tick=11)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "post.json"
            p.write_text(json.dumps({"cases": [item]}), encoding="utf-8")
            out = evaluate_omnibus(p)
            self.assertEqual(out["verification_status"], "NOT_CHECKED")
            self.assertIsNone(out["all_match_expected"])
            at_v = out["cases"][0]["at_V"]
            self.assertEqual(at_v["wallet_capacity_C"], 500)
            self.assertEqual(at_v["wallet_restricted_total"], 0)
            self.assertEqual(at_v["status"], "RESOLVED")

    def test_p0_5_late_observed_hold_unknown_at_v_and_380_at_w(self) -> None:
        pos = PositionSpec(
            "POS-OMN-LATE",
            "SYNTH",
            "OMNIBUS-W",
            500,
            customer_balances={"CUST_A": 200, "CUST_B": 180, "CUST_C": 120},
        )
        ev = EventRecord(1, "OH1", "hold_on", -15, 125, amount=120, attributed_customer="CUST_C", attribution_observed_tick=130)
        bundle = EvidenceBundle(
            events=(ev,),
            coverage=(
                CoverageAssertion(0, 100, False),
                CoverageAssertion(0, 150, True),
            ),
        )
        rv = reconstruct_position(pos, 0, 100, bundle)
        self.assertIsNone(rv.closing_transfer_capacity)
        self.assertEqual(rv.status, "UNKNOWN")
        self.assertIn("MISSING_HISTORY", rv.reason_codes)
        self.assertNotIn("OH1", json.dumps(rv.to_json_dict()))

        rw = reconstruct_position(pos, 0, 150, bundle)
        self.assertEqual(rw.closing_transfer_capacity, 380)
        self.assertIsNotNone(rw.omnibus)
        self.assertEqual(rw.omnibus.unallocated_restricted_qty, 0)
        self.assertEqual(rw.omnibus.customer_bounds["CUST_C"], [0, 0])

    def test_omnibus_invalid_balance_sum_and_over_attribution_fail(self) -> None:
        with self.assertRaises(ValidationError):
            PositionSpec("BAD", "SYNTH", "W", 500, customer_balances={"A": 100, "B": 100})

        with tempfile.TemporaryDirectory() as tmp:
            raw = json.loads((FIXTURES / "extensions" / "ext_omnibus_inputs.json").read_text(encoding="utf-8"))
            raw["cases"][0]["restriction"]["amount"] = 150  # > CUST_C balance 120
            p = Path(tmp) / "bad.json"
            p.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(ValidationError):
                evaluate_omnibus(p)


if __name__ == "__main__":
    unittest.main()
