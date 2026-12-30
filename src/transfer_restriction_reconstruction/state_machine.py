"""Deterministic ordinary transfer capacity state machine (stdlib only).

Applies ordered synthetic restriction events strictly without reading any
coverage declarations, snapshots, or post-hoc expected tables.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Set, Tuple, Union

from .errors import ValidationError
from .ordering import sort_events_canonically
from .types import EventRecord, ReplayState, VisibleEvent, require_int

INITIAL_BALANCE_DEFAULT = 100
TICK_C_DEFAULT = 0
TICK_V_DEFAULT = 100
TICK_W_DEFAULT = 150

OUTPUT_COLUMNS = [
    "case_id",
    "complete_through_C_at_V",
    "complete_through_C_at_W",
    "true_C",
    "true_V",
    "balance_only_V",
    "current_capacity_V",
    "replay_C_at_V",
    "replay_C_at_W",
]


def replay_events(
    events: Sequence[Union[EventRecord, VisibleEvent]],
    initial_balance: int = INITIAL_BALANCE_DEFAULT,
    *,
    position_label: str = "",
) -> ReplayState:
    """Apply restriction events in canonical order and compute ordinary transfer capacity."""
    bal = require_int(initial_balance, "initial_balance", minimum=0)
    ordered = sort_events_canonically(events)
    prefix = f"{position_label} " if position_label else ""

    active_holds: Dict[str, int] = {}
    retired_hold_ids: Set[str] = set()
    active_blocks: Set[str] = set()
    retired_block_ids: Set[str] = set()
    eligible_blocks: Set[str] = set()
    all_created_ids: Set[str] = set()
    applied_ids: List[int] = []

    for ev in ordered:
        rid = ev.restriction_id
        if ev.event_type == "hold_on":
            if ev.amount is None or isinstance(ev.amount, bool) or not isinstance(ev.amount, int) or ev.amount <= 0:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: hold_on requires positive integer amount"
                )
            if rid in all_created_ids:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: restriction_id {rid!r} already created or retired"
                )
            if sum(active_holds.values()) + ev.amount > bal:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: hold_on {rid!r} ({ev.amount}) exceeds spendable balance ({bal - sum(active_holds.values())})"
                )
            active_holds[rid] = ev.amount
            all_created_ids.add(rid)

        elif ev.event_type == "block_out":
            if ev.amount is not None:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: block_out must not specify amount"
                )
            if rid in all_created_ids:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: restriction_id {rid!r} already created or retired"
                )
            active_blocks.add(rid)
            all_created_ids.add(rid)

        elif ev.event_type == "eligible":
            if ev.amount is not None:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: eligible must not specify amount"
                )
            if rid not in active_blocks:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: eligible references non-active block_out {rid!r}"
                )
            eligible_blocks.add(rid)

        elif ev.event_type == "release":
            if ev.amount is not None:
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: release must not specify amount"
                )
            if rid in active_holds:
                del active_holds[rid]
                retired_hold_ids.add(rid)
            elif rid in active_blocks:
                active_blocks.remove(rid)
                retired_block_ids.add(rid)
                eligible_blocks.discard(rid)
            else:
                reason = "already released" if (rid in retired_hold_ids or rid in retired_block_ids) else "unknown"
                raise ValidationError(
                    f"{prefix}event {ev.event_id}: cannot release {reason} restriction_id {rid!r}"
                )
        else:
            raise ValidationError(f"{prefix}event {ev.event_id}: unknown event_type {ev.event_type!r}")

        applied_ids.append(ev.event_id)

    held_total = sum(active_holds.values())
    if held_total < 0 or held_total > bal:
        raise ValidationError(f"Invariant violation: held_total={held_total} out of bounds [0, {bal}]")

    spendable_after_holds = bal - held_total
    if active_blocks:
        # Wallet-wide block overrides balance-minus-holds without double counting.
        ordinary_capacity = 0
        restricted_amount = bal
    else:
        ordinary_capacity = spendable_after_holds
        restricted_amount = held_total

    if not (0 <= ordinary_capacity <= bal):
        raise ValidationError(f"Invariant violation: ordinary_capacity={ordinary_capacity}")
    if not (0 <= restricted_amount <= bal):
        raise ValidationError(f"Invariant violation: restricted_amount={restricted_amount}")
    if ordinary_capacity + restricted_amount != bal:
        raise ValidationError(
            f"Invariant violation: ordinary_capacity ({ordinary_capacity}) + "
            f"restricted_amount ({restricted_amount}) != balance ({bal})"
        )

    return ReplayState(
        balance=bal,
        held_total=held_total,
        active_holds=dict(sorted(active_holds.items())),
        active_blocks=sorted(active_blocks),
        eligible_blocks=sorted(eligible_blocks),
        ordinary_capacity=ordinary_capacity,
        restricted_amount=restricted_amount,
        applied_event_ids=applied_ids,
    )


def has_order_sensitive_tie(
    events: Sequence[Union[EventRecord, VisibleEvent]],
    initial_balance: int,
) -> Tuple[bool, List[int]]:
    """Return (is_sensitive, ambiguous_ticks) for same-tick ties lacking complete order_key."""
    by_tick: Dict[int, List[Union[EventRecord, VisibleEvent]]] = {}
    for ev in sort_events_canonically(events):
        by_tick.setdefault(ev.effective_tick, []).append(ev)

    sensitive_ticks: List[int] = []
    for tick in sorted(by_tick):
        group = by_tick[tick]
        if len(group) < 2:
            continue
        keys = [e.order_key for e in group]
        if all(k is not None for k in keys) and len(set(keys)) == len(keys):
            continue
        # Compare canonical order vs reversed order within this tied tick group.
        # If either raises ValidationError while the other succeeds, or states differ,
        # the tie is order-sensitive (ambiguous without authoritative order_key).
        alt_events: List[Union[EventRecord, VisibleEvent]] = []
        for t in sorted(by_tick):
            if t == tick:
                alt_events.extend(reversed(by_tick[t]))
            else:
                alt_events.extend(by_tick[t])

        def _run_exact_order(seq: Sequence[Union[EventRecord, VisibleEvent]]) -> Tuple[bool, Union[ReplayState, str]]:
            # Apply strictly in the passed sequence order (preserving tick ordering)
            # Reuse replay logic by assigning synthetic tie-breaking EventRecord copies
            # purely inside this probe.
            active_holds: Dict[str, int] = {}
            retired_hold_ids: Set[str] = set()
            active_blocks: Set[str] = set()
            retired_block_ids: Set[str] = set()
            eligible_blocks: Set[str] = set()
            all_created: Set[str] = set()
            try:
                for ev in seq:
                    rid = ev.restriction_id
                    if ev.event_type == "hold_on":
                        if ev.amount is None or ev.amount <= 0 or rid in all_created or sum(active_holds.values()) + ev.amount > initial_balance:
                            return (False, "invalid")
                        active_holds[rid] = ev.amount
                        all_created.add(rid)
                    elif ev.event_type == "block_out":
                        if ev.amount is not None or rid in all_created:
                            return (False, "invalid")
                        active_blocks.add(rid)
                        all_created.add(rid)
                    elif ev.event_type == "eligible":
                        if ev.amount is not None or rid not in active_blocks:
                            return (False, "invalid")
                        eligible_blocks.add(rid)
                    elif ev.event_type == "release":
                        if ev.amount is not None:
                            return (False, "invalid")
                        if rid in active_holds:
                            del active_holds[rid]
                            retired_hold_ids.add(rid)
                        elif rid in active_blocks:
                            active_blocks.remove(rid)
                            retired_block_ids.add(rid)
                            eligible_blocks.discard(rid)
                        else:
                            return (False, "invalid")
                    else:
                        return (False, "invalid")
                held_total = sum(active_holds.values())
                ord_cap = 0 if active_blocks else initial_balance - held_total
                rest = initial_balance if active_blocks else held_total
                return (
                    True,
                    ReplayState(
                        balance=initial_balance,
                        held_total=held_total,
                        active_holds=dict(sorted(active_holds.items())),
                        active_blocks=sorted(active_blocks),
                        eligible_blocks=sorted(eligible_blocks),
                        ordinary_capacity=ord_cap,
                        restricted_amount=rest,
                        applied_event_ids=[],
                    ),
                )
            except Exception:
                return (False, "invalid")

        canonical_seq: List[Union[EventRecord, VisibleEvent]] = []
        for t in sorted(by_tick):
            canonical_seq.extend(by_tick[t])
        r1 = _run_exact_order(canonical_seq)
        r2 = _run_exact_order(alt_events)
        if r1 != r2:
            sensitive_ticks.append(tick)
    return (bool(sensitive_ticks), sensitive_ticks)


def derive_oracle_and_snapshots(
    events: Sequence[EventRecord],
    initial_balance: int = INITIAL_BALANCE_DEFAULT,
    tick_c: int = TICK_C_DEFAULT,
    tick_v: int = TICK_V_DEFAULT,
) -> Dict[str, Union[int, ReplayState]]:
    """POST-HOC synthetic oracle layer only (NEVER call from inference or record generation).

    Generates ground-truth values (true_C, true_V) and separate simulated read-only
    snapshots at tick V for baseline methods A (balance only) and B (current capacity).
    """
    events_at_c = [e for e in events if e.effective_tick <= tick_c]
    events_at_v = [e for e in events if e.effective_tick <= tick_v]
    state_c = replay_events(events_at_c, initial_balance=initial_balance)
    state_v = replay_events(events_at_v, initial_balance=initial_balance)
    return {
        "true_C": state_c.ordinary_capacity,
        "true_V": state_v.ordinary_capacity,
        "balance_at_V": state_v.balance,
        "current_capacity_at_V": state_v.ordinary_capacity,
        "restricted_C": state_c.restricted_amount,
        "restricted_V": state_v.restricted_amount,
        "state_C": state_c,
        "state_V": state_v,
    }


def method_a_balance_only(balance_at_v: int) -> int:
    """Method A sees ONLY the read-only unit balance snapshot at V."""
    return require_int(balance_at_v, "balance_at_v", minimum=0)


def method_b_current_capacity(current_capacity_at_v: int) -> int:
    """Method B sees ONLY the read-only ordinary transfer capacity snapshot at V."""
    return require_int(current_capacity_at_v, "current_capacity_at_v", minimum=0)
