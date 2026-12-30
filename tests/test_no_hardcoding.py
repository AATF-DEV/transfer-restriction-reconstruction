"""Tests for P0-2 metadata-driven exception records (zero case-ID hardcoding or oracle reads)."""

from __future__ import annotations

import sys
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
    build_exception_record,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import evaluate_csv_dataset, get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.records import generate_exception_records  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestNoHardcoding(unittest.TestCase):
    def test_records_source_has_no_case_id_branches_or_oracle_reads(self) -> None:
        src = (SRC / "transfer_restriction_reconstruction" / "records.py").read_text(encoding="utf-8")
        for forbidden in ("SCOPE_BY_CASE", "SEC-04", "SEC-06A", "SEC-06B", "SEC-06C", "restricted_C", '"oracle"'):
            self.assertNotIn(forbidden, src)

    def test_sec04_and_sec06a_single_event_timestamps_exact(self) -> None:
        _, audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        omni = evaluate_omnibus(FIXTURES / "extensions" / "ext_omnibus_inputs.json")
        fin = evaluate_finality(FIXTURES / "extensions" / "ext_finality_inputs.json")
        recs = generate_exception_records(audit, omni, fin)
        by_id = {r["disposition_and_corrections"]["record_id"]: r for r in recs}

        r04 = by_id["EX-SEC-04-V"]
        self.assertEqual((r04["effective_time"]["effective_tick"], r04["observation_time"]["observed_tick"]), (-12, -10))
        r06a = by_id["EX-SEC-06A-V"]
        self.assertEqual((r06a["effective_time"]["effective_tick"], r06a["observation_time"]["observed_tick"]), (-15, 40))

    def test_multiple_restrictions_preserve_distinct_event_references(self) -> None:
        _, audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        omni = evaluate_omnibus(FIXTURES / "extensions" / "ext_omnibus_inputs.json")
        fin = evaluate_finality(FIXTURES / "extensions" / "ext_finality_inputs.json")
        recs = generate_exception_records(audit, omni, fin)
        by_id = {r["disposition_and_corrections"]["record_id"]: r for r in recs}

        r02 = by_id["EX-SEC-02-V"]
        refs = r02["evidence_provenance"]["event_references"]
        self.assertEqual(len(refs), 2)
        self.assertEqual([e["restriction_id"] for e in refs], ["H1", "W1"])
        self.assertEqual([e["effective_tick"] for e in refs], [-80, -40])

    def test_renamed_case_arbitrary_balance_and_ticks(self) -> None:
        pos = PositionSpec("ARBITRARY-Z99", "CUSTOM-ASSET-42", "VAULT-Q", 1234, wallet_address="W-Q", network="custom-net")
        ev = EventRecord(7, "HOLD-Q", "hold_on", effective_tick=-333, observed_tick=-200, amount=334)
        bundle = EvidenceBundle(events=(ev,), coverage=(CoverageAssertion(close_at := -100, 50, True),))
        res = reconstruct_position(pos, close_at, 50, bundle)
        rec = build_exception_record(res)

        self.assertEqual(res.closing_transfer_capacity, 900)
        self.assertEqual(rec["position_and_custody_ref"]["position_id"], "ARBITRARY-Z99")
        self.assertEqual(rec["position_and_custody_ref"]["asset_identifier"], "CUSTOM-ASSET-42")
        self.assertEqual(rec["close_reference"]["close_tick"], -100)
        self.assertEqual(rec["effective_time"]["effective_tick"], -333)
        self.assertEqual(rec["observation_time"]["observed_tick"], -200)
        self.assertEqual(rec["quantity_and_scope"]["position_balance"], 1234)
        self.assertEqual(rec["quantity_and_scope"]["affected_quantity"], 334)
        self.assertEqual(rec["quantity_and_scope"]["capacity_bounds"], [900, 900])


if __name__ == "__main__":
    unittest.main()
