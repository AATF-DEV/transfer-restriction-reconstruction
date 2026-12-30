"""RC3 permanent regression tests for D2 (6-dimensional RecordScope across full amendment chains)."""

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
    append_exception_record,
    build_exception_record,
    reconstruct_position,
    validate_record_set,
)
from transfer_restriction_reconstruction.adapters import get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
CUSTOM = ROOT / "examples" / "custom-position.json"
SCHEMA = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(EXPLAIN), *args], cwd=cwd, capture_output=True, text=True, timeout=30)


def _make_five_step_chain(pos_id: str = "POS-5S", asset: str = "SYNTH-A", custody: str = "LOC-1", wallet: str = "W-1", network: str = "net-1", close_at: int = 10) -> list[dict]:
    pos = PositionSpec(pos_id, asset, custody, 200, network=network, wallet_address=wallet)
    bundle = EvidenceBundle(
        events=(
            EventRecord(1, "H1", "hold_on", 5, 40, amount=50),
            EventRecord(2, "H2", "hold_on", 8, 60, amount=30),
        ),
        coverage=(
            CoverageAssertion(close_at, 20, False),
            CoverageAssertion(close_at, 30, False),
            CoverageAssertion(close_at, 40, False),
            CoverageAssertion(close_at, 50, True),
            CoverageAssertion(close_at, 60, True),
        ),
    )
    recs: list[dict] = []
    prior = None
    for tick in (20, 30, 40, 50, 60):
        res = reconstruct_position(pos, close_at, tick, bundle, prior_record=prior)
        rec = build_exception_record(res, record_id=f"EX-{pos_id}-{tick}", prior_record=prior)
        recs.append(rec)
        prior = rec
    return recs


class TestRC3AmendmentScope(unittest.TestCase):
    def test_d2_exact_repro_tampered_root_ancestor_rejected_via_cli(self) -> None:
        """Mutating network, wallet_address, or custody_location_ref on R=30 root MUST fail R=50."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            seed = base / "seed.jsonl"
            for tick, rid in ((30, "EX-ALPHA-30"), (45, "EX-ALPHA-45")):
                p = _cli([
                    "--input", str(CUSTOM), "--close", "10", "--as-of", str(tick),
                    "--format", "json", "--history-file", str(seed), "--record-id", rid,
                ], base)
                self.assertEqual(p.returncode, 0, p.stderr)
            base_recs = [json.loads(ln) for ln in seed.read_text(encoding="utf-8").splitlines() if ln.strip()]

            for field in ("network", "wallet_address", "custody_location_ref"):
                hp = base / f"hist_{field}.jsonl"
                mut = copy.deepcopy(base_recs)
                mut[0]["position_and_custody_ref"][field] = "OTHER"
                orig_bytes = ("\n".join(json.dumps(r) for r in mut) + "\n").encode("utf-8")
                hp.write_bytes(orig_bytes)

                p50 = _cli([
                    "--input", str(CUSTOM), "--close", "10", "--as-of", "50",
                    "--format", "json", "--history-file", str(hp), "--record-id", "EX-ALPHA-50",
                ], base)
                self.assertEqual(p50.returncode, 2, f"{field}: expected exit 2, got {p50.returncode}, out={p50.stdout}")
                self.assertEqual(p50.stdout, "")
                self.assertNotIn("full_history_chain_verified", p50.stdout)
                self.assertEqual(hp.read_bytes(), orig_bytes, f"{field}: history file was mutated")

    def test_d2_five_step_chain_all_6_dimensions_and_positions(self) -> None:
        """Tampering ANY of the 6 scope dimensions at root, middle, or direct prior MUST fail."""
        recs = _make_five_step_chain()
        validate_record_set(recs, SCHEMA)

        dimensions = [
            ("position_and_custody_ref", "position_id", "OTHER-POS"),
            ("position_and_custody_ref", "asset_identifier", "OTHER-ASSET"),
            ("position_and_custody_ref", "custody_location_ref", "OTHER-LOC"),
            ("position_and_custody_ref", "wallet_address", "OTHER-WALLET"),
            ("position_and_custody_ref", "network", "OTHER-NET"),
            ("close_reference", "close_tick", 11),
        ]
        for idx in (0, 2, 3):  # root, middle, direct prior
            for sec, key, val in dimensions:
                mut = copy.deepcopy(recs)
                mut[idx][sec][key] = val
                with self.assertRaises(ChainIntegrityError, msg=f"idx={idx}, {sec}.{key}"):
                    validate_record_set(mut, SCHEMA)

        # Also test append_exception_record refuses appending onto a chain with a cross-scope root
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "five.jsonl"
            mut4 = copy.deepcopy(recs[:4])
            mut4[0]["position_and_custody_ref"]["network"] = "OTHER-NET"
            raw = ("\n".join(json.dumps(r) for r in mut4) + "\n").encode("utf-8")
            hp.write_bytes(raw)
            with self.assertRaises(ChainIntegrityError):
                append_exception_record(hp, recs[4], SCHEMA)
            self.assertEqual(hp.read_bytes(), raw)

    def test_d2_distinct_scopes_coexist_and_idempotency_preserved(self) -> None:
        """Legitimate separate sequences sharing position_id/asset/close but differing in network/wallet/custody coexist."""
        chain_a = _make_five_step_chain(network="net-A", wallet="W-A", custody="LOC-A")
        chain_b = copy.deepcopy(_make_five_step_chain(network="net-B", wallet="W-B", custody="LOC-B"))
        for r in chain_b:
            d = r["disposition_and_corrections"]
            d["record_id"] = d["record_id"].replace("EX-POS-5S-", "EX-POS-5S-B-")
            if d["prior_record_id"] is not None:
                d["prior_record_id"] = d["prior_record_id"].replace("EX-POS-5S-", "EX-POS-5S-B-")
        validate_record_set(chain_a + chain_b, SCHEMA)

        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "multi.jsonl"
            for r in chain_a[:3]:
                append_exception_record(hp, r, SCHEMA)
            for r in chain_b[:2]:
                append_exception_record(hp, r, SCHEMA)
            snap = hp.read_bytes()
            self.assertEqual(append_exception_record(hp, chain_a[2], SCHEMA), "idempotent_noop")
            self.assertEqual(append_exception_record(hp, chain_b[1], SCHEMA), "idempotent_noop")
            self.assertEqual(hp.read_bytes(), snap)


if __name__ == "__main__":
    unittest.main()
