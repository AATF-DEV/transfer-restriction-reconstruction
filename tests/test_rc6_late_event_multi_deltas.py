"""RC6 permanent regression tests for G3 (independent facts arriving with late pre-close events)."""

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
    EventRecord,
    EvidenceBundle,
    PositionSpec,
    build_exception_record,
    reconstruct_position,
)


def _run_path(pos: PositionSpec, bundle: EvidenceBundle, ticks: list[int]) -> list[tuple[str, int | None]]:
    prior = None
    facts: list[tuple[str, int | None]] = []
    for tick in ticks:
        res = reconstruct_position(pos, 0, tick, bundle, prior_record=prior)
        if res.amendment is not None:
            for ch in res.amendment.evidence_changes:
                facts.append((ch["change_type"], ch.get("evidence_observed_tick")))
        prior = build_exception_record(res, record_id=f"EX-G3-{tick}", prior_record=prior)
    return facts


class TestRC6LateEventMultiDeltas(unittest.TestCase):
    def test_g3_late_finalized_and_reverted_direct_vs_split_parity(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
        for outcome, fin_t, rev_t, code in (
            ("finalized", 130, None, "FINALITY_CONFIRMED"),
            ("reverted", None, 130, "FINALITY_REVERTED"),
        ):
            bundle = EvidenceBundle(
                events=(
                    EventRecord(
                        1,
                        "R-DEMO",
                        "block_out",
                        -15,
                        110,
                        finality_outcome=outcome,
                        finalized_tick=fin_t,
                        reorg_reverted_tick=rev_t,
                        requires_explicit_finality_time=True,
                    ),
                ),
                coverage=(CoverageAssertion(0, 50, True),),
            )
            direct_facts = _run_path(pos, bundle, [100, 150, 160])
            split_facts = _run_path(pos, bundle, [100, 120, 150, 160])
            for label, facts in (("direct", direct_facts), ("split", split_facts)):
                self.assertEqual(facts.count(("LATE_PRE_CLOSE_EVENT_OBSERVED", 110)), 1, f"{outcome}/{label}: {facts}")
                self.assertEqual(facts.count((code, 130)), 1, f"{outcome}/{label}: {facts}")

    def test_g3_late_omnibus_hold_with_independent_attribution(self) -> None:
        pos = PositionSpec("OMNI-100", "SYNTH", "WALLET-X", 100, customer_balances={"alice": 60, "bob": 40})
        bundle = EvidenceBundle(
            events=(
                EventRecord(
                    1,
                    "H-LATE",
                    "hold_on",
                    -15,
                    110,
                    amount=20,
                    attributed_customer="alice",
                    attribution_observed_tick=130,
                ),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        direct_facts = _run_path(pos, bundle, [100, 150, 160])
        split_facts = _run_path(pos, bundle, [100, 120, 150, 160])
        for label, facts in (("direct", direct_facts), ("split", split_facts)):
            self.assertEqual(facts.count(("LATE_PRE_CLOSE_EVENT_OBSERVED", 110)), 1, f"{label}: {facts}")
            self.assertEqual(facts.count(("CUSTOMER_ATTRIBUTION_RECEIVED", 130)), 1, f"{label}: {facts}")

    def test_g3_late_conflicting_event_and_plain_legacy_late_event(self) -> None:
        pos = PositionSpec("DEMO-100", "SYNTH", "WALLET-X", 100)
        b_conf = EvidenceBundle(
            events=(
                EventRecord(
                    1,
                    "R-CONF",
                    "block_out",
                    -15,
                    110,
                    finality_outcome="pending",
                    finalized_tick=130,
                    requires_explicit_finality_time=True,
                ),
            ),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        conf_facts = _run_path(pos, b_conf, [100, 150, 160])
        self.assertEqual(conf_facts.count(("LATE_PRE_CLOSE_EVENT_OBSERVED", 110)), 1)
        self.assertEqual(conf_facts.count(("EVENT_FINALITY_CONFLICT_DETECTED", 130)), 1)

        b_legacy = EvidenceBundle(
            events=(EventRecord(1, "R-LEG", "hold_on", -15, 110, amount=20),),
            coverage=(CoverageAssertion(0, 50, True),),
        )
        leg_facts = _run_path(pos, b_legacy, [100, 150, 160])
        self.assertEqual(leg_facts.count(("LATE_PRE_CLOSE_EVENT_OBSERVED", 110)), 1)
        self.assertFalse(any(t == "FINALITY_CONFIRMED" for t, _ in leg_facts))


if __name__ == "__main__":
    unittest.main()
