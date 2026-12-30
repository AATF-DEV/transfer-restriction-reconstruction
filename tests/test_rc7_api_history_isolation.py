"""RC7 permanent regression tests for H2 (Python API and CLI shared history scope/time isolation)."""

from __future__ import annotations

import copy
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
    PositionSpec,
    SnapshotReading,
    build_exception_record,
    collect_prior_unresolved_conflicts,
    position_scope_key,
    reconstruct_position,
    resolve_validated_prior_history,
    snapshot_from_prior_record,
    validate_record_semantics,
)
from transfer_restriction_reconstruction.errors import ChainIntegrityError  # noqa: E402


def _bundle(snap_tick: int | None = None) -> EvidenceBundle:
    snaps = (
        tuple(SnapshotReading(snap_tick, snap_tick, 100, x, str(x)) for x in (0, 100))
        if snap_tick is not None
        else ()
    )
    return EvidenceBundle(coverage=(CoverageAssertion(0, 50, True),), snapshots=snaps)


def _pos(name: str) -> PositionSpec:
    return PositionSpec(name, "SYNTH", "WALLET-X", 100)


def _make(pos: PositionSpec, tick: int, ev: EvidenceBundle, prev: dict | None = None) -> dict:
    res = reconstruct_position(pos, 0, tick, ev, prior_record=prev)
    rec = build_exception_record(res, prior_record=prev)
    validate_record_semantics(rec)
    return rec


class TestRC7ApiHistoryIsolation(unittest.TestCase):
    def test_h2_exact_control_foreign_and_future_isolated(self) -> None:
        pos = _pos("DEMO-100")
        root = _make(pos, 100, _bundle())
        elsewhere = _make(_pos("OTHER"), 90, _bundle(90))
        future = _make(pos, 200, _bundle(200), root)

        res_ctrl = reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=[root])
        res_foreign = reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=[elsewhere, root])
        res_future = reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=[root, future])

        for label, res in (("control", res_ctrl), ("foreign", res_foreign), ("future", res_future)):
            self.assertEqual(res.unresolved_historical_conflicts, (), label)
            rec = build_exception_record(res, prior_record=root)
            validate_record_semantics(rec)
            self.assertEqual(res.to_json_dict(), res_ctrl.to_json_dict(), label)

    def test_h2_direct_helpers_never_leak_foreign_future_or_unanchored_history(self) -> None:
        pos = _pos("DEMO-100")
        root = _make(pos, 100, _bundle())
        elsewhere = _make(_pos("OTHER"), 90, _bundle(90))
        future = _make(pos, 200, _bundle(200), root)

        self.assertEqual(collect_prior_unresolved_conflicts(None, [elsewhere, future]), ())
        self.assertEqual(collect_prior_unresolved_conflicts(root, [elsewhere, root, future]), ())

        snap = snapshot_from_prior_record(root, 0, prior_history=[elsewhere, root, future])
        self.assertEqual(snap.unresolved_historical_conflicts, {})
        self.assertEqual(snap.historical_pre_close_events, {})

        scope = position_scope_key(pos, 0)
        resolved = resolve_validated_prior_history(scope, 150, root, [elsewhere, root, future])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["disposition_and_corrections"]["record_id"], root["disposition_and_corrections"]["record_id"])

    def test_h2_invalid_mismatched_disconnected_and_orphan_prior_history_rejected(self) -> None:
        pos = _pos("DEMO-100")
        root = _make(pos, 100, _bundle())
        rec120 = _make(pos, 120, _bundle(), root)
        rec140 = _make(pos, 140, _bundle(), rec120)

        # Orphan prior_history without prior_record
        with self.assertRaises(ChainIntegrityError):
            reconstruct_position(pos, 0, 150, _bundle(), prior_record=None, prior_history=[root])

        # Non-sequence prior_history
        with self.assertRaises(ChainIntegrityError):
            reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=root)  # type: ignore[arg-type]

        # Missing intermediate ancestor in scoped history
        with self.assertRaises(ChainIntegrityError):
            reconstruct_position(pos, 0, 150, _bundle(), prior_record=rec140, prior_history=[root])

        # Conflicting copy of prior_record inside prior_history
        tampered_root = copy.deepcopy(root)
        tampered_root["quantity_and_scope"]["position_balance"] = 999
        with self.assertRaises(Exception):
            reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=[tampered_root])

        # Disconnected / same-tick duplicate record in prior_history
        alt100 = copy.deepcopy(root)
        alt100["disposition_and_corrections"]["record_id"] = "EX-DEMO-100-ALT-R100"
        with self.assertRaises(ChainIntegrityError):
            reconstruct_position(pos, 0, 150, _bundle(), prior_record=root, prior_history=[root, alt100])

        # Legitimate multi-step scoped history succeeds
        res_ok = reconstruct_position(pos, 0, 150, _bundle(), prior_record=rec120, prior_history=[root, rec120, rec140])
        self.assertEqual(res_ok.amendment.amendment_reason, "none")


if __name__ == "__main__":
    unittest.main()
