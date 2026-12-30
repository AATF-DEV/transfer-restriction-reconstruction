"""Canonical event ordering, validation of (block, tx, log) keys, and same-tick tie checks."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, TypeVar, Union

from .errors import InputContractError
from .types import EventRecord, VisibleEvent, validate_order_key

E = TypeVar("E", EventRecord, VisibleEvent)


def extract_order_key_from_mapping(
    ref: Mapping[str, Any],
    *,
    context: str = "",
) -> Optional[Tuple[int, int, int]]:
    """Extract and validate optional (block_number, transaction_index, log_index) from a mapping."""
    return validate_order_key(
        ref.get("block_number"),
        ref.get("transaction_index"),
        ref.get("log_index"),
        context=context,
    )


def canonical_event_sort_key(
    effective_tick: int,
    order_key: Optional[Tuple[int, int, int]],
    event_id: int,
) -> Tuple[int, int, Tuple[int, int, int], int]:
    """Return canonical sort key: effective_tick, authoritative order_key (if present), then event_id."""
    return (
        effective_tick,
        0 if order_key is not None else 1,
        order_key if order_key is not None else (0, 0, 0),
        event_id,
    )


def validate_unique_order_keys(events: Sequence[Union[EventRecord, VisibleEvent]], *, scope_label: str = "") -> None:
    """Reject duplicate (block_number, transaction_index, log_index) within the same source."""
    seen_keys: Set[Tuple[str, Tuple[int, int, int]]] = set()
    prefix = f"{scope_label}: " if scope_label else ""
    for ev in events:
        if ev.order_key is None:
            continue
        k = (ev.source, ev.order_key)
        if k in seen_keys:
            raise InputContractError(
                f"{prefix}duplicate ordering key {ev.order_key} in source {ev.source!r} (event_id={ev.event_id})"
            )
        seen_keys.add(k)


def sort_events_canonically(events: Sequence[E]) -> List[E]:
    """Sort by effective_tick ascending, authoritative order_key (if present), then event_id."""
    return sorted(
        events,
        key=lambda e: canonical_event_sort_key(e.effective_tick, e.order_key, e.event_id),
    )


def detect_same_tick_ties(events: Sequence[Union[EventRecord, VisibleEvent]]) -> List[Dict[str, Any]]:
    """Return structured metadata for every effective_tick holding two or more events."""
    by_tick: Dict[int, List[Union[EventRecord, VisibleEvent]]] = {}
    for ev in sort_events_canonically(events):
        by_tick.setdefault(ev.effective_tick, []).append(ev)
    ties: List[Dict[str, Any]] = []
    for tick in sorted(by_tick):
        group = by_tick[tick]
        if len(group) >= 2:
            keys = [e.order_key for e in group]
            resolved = all(k is not None for k in keys) and len(set(keys)) == len(keys)
            ties.append(
                {
                    "effective_tick": tick,
                    "event_ids": [e.event_id for e in group],
                    "event_types": [e.event_type for e in group],
                    "restriction_ids": [e.restriction_id for e in group],
                    "resolved_by_order_key": resolved,
                }
            )
    return ties
