"""Deterministic random-history fuzz runner with accurate per-trial execution tracking."""

from __future__ import annotations

import random
from typing import Any, Callable, Dict, List, Optional

from .reconstruct import reconstruct_position
from .state_machine import replay_events
from .types import CoverageAssertion, EvidenceBundle, EventRecord, PositionSpec

# Stack of real runtime fuzz counters so nested calls in negative tests never clobber
# the outer run's actual completed/failed/interrupted counts (NEVER hardcoded to 1000!).
def new_fuzz_bucket() -> Dict[str, Any]:
    return {
        "planned_histories": 0,
        "started_histories": 0,
        "completed_histories": 0,
        "failed_histories": 0,
        "skipped_histories": 0,
        "interrupted_histories": 0,
        "master_seed": None,
        "seeds": [],
        "failed_seeds": [],
        "failed_trial_indices": [],
        "failed_inputs": [],
    }


_FUZZ_STACK: List[Dict[str, Any]] = [new_fuzz_bucket()]


def push_fuzz_bucket() -> None:
    _FUZZ_STACK.append(new_fuzz_bucket())


def pop_fuzz_bucket() -> Dict[str, Any]:
    stats = get_fuzz_stats()
    if len(_FUZZ_STACK) > 1:
        _FUZZ_STACK.pop()
    return stats


def reset_fuzz_stats() -> None:
    _FUZZ_STACK[-1] = new_fuzz_bucket()


def record_fuzz_trial(
    *,
    seed: int,
    completed: int,
    failed: int = 0,
    skipped: int = 0,
    planned: Optional[int] = None,
    started: Optional[int] = None,
    interrupted: int = 0,
    failed_seeds: Optional[List[int]] = None,
    failed_trial_indices: Optional[List[int]] = None,
    failed_inputs: Optional[List[Dict[str, Any]]] = None,
) -> None:
    cur = _FUZZ_STACK[-1]
    if cur["master_seed"] is None:
        cur["master_seed"] = int(seed)
    if planned is not None:
        cur["planned_histories"] = max(int(cur["planned_histories"]), int(planned))
    else:
        cur["planned_histories"] += int(completed) + int(failed) + int(skipped) + int(interrupted)
    if started is not None:
        cur["started_histories"] += int(started)
    else:
        cur["started_histories"] += int(completed) + int(failed)
    cur["completed_histories"] += int(completed)
    cur["failed_histories"] += int(failed)
    cur["skipped_histories"] += int(skipped)
    cur["interrupted_histories"] += int(interrupted)
    if seed not in cur["seeds"]:
        cur["seeds"].append(int(seed))
    if failed_seeds:
        cur["failed_seeds"].extend(int(s) for s in failed_seeds)
    if failed_trial_indices:
        cur["failed_trial_indices"].extend(int(i) for i in failed_trial_indices)
    if failed_inputs:
        cur["failed_inputs"].extend(dict(x) for x in failed_inputs)


def get_fuzz_stats() -> Dict[str, Any]:
    cur = _FUZZ_STACK[-1]
    return {
        "planned_histories": int(cur["planned_histories"]),
        "started_histories": int(cur["started_histories"]),
        "completed_histories": int(cur["completed_histories"]),
        "failed_histories": int(cur["failed_histories"]),
        "skipped_histories": int(cur["skipped_histories"]),
        "interrupted_histories": int(cur["interrupted_histories"]),
        "master_seed": cur["master_seed"],
        "seeds": list(cur["seeds"]),
        "failed_seeds": list(cur["failed_seeds"]),
        "failed_trial_indices": list(cur["failed_trial_indices"]),
        "failed_inputs": list(cur["failed_inputs"]),
    }


def _make_ev(eid: int, eff: int, obs: int, etype: str, rid: str, amt: Optional[int] = None) -> EventRecord:
    return EventRecord(eid, rid, etype, eff, obs, amt, source="fuzz_generator")


