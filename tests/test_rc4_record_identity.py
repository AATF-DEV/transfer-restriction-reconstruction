"""RC4 permanent regression tests for E6 (D2 default record ID uniqueness & legacy compatibility)."""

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
    RecordScope,
    append_exception_record,
    build_exception_record,
    canonical_scope_digest,
    default_record_id,
    position_scope_key,
    reconstruct_position,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.records import _legacy_default_record_id  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
CUSTOM_JSON = ROOT / "examples" / "custom-position.json"


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


class TestRC4RecordIdentity(unittest.TestCase):
    def test_e6_exact_repro_dual_network_6_record_interleaved_sequence(self) -> None:
        doc_base = json.loads(CUSTOM_JSON.read_text(encoding="utf-8"))
        doc_x = dict(doc_base, network="X")
        doc_y = dict(doc_base, network="Y")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fx = base / "net_x.json"
            fy = base / "net_y.json"
            fx.write_text(json.dumps(doc_x), encoding="utf-8")
            fy.write_text(json.dumps(doc_y), encoding="utf-8")
            hp = base / "interleaved.jsonl"

            # Interleave X and Y across R=30, 45, 50 without passing --record-id!
            for r_tick in (30, 45, 50):
                for fp, net in ((fx, "X"), (fy, "Y")):
                    p = _cli(
                        ["--input", str(fp), "--close", "10", "--as-of", str(r_tick), "--format", "json", "--history-file", str(hp)],
                        base,
                    )
                    self.assertEqual(p.returncode, 0, f"net={net}, R={r_tick}: {p.stderr}")
                    j = json.loads(p.stdout)
                    if r_tick > 30:
                        self.assertEqual(j["amendment"]["prior_verification_scope"], "full_history_chain_verified")

            lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 6)
            rec_ids = [r["disposition_and_corrections"]["record_id"] for r in lines]
            self.assertEqual(len(set(rec_ids)), 6)

            # Verify chains stay completely isolated by network
            by_net = {"X": [], "Y": []}
            for r in lines:
                by_net[r["position_and_custody_ref"]["network"]].append(r)
            for net in ("X", "Y"):
                recs = by_net[net]
                self.assertEqual(len(recs), 3)
                self.assertIsNone(recs[0]["disposition_and_corrections"]["prior_record_id"])
                self.assertEqual(recs[1]["disposition_and_corrections"]["prior_record_id"], recs[0]["disposition_and_corrections"]["record_id"])
                self.assertEqual(recs[2]["disposition_and_corrections"]["prior_record_id"], recs[1]["disposition_and_corrections"]["record_id"])

            # Re-running same queries is idempotent (leaves file byte-for-byte unchanged)
            orig_bytes = hp.read_bytes()
            p_idem = _cli(["--input", str(fx), "--close", "10", "--as-of", "30", "--format", "json", "--history-file", str(hp)], base)
            self.assertEqual(p_idem.returncode, 0, p_idem.stderr)
            self.assertEqual(hp.read_bytes(), orig_bytes)

    def test_e6_all_6_dimensions_and_delimiters_and_non_ascii_unique(self) -> None:
        base_scope = RecordScope("POS-1", "ASSET", "LOC", "WALLET", "NET", 10)
        base_id = default_record_id(base_scope, 30)

        flipped = [
            RecordScope("POS-2", "ASSET", "LOC", "WALLET", "NET", 10),
            RecordScope("POS-1", "ASSET2", "LOC", "WALLET", "NET", 10),
            RecordScope("POS-1", "ASSET", "LOC2", "WALLET", "NET", 10),
            RecordScope("POS-1", "ASSET", "LOC", "WALLET2", "NET", 10),
            RecordScope("POS-1", "ASSET", "LOC", "WALLET", "NET2", 10),
            RecordScope("POS-1", "ASSET", "LOC", "WALLET", "NET", 11),
        ]
        for s in flipped:
            self.assertNotEqual(default_record_id(s, 30), base_id)
            self.assertNotEqual(canonical_scope_digest(s), canonical_scope_digest(base_scope))

        # Delimiter ambiguity check ("a|b", "c") vs ("a", "b|c")
        s_a = RecordScope("P", "a|b", "c", "W", "N", 0)
        s_b = RecordScope("P", "a", "b|c", "W", "N", 0)
        self.assertNotEqual(default_record_id(s_a, 10), default_record_id(s_b, 10))

        # Non-ASCII and spaces handled cleanly without collision
        s_u1 = RecordScope("POS ALPHA 账户", "SYNTH", "LOC", "W", "N", -5)
        s_u2 = RecordScope("POS ALPHA 账户", "SYNTH", "LOC", "W", "N", -6)
        self.assertNotEqual(default_record_id(s_u1, 0), default_record_id(s_u2, 0))
        self.assertNotIn(" ", default_record_id(s_u1, 0))

        # Negative review ticks distinct
        self.assertNotEqual(default_record_id(base_scope, -1), default_record_id(base_scope, -2))

    def test_e6_future_evidence_independence_and_cross_cwd_stability(self) -> None:
        pos = PositionSpec("POS-ALPHA", "SYNTH", "LOC", 100, network="NET-1")
        b_early = EvidenceBundle(coverage=(CoverageAssertion(0, 50, True),))
        b_future = EvidenceBundle(
            events=(EventRecord(1, "FUT", "block_out", -5, 140),),
            coverage=(CoverageAssertion(0, 50, True), CoverageAssertion(0, 150, False)),
        )
        r1 = build_exception_record(reconstruct_position(pos, 0, 100, b_early))
        r2 = build_exception_record(reconstruct_position(pos, 0, 100, b_future))
        self.assertEqual(r1["disposition_and_corrections"]["record_id"], r2["disposition_and_corrections"]["record_id"])

        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            p1 = _cli(["--input", str(CUSTOM_JSON), "--close", "10", "--as-of", "30", "--format", "json"], Path(td1))
            p2 = _cli(["--input", str(CUSTOM_JSON), "--close", "10", "--as-of", "30", "--format", "json"], Path(td2))
            self.assertEqual(p1.returncode, 0)
            self.assertEqual(p2.returncode, 0)
            self.assertEqual(
                default_record_id(position_scope_key(load_position_input_json(CUSTOM_JSON)[0], 10), 30),
                build_exception_record(reconstruct_position(load_position_input_json(CUSTOM_JSON)[0], 10, 30, load_position_input_json(CUSTOM_JSON)[1]))["disposition_and_corrections"]["record_id"],
            )

    def test_e6_legacy_rc3_default_id_continuation_and_idempotency(self) -> None:
        schema = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
        pos, bundle, _ = load_position_input_json(CUSTOM_JSON)
        res30 = reconstruct_position(pos, 10, 30, bundle)
        scope = position_scope_key(pos, 10)
        legacy_id = _legacy_default_record_id(pos.position_id, 30)

        # Simulate a genuine pre-RC4 record (no active_conflicts/finality_coverage_status/finality_observed_tick/excluded_from_replay)
        legacy_rec = build_exception_record(res30, record_id=legacy_id)
        legacy_rec["evidence_provenance"].pop("finality_coverage_status", None)
        legacy_rec["evidence_provenance"].pop("finality_observed_tick", None)
        legacy_rec["evidence_provenance"].pop("active_conflicts", None)
        for ref in legacy_rec["evidence_provenance"]["event_references"]:
            ref.pop("excluded_from_replay", None)
            ref.pop("exclusion_reason", None)

        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "legacy.jsonl"
            orig_bytes = (json.dumps(legacy_rec) + "\n").encode("utf-8")
            hp.write_bytes(orig_bytes)

            # 1. Re-running RC4 default ID at R=30 is idempotent_noop without touching legacy bytes!
            new_rec30 = build_exception_record(res30)
            self.assertNotEqual(new_rec30["disposition_and_corrections"]["record_id"], legacy_id)
            self.assertEqual(append_exception_record(hp, new_rec30, schema), "idempotent_noop")
            self.assertEqual(hp.read_bytes(), orig_bytes)

            # 2. Substantive conflict at same R=30 is still rejected!
            bad_rec30 = copy.deepcopy(new_rec30)
            bad_rec30["quantity_and_scope"]["quantity_under_review"] = 10
            with self.assertRaises(ChainIntegrityError):
                append_exception_record(hp, bad_rec30, schema)
            self.assertEqual(hp.read_bytes(), orig_bytes)

            # 3. Continuing legacy chain at R=45 with new RC4 default ID works seamlessly
            res45 = reconstruct_position(pos, 10, 45, bundle, prior_record=legacy_rec)
            rec45 = build_exception_record(res45, prior_record=legacy_rec)
            self.assertEqual(rec45["disposition_and_corrections"]["prior_record_id"], legacy_id)
            self.assertEqual(rec45["disposition_and_corrections"]["record_id"], default_record_id(scope, 45))
            self.assertEqual(append_exception_record(hp, rec45, schema), "appended")
            self.assertTrue(hp.read_bytes().startswith(orig_bytes))
            lines = [json.loads(ln) for ln in hp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            validate_record_set(lines, schema)


if __name__ == "__main__":
    unittest.main()
