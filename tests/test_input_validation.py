"""Tests for P1-3b strict input contract validation (types, bools, floats, conflicts, R < C)."""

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
    SnapshotReading,
    ValidationError,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import load_events_csv, load_position_input_json  # noqa: E402


class TestInputValidation(unittest.TestCase):
    def test_reject_bool_float_and_negative_quantities(self) -> None:
        with self.assertRaises(ValidationError):
            PositionSpec("P", "A", "W", True)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            PositionSpec("P", "A", "W", 100.5)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            PositionSpec("P", "A", "W", -1)
        with self.assertRaises(ValidationError):
            EventRecord(1, "H1", "hold_on", -10, -9, amount=True)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            EventRecord(1, "H1", "hold_on", -10, -9, amount=10.9)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            EventRecord(1, "B1", "block_out", -10, -9, amount=5)
        with self.assertRaises(ValidationError):
            SnapshotReading(10, 5, 100, 100)  # observed < at_tick
        with self.assertRaises(ValidationError):
            SnapshotReading(10, 10, 50, 60)  # capacity > balance

    def test_reject_decimal_in_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dec.csv"
            p.write_text(
                "case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount\n"
                "C1,1,-10,-9,hold_on,H1,12.5\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_events_csv(p)

    def test_reject_as_of_preceding_close_at(self) -> None:
        pos = PositionSpec("P", "A", "W", 100)
        with self.assertRaises(ValidationError):
            reconstruct_position(pos, 10, 9, EvidenceBundle())

    def test_conflicting_coverage_returns_unknown_with_conflicting_evidence(self) -> None:
        pos = PositionSpec("P-CONF", "A", "W", 100)
        bundle = EvidenceBundle(
            events=(),
            coverage=(
                CoverageAssertion(0, 100, True, "source-a"),
                CoverageAssertion(0, 100, False, "source-b"),
            ),
        )
        res = reconstruct_position(pos, 0, 100, bundle)
        self.assertIsNone(res.closing_transfer_capacity)
        self.assertEqual(res.status, "UNKNOWN")
        self.assertEqual(res.coverage_status, "conflicting")
        self.assertIn("CONFLICTING_EVIDENCE", res.reason_codes)

    def test_bad_schema_version_in_json_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "badver.json"
            p.write_text(
                json.dumps({
                    "schema_version": "9.9",
                    "position_id": "P",
                    "asset_id": "A",
                    "custody_ref": "W",
                    "initial_balance": 100,
                    "events": [],
                    "coverage": [],
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                load_position_input_json(p)


if __name__ == "__main__":
    unittest.main()
