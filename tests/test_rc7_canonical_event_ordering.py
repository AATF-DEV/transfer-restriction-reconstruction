"""RC7 permanent regression tests for H1 (canonical event ordering and replay unification)."""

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
    build_exception_record,
    derive_active_restrictions_from_event_refs,
    reconstruct_position,
    validate_record_semantics,
)
from transfer_restriction_reconstruction.errors import ValidationError  # noqa: E402


def _same_tick_payload(hold_eid: int, release_eid: int, *, hold_log: int = 0, release_log: int = 1) -> dict:
    return {
        "schema_version": "1.0",
        "position_id": "DEMO-100",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "customer_balances": {"alice": 60, "bob": 40},
        "events": [
            {
                "event_id": hold_eid,
                "restriction_id": "R-DEMO",
                "event_type": "hold_on",
                "effective_tick": -15,
                "observed_tick": -10,
                "amount": 20,
                "attributed_customer": "alice",
                "attribution_observed_tick": 50,
                "block_number": 10,
                "transaction_index": 0,
                "log_index": hold_log,
            },
            {
                "event_id": release_eid,
                "restriction_id": "R-DEMO",
                "event_type": "release",
                "effective_tick": -15,
                "observed_tick": -10,
                "amount": None,
                "block_number": 10,
                "transaction_index": 0,
                "log_index": release_log,
            },
        ],
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }


