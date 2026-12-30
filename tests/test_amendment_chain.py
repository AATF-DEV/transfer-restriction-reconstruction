"""Tests for P0-3a/b amendment chains, immutability, idempotency, and negative chain rejections."""

from __future__ import annotations

import copy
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
    ChainIntegrityError,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    ValidationError,
    append_exception_record,
    build_exception_record,
    reconstruct_position,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

SCHEMA = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


class TestAmendmentChain(unittest.TestCase):
    def _build_three_step_chain(self):
        pos = PositionSpec("POS-CH1", "ASSET-1", "LOC-1", 100)
        e1 = EventRecord(1, "H1", "hold_on", -20, 120, amount=40)
        e2 = EventRecord(2, "W1", "block_out", -10, 180)
        bundle = EvidenceBundle(
            events=(e1, e2),
            coverage=(
                CoverageAssertion(0, 100, False),
                CoverageAssertion(0, 150, True),
                CoverageAssertion(0, 200, True),
            ),
        )
        r1 = reconstruct_position(pos, 0, 100, bundle)
        rec1 = build_exception_record(r1, record_id="EX-CH1-100")

        r2 = reconstruct_position(pos, 0, 150, bundle, prior_record=rec1)
        rec2 = build_exception_record(r2, record_id="EX-CH1-150", prior_record=rec1)

        r3 = reconstruct_position(pos, 0, 200, bundle, prior_record=rec2)
        rec3 = build_exception_record(r3, record_id="EX-CH1-200", prior_record=rec2)
        return rec1, rec2, rec3

    def test_two_consecutive_amendments_immutability_and_idempotency(self) -> None:
        rec1, rec2, rec3 = self._build_three_step_chain()
        validate_record_set([rec1, rec2, rec3], SCHEMA)

        self.assertEqual(rec1["disposition_and_corrections"]["status"], "UNKNOWN")
        self.assertEqual(rec2["disposition_and_corrections"]["status"], "AMENDED")
        self.assertEqual(rec2["disposition_and_corrections"]["prior_record_id"], "EX-CH1-100")
        self.assertEqual(rec2["disposition_and_corrections"]["amended_determination"], 60)
        self.assertEqual(rec3["disposition_and_corrections"]["status"], "AMENDED")
        self.assertEqual(rec3["disposition_and_corrections"]["prior_record_id"], "EX-CH1-150")
        self.assertEqual(rec3["disposition_and_corrections"]["amended_determination"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            hp = Path(tmp) / "history.jsonl"
            self.assertEqual(append_exception_record(hp, rec1, SCHEMA), "created")
            bytes1 = hp.read_bytes()

            self.assertEqual(append_exception_record(hp, rec2, SCHEMA), "appended")
            bytes2 = hp.read_bytes()
            self.assertTrue(bytes2.startswith(bytes1))

            self.assertEqual(append_exception_record(hp, rec3, SCHEMA), "appended")
            bytes3 = hp.read_bytes()
            self.assertTrue(bytes3.startswith(bytes2))

            # Idempotency: re-appending identical records is a no-op
            self.assertEqual(append_exception_record(hp, rec2, SCHEMA), "idempotent_noop")
            self.assertEqual(append_exception_record(hp, rec3, SCHEMA), "idempotent_noop")
            self.assertEqual(hp.read_bytes(), bytes3)

            # Attempting to rewrite an existing tick with different (semantically valid) data fails
            bad_rec2 = copy.deepcopy(rec2)
            bad_rec2["disposition_and_corrections"]["amended_determination"] = 99
            bad_rec2["quantity_and_scope"]["capacity_bounds"] = [99, 99]
            bad_rec2["quantity_and_scope"]["affected_quantity"] = 1
            with self.assertRaises(ChainIntegrityError):
                append_exception_record(hp, bad_rec2, SCHEMA)

    def test_negative_chain_rejections(self) -> None:
        rec1, rec2, rec3 = self._build_three_step_chain()

        # 1. Future observation
        t = copy.deepcopy([rec1, rec2])
        t[1]["observation_time"]["observed_tick"] = 999
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 2. Duplicate record_id
        t = copy.deepcopy([rec1, rec2])
        t[1]["disposition_and_corrections"]["record_id"] = "EX-CH1-100"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 3. Missing prior_record_id
        t = copy.deepcopy([rec2])
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 4. Self-reference
        t = copy.deepcopy([rec1, rec2])
        t[1]["disposition_and_corrections"]["prior_record_id"] = "EX-CH1-150"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 5. Cycle (rec1 -> rec2 -> rec1)
        t = copy.deepcopy([rec1, rec2])
        t[0]["disposition_and_corrections"]["prior_record_id"] = "EX-CH1-150"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 6. Cross-position reference
        other = copy.deepcopy(rec1)
        other["disposition_and_corrections"]["record_id"] = "EX-OTHER-50"
        other["position_and_custody_ref"]["position_id"] = "POS-OTHER"
        t = copy.deepcopy([other, rec2])
        t[1]["disposition_and_corrections"]["prior_record_id"] = "EX-OTHER-50"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 7. Cross-asset reference
        other_asset = copy.deepcopy(rec1)
        other_asset["disposition_and_corrections"]["record_id"] = "EX-ASSET-50"
        other_asset["position_and_custody_ref"]["asset_identifier"] = "ASSET-OTHER"
        t = copy.deepcopy([other_asset, rec2])
        t[1]["disposition_and_corrections"]["prior_record_id"] = "EX-ASSET-50"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 8. Cross-close reference
        other_close = copy.deepcopy(rec1)
        other_close["disposition_and_corrections"]["record_id"] = "EX-CLOSE-50"
        other_close["close_reference"]["close_tick"] = 5
        t = copy.deepcopy([other_close, rec2])
        t[1]["disposition_and_corrections"]["prior_record_id"] = "EX-CLOSE-50"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 9. Reversed review_tick
        t = copy.deepcopy([rec1, rec2])
        t[1]["observation_time"]["review_tick"] = 90
        t[1]["observation_time"]["observed_tick"] = 90
        t[1]["evidence_provenance"]["event_references"] = []
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 10. Implicit fork (rec2 and rec3 both point to rec1)
        t = copy.deepcopy([rec1, rec2, rec3])
        t[2]["disposition_and_corrections"]["prior_record_id"] = "EX-CH1-100"
        with self.assertRaises(ChainIntegrityError):
            validate_record_set(t, SCHEMA)

        # 11. Implicit fork (two roots for same position/asset/close)
        root2 = copy.deepcopy(rec1)
        root2["disposition_and_corrections"]["record_id"] = "EX-CH1-101"
        root2["observation_time"]["review_tick"] = 101
        with self.assertRaises(ChainIntegrityError):
            validate_record_set([rec1, root2], SCHEMA)

        # 12. UNKNOWN without escalation
        bad_u = copy.deepcopy(rec1)
        bad_u["disposition_and_corrections"]["escalation_required"] = False
        with self.assertRaises(ValidationError):
            validate_record_set([bad_u], SCHEMA)


if __name__ == "__main__":
    unittest.main()
