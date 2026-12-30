"""Core 9 histories, CTRL-00, original 23-test equivalents, and 1,000-history fuzzing with real counters."""

from __future__ import annotations

import csv
import random
import sys
import tempfile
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
    ValidationError,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import (  # noqa: E402
    evaluate_csv_dataset,
    get_resource_root,
    load_coverage_csv,
    load_events_csv,
)
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.ordering import detect_same_tick_ties  # noqa: E402
from transfer_restriction_reconstruction.records import (  # noqa: E402
    generate_exception_records,
    validate_record_semantics,
    validate_record_set,
)
from transfer_restriction_reconstruction.runner import (  # noqa: E402
    get_fuzz_stats,
    record_fuzz_trial,
    reset_fuzz_stats,
)
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402
from transfer_restriction_reconstruction.state_machine import (  # noqa: E402
    derive_oracle_and_snapshots,
    replay_events,
)

FIXTURES = get_resource_root() / "fixtures"
SCHEMAS = get_resource_root() / "schemas"


def _ev(eid: int, eff: int, obs: int, etype: str, rid: str, amt: int | None = None, order_key=None) -> EventRecord:
    return EventRecord(
        event_id=eid,
        restriction_id=rid,
        event_type=etype,
        effective_tick=eff,
        observed_tick=obs,
        amount=amt,
        order_key=order_key,
    )


