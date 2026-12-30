"""RC5 permanent regression tests for F2 (historical provenance timestamp & consistency validation)."""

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


def _base_payload(*, finality_policy: str = "event_driven", events: list | None = None, coverage: list | None = None, finality_assertions: list | None = None) -> dict:
    payload: dict = {
        "schema_version": "1.0",
        "position_id": "DEMO-100",
        "asset_id": "SYNTH",
        "custody_ref": "WALLET-X",
        "initial_balance": 100,
        "finality_policy": finality_policy,
        "events": events or [],
        "coverage": coverage if coverage is not None else [{"through_tick": 0, "observed_tick": 50, "complete": True}],
        "snapshots": [],
    }
    if finality_assertions is not None:
        payload["finality_assertions"] = finality_assertions
    return payload


class TestRC5HistoricalProvenanceTime(unittest.TestCase):
    def _assert_rejected(self, pos_path: Path, tampered: dict, substr: str) -> None:
        pos, ev, _ = load_position_input_json(pos_path)
        schema = _record_schema()
        with self.assertRaises(ValidationError) as c1:
            validate_record_semantics(tampered)
        self.assertIn(substr, str(c1.exception).lower())

        with self.assertRaises(ValidationError) as c2:
            validate_record_set([tampered], schema)
        self.assertIn(substr, str(c2.exception).lower())

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hist = td_p / "history.jsonl"
            orig_bytes = (json.dumps(tampered) + "\n").encode("utf-8")
            hist.write_bytes(orig_bytes)
            prior_p = _write_json(td_p / "prior.json", tampered)

            rec150 = build_exception_record(reconstruct_position(pos, 0, 150, ev), record_id="EX-F2-150")
            with self.assertRaises((ValidationError, ChainIntegrityError)):
                append_exception_record(hist, rec150, schema)
            self.assertEqual(hist.read_bytes(), orig_bytes)

            p1 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--prior-record", str(prior_p)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 2, msg=p1.stderr)
            self.assertIn(substr, p1.stderr.lower())

            p2 = subprocess.run(
                [sys.executable, str(ROOT / "explain.py"), "--input", str(pos_path), "--close", "0", "--as-of", "150", "--format", "json", "--history-file", str(hist), "--record-id", "EX-F2-150"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 2, msg=p2.stderr)
            self.assertIn(substr, p2.stderr.lower())
            self.assertEqual(hist.read_bytes(), orig_bytes)

    def test_f2_exact_repro_a_b_c(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            pa = _write_json(
                td_p / "a.json",
                _base_payload(
                    finality_policy="require_assertion",
                    finality_assertions=[{"through_tick": 0, "observed_tick": 50, "complete": True}],
                ),
            )
            pos_a, ev_a, _ = load_position_input_json(pa)
            rec_a = build_exception_record(reconstruct_position(pos_a, 0, 100, ev_a), record_id="EX-F2A-100")
            bad_a = copy.deepcopy(rec_a)
            bad_a["evidence_provenance"]["finality_observed_tick"] = 999
            self._assert_rejected(pa, bad_a, "finality_observed_tick")

            pb = _write_json(
                td_p / "b.json",
                _base_payload(
                    coverage=[
                        {"through_tick": 0, "observed_tick": 50, "complete": True},
                        {"through_tick": 0, "observed_tick": 50, "complete": False},
                    ]
                ),
            )
            pos_b, ev_b, _ = load_position_input_json(pb)
            rec_b = build_exception_record(reconstruct_position(pos_b, 0, 100, ev_b), record_id="EX-F2B-100")
            bad_b = copy.deepcopy(rec_b)
            bad_b["evidence_provenance"]["active_conflicts"][0]["observed_tick"] = 999
            self._assert_rejected(pb, bad_b, "active_conflicts")

            pc = _write_json(
                td_p / "c.json",
                _base_payload(
                    finality_policy="require_assertion",
                    finality_assertions=[{"through_tick": 0, "observed_tick": 130, "complete": True}],
                ),
            )
            pos_c, ev_c, _ = load_position_input_json(pc)
            r100 = reconstruct_position(pos_c, 0, 100, ev_c)
            rec_c100 = build_exception_record(r100, record_id="EX-F2C-100")
            r150_ok = reconstruct_position(pos_c, 0, 150, ev_c, prior_record=rec_c100)
            self.assertIn("FINALITY_COVERAGE_COMPLETED@tick=130", r150_ok.amendment.evidence_delta)

            bad_c = copy.deepcopy(rec_c100)
            bad_c["evidence_provenance"]["finality_coverage_status"] = "complete"
            bad_c["evidence_provenance"]["finality_observed_tick"] = 130
            self._assert_rejected(pc, bad_c, "finality_observed_tick")

    def test_f2_all_time_fields_boundaries_and_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            p = _write_json(
                td_p / "ev.json",
                _base_payload(
                    finality_policy="require_assertion",
                    events=[
                        {
                            "event_id": 1,
                            "restriction_id": "R-DEMO",
                            "event_type": "block_out",
                            "effective_tick": -15,
                            "observed_tick": -10,
                            "amount": None,
                            "finality_outcome": "finalized",
                            "finalized_tick": 80,
                            "requires_explicit_finality_time": True,
                        }
                    ],
                    finality_assertions=[{"through_tick": 0, "observed_tick": 50, "complete": True}],
                ),
            )
            pos, ev, _ = load_position_input_json(p)
            base = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-F2-BOUND")
            validate_record_semantics(base)

            for tick in (-10, 99, 100):
                ok = copy.deepcopy(base)
                ok["evidence_provenance"]["finality_observed_tick"] = tick
                validate_record_semantics(ok)

            for bad_tick in (101, 130, 150, 999, True, 10.5, "100"):
                b1 = copy.deepcopy(base)
                b1["evidence_provenance"]["finality_observed_tick"] = bad_tick
                with self.assertRaises(ValidationError):
                    validate_record_semantics(b1)

                b2 = copy.deepcopy(base)
                b2["evidence_provenance"]["event_references"][0]["finality_timestamp_observed"] = bad_tick
                with self.assertRaises(ValidationError):
                    validate_record_semantics(b2)

                b3 = copy.deepcopy(base)
                b3["evidence_provenance"]["event_references"][0]["observed_tick"] = bad_tick
                with self.assertRaises(ValidationError):
                    validate_record_semantics(b3)

            b_attr = copy.deepcopy(base)
            b_attr["evidence_provenance"]["event_references"][0]["attribution_observed_tick"] = 50
            with self.assertRaises(ValidationError):
                validate_record_semantics(b_attr)

            b_miss = copy.deepcopy(base)
            b_miss["evidence_provenance"]["finality_coverage_status"] = "missing"
            b_miss["evidence_provenance"]["finality_observed_tick"] = 50
            with self.assertRaises(ValidationError):
                validate_record_semantics(b_miss)

            b_excl = copy.deepcopy(base)
            b_excl["evidence_provenance"]["event_references"][0]["excluded_from_replay"] = True
            b_excl["evidence_provenance"]["event_references"][0]["exclusion_reason"] = "reverted_by_reorg"
            with self.assertRaises(ValidationError):
                validate_record_semantics(b_excl)

    def test_f2_tampered_root_middle_latest_and_multi_scope_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            p = _write_json(
                td_p / "c.json",
                _base_payload(
                    finality_policy="require_assertion",
                    finality_assertions=[{"through_tick": 0, "observed_tick": 50, "complete": True}],
                ),
            )
            pos, ev, _ = load_position_input_json(p)
            schema = _record_schema()
            r1 = build_exception_record(reconstruct_position(pos, 0, 100, ev), record_id="EX-C-100")
            r2 = build_exception_record(reconstruct_position(pos, 0, 120, ev, prior_record=r1), record_id="EX-C-120")
            r3 = build_exception_record(reconstruct_position(pos, 0, 140, ev, prior_record=r2), record_id="EX-C-140")

            for idx, bad_t in ((0, 110), (1, 121), (2, 150)):
                chain = [copy.deepcopy(r1), copy.deepcopy(r2), copy.deepcopy(r3)]
                chain[idx]["evidence_provenance"]["finality_observed_tick"] = bad_t
                with self.assertRaises(ValidationError):
                    validate_record_set(chain, schema)


if __name__ == "__main__":
    unittest.main()
