"""RC3 permanent regression tests for D3 (uniform effective-determination & quantity invariants)."""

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
    ChainIntegrityError,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    ValidationError,
    append_exception_record,
    build_exception_record,
    effective_determination,
    reconstruct_position,
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
CUSTOM = ROOT / "examples" / "custom-position.json"
SCHEMA = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


class TestRC3RecordSemantics(unittest.TestCase):
    def _build_custom_chain(self, td: Path) -> list[dict]:
        hp = td / "chain.jsonl"
        for tick, rid in ((30, "EX-D3-30"), (45, "EX-D3-45"), (50, "EX-D3-50")):
            p = _cli([
                "--input", str(CUSTOM), "--close", "10", "--as-of", str(tick),
                "--format", "json", "--history-file", str(hp), "--record-id", rid,
            ], td)
            self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_d3_exact_repro_amended_999_rejected_across_all_entry_points(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            recs = self._build_custom_chain(base)
            r50 = recs[2]
            self.assertEqual(effective_determination(r50), 150)

            bad = copy.deepcopy(r50)
            bad["disposition_and_corrections"]["amended_determination"] = 999
            prior_p = base / "bad_prior.json"
            prior_p.write_text(json.dumps(bad), encoding="utf-8")

            # 1. --prior-record CLI
            hp_out = base / "out_hist.jsonl"
            p_cli = _cli([
                "--input", str(CUSTOM), "--close", "10", "--as-of", "55",
                "--format", "json", "--prior-record", str(prior_p), "--history-file", str(hp_out),
            ], base)
            self.assertEqual(p_cli.returncode, 2)
            self.assertEqual(p_cli.stdout, "")
            self.assertFalse(hp_out.exists())

            # 2. --history-file CLI
            hp_bad = base / "bad_chain.jsonl"
            bad_chain = copy.deepcopy(recs)
            bad_chain[2] = bad
            raw_bad = ("\n".join(json.dumps(r) for r in bad_chain) + "\n").encode("utf-8")
            hp_bad.write_bytes(raw_bad)
            p_hf = _cli([
                "--input", str(CUSTOM), "--close", "10", "--as-of", "55",
                "--format", "json", "--history-file", str(hp_bad),
            ], base)
            self.assertEqual(p_hf.returncode, 2)
            self.assertEqual(hp_bad.read_bytes(), raw_bad)

            # 3. Direct Python API, validate_record_semantics, validate_record_set, append_exception_record
            with self.assertRaises(ValidationError):
                validate_record_semantics(bad)
            with self.assertRaises(ValidationError):
                validate_record_set(bad_chain, SCHEMA)
            with self.assertRaises(ValidationError):
                append_exception_record(base / "fresh.jsonl", bad, SCHEMA)
            pos = PositionSpec("POS-CUSTOM-ALPHA", "SYNTH-ALPHA", "LOC-ALPHA-01", 250, wallet_address="W-ALPHA-01", network="synthetic-evm")
            bundle = EvidenceBundle(coverage=(CoverageAssertion(10, 55, True),))
            with self.assertRaises(ValidationError):
                reconstruct_position(pos, 10, 55, bundle, prior_record=bad)

    def test_d3_all_invalid_determination_and_quantity_combinations_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            recs = self._build_custom_chain(base)
            r30, r45, r50 = recs

            # Capacity > balance (already tested with 999, also test 251)
            m = copy.deepcopy(r50)
            m["disposition_and_corrections"]["amended_determination"] = 251
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # Capacity < 0
            m = copy.deepcopy(r50)
            m["disposition_and_corrections"]["amended_determination"] = -1
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # Exact bounds mismatch (within balance, != [150, 150])
            m = copy.deepcopy(r50)
            m["disposition_and_corrections"]["amended_determination"] = 149
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # Confirmed affected + effective_det != balance
            m = copy.deepcopy(r50)
            m["quantity_and_scope"]["affected_quantity"] = 50
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # UNKNOWN with bounds or escalation_required=False (on AMENDED record!)
            m = copy.deepcopy(r45)
            m["quantity_and_scope"]["capacity_bounds"] = [100, 100]
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)
            m = copy.deepcopy(r45)
            m["disposition_and_corrections"]["escalation_required"] = False
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # AMENDED missing amended_determination or bool determination
            m = copy.deepcopy(r50)
            m["disposition_and_corrections"]["amended_determination"] = None
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)
            m = copy.deepcopy(r50)
            m["disposition_and_corrections"]["amended_determination"] = True
            with self.assertRaises(ValidationError):
                validate_record_semantics(m)

            # Non-AMENDED carrying amended_determination or prior_record_id
            m = copy.deepcopy(r30)
            m["disposition_and_corrections"]["amended_determination"] = 100
            with self.assertRaises(ChainIntegrityError):
                validate_record_semantics(m)
            m = copy.deepcopy(r30)
            m["disposition_and_corrections"]["prior_record_id"] = "EX-NONE"
            with self.assertRaises(ChainIntegrityError):
                validate_record_semantics(m)

            # initial_determination drift along linked chain rejected
            m_chain = copy.deepcopy(recs)
            m_chain[2]["disposition_and_corrections"]["initial_determination"] = 150
            with self.assertRaises(ChainIntegrityError):
                validate_record_set(m_chain, SCHEMA)

    def test_d3_legitimate_omnibus_and_amended_records_pass(self) -> None:
        """UNALLOCATED, WALLET_BLOCKED_UNATTRIBUTED, WALLET_BLOCKED_ATTRIBUTED amendments remain valid."""
        pos = PositionSpec("POS-OMNI-D3", "SYNTH", "OMNI-LOC", 500, wallet_address="OMNI-W", customer_balances={"A": 300, "B": 200})
        # Partial hold: UNALLOCATED -> AMENDED(380)
        b_hold = EvidenceBundle(
            events=(EventRecord(1, "H1", "hold_on", -10, -5, amount=120, attributed_customer="A", attribution_observed_tick=150),),
            coverage=(CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True)),
        )
        r_v = reconstruct_position(pos, 0, 100, b_hold)
        rec_v = build_exception_record(r_v, record_id="EX-OH-V")
        self.assertEqual(effective_determination(rec_v), "UNALLOCATED")
        r_w = reconstruct_position(pos, 0, 150, b_hold, prior_record=rec_v)
        rec_w = build_exception_record(r_w, record_id="EX-OH-W", prior_record=rec_v)
        self.assertEqual(effective_determination(rec_w), 380)
        validate_record_set([rec_v, rec_w], SCHEMA)

        # Wallet block: WALLET_BLOCKED_UNATTRIBUTED -> AMENDED(WALLET_BLOCKED_ATTRIBUTED)
        b_blk = EvidenceBundle(
            events=(EventRecord(1, "B1", "block_out", -10, -5, attributed_customer="A", attribution_observed_tick=150),),
            coverage=(CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True)),
        )
        rb_v = reconstruct_position(pos, 0, 100, b_blk)
        rec_bv = build_exception_record(rb_v, record_id="EX-OB-V")
        self.assertEqual(effective_determination(rec_bv), "WALLET_BLOCKED_UNATTRIBUTED")
        rb_w = reconstruct_position(pos, 0, 150, b_blk, prior_record=rec_bv)
        rec_bw = build_exception_record(rb_w, record_id="EX-OB-W", prior_record=rec_bv)
        self.assertEqual(effective_determination(rec_bw), "WALLET_BLOCKED_ATTRIBUTED")
        validate_record_set([rec_bv, rec_bw], SCHEMA)


if __name__ == "__main__":
    unittest.main()