class TestCoreAndBaselineMapping(unittest.TestCase):
    def test_state_machine_never_references_expected_csv(self) -> None:
        sm_src = (SRC / "transfer_restriction_reconstruction" / "state_machine.py").read_text(encoding="utf-8")
        self.assertNotIn("expected.csv", sm_src)
        self.assertNotIn("expected_rows", sm_src)

    def test_all_nine_core_histories(self) -> None:
        rows, audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        by_id = {r["case_id"]: r for r in rows}
        self.assertEqual(len(by_id), 9)

        self.assertEqual(by_id["SEC-01A"]["balance_only_V"], 100)
        self.assertEqual(by_id["SEC-01B"]["balance_only_V"], 100)
        self.assertEqual(by_id["SEC-01A"]["current_capacity_V"], 70)
        self.assertEqual(by_id["SEC-01B"]["current_capacity_V"], 70)
        self.assertEqual(by_id["SEC-01A"]["true_C"], 0)
        self.assertEqual(by_id["SEC-01B"]["true_C"], 70)
        self.assertEqual(by_id["SEC-01A"]["replay_C_at_V"], 0)
        self.assertEqual(by_id["SEC-01B"]["replay_C_at_V"], 70)

        self.assertEqual(by_id["SEC-02"]["true_C"], 0)
        self.assertEqual(by_id["SEC-02"]["true_V"], 0)
        self.assertEqual(audit["cases"]["SEC-02"]["oracle"]["restricted_C"], 100)
        self.assertEqual(audit["cases"]["SEC-02"]["oracle"]["restricted_V"], 100)

        self.assertEqual(by_id["SEC-03"]["true_C"], 0)
        self.assertEqual(by_id["SEC-03"]["true_V"], 100)
        self.assertEqual(by_id["SEC-04"]["balance_only_V"], 100)
        self.assertEqual(by_id["SEC-04"]["true_C"], 75)
        self.assertEqual(by_id["SEC-04"]["true_V"], 75)
        self.assertEqual(by_id["SEC-05"]["true_C"], 0)
        self.assertEqual(by_id["SEC-05"]["true_V"], 100)
        self.assertEqual(by_id["SEC-06A"]["true_C"], 0)
        self.assertEqual(by_id["SEC-06A"]["replay_C_at_V"], 0)
        self.assertEqual(by_id["SEC-06B"]["true_C"], 100)
        self.assertEqual(by_id["SEC-06B"]["replay_C_at_V"], 100)
        self.assertEqual(by_id["SEC-06C"]["replay_C_at_V"], "UNKNOWN")
        self.assertEqual(by_id["SEC-06C"]["replay_C_at_W"], 0)
        self.assertTrue(audit["cases"]["SEC-06C"]["method_C_replay"]["amended_at_W"])
        self.assertEqual(
            audit["cases"]["SEC-06C"]["method_C_replay"]["amendment_reason"],
            "coverage_completed_and_late_pre_close_event_observed",
        )

    def test_unrestricted_control_case_ctrl00(self) -> None:
        rows, audit = evaluate_csv_dataset(
            FIXTURES / "control" / "control_events.csv",
            FIXTURES / "control" / "control_coverage.csv",
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["case_id"], "CTRL-00")
        for col in ("true_C", "true_V", "balance_only_V", "current_capacity_V", "replay_C_at_V", "replay_C_at_W"):
            self.assertEqual(row[col], 100)
        self.assertEqual(audit["cases"]["CTRL-00"]["oracle"]["restricted_C"], 0)

    def test_row_order_invariance_across_20_shuffles(self) -> None:
        baseline_rows, _ = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        with (FIXTURES / "core" / "events.csv").open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            data_rows = list(reader)

        rng = random.Random(20261229)
        with tempfile.TemporaryDirectory() as tmpdir:
            for i in range(20):
                shuffled = list(data_rows)
                rng.shuffle(shuffled)
                p = Path(tmpdir) / f"shuffled_{i}.csv"
                with p.open("w", encoding="utf-8", newline="") as fh:
                    writer = csv.writer(fh)
                    writer.writerow(header)
                    writer.writerows(shuffled)
                run_rows, _ = evaluate_csv_dataset(p, FIXTURES / "core" / "coverage.csv")
                self.assertEqual(run_rows, baseline_rows)

    def test_exact_close_and_observation_boundaries(self) -> None:
        evs_at_c = [_ev(1, 0, 0, "hold_on", "H1", 20)]
        self.assertEqual(derive_oracle_and_snapshots(evs_at_c)["true_C"], 80)
        evs_after_c = [_ev(1, 1, 1, "hold_on", "H1", 20)]
        self.assertEqual(derive_oracle_and_snapshots(evs_after_c)["true_C"], 100)
        self.assertEqual(derive_oracle_and_snapshots(evs_after_c)["true_V"], 80)

        pos = PositionSpec("POS-BND", "SYNTH", "W", 100)
        cov = (CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True))
        r1 = reconstruct_position(pos, 0, 100, EvidenceBundle(events=(_ev(1, -5, 100, "block_out", "W1"),), coverage=cov))
        self.assertEqual(r1.closing_transfer_capacity, 0)
        r2 = reconstruct_position(pos, 0, 100, EvidenceBundle(events=(_ev(1, -5, 101, "block_out", "W1"),), coverage=cov))
        self.assertEqual(r2.closing_transfer_capacity, 100)
        r3 = reconstruct_position(pos, 0, 150, EvidenceBundle(events=(_ev(1, -5, 101, "block_out", "W1"),), coverage=cov))
        self.assertEqual(r3.closing_transfer_capacity, 0)

    def test_missing_coverage_unknown_even_zero_events(self) -> None:
        pos = PositionSpec("POS-EMPTY", "SYNTH", "W", 100)
        r_no = reconstruct_position(pos, 0, 100, EvidenceBundle(events=(), coverage=(CoverageAssertion(0, 100, False),)))
        self.assertIsNone(r_no.closing_transfer_capacity)
        self.assertEqual(r_no.status, "UNKNOWN")
        self.assertIn("MISSING_HISTORY", r_no.reason_codes)

    def test_post_close_release_never_rewrites_close_and_partial_release(self) -> None:
        evs = [_ev(1, -10, -9, "block_out", "W1"), _ev(2, 20, 21, "release", "W1")]
        pos = PositionSpec("POS-PR", "SYNTH", "W", 100)
        cov = (CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True))
        rw = reconstruct_position(pos, 0, 150, EvidenceBundle(events=tuple(evs), coverage=cov))
        self.assertEqual(rw.closing_transfer_capacity, 0)
        self.assertEqual([e["event_id"] for e in rw.excluded_events], [2])

        evs_part = [
            _ev(1, -30, -29, "block_out", "W1"),
            _ev(2, -20, -19, "block_out", "W2"),
            _ev(3, -10, -9, "release", "W1"),
            _ev(4, -5, -5, "eligible", "W2"),
        ]
        st = replay_events(evs_part)
        self.assertEqual(st.ordinary_capacity, 0)
        self.assertEqual(st.active_blocks, ["W2"])
        self.assertEqual(st.eligible_blocks, ["W2"])

    def test_fail_closed_state_machine_and_csv_errors(self) -> None:
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "hold_on", "H1", 101)])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "hold_on", "H1", 0)])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "hold_on", "H1", -5)])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "release", "NOPE")])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -20, -19, "hold_on", "H1", 10), _ev(2, -10, -9, "release", "H1"), _ev(3, -5, -4, "release", "H1")])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -20, -19, "hold_on", "H1", 10), _ev(2, -10, -9, "hold_on", "H1", 20)])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -30, -29, "hold_on", "H1", 10), _ev(2, -20, -19, "release", "H1"), _ev(3, -10, -9, "hold_on", "H1", 15)])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "eligible", "UNKNOWN")])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -20, -19, "hold_on", "H1", 10), _ev(2, -10, -9, "eligible", "H1")])
        with self.assertRaises(ValidationError):
            replay_events([_ev(1, -10, -9, "magic_event", "M1")])
        with self.assertRaises(ValidationError):
            _ev(1, 10, 5, "block_out", "W1")

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_cov = Path(tmpdir) / "cov.csv"
            bad_cov.write_text("case_id,complete_through_C_at_V,complete_through_C_at_W\nC1,maybe,yes\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_coverage_csv(bad_cov)

            ok_cov = Path(tmpdir) / "ok.csv"
            ev_miss = Path(tmpdir) / "ev.csv"
            ok_cov.write_text("case_id,complete_through_C_at_V,complete_through_C_at_W\nC1,yes,yes\n", encoding="utf-8")
            ev_miss.write_text("case_id,event_id,effective_tick,observed_tick,event_type,restriction_id,amount\nC2,1,-10,-9,block_out,W1,\n", encoding="utf-8")
            cov = load_coverage_csv(ok_cov)
            with self.assertRaises(ValidationError):
                load_events_csv(ev_miss, cov)

    def test_same_tick_tie_detection_and_parameterized_ticks(self) -> None:
        ev_block_first = [
            _ev(2, 0, 1, "block_out", "W1", order_key=(100, 1, 0)),
            _ev(1, 0, 1, "release", "W1", order_key=(100, 2, 0)),
        ]
        ties = detect_same_tick_ties(ev_block_first)
        self.assertEqual(len(ties), 1)
        self.assertTrue(ties[0]["resolved_by_order_key"])
        self.assertEqual(replay_events(ev_block_first).ordinary_capacity, 100)

        ev_release_first = [
            _ev(1, 0, 1, "block_out", "W1", order_key=(100, 5, 0)),
            _ev(2, 0, 1, "release", "W1", order_key=(100, 1, 0)),
        ]
        with self.assertRaises(ValidationError):
            replay_events(ev_release_first)

        ties_no_key = detect_same_tick_ties([_ev(1, 0, 1, "block_out", "W1"), _ev(2, 0, 1, "release", "W1")])
        self.assertFalse(ties_no_key[0]["resolved_by_order_key"])

        evs_param = [_ev(1, 5, 10, "hold_on", "H1", 120), _ev(2, 25, 26, "block_out", "W1")]
        ora = derive_oracle_and_snapshots(evs_param, initial_balance=500, tick_c=10, tick_v=50)
        self.assertEqual(ora["true_C"], 380)
        self.assertEqual(ora["true_V"], 0)

    def test_deterministic_fuzz_1000_random_histories(self) -> None:
        from transfer_restriction_reconstruction.fuzz import run_deterministic_fuzz_suite

        stats = run_deterministic_fuzz_suite(master_seed=20261229, planned_histories=1000, record_into_global_stats=True)
        self.assertEqual(stats["planned_histories"], 1000)
        self.assertEqual(stats["started_histories"], 1000)
        self.assertEqual(stats["completed_histories"], 1000)
        self.assertEqual(stats["failed_histories"], 0)
        self.assertEqual(stats["interrupted_histories"], 0)
        self.assertEqual(stats["master_seed"], 20261229)

    def test_fuzz_counter_reports_actual_partial_count_never_hardcoded(self) -> None:
        from transfer_restriction_reconstruction.fuzz import pop_fuzz_bucket, push_fuzz_bucket

        push_fuzz_bucket()
        try:
            record_fuzz_trial(seed=42, completed=7, failed=1, interrupted=992, failed_seeds=[42], failed_trial_indices=[7])
            st = get_fuzz_stats()
            self.assertEqual(st["completed_histories"], 7)
            self.assertEqual(st["failed_histories"], 1)
            self.assertEqual(st["interrupted_histories"], 992)
            self.assertEqual(st["failed_seeds"], [42])
            self.assertEqual(st["failed_trial_indices"], [7])
            self.assertNotEqual(st["completed_histories"], 1000)
        finally:
            pop_fuzz_bucket()

    def test_extensions_and_linked_exception_records_bundle(self) -> None:
        _, core_audit = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        omni = evaluate_omnibus(
            FIXTURES / "extensions" / "ext_omnibus_inputs.json",
            expected_path=FIXTURES / "extensions" / "ext_omnibus_expected.json",
        )
        fin = evaluate_finality(
            FIXTURES / "extensions" / "ext_finality_inputs.json",
            expected_path=FIXTURES / "extensions" / "ext_finality_expected.json",
        )
        self.assertTrue(omni["all_match_expected"])
        self.assertTrue(fin["all_match_expected"])

        schema = load_schema(SCHEMAS / "linked_exception_record.schema.json")
        recs = generate_exception_records(core_audit, omni, fin)
        validate_record_set(recs, schema)
        self.assertEqual(len(recs), 16)
        # Validate single semantic error raises
        bad = dict(recs[0])
        import copy
        bad_qty = copy.deepcopy(bad)
        bad_qty["quantity_and_scope"]["unallocated_portion"] = 999
        with self.assertRaises(ValidationError):
            validate_record_semantics(bad_qty)


if __name__ == "__main__":
    unittest.main()
