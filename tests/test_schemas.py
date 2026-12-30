"""Tests for P0-3c: Draft 2020-12 structural schema validation separate from semantic checks."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction.adapters import (  # noqa: E402
    evaluate_csv_dataset,
    get_resource_root,
    load_position_input_json,
)
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.reconstruct import reconstruct_position  # noqa: E402
from transfer_restriction_reconstruction.records import generate_exception_records, validate_record_set  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema, validate_structural  # noqa: E402

RES = get_resource_root()
SCHEMAS = RES / "schemas"
EXAMPLES = RES / "examples"
FIXTURES = RES / "fixtures"


class TestSchemas(unittest.TestCase):
    def test_all_three_schemas_validate_examples_and_outputs(self) -> None:
        in_schema = load_schema(SCHEMAS / "position_input.schema.json")
        rep_schema = load_schema(SCHEMAS / "reconstruction_report.schema.json")
        rec_schema = load_schema(SCHEMAS / "linked_exception_record.schema.json")

        for ex_name in ("example-input.json", "custom-position.json"):
            doc = json.loads((EXAMPLES / ex_name).read_text(encoding="utf-8"))
            rep = validate_structural(doc, in_schema)
            self.assertTrue(rep.valid, f"{ex_name}: {rep.errors}")

        pos, bundle, _ = load_position_input_json(EXAMPLES / "example-input.json")
        for r_tick in (100, 130, 150):
            res = reconstruct_position(pos, 0, r_tick, bundle)
            rep = validate_structural(res.to_json_dict(), rep_schema)
            self.assertTrue(rep.valid, f"report@{r_tick}: {rep.errors}")

        _, core_audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        omni = evaluate_omnibus(FIXTURES / "extensions" / "ext_omnibus_inputs.json")
        fin = evaluate_finality(FIXTURES / "extensions" / "ext_finality_inputs.json")
        recs = generate_exception_records(core_audit, omni, fin)
        for rec in recs:
            rep = validate_structural(rec, rec_schema)
            self.assertTrue(rep.valid, f"rec: {rep.errors}")
        combined = validate_record_set(recs, rec_schema)
        self.assertEqual(combined["semantic_validation"], "PASS")

    def test_structural_rejects_bad_types_and_extra_keys(self) -> None:
        in_schema = load_schema(SCHEMAS / "position_input.schema.json")
        bad = json.loads((EXAMPLES / "example-input.json").read_text(encoding="utf-8"))
        bad["unexpected_field"] = 123
        self.assertFalse(validate_structural(bad, in_schema).valid)

        bad2 = json.loads((EXAMPLES / "example-input.json").read_text(encoding="utf-8"))
        bad2["initial_balance"] = True
        self.assertFalse(validate_structural(bad2, in_schema).valid)

        rep_schema = load_schema(SCHEMAS / "reconstruction_report.schema.json")
        pos, bundle, _ = load_position_input_json(EXAMPLES / "example-input.json")
        good_rep = reconstruct_position(pos, 0, 150, bundle).to_json_dict()
        bad_rep = copy.deepcopy(good_rep)
        bad_rep["status"] = "BOGUS"
        self.assertFalse(validate_structural(bad_rep, rep_schema).valid)

    def test_if_jsonschema_installed_reports_full_draft_2020_12(self) -> None:
        in_schema = load_schema(SCHEMAS / "position_input.schema.json")
        doc = json.loads((EXAMPLES / "example-input.json").read_text(encoding="utf-8"))
        rep = validate_structural(doc, in_schema)
        try:
            import jsonschema  # noqa: F401
        except ImportError:
            self.assertEqual(rep.mode, "stdlib_structural_subset")
            self.assertFalse(rep.full_draft_2020_12_compliant)
        else:
            self.assertEqual(rep.mode, "jsonschema_draft_2020_12")
            self.assertTrue(rep.full_draft_2020_12_compliant)


if __name__ == "__main__":
    unittest.main()
