"""RC4 permanent regression tests for E1/E2 (D3-A/B/C) unified quantity & allocation invariants."""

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
    reconstruct_position,
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
CUSTOM_JSON = ROOT / "examples" / "custom-position.json"


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


def _record_schema() -> dict:
    return load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _build_alpha_chain(base: Path) -> tuple[list[dict], Path]:
    hp = base / "alpha.jsonl"
    for r_tick in (30, 45, 50):
        p = _cli(
            ["--input", str(CUSTOM_JSON), "--close", "10", "--as-of", str(r_tick), "--format", "json", "--history-file", str(hp)],
            base,
        )
        assert p.returncode == 0, f"R={r_tick} failed: {p.stderr}"
    lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3
    return lines, hp


class TestRC4QuantityInvariants(unittest.TestCase):
    def test_e1_e2_exact_repro_d3a_d3b_d3c_rejected_across_all_6_entrypoints(self) -> None:
        schema = _record_schema()
        pos, bundle, _ = load_position_input_json(CUSTOM_JSON)

        variants = {
            "D3-A": (100, 101, "exceeds confirmed affected_quantity"),
            "D3-B": (50, 1, "positive unallocated_portion"),
            "D3-C": (50, 0, "!= position_balance"),
        }
        # Even if caller tries to disguise D3-B inside an omnibus scope, A + C == B and unalloc == 0 still reject it!
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            chain, _ = _build_alpha_chain(base)
            self.assertEqual(chain[2]["quantity_and_scope"]["position_balance"], 250)
            self.assertEqual(chain[2]["quantity_and_scope"]["affected_quantity"], 100)
            self.assertEqual(chain[2]["quantity_and_scope"]["unallocated_portion"], 0)
            self.assertEqual(chain[2]["quantity_and_scope"]["capacity_bounds"], [150, 150])
            self.assertEqual(chain[2]["disposition_and_corrections"]["amended_determination"], 150)

            for name, (aff_val, unalloc_val, expected_msg) in variants.items():
                tampered_r50 = copy.deepcopy(chain[2])
                tampered_r50["quantity_and_scope"]["affected_quantity"] = aff_val
                tampered_r50["quantity_and_scope"]["unallocated_portion"] = unalloc_val
                tampered_set = [copy.deepcopy(chain[0]), copy.deepcopy(chain[1]), tampered_r50]

                # 1. validate_record_semantics()
                with self.assertRaises(ValidationError, msg=name) as cm:
                    validate_record_semantics(tampered_r50)
                self.assertIn(expected_msg, str(cm.exception), name)

                # 2. validate_record_set()
                with self.assertRaises(ValidationError, msg=name) as cm_set:
                    validate_record_set(tampered_set, schema)
                self.assertIn(expected_msg, str(cm_set.exception), name)

                # 3. append_exception_record() (preserves original bytes!)
                hp = base / f"{name}.jsonl"
                orig_text = "\n".join(json.dumps(r) for r in tampered_set) + "\n"
                hp.write_text(orig_text, encoding="utf-8")
                orig_bytes = hp.read_bytes()
                r55_valid = reconstruct_position(pos, 10, 55, bundle, prior_record=chain[2])
                rec55 = build_exception_record(r55_valid, prior_record=chain[2])
                with self.assertRaises(ValidationError, msg=name) as cm_app:
                    append_exception_record(hp, rec55, schema)
                self.assertIn(expected_msg, str(cm_app.exception), name)
                self.assertEqual(hp.read_bytes(), orig_bytes, f"{name}: history file mutated on rejected append")

                # 4. Python API reconstruct_position(..., prior_record=...)
                with self.assertRaises(ValidationError, msg=name) as cm_api:
                    reconstruct_position(pos, 10, 55, bundle, prior_record=tampered_r50)
                self.assertIn(expected_msg, str(cm_api.exception), name)

                # 5. CLI --prior-record
                pp = base / f"{name}_prior.json"
                pp.write_text(json.dumps(tampered_r50), encoding="utf-8")
                p_pr = _cli(
                    ["--input", str(CUSTOM_JSON), "--close", "10", "--as-of", "55", "--format", "json", "--prior-record", str(pp)],
                    base,
                )
                self.assertEqual(p_pr.returncode, 2, f"{name}: {p_pr.stdout} {p_pr.stderr}")
                self.assertIn(expected_msg, p_pr.stderr, name)

                # 6. CLI --history-file (leaves original bytes untouched!)
                p_hf = _cli(
                    ["--input", str(CUSTOM_JSON), "--close", "10", "--as-of", "55", "--format", "json", "--history-file", str(hp)],
                    base,
                )
                self.assertEqual(p_hf.returncode, 2, f"{name}: {p_hf.stdout} {p_hf.stderr}")
                self.assertIn(expected_msg, p_hf.stderr, name)
                self.assertEqual(hp.read_bytes(), orig_bytes, f"{name}: CLI mutated history file")

            # Also verify D3-B disguised with scope="omnibus_partial_hold" is STILL rejected (unalloc != 0 AND A+C != B)
            disguised = copy.deepcopy(chain[2])
            disguised["quantity_and_scope"]["scope"] = "omnibus_partial_hold"
            disguised["quantity_and_scope"]["affected_quantity"] = 50
            disguised["quantity_and_scope"]["unallocated_portion"] = 1
            with self.assertRaises(ValidationError) as cm_d:
                validate_record_semantics(disguised)
            self.assertIn("unallocated_portion=0 or null", str(cm_d.exception))

            # Disguised with unalloc=0, A=50, C=150, B=250 in omnibus scope also rejected (conservation)
            disguised["quantity_and_scope"]["unallocated_portion"] = 0
            with self.assertRaises(ValidationError) as cm_d2:
                validate_record_semantics(disguised)
            self.assertIn("!= position_balance", str(cm_d2.exception))

    def test_section_4_5_comprehensive_quantity_scenarios_and_perturbations(self) -> None:
        # Legitimate scenarios generated from actual reconstruction (no hand-fabricated answers)
        # 1. Zero balance, zero restriction
        p_zero = PositionSpec("POS-Z", "SYNTH", "W0", 0)
        r_zero = reconstruct_position(p_zero, 0, 10, EvidenceBundle(coverage=(CoverageAssertion(0, 10, True),)))
        rec_zero = build_exception_record(r_zero)
        validate_record_semantics(rec_zero)
        self.assertEqual(rec_zero["quantity_and_scope"]["position_balance"], 0)
        self.assertEqual(rec_zero["quantity_and_scope"]["affected_quantity"], 0)
        self.assertEqual(rec_zero["disposition_and_corrections"]["initial_determination"], 0)

        # 2. Zero restriction on positive balance
        p_100 = PositionSpec("POS-100", "SYNTH", "W1", 100)
        r_free = reconstruct_position(p_100, 0, 10, EvidenceBundle(coverage=(CoverageAssertion(0, 10, True),)))
        rec_free = build_exception_record(r_free)
        validate_record_semantics(rec_free)
        self.assertEqual(rec_free["disposition_and_corrections"]["initial_determination"], 100)

        # 3. Full freeze (wallet_block)
        r_blk = reconstruct_position(
            p_100, 0, 10,
            EvidenceBundle(events=(EventRecord(1, "B1", "block_out", -5, -1),), coverage=(CoverageAssertion(0, 10, True),)),
        )
        rec_blk = build_exception_record(r_blk)
        validate_record_semantics(rec_blk)
        self.assertEqual(rec_blk["quantity_and_scope"]["affected_quantity"], 100)
        self.assertEqual(rec_blk["disposition_and_corrections"]["initial_determination"], 0)

        # 4. Overlapping hold + block (never double-counted beyond B=100)
        r_ov = reconstruct_position(
            p_100, 0, 10,
            EvidenceBundle(
                events=(
                    EventRecord(1, "H1", "hold_on", -5, -1, amount=60),
                    EventRecord(2, "B1", "block_out", -3, -1),
                ),
                coverage=(CoverageAssertion(0, 10, True),),
            ),
        )
        rec_ov = build_exception_record(r_ov)
        validate_record_semantics(rec_ov)
        self.assertEqual(rec_ov["quantity_and_scope"]["affected_quantity"], 100)
        self.assertEqual(rec_ov["disposition_and_corrections"]["initial_determination"], 0)

        # 5. Omnibus unallocated partial hold -> amended to attributed resolved (legitimate non-numeric & numeric)
        op = PositionSpec("POS-OMNI", "SYNTH", "OW", 500, customer_balances={"C1": 300, "C2": 200})
        ob = EvidenceBundle(
            events=(EventRecord(1, "H1", "hold_on", -5, -1, amount=120, attributed_customer="C1", attribution_observed_tick=20),),
            coverage=(CoverageAssertion(0, 10, True),),
        )
        ro1 = reconstruct_position(op, 0, 10, ob)
        rec_o1 = build_exception_record(ro1)
        validate_record_semantics(rec_o1)
        self.assertEqual(rec_o1["disposition_and_corrections"]["initial_determination"], "UNALLOCATED")
        self.assertEqual(rec_o1["quantity_and_scope"]["unallocated_portion"], 120)
        self.assertEqual(rec_o1["quantity_and_scope"]["affected_quantity"], 120)

        ro2 = reconstruct_position(op, 0, 25, ob, prior_record=rec_o1)
        rec_o2 = build_exception_record(ro2, prior_record=rec_o1)
        validate_record_semantics(rec_o2)
        self.assertEqual(rec_o2["disposition_and_corrections"]["status"], "AMENDED")
        self.assertEqual(rec_o2["disposition_and_corrections"]["amended_determination"], 380)

        # 6. Omnibus wallet-wide block unattributed -> attributed
        ob_blk = EvidenceBundle(
            events=(EventRecord(1, "B1", "block_out", -5, -1, attributed_customer="C1", attribution_observed_tick=20),),
            coverage=(CoverageAssertion(0, 10, True),),
        )
        rb1 = reconstruct_position(op, 0, 10, ob_blk)
        rec_b1 = build_exception_record(rb1)
        validate_record_semantics(rec_b1)
        rb2 = reconstruct_position(op, 0, 25, ob_blk, prior_record=rec_b1)
        rec_b2 = build_exception_record(rb2, prior_record=rec_b1)
        validate_record_semantics(rec_b2)
        self.assertEqual(rec_b2["disposition_and_corrections"]["amended_determination"], "WALLET_BLOCKED_ATTRIBUTED")

        # 7. Omnibus UNKNOWN initial -> UNKNOWN amended (still valid!)
        ob_unk = EvidenceBundle(
            events=(EventRecord(1, "H1", "hold_on", -5, -1, amount=120),),
            coverage=(CoverageAssertion(0, 10, False),),
        )
        ru1 = reconstruct_position(op, 0, 10, ob_unk)
        rec_u1 = build_exception_record(ru1)
        validate_record_semantics(rec_u1)
        ru2 = reconstruct_position(op, 0, 20, ob_unk, prior_record=rec_u1)
        rec_u2 = build_exception_record(ru2, prior_record=rec_u1)
        validate_record_semantics(rec_u2)
        self.assertEqual(rec_u2["disposition_and_corrections"]["amended_determination"], "UNKNOWN")

        # 8. Single-field & multi-field invalid perturbations asserting specific business errors
        neg_cases: list[tuple[str, dict, type[Exception], str]] = []

        # U == A valid (rec_o1), U > A invalid
        d_u_gt_a = copy.deepcopy(rec_o1)
        d_u_gt_a["quantity_and_scope"]["unallocated_portion"] = 121
        neg_cases.append(("unalloc_gt_affected", d_u_gt_a, ValidationError, "exceeds confirmed affected_quantity"))

        # U > B invalid
        d_u_gt_b = copy.deepcopy(rec_o1)
        d_u_gt_b["quantity_and_scope"]["unallocated_portion"] = 501
        neg_cases.append(("unalloc_gt_balance", d_u_gt_b, ValidationError, "> position_balance"))

        # U > 0 without omnibus context
        d_u_no_omni = copy.deepcopy(rec_free)
        d_u_no_omni["quantity_and_scope"]["unallocated_portion"] = 1
        d_u_no_omni["quantity_and_scope"]["affected_quantity"] = 1
        neg_cases.append(("unalloc_pos_non_omnibus", d_u_no_omni, ValidationError, "without omnibus context"))

        # Q < U on UNALLOCATED
        d_q_lt_u = copy.deepcopy(rec_o1)
        d_q_lt_u["quantity_and_scope"]["quantity_under_review"] = 50
        neg_cases.append(("qur_lt_unalloc", d_q_lt_u, ValidationError, "quantity_under_review (50) < unallocated_portion (120)"))

        # Customer upper bound exceeds wallet capacity upper bound
        d_cb_hi = copy.deepcopy(rec_o1)
        d_cb_hi["quantity_and_scope"]["customer_bounds"]["C1"] = [0, 450]
        neg_cases.append(("cust_bound_gt_wallet_hi", d_cb_hi, ValidationError, "exceeds wallet capacity upper bound"))

        # Sum of customer lower bounds exceeds wallet capacity upper bound
        d_cb_sum = copy.deepcopy(rec_o1)
        d_cb_sum["quantity_and_scope"]["customer_bounds"] = {"C1": [250, 300], "C2": [150, 200]}
        neg_cases.append(("sum_cust_low_gt_wallet_hi", d_cb_sum, ValidationError, "sum of customer lower bounds"))

        # Missing capacity bounds on numeric determination
        d_no_bounds = copy.deepcopy(rec_free)
        d_no_bounds["quantity_and_scope"]["capacity_bounds"] = None
        neg_cases.append(("numeric_missing_bounds", d_no_bounds, ValidationError, "requires non-null capacity_bounds"))

        # Inverted capacity bounds [100, 50]
        d_inv_bounds = copy.deepcopy(rec_free)
        d_inv_bounds["quantity_and_scope"]["capacity_bounds"] = [100, 50]
        neg_cases.append(("inverted_bounds", d_inv_bounds, ValidationError, "invalid capacity_bounds"))

        # Bool / float / negative in quantities & determinations
        for field_name, bad_val in (("bool", True), ("float", 10.5), ("neg", -1)):
            d_bad = copy.deepcopy(rec_free)
            d_bad["quantity_and_scope"]["affected_quantity"] = bad_val
            neg_cases.append((f"bad_aff_{field_name}", d_bad, ValidationError, "must be an integer" if field_name != "neg" else "must be >= 0"))

        d_bad_det_bool = copy.deepcopy(rec_free)
        d_bad_det_bool["disposition_and_corrections"]["initial_determination"] = False
        neg_cases.append(("bad_det_bool", d_bad_det_bool, ValidationError, "boolean value"))

        d_bad_det_str = copy.deepcopy(rec_o2)
        d_bad_det_str["disposition_and_corrections"]["amended_determination"] = "BOGUS"
        neg_cases.append(("bad_amended_det_str", d_bad_det_str, ValidationError, "invalid string determination"))

        d_missing_amend = copy.deepcopy(rec_o2)
        d_missing_amend["disposition_and_corrections"]["amended_determination"] = None
        neg_cases.append(("amended_missing_det", d_missing_amend, ValidationError, "non-null amended_determination"))

        d_non_amend_prior = copy.deepcopy(rec_free)
        d_non_amend_prior["disposition_and_corrections"]["prior_record_id"] = "EX-OTHER"
        neg_cases.append(("non_amended_with_prior", d_non_amend_prior, ChainIntegrityError, "cannot link prior_record_id"))

        # WALLET_BLOCKED_UNATTRIBUTED with unalloc=0 on B=500
        d_wbu_zero = copy.deepcopy(rec_b1)
        d_wbu_zero["quantity_and_scope"]["unallocated_portion"] = 0
        neg_cases.append(("wbu_zero_unalloc", d_wbu_zero, ValidationError, "requires positive unallocated_portion"))

        # WALLET_BLOCKED_ATTRIBUTED with nonzero unalloc
        d_wba_pos = copy.deepcopy(rec_b2)
        d_wba_pos["quantity_and_scope"]["unallocated_portion"] = 10
        neg_cases.append(("wba_pos_unalloc", d_wba_pos, ValidationError, "requires unallocated_portion=0 or null"))

        # Non-null affected_quantity=None allowed on numeric determination only when unknown? Wait: allowed in schema as nullable,
        # and A + C == B only fires when A is non-null. Verify A=None with C=100 passes cleanly!
        d_aff_none = copy.deepcopy(rec_free)
        d_aff_none["quantity_and_scope"]["affected_quantity"] = None
        validate_record_semantics(d_aff_none)

        for label, bad_rec, exc_cls, substr in neg_cases:
            with self.assertRaises(exc_cls, msg=label) as cm:
                validate_record_semantics(bad_rec)
            self.assertIn(substr, str(cm.exception), f"{label}: got {cm.exception!r}")


if __name__ == "__main__":
    unittest.main()
