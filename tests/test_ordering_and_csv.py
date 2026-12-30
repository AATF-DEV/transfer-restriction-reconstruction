"""Tests for P1-2 CSV & JSON ordering keys, shuffling, missing/duplicate keys, and same-tick ambiguity."""

from __future__ import annotations

import csv
import json
import random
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
    ValidationError,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import (  # noqa: E402
    load_coverage_csv,
    load_events_csv,
    load_position_input_json,
)


class TestOrderingAndCSV(unittest.TestCase):
    def test_real_csv_order_keys_and_shuffle_invariance(self) -> None:
        header = [
            "case_id", "event_id", "effective_tick", "observed_tick", "event_type",
            "restriction_id", "amount", "block_number", "transaction_index", "log_index",
        ]
        # Same tick=0: event_id=99 creates W1 first (block 10, tx 1, log 0); event_id=1 releases W1 second (tx 2, log 0)
        rows = [
            ["T1", "1", "0", "2", "release", "W1", "", "10", "2", "0"],
            ["T1", "99", "0", "2", "block_out", "W1", "", "10", "1", "0"],
        ]
        rng = random.Random(12345)
        with tempfile.TemporaryDirectory() as tmp:
            cov_p = Path(tmp) / "cov.csv"
            cov_p.write_text("case_id,complete_through_C_at_V,complete_through_C_at_W\nT1,yes,yes\n", encoding="utf-8")
            cov = load_coverage_csv(cov_p)

            for i in range(10):
                ev_p = Path(tmp) / f"ev_{i}.csv"
                shuffled = list(rows)
                rng.shuffle(shuffled)
                with ev_p.open("w", encoding="utf-8", newline="") as fh:
                    w = csv.writer(fh)
                    w.writerow(header)
                    w.writerows(shuffled)
                grouped = load_events_csv(ev_p, cov)
                from transfer_restriction_reconstruction.types import PositionSpec
                res = reconstruct_position(
                    PositionSpec("POS-T1", "SYNTH", "W", 100),
                    0, 10,
                    EvidenceBundle(events=tuple(grouped["T1"]), coverage=(CoverageAssertion(0, 10, True),)),
                    ordering_mode="strict",
                )
                self.assertEqual(res.closing_transfer_capacity, 100)
                self.assertEqual(res.status, "RESOLVED")
                self.assertTrue(res.same_tick_ties[0]["resolved_by_order_key"])

    def test_csv_missing_component_duplicate_key_and_negative_key_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cov_p = Path(tmp) / "cov.csv"
            cov_p.write_text("case_id,complete_through_C_at_V,complete_through_C_at_W\nT1,yes,yes\n", encoding="utf-8")
            cov = load_coverage_csv(cov_p)

            # Missing log_index value in row
            p_miss = Path(tmp) / "miss.csv"
            p_miss.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount,block_number,transaction_index,log_index\n"
                "T1,1,0,1,block_out,W1,,10,0,\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_events_csv(p_miss, cov)

            # Missing column entirely
            p_col = Path(tmp) / "col.csv"
            p_col.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount,block_number,transaction_index\n"
                "T1,1,0,1,block_out,W1,,10,0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_events_csv(p_col, cov)

            # Duplicate (block_number, transaction_index, log_index)
            p_dup = Path(tmp) / "dup.csv"
            p_dup.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount,block_number,transaction_index,log_index\n"
                "T1,1,0,1,block_out,W1,,10,0,0\n"
                "T1,2,0,1,release,W1,,10,0,0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_events_csv(p_dup, cov)

            # Negative ordering key component
            p_neg = Path(tmp) / "neg.csv"
            p_neg.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount,block_number,transaction_index,log_index\n"
                "T1,1,0,1,block_out,W1,,-1,0,0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_events_csv(p_neg, cov)

    def test_json_same_tick_without_order_key_flagged_ambiguous_in_strict_mode(self) -> None:
        payload = {
            "schema_version": "1.0",
            "position_id": "AMB-1",
            "asset_id": "SYNTH",
            "custody_ref": "W",
            "initial_balance": 100,
            "events": [
                {"event_id": 1, "restriction_id": "W1", "event_type": "block_out", "effective_tick": 0, "observed_tick": 5, "amount": None},
                {"event_id": 2, "restriction_id": "W1", "event_type": "release", "effective_tick": 0, "observed_tick": 5, "amount": None},
            ],
            "coverage": [{"through_tick": 0, "observed_tick": 10, "complete": True}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "amb.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            pos, bundle, _ = load_position_input_json(p)
            res = reconstruct_position(pos, 0, 10, bundle, ordering_mode="strict")
            self.assertIsNone(res.closing_transfer_capacity)
            self.assertEqual(res.status, "UNKNOWN")
            self.assertIn("AMBIGUOUS_EVENT_ORDER", res.reason_codes)
            self.assertTrue(res.escalation_required)

            # Duplicate order_key in JSON rejected
            payload["events"][0].update(block_number=5, transaction_index=0, log_index=1)
            payload["events"][1].update(block_number=5, transaction_index=0, log_index=1)
            p.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_position_input_json(p)


if __name__ == "__main__":
    unittest.main()