def run_deterministic_fuzz_suite(
    *,
    master_seed: int = 20261229,
    planned_histories: int = 1000,
    fault_injector: Optional[Callable[[int, Dict[str, Any]], None]] = None,
    record_into_global_stats: bool = True,
) -> Dict[str, Any]:
    """Generate and verify random bitemporal histories, recording real stats per trial.

    Even if an assertion or exception interrupts execution mid-loop (e.g. trial index 7),
    exact started/completed/failed/interrupted counts, master_seed, and failed_trial_indices
    are committed BEFORE re-raising.
    """
    if planned_histories <= 0:
        raise ValueError(f"planned_histories must be positive, got {planned_histories}")

    rng = random.Random(master_seed)
    local_stats: Dict[str, Any] = {
        "planned_histories": int(planned_histories),
        "started_histories": 0,
        "completed_histories": 0,
        "failed_histories": 0,
        "skipped_histories": 0,
        "interrupted_histories": 0,
        "master_seed": int(master_seed),
        "seeds": [int(master_seed)],
        "failed_seeds": [],
        "failed_trial_indices": [],
        "failed_inputs": [],
    }

    if record_into_global_stats:
        cur = _FUZZ_STACK[-1]
        cur["master_seed"] = int(master_seed)
        cur["planned_histories"] = int(cur["planned_histories"]) + int(planned_histories)
        if int(master_seed) not in cur["seeds"]:
            cur["seeds"].append(int(master_seed))

    for trial in range(planned_histories):
        local_stats["started_histories"] += 1
        if record_into_global_stats:
            _FUZZ_STACK[-1]["started_histories"] += 1

        bal = rng.choice([100, 250, 500])
        events: List[EventRecord] = []
        active_holds: Dict[str, int] = {}
        active_blocks: set[str] = set()
        eid = 1
        cur_t = -90
        for step in range(rng.randint(0, 10)):
            cur_t += rng.randint(1, 20)
            if cur_t > 140:
                break
            obs_t = cur_t + rng.randint(0, 60)
            choices = ["hold_on", "block_out"]
            if active_holds or active_blocks:
                choices.append("release")
            if active_blocks:
                choices.append("eligible")
            action = rng.choice(choices)
            if action == "hold_on":
                rem = bal - sum(active_holds.values())
                if rem <= 0:
                    continue
                amt = rng.randint(1, rem)
                rid = f"H{trial}_{step}"
                active_holds[rid] = amt
                events.append(_make_ev(eid, cur_t, obs_t, "hold_on", rid, amt))
            elif action == "block_out":
                rid = f"B{trial}_{step}"
                active_blocks.add(rid)
                events.append(_make_ev(eid, cur_t, obs_t, "block_out", rid))
            elif action == "eligible":
                rid = rng.choice(sorted(active_blocks))
                events.append(_make_ev(eid, cur_t, obs_t, "eligible", rid))
            else:
                pool = [(r, "h") for r in sorted(active_holds)] + [(r, "b") for r in sorted(active_blocks)]
                rid, kind = rng.choice(pool)
                if kind == "h":
                    del active_holds[rid]
                else:
                    active_blocks.remove(rid)
                events.append(_make_ev(eid, cur_t, obs_t, "release", rid))
            eid += 1

        trial_ctx = {
            "trial_index": trial,
            "master_seed": int(master_seed),
            "initial_balance": bal,
            "event_count": len(events),
            "event_summary": [
                {
                    "event_id": e.event_id,
                    "restriction_id": e.restriction_id,
                    "event_type": e.event_type,
                    "effective_tick": e.effective_tick,
                    "observed_tick": e.observed_tick,
                    "amount": e.amount,
                }
                for e in events
            ],
        }

        try:
            if fault_injector is not None:
                fault_injector(trial, trial_ctx)

            st = replay_events(events, initial_balance=bal)
            if st.ordinary_capacity < 0 or st.ordinary_capacity > bal:
                raise AssertionError(f"trial {trial}: capacity {st.ordinary_capacity} outside [0, {bal}]")
            if st.ordinary_capacity + st.restricted_amount != bal:
                raise AssertionError(
                    f"trial {trial}: capacity+restricted={st.ordinary_capacity + st.restricted_amount} != {bal}"
                )

            pos = PositionSpec(f"POS-FZ-{trial}", "SYNTH", "W", bal)
            r_gap = reconstruct_position(
                pos,
                0,
                100,
                EvidenceBundle(events=tuple(events), coverage=(CoverageAssertion(0, 100, False),)),
                ordering_mode="legacy_event_id",
            )
            if r_gap.closing_transfer_capacity is not None:
                raise AssertionError(f"trial {trial}: expected UNKNOWN under incomplete coverage")

            cov_yes = (CoverageAssertion(0, 100, True), CoverageAssertion(0, 150, True))
            r_base = reconstruct_position(
                pos,
                0,
                100,
                EvidenceBundle(events=tuple(events), coverage=cov_yes),
                ordering_mode="legacy_event_id",
            )
            extra = tuple(events) + (_make_ev(eid + 99, 15, 20, "block_out", f"POST_{trial}"),)
            r_post = reconstruct_position(
                pos,
                0,
                100,
                EvidenceBundle(events=extra, coverage=cov_yes),
                ordering_mode="legacy_event_id",
            )
            if r_base.closing_transfer_capacity != r_post.closing_transfer_capacity:
                raise AssertionError(f"trial {trial}: post-close event altered close capacity")

            shuffled = list(events)
            rng.shuffle(shuffled)
            if st != replay_events(shuffled, initial_balance=bal):
                raise AssertionError(f"trial {trial}: replay not permutation-invariant")

            local_stats["completed_histories"] += 1
            if record_into_global_stats:
                _FUZZ_STACK[-1]["completed_histories"] += 1
        except BaseException as exc:
            interrupted = planned_histories - local_stats["started_histories"]
            fail_entry = {
                "trial_index": trial,
                "master_seed": int(master_seed),
                "initial_balance": bal,
                "event_count": len(events),
                "error_type": type(exc).__name__,
                "error_message": str(exc),
                "event_summary": trial_ctx["event_summary"],
            }
            local_stats["failed_histories"] += 1
            local_stats["interrupted_histories"] += interrupted
            local_stats["failed_seeds"].append(int(master_seed))
            local_stats["failed_trial_indices"].append(trial)
            local_stats["failed_inputs"].append(fail_entry)
            if record_into_global_stats:
                cur = _FUZZ_STACK[-1]
                cur["failed_histories"] += 1
                cur["interrupted_histories"] += interrupted
                cur["failed_seeds"].append(int(master_seed))
                cur["failed_trial_indices"].append(trial)
                cur["failed_inputs"].append(fail_entry)
            raise

    return local_stats
