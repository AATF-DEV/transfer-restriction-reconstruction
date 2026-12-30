"""RC6 permanent regression tests for G2 (bidirectional historical provenance consistency)."""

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
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.errors import ChainIntegrityError, ValidationError  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402


def _record_schema() -> dict:
    return load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _base_doc(**overrides: object) -> dict:
    doc: dict = {
        "schema_version": "1.0",
        "position_id": "DEMO-100",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "events": [],
        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }
    doc.update(overrides)
    return doc


class TestRC6ProvenanceBidirectionalConsistency(unittest.TestCase):
    def _assert_rejected_cli_and_api(self, pos_path: Path, tampered: dict, expected_substr: str) -> None:
        pos, ev, _ = load_position_input_json(pos_path)
        schema = _record_schema()

        with self.assertRaises((ValidationError, ChainIntegrityError)) as c1:
            validate_record_semantics(tampered)
        self.assertIn(expected_substr, str(c1.exception).lower())

        with self.assertRaises((ValidationError, ChainIntegrityError)) as c2:
            validate_record_set([tampered], schema)
        self.assertIn(expected_substr, str(c2.exception).lower())

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hist = td_p / "hist.jsonl"
            orig_bytes = (json.dumps(tampered) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)
            prior_p = _write_json(td_p / "prior.json", tampered)

            rec150 = build_exception_record(reconstruct_position(pos, 0, 150, ev), record_id="EX-G2-150")
            with self.assertRaises((ValidationError, ChainIntegrityError)):
                append_exception_record(hist, rec150, schema)
            self.assertEqual(hist.read_bytes(), orig_bytes)

            p1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 2, msg=p1.stderr)
            self.assertIn(expected_substr, p1.stderr.lower())

            p2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist), "--record-id", "EX-G2-150"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 2, msg=p2.stderr)
            self.assertIn(expected_substr, p2.stderr.lower())
            self.assertEqual(hist.read_bytes(), orig_bytes)

    def test_g2_exact_repro_contradict_coverage_and_contradict_finality(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            snaps = [
                {"at_tick": 100, "observed_tick": 100, "balance": 100, "transfer_capacity": 0, "source": "s0"},
                {"at_tick": 100, "observed_tick": 100, "balance": 100, "transfer_capacity": 100, "source": "s1"},
            ]
            p_cov = _write_json(td_p / "cov.json", _base_doc(snapshots=snaps))
            pos, ev, _ = load_position_input_json(p_cov)
            rec_cov = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-G2-COV")
            bad_cov = copy.deepcopy(rec_cov)
            bad_cov["evidence_provenance"]["active_conflicts"][0].update(
                conflict_type="HISTORY_COVERAGE_CONFLICT",
                scope="history",
                subject_id="close:0",
                observed_tick=50,
                detail="Coverage conflict",
            )
            self._assert_rejected_cli_and_api(p_cov, bad_cov, "history_coverage_conflict")

            ev_fin = [
                {
                    "event_id": 1,
                    "restriction_id": "R-DEMO",
                    "event_type": "block_out",
                    "effective_tick": -15,
                    "observed_tick": -10,
                    "amount": None,
                    "finality_outcome": "finalized",
                    "finalized_tick": 130,
                }
            ]
            p_fin = _write_json(td_p / "fin.json", _base_doc(events=ev_fin))
            pos_f, ev_f, _ = load_position_input_json(p_fin)
            rec_fin = build_exception_record(reconstruct_position(pos_f, 0, 100, ev_f), record_id="EX-G2-FIN")
            bad_fin = copy.deepcopy(rec_fin)
            bad_fin["evidence_provenance"]["event_references"][0]["finality_status"] = "finalized"
            self._assert_rejected_cli_and_api(p_fin, bad_fin, "missing_confirmation_time")

    def test_g2_bidirectional_matrix_and_unresolved_historical_conflicts_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            p_clean = _write_json(td_p / "clean.json", _base_doc())
            pos, ev, _ = load_position_input_json(p_clean)
            clean = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-G2-OK")
            validate_record_semantics(clean)

            # 1. MISSING_HISTORY <-> coverage_status
            m1 = copy.deepcopy(clean)
            m1["evidence_provenance"]["coverage_complete_through_C"] = "no"
            m1["evidence_provenance"]["coverage_status"] = "incomplete"
            with self.assertRaises(ValidationError):
                validate_record_semantics(m1)

            # 2. CONFLICTING_EVIDENCE <-> active_conflicts (both directions)
            m2 = copy.deepcopy(clean)
            m2["evidence_provenance"]["reason_codes"] = ["CONFLICTING_EVIDENCE"]
            m2["disposition_and_corrections"]["status"] = "UNKNOWN"
            m2["disposition_and_corrections"]["initial_determination"] = "UNKNOWN"
            m2["disposition_and_corrections"]["escalation_required"] = True
            m2["quantity_and_scope"]["capacity_bounds"] = None
            m2["quantity_and_scope"]["affected_quantity"] = None
            with self.assertRaises(ValidationError):
                validate_record_semantics(m2)

            # 3. FINALITY_COVERAGE_CONFLICT <-> finality_coverage_status
            m3 = copy.deepcopy(m2)
            m3["evidence_provenance"]["active_conflicts"] = [
                {"conflict_type": "FINALITY_COVERAGE_CONFLICT", "scope": "finality", "subject_id": "close:0", "observed_tick": 50, "detail": "x"}
            ]
            with self.assertRaises(ValidationError):
                validate_record_semantics(m3)

            # 4. Blocking reason code cannot coexist with numeric RESOLVED capacity
            m4 = copy.deepcopy(clean)
            m4["evidence_provenance"]["reason_codes"] = ["CONFLICTING_EVIDENCE"]
            m4["evidence_provenance"]["active_conflicts"] = [
                {"conflict_type": "SNAPSHOT_CONFLICT", "scope": "snapshot", "subject_id": "snapshot:100", "observed_tick": 100, "detail": "x"}
            ]
            with self.assertRaises(ValidationError):
                validate_record_semantics(m4)

            # 5. PENDING_FINALITY requires pending event or incomplete/missing finality coverage
            m5 = copy.deepcopy(clean)
            m5["evidence_provenance"]["reason_codes"] = ["PENDING_FINALITY"]
            m5["effective_time"]["finality_status"] = "pending"
            m5["disposition_and_corrections"]["status"] = "UNKNOWN"
            m5["disposition_and_corrections"]["initial_determination"] = "UNKNOWN"
            m5["disposition_and_corrections"]["escalation_required"] = True
            m5["quantity_and_scope"]["capacity_bounds"] = None
            m5["quantity_and_scope"]["affected_quantity"] = None
            with self.assertRaises(ValidationError):
                validate_record_semantics(m5)

            # 6. unresolved_historical_conflicts future timestamp and active overlap rejected
            m6 = copy.deepcopy(clean)
            m6["evidence_provenance"]["unresolved_historical_conflicts"] = [
                {"conflict_type": "SNAPSHOT_CONFLICT", "scope": "snapshot", "subject_id": "snapshot:100", "observed_tick": 150, "detail": "future"}
            ]
            with self.assertRaises(ChainIntegrityError):
                validate_record_semantics(m6)

            m7 = copy.deepcopy(m4)
            m7["disposition_and_corrections"]["status"] = "UNKNOWN"
            m7["disposition_and_corrections"]["initial_determination"] = "UNKNOWN"
            m7["disposition_and_corrections"]["escalation_required"] = True
            m7["quantity_and_scope"]["capacity_bounds"] = None
            m7["quantity_and_scope"]["affected_quantity"] = None
            m7["evidence_provenance"]["unresolved_historical_conflicts"] = [
                {"conflict_type": "SNAPSHOT_CONFLICT", "scope": "snapshot", "subject_id": "snapshot:100", "observed_tick": 100, "detail": "dup"}
            ]
            with self.assertRaises(ValidationError):
                validate_record_semantics(m7)

            # 7. Sparse pre-RC4 record omitting active_conflicts and finality_coverage_status remains readable
            sparse = copy.deepcopy(m2)
            sparse["evidence_provenance"].pop("active_conflicts", None)
            sparse["evidence_provenance"].pop("finality_coverage_status", None)
            sparse["evidence_provenance"].pop("finality_observed_tick", None)
            validate_record_semantics(sparse)


if __name__ == "__main__":
    unittest.main()
