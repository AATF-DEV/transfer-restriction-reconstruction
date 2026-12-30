"""RC5 permanent regression tests for F5 (consistent effective record export on idempotent retry)."""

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
    AppendRecordResult,
    append_exception_record,
    append_exception_record_with_result,
    build_exception_record,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.errors import ChainIntegrityError  # noqa: E402
from transfer_restriction_reconstruction.records import load_jsonl_history  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402


def _record_schema() -> dict:
    return load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _make_pre_rc4_legacy_record(rec: dict, legacy_id: str) -> dict:
    """Derive a minimal pre-RC4 (RC3-shape) record carrying legacy default ID and omitting RC4/RC5 optional fields."""
    leg = copy.deepcopy(rec)
    leg["disposition_and_corrections"]["record_id"] = legacy_id
    for k in ("finality_coverage_status", "finality_observed_tick", "active_conflicts"):
        leg["evidence_provenance"].pop(k, None)
    for ref in leg["evidence_provenance"].get("event_references", []):
        ref.pop("excluded_from_replay", None)
        ref.pop("exclusion_reason", None)
    leg["quantity_and_scope"].pop("customer_bounds_coverage", None)
    leg["quantity_and_scope"].pop("customer_balances", None)
    return leg


class TestRC5LegacyPersistenceExport(unittest.TestCase):
    def _custom_pos(self, tmp: Path) -> Path:
        p = tmp / "pos.json"
        p.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "position_id": "DEMO-100",
                    "asset_id": "SYNTH",
                    "custody_ref": "WALLET-X",
                    "initial_balance": 100,
                    "events": [
                        {
                            "event_id": 1,
                            "restriction_id": "R-DEMO",
                            "event_type": "hold_on",
                            "effective_tick": -15,
                            "observed_tick": -10,
                            "amount": 20,
                        }
                    ],
                    "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": False}],
                    "snapshots": [],
                }
            ),
            encoding="utf-8",
        )
        return p

    def test_f5_scenarios_a_b_legacy_rc3_id_retry_and_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            pos_path = self._custom_pos(td_p)
            pos, ev, _ = load_position_input_json(pos_path)
            schema = _record_schema()

            rc5_root = build_exception_record(reconstruct_position(pos, 0, 100, ev))
            legacy_root = _make_pre_rc4_legacy_record(rc5_root, "EX-DEMO-100-R100")

            hist = td_p / "history.jsonl"
            orig_bytes = (json.dumps(legacy_root) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)

            res = append_exception_record_with_result(hist, rc5_root, schema)
            self.assertIsInstance(res, AppendRecordResult)
            self.assertEqual(res.operation, "idempotent_noop")
            self.assertTrue(res.idempotent)
            self.assertFalse(res.appended)
            self.assertEqual(res.effective_record["disposition_and_corrections"]["record_id"], "EX-DEMO-100-R100")
            self.assertEqual(res.effective_record, legacy_root)
            self.assertEqual(hist.read_bytes(), orig_bytes)
            res.effective_record["disposition_and_corrections"]["record_id"] = "MUTATED"

            save_a = td_p / "save_a"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hist), "--save-dir", str(save_a)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(hist.read_bytes(), orig_bytes)
            exported = json.loads((save_a / "exception_record.json").read_text(encoding="utf-8"))
            self.assertEqual(exported, legacy_root)
            self.assertEqual(exported["disposition_and_corrections"]["record_id"], "EX-DEMO-100-R100")

            save_b = td_p / "save_b"
            proc2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "120", "--format", "json", "--history-file", str(hist), "--save-dir", str(save_b)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
            self.assertTrue(hist.read_bytes().startswith(orig_bytes))
            rows = load_jsonl_history(hist)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["disposition_and_corrections"]["prior_record_id"], "EX-DEMO-100-R100")
            exported_b = json.loads((save_b / "exception_record.json").read_text(encoding="utf-8"))
            self.assertEqual(exported_b, rows[1])

    def test_f5_scenario_c_pre_rc5_omnibus_record_idempotent_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            p = td_p / "omni.json"
            p.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "position_id": "OMNI-100",
                        "asset_id": "SYNTH",
                        "custody_ref": "WALLET-X",
                        "initial_balance": 100,
                        "customer_balances": {"alice": 60, "bob": 40},
                        "events": [{"event_id": 1, "restriction_id": "R1", "event_type": "hold_on", "effective_tick": -15, "observed_tick": -10, "amount": 20}],
                        "coverage": [{"through_tick": 0, "observed_tick": 50, "complete": True}],
                        "snapshots": [],
                    }
                ),
                encoding="utf-8",
            )
            pos, ev, _ = load_position_input_json(p)
            rc5_omni = build_exception_record(reconstruct_position(pos, 0, 100, ev))
            rc4_omni = copy.deepcopy(rc5_omni)
            rc4_omni["quantity_and_scope"].pop("customer_bounds_coverage", None)
            rc4_omni["quantity_and_scope"].pop("customer_balances", None)

            hist = td_p / "omni.jsonl"
            orig_bytes = (json.dumps(rc4_omni) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)

            save_dir = td_p / "save_omni"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(p), "--close", "0", "--as-of", "100", "--format", "json", "--history-file", str(hist), "--save-dir", str(save_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(hist.read_bytes(), orig_bytes)
            exported = json.loads((save_dir / "exception_record.json").read_text(encoding="utf-8"))
            self.assertEqual(exported, rc4_omni)

    def test_f5_scenarios_d_e_f_native_rc5_conflict_rejection_and_mixed_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            p1 = self._custom_pos(td_p)
            p2 = td_p / "pos_net2.json"
            d2 = json.loads(p1.read_text(encoding="utf-8"))
            d2["network"] = "NET-2"
            p2.write_text(json.dumps(d2), encoding="utf-8")

            pos1, ev1, _ = load_position_input_json(p1)
            pos2, ev2, _ = load_position_input_json(p2)
            schema = _record_schema()
            r1 = build_exception_record(reconstruct_position(pos1, 0, 100, ev1))
            r2 = build_exception_record(reconstruct_position(pos2, 0, 100, ev2))

            hist = td_p / "mixed.jsonl"
            res1 = append_exception_record_with_result(hist, r1, schema)
            self.assertEqual(res1.operation, "created")
            self.assertTrue(res1.created)
            self.assertTrue(res1.appended)
            self.assertFalse(res1.idempotent)
            self.assertEqual(res1.effective_record, r1)
            self.assertEqual(append_exception_record(hist, r1, schema), "idempotent_noop")

            res2 = append_exception_record_with_result(hist, r2, schema)
            self.assertEqual(res2.operation, "appended")
            self.assertFalse(res2.created)
            self.assertTrue(res2.appended)
            self.assertFalse(res2.idempotent)
            self.assertNotEqual(
                res1.effective_record["disposition_and_corrections"]["record_id"],
                res2.effective_record["disposition_and_corrections"]["record_id"],
            )

            conflict = copy.deepcopy(r1)
            conflict["quantity_and_scope"]["position_balance"] = 999
            with self.assertRaises((ChainIntegrityError, Exception)):
                append_exception_record_with_result(hist, conflict, schema)

            bad_prior = _make_pre_rc4_legacy_record(r1, "EX-WRONG-ID")
            prior_file = td_p / "wrong_prior.json"
            prior_file.write_text(json.dumps(bad_prior), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(p1), "--close", "0", "--as-of", "120", "--format", "json", "--history-file", str(hist), "--prior-record", str(prior_file)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stderr)


if __name__ == "__main__":
    unittest.main()