class TestRC7CanonicalEventOrdering(unittest.TestCase):
    def test_h1_aligned_and_reversed_event_ids_query_write_retry_export_continue(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for label, hold_id, rel_id in (("aligned", 1, 2), ("reversed", 2, 1)):
                inp = base / f"{label}.json"
                inp.write_text(json.dumps(_same_tick_payload(hold_id, rel_id)), encoding="utf-8")
                hist = base / f"{label}.jsonl"
                save_dir = base / f"save_{label}"

                # Query only
                p_q = subprocess.run(
                    [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "100", "--format", "json"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_q.returncode, 0, p_q.stderr)
                self.assertEqual(json.loads(p_q.stdout)["closing_transfer_capacity"], 100)

                # Query + persist
                p_w = subprocess.run(
                    [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hist), "--save-dir", str(save_dir)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_w.returncode, 0, f"{label}: {p_w.stderr}")
                self.assertEqual(json.loads(p_w.stdout)["closing_transfer_capacity"], 100)
                orig_bytes = hist.read_bytes()

                rec = json.loads((save_dir / "exception_record.json").read_text(encoding="utf-8"))
                refs = rec["evidence_provenance"]["event_references"]
                self.assertEqual([r["event_id"] for r in refs], [hold_id, rel_id])
                self.assertEqual([r["log_index"] for r in refs], [0, 1])
                self.assertEqual([r["block_number"] for r in refs], [10, 10])
                self.assertEqual([r["transaction_index"] for r in refs], [0, 0])
                validate_record_semantics(rec, position_customer_balances={"alice": 60, "bob": 40})

                # Idempotent retry leaves bytes identical
                p_r = subprocess.run(
                    [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hist)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_r.returncode, 0, p_r.stderr)
                self.assertEqual(hist.read_bytes(), orig_bytes)

                # Continuation at tick 150
                p_c = subprocess.run(
                    [sys.executable, str(ROOT / "explain.py"), "--input", str(inp), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_c.returncode, 0, p_c.stderr)
                self.assertEqual(json.loads(p_c.stdout)["closing_transfer_capacity"], 100)
                self.assertEqual(json.loads(p_c.stdout)["amendment"]["amendment_reason"], "none")

    def test_h1_true_reversed_illegal_order_and_bad_order_keys_rejected(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        valid_bundle = EvidenceBundle(
            events=(
                EventRecord(2, "R-DEMO", "hold_on", -15, -10, amount=20, order_key=(10, 0, 0), attributed_customer="alice", attribution_observed_tick=50),
                EventRecord(1, "R-DEMO", "release", -15, -10, order_key=(10, 0, 1)),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        base_rec = build_exception_record(reconstruct_position(pos, 0, 100, valid_bundle), record_id="EX-H1-BAD")

        # Swap log_index so authoritative order is release(0) -> hold_on(1): MUST fail!
        swapped = copy.deepcopy(base_rec)
        swapped["evidence_provenance"]["event_references"][0]["log_index"] = 1
        swapped["evidence_provenance"]["event_references"][1]["log_index"] = 0
        with self.assertRaises(ValidationError):
            validate_record_semantics(swapped, position_customer_balances=pos.customer_balances)

        # Partial order key rejected
        partial = copy.deepcopy(base_rec)
        partial["evidence_provenance"]["event_references"][0].pop("log_index")
        with self.assertRaises(ValidationError):
            validate_record_semantics(partial, position_customer_balances=pos.customer_balances)

        # Duplicate order key in same source rejected
        dup_key = copy.deepcopy(base_rec)
        dup_key["evidence_provenance"]["event_references"][1]["log_index"] = 0
        with self.assertRaises(ValidationError):
            validate_record_semantics(dup_key, position_customer_balances=pos.customer_balances)

    def test_h1_legacy_missing_order_keys_and_ambiguous_omnibus_roundtrip(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        valid_bundle = EvidenceBundle(
            events=(
                EventRecord(2, "R-DEMO", "hold_on", -15, -10, amount=20, order_key=(10, 0, 0), attributed_customer="alice", attribution_observed_tick=50),
                EventRecord(1, "R-DEMO", "release", -15, -10, order_key=(10, 0, 1)),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        rec = build_exception_record(reconstruct_position(pos, 0, 100, valid_bundle), record_id="EX-H1-LEG")

        # Strip order keys to simulate pre-RC7 persisted record: feasible same-tick fallback recovers and discloses scope.
        legacy = copy.deepcopy(rec)
        for ref in legacy["evidence_provenance"]["event_references"]:
            for k in ("block_number", "transaction_index", "log_index"):
                ref.pop(k, None)
        validate_record_semantics(legacy, position_customer_balances=pos.customer_balances)
        summary = derive_active_restrictions_from_event_refs(
            legacy["evidence_provenance"]["event_references"], 0, 100, "EX-H1-LEG"
        )
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary.active_holds, {})
        self.assertEqual(summary.order_verification_scope, "legacy_missing_same_tick_order_keys")

        # Truly impossible legacy refs (releasing unknown restriction with no hold_on) still fail!
        bad_legacy = copy.deepcopy(legacy)
        bad_legacy["evidence_provenance"]["event_references"] = [bad_legacy["evidence_provenance"]["event_references"][1]]
        with self.assertRaises(ValidationError):
            derive_active_restrictions_from_event_refs(
                bad_legacy["evidence_provenance"]["event_references"], 0, 100, "EX-H1-BADLEG"
            )

        # Omnibus strict-mode AMBIGUOUS_EVENT_ORDER UNKNOWN record generated by reconstruct_position passes semantics.
        amb_bundle = EvidenceBundle(
            events=(
                EventRecord(1, "R-AMB", "release", -15, -10),
                EventRecord(2, "R-AMB", "hold_on", -15, -10, amount=20, attributed_customer="alice", attribution_observed_tick=50),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        amb_res = reconstruct_position(pos, 0, 100, amb_bundle, ordering_mode="strict")
        self.assertIn("AMBIGUOUS_EVENT_ORDER", amb_res.reason_codes)
        amb_rec = build_exception_record(amb_res, record_id="EX-H1-AMB")
        validate_record_semantics(amb_rec, position_customer_balances=pos.customer_balances)

    def test_h1_production_records_always_roundtrip_same_tick_permutations(self) -> None:
        pos = PositionSpec("DEMO-RT", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        scenarios = [
            # Reversed IDs: hold(10)->release(5) transient, plus persistent hold(25)
            (
                EventRecord(30, "R-T", "hold_on", -15, -10, amount=20, order_key=(5, 0, 0), attributed_customer="alice", attribution_observed_tick=-5),
                EventRecord(10, "R-T", "release", -15, -10, order_key=(5, 0, 1)),
                EventRecord(20, "R-P", "hold_on", -15, -10, amount=25, order_key=(5, 1, 0), attributed_customer="bob", attribution_observed_tick=-5),
            ),
            # block_out -> eligible -> release in same tick with reversed IDs
            (
                EventRecord(3, "B-1", "block_out", -15, -10, order_key=(7, 0, 0)),
                EventRecord(2, "B-1", "eligible", -15, -10, order_key=(7, 0, 1)),
                EventRecord(1, "B-1", "release", -15, -10, order_key=(7, 0, 2)),
            ),
        ]
        for idx, evs in enumerate(scenarios):
            bundle = EvidenceBundle(events=evs, coverage=(CoverageAssertion(0, 50, True),))
            res = reconstruct_position(pos, 0, 100, bundle)
            rec = build_exception_record(res, record_id=f"EX-H1-RT-{idx}")
            validate_record_semantics(rec, position_customer_balances=pos.customer_balances)


if __name__ == "__main__":
    unittest.main()
