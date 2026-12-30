"""Unified quantity, allocation, capacity, and effective-determination invariants (D3, E1, E2).

All entrypoints (validate_record_semantics, validate_record_set, append_exception_record,
--prior-record, --history-file, and Python reconstruction APIs) MUST share these rules
so no status (including AMENDED) and no positive unallocated_portion can bypass invariants.

Quantity definitions (all nullable integers unless noted; null != 0):
- B (position_balance)           : total position or shared-wallet balance (>= 0, non-null)
- C (closing_transfer_capacity)  : resolved ordinary outbound transfer capacity (0 <= C <= B)
- A (affected_quantity)          : confirmed restricted total at close (0 <= A <= B)
- U (unallocated_portion)        : unattributed subset of confirmed restricted total A (0 <= U <= A <= B)
- Q (quantity_under_review)      : quantity currently under review (0 <= Q <= B, non-null)
- [L, H] (capacity_bounds)       : feasible ordinary transfer capacity bounds (0 <= L <= H <= B)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .errors import ChainIntegrityError, InputContractError, ValidationError
from .ordering import canonical_event_sort_key, extract_order_key_from_mapping
from .types import require_int

OMNIBUS_SCOPES = frozenset({"omnibus_partial_hold", "omnibus_wallet_block"})

VALID_STRING_DETERMINATIONS = frozenset(
    {"UNKNOWN", "UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED", "WALLET_BLOCKED_ATTRIBUTED"}
)


@dataclass(frozen=True)
class ActiveRestrictionsSummary:
    """Net active pre-close restrictions reconstructed strictly from finalized event_references (G1, H1)."""

    active_holds: Dict[str, int]
    active_blocks: Tuple[str, ...]
    attributed_holds_by_customer: Dict[str, int]
    unattributed_holds_total: int
    attributed_blocks: Dict[str, str]
    unattributed_blocks: Tuple[str, ...]
    order_verification_scope: str = "canonical_order_verified"


@dataclass
class _RefReplayState:
    active_holds: Dict[str, int]
    active_blocks: Set[str]
    eligible_blocks: Set[str]
    retired_holds: Set[str]
    retired_blocks: Set[str]
    all_created: Set[str]
    attr_by_rid: Dict[str, str]

    def copy(self) -> "_RefReplayState":
        return _RefReplayState(
            active_holds=dict(self.active_holds),
            active_blocks=set(self.active_blocks),
            eligible_blocks=set(self.eligible_blocks),
            retired_holds=set(self.retired_holds),
            retired_blocks=set(self.retired_blocks),
            all_created=set(self.all_created),
            attr_by_rid=dict(self.attr_by_rid),
        )

    def snapshot(self) -> Tuple[Any, ...]:
        return (
            tuple(sorted(self.active_holds.items())),
            tuple(sorted(self.active_blocks)),
            tuple(sorted(self.eligible_blocks)),
            tuple(sorted(self.retired_holds)),
            tuple(sorted(self.retired_blocks)),
            tuple(sorted(self.all_created)),
            tuple(sorted(self.attr_by_rid.items())),
        )


def _apply_ref_sequence(
    refs: Sequence[Mapping[str, Any]],
    state: _RefReplayState,
    balance: int,
    rec_id: str,
) -> None:
    """Apply a sequence of finalized pre-close event references matching state_machine.replay_events rules."""
    for ref in refs:
        eid = int(ref["event_id"])
        rid = str(ref["restriction_id"])
        etype = str(ref["event_type"])
        amt = ref.get("amount")
        raw_attr = ref.get("attributed_customer")
        attr_cust: Optional[str] = None
        if raw_attr is not None:
            if not isinstance(raw_attr, str) or not raw_attr.strip():
                raise ValidationError(f"{rec_id}: event {eid} has invalid attributed_customer {raw_attr!r}")
            attr_cust = raw_attr.strip()

        if etype == "hold_on":
            hold_amt = _require_nonneg_int_val(amt, f"{rec_id}.event[{eid}].amount")
            if hold_amt <= 0:
                raise ValidationError(f"{rec_id}: event {eid} hold_on requires positive amount, got {hold_amt}")
            if rid in state.all_created:
                raise ValidationError(f"{rec_id}: event {eid} restriction_id {rid!r} already created or retired")
            if sum(state.active_holds.values()) + hold_amt > balance:
                raise ValidationError(
                    f"{rec_id}: event {eid} hold_on {rid!r} ({hold_amt}) exceeds remaining balance "
                    f"({balance - sum(state.active_holds.values())})"
                )
            state.active_holds[rid] = hold_amt
            state.all_created.add(rid)
            if attr_cust is not None:
                state.attr_by_rid[rid] = attr_cust
        elif etype == "block_out":
            if amt is not None:
                raise ValidationError(f"{rec_id}: event {eid} block_out must have null amount, got {amt!r}")
            if rid in state.all_created:
                raise ValidationError(f"{rec_id}: event {eid} restriction_id {rid!r} already created or retired")
            state.active_blocks.add(rid)
            state.all_created.add(rid)
            if attr_cust is not None:
                state.attr_by_rid[rid] = attr_cust
        elif etype == "eligible":
            if amt is not None:
                raise ValidationError(f"{rec_id}: event {eid} eligible must have null amount, got {amt!r}")
            if rid not in state.active_blocks:
                raise ValidationError(f"{rec_id}: event {eid} eligible references non-active block_out {rid!r}")
            state.eligible_blocks.add(rid)
            if attr_cust is not None:
                state.attr_by_rid[rid] = attr_cust
        elif etype == "release":
            if amt is not None:
                raise ValidationError(f"{rec_id}: event {eid} release must have null amount, got {amt!r}")
            if rid in state.active_holds:
                del state.active_holds[rid]
                state.retired_holds.add(rid)
                state.attr_by_rid.pop(rid, None)
            elif rid in state.active_blocks:
                state.active_blocks.remove(rid)
                state.retired_blocks.add(rid)
                state.eligible_blocks.discard(rid)
                state.attr_by_rid.pop(rid, None)
            else:
                state_lbl = (
                    "already released"
                    if (rid in state.retired_holds or rid in state.retired_blocks)
                    else "unknown"
                )
                raise ValidationError(f"{rec_id}: event {eid} cannot release {state_lbl} restriction_id {rid!r}")
        else:
            raise ValidationError(f"{rec_id}: event {eid} has unknown event_type {etype!r}")


def _legacy_feasible_same_tick_order(
    group: Sequence[Mapping[str, Any]],
    state: _RefReplayState,
) -> List[Mapping[str, Any]]:
    """Deterministic feasible ordering fallback ONLY for legacy same-tick refs lacking order keys."""
    pre_existing_holds = set(state.active_holds.keys())
    pre_existing_blocks = set(state.active_blocks)
    pre_existing_all = pre_existing_holds | pre_existing_blocks

    by_rid: Dict[str, List[Mapping[str, Any]]] = {}
    for ref in group:
        by_rid.setdefault(str(ref["restriction_id"]), []).append(ref)

    phase0_pre_eligible: List[Mapping[str, Any]] = []
    phase1_pre_release: List[Mapping[str, Any]] = []
    transient_rids: List[Tuple[int, str, List[Mapping[str, Any]]]] = []
    phase2_persist_create: List[Mapping[str, Any]] = []
    phase3_remaining: List[Mapping[str, Any]] = []

    for rid in sorted(by_rid):
        items = by_rid[rid]
        if rid in pre_existing_all:
            eligs = [r for r in items if str(r["event_type"]) == "eligible"]
            rels = [r for r in items if str(r["event_type"]) == "release"]
            others = [r for r in items if str(r["event_type"]) not in ("eligible", "release")]
            phase0_pre_eligible.extend(eligs)
            phase1_pre_release.extend(rels)
            phase3_remaining.extend(others)
            continue

        creates = [r for r in items if str(r["event_type"]) in ("hold_on", "block_out")]
        eligs = [r for r in items if str(r["event_type"]) == "eligible"]
        rels = [r for r in items if str(r["event_type"]) == "release"]
        others = [r for r in items if str(r["event_type"]) not in ("hold_on", "block_out", "eligible", "release")]
        if creates and rels:
            min_amt = min(
                (int(r["amount"]) for r in creates if isinstance(r.get("amount"), int) and not isinstance(r.get("amount"), bool)),
                default=0,
            )
            transient_rids.append((min_amt, rid, creates + eligs + rels + others))
        elif creates:
            phase2_persist_create.extend(creates)
            phase3_remaining.extend(eligs + others)
        else:
            phase3_remaining.extend(items)

    transient_rids.sort(key=lambda t: (t[0], t[1]))
    phase1_5_transient: List[Mapping[str, Any]] = []
    for _amt, _rid, seq in transient_rids:
        phase1_5_transient.extend(seq)

    return phase0_pre_eligible + phase1_pre_release + phase1_5_transient + phase2_persist_create + phase3_remaining


def _is_group_order_sensitive(
    group: Sequence[Mapping[str, Any]],
    base_state: _RefReplayState,
    canonical_after: _RefReplayState,
    balance: int,
    rec_id: str,
) -> bool:
    rev_state = base_state.copy()
    try:
        _apply_ref_sequence(list(reversed(group)), rev_state, balance, rec_id)
    except ValidationError:
        return True
    return rev_state.snapshot() != canonical_after.snapshot()


def derive_active_restrictions_from_event_refs(
    event_refs: Sequence[Mapping[str, Any]],
    close_tick: int,
    balance: int,
    rec_id: str,
) -> Optional[ActiveRestrictionsSummary]:
    """Replay finalized pre-close event_references using canonical ordering and state-machine rules (G1, H1).

    Returns None if any non-excluded pre-close event reference is not yet finalized.
    """
    pre_active: List[Tuple[int, Optional[Tuple[int, int, int]], int, Mapping[str, Any]]] = []
    seen_order_keys: Set[Tuple[str, Tuple[int, int, int]]] = set()
    for idx, ref in enumerate(event_refs):
        if not isinstance(ref, Mapping):
            raise ValidationError(f"{rec_id}: event_references[{idx}] must be an object")
        e_eff = _require_nonneg_or_signed_int(ref.get("effective_tick"), f"{rec_id}.event_references[{idx}].effective_tick")
        order_key = extract_order_key_from_mapping(ref, context=f"{rec_id}.event_references[{idx}]")
        if order_key is not None:
            src_key = (str(ref.get("source", "")), order_key)
            if src_key in seen_order_keys:
                raise ValidationError(
                    f"{rec_id}: event_references[{idx}] duplicate ordering key {order_key} in source {src_key[0]!r}"
                )
            seen_order_keys.add(src_key)
        if e_eff > close_tick:
            continue
        if ref.get("excluded_from_replay") is True:
            continue
        e_fin = str(ref.get("finality_status", "unknown"))
        if e_fin == "reverted":
            continue
        if e_fin != "finalized":
            return None
        eid = _require_nonneg_or_signed_int(ref.get("event_id"), f"{rec_id}.event_references[{idx}].event_id")
        pre_active.append((e_eff, order_key, eid, ref))

    by_tick: Dict[int, List[Tuple[int, Optional[Tuple[int, int, int]], int, Mapping[str, Any]]]] = {}
    for item in pre_active:
        by_tick.setdefault(item[0], []).append(item)

    state = _RefReplayState(
        active_holds={},
        active_blocks=set(),
        eligible_blocks=set(),
        retired_holds=set(),
        retired_blocks=set(),
        all_created=set(),
        attr_by_rid={},
    )
    order_scope = "canonical_order_verified"

    for tick in sorted(by_tick):
        group_items = sorted(by_tick[tick], key=lambda it: canonical_event_sort_key(it[0], it[1], it[2]))
        group_keys = [it[1] for it in group_items]
        group_refs = [it[3] for it in group_items]

        if len(group_refs) == 1 or all(k is not None for k in group_keys):
            _apply_ref_sequence(group_refs, state, balance, rec_id)
        elif any(k is not None for k in group_keys):
            # Mixed keys: replay strictly in canonical order; reject any error; flag order-sensitivity if present.
            base = state.copy()
            _apply_ref_sequence(group_refs, state, balance, rec_id)
            if _is_group_order_sensitive(group_refs, base, state, balance, rec_id):
                if order_scope == "canonical_order_verified":
                    order_scope = "partial_same_tick_order_keys"
        else:
            # Legacy same-tick refs lacking persisted order keys.
            base = state.copy()
            canon_state = state.copy()
            try:
                _apply_ref_sequence(group_refs, canon_state, balance, rec_id)
            except ValidationError as canon_exc:
                alt_refs = _legacy_feasible_same_tick_order(group_refs, base)
                alt_state = base.copy()
                try:
                    _apply_ref_sequence(alt_refs, alt_state, balance, rec_id)
                except ValidationError:
                    raise canon_exc from None
                state = alt_state
                order_scope = "legacy_missing_same_tick_order_keys"
            else:
                state = canon_state
                if _is_group_order_sensitive(group_refs, base, state, balance, rec_id):
                    if order_scope == "canonical_order_verified":
                        order_scope = "missing_same_tick_order_keys"

    attributed_holds: Dict[str, int] = {}
    unattributed_holds_total = 0
    for rid, hold_amt in sorted(state.active_holds.items()):
        if rid in state.attr_by_rid:
            cid = state.attr_by_rid[rid]
            attributed_holds[cid] = attributed_holds.get(cid, 0) + hold_amt
        else:
            unattributed_holds_total += hold_amt

    attributed_blocks: Dict[str, str] = {}
    unattributed_blocks: List[str] = []
    for rid in sorted(state.active_blocks):
        if rid in state.attr_by_rid:
            attributed_blocks[rid] = state.attr_by_rid[rid]
        else:
            unattributed_blocks.append(rid)

    return ActiveRestrictionsSummary(
        active_holds=dict(sorted(state.active_holds.items())),
        active_blocks=tuple(sorted(state.active_blocks)),
        attributed_holds_by_customer=dict(sorted(attributed_holds.items())),
        unattributed_holds_total=unattributed_holds_total,
        attributed_blocks=dict(sorted(attributed_blocks.items())),
        unattributed_blocks=tuple(unattributed_blocks),
        order_verification_scope=order_scope,
    )


def _require_nonneg_or_signed_int(val: Any, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"{label} must be an integer (not bool/float/str/null), got {type(val).__name__} ({val!r})")
    return val


def _require_nonneg_int_val(val: Any, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"{label} must be an integer (not bool/float/str/null), got {type(val).__name__} ({val!r})")
    if val < 0:
        raise ValidationError(f"{label} must be >= 0, got {val}")
    return val


def effective_determination(record: Mapping[str, Any]) -> Any:
    """Return the currently effective determination of a linked exception record (D3)."""
    disp = record["disposition_and_corrections"]
    amended = disp.get("amended_determination")
    return amended if amended is not None else disp.get("initial_determination")


def validate_determination_value(val: Any, bal: int, field_label: str) -> None:
    """Validate that a determination value is a strict int within [0, bal] or a recognized string state."""
    if isinstance(val, bool):
        raise ValidationError(f"{field_label}: boolean value {val!r} is not a valid determination")
    if isinstance(val, int):
        if val < 0 or val > bal:
            raise ValidationError(
                f"{field_label}: integer determination ({val}) out of balance range [0, {bal}]"
            )
        return
    if isinstance(val, str):
        if val not in VALID_STRING_DETERMINATIONS:
            raise ValidationError(
                f"{field_label}: invalid string determination {val!r}; "
                f"expected one of {sorted(VALID_STRING_DETERMINATIONS)}"
            )
        return
    raise ValidationError(f"{field_label}: unsupported determination type {type(val).__name__} ({val!r})")


def validate_quantity_invariants(
    qty: Mapping[str, Any],
    rec_id: str,
) -> Tuple[int, Optional[int], int, Optional[int], Optional[Tuple[int, int]], Optional[Dict[str, Tuple[int, int]]]]:
    """Validate basic ranges and null/zero semantics for B, A, Q, U, [L, H], and customer_bounds."""
    bal = _require_nonneg_int_val(qty["position_balance"], f"{rec_id}.position_balance")

    aff: Optional[int] = None
    if qty["affected_quantity"] is not None:
        aff = _require_nonneg_int_val(qty["affected_quantity"], f"{rec_id}.affected_quantity")
        if aff > bal:
            raise ValidationError(f"{rec_id}: affected_quantity ({aff}) > position_balance ({bal})")

    qur = _require_nonneg_int_val(qty["quantity_under_review"], f"{rec_id}.quantity_under_review")
    if qur > bal:
        raise ValidationError(f"{rec_id}: quantity_under_review ({qur}) > position_balance ({bal})")

    unalloc: Optional[int] = None
    if qty["unallocated_portion"] is not None:
        unalloc = _require_nonneg_int_val(qty["unallocated_portion"], f"{rec_id}.unallocated_portion")
        if unalloc > bal:
            raise ValidationError(f"{rec_id}: unallocated_portion ({unalloc}) > position_balance ({bal})")

    bounds_tuple: Optional[Tuple[int, int]] = None
    if qty["capacity_bounds"] is not None:
        raw_bounds = qty["capacity_bounds"]
        if not isinstance(raw_bounds, list) or len(raw_bounds) != 2:
            raise ValidationError(f"{rec_id}: capacity_bounds must be a 2-element list, got {raw_bounds!r}")
        lo = _require_nonneg_int_val(raw_bounds[0], f"{rec_id}.capacity_bounds[0]")
        hi = _require_nonneg_int_val(raw_bounds[1], f"{rec_id}.capacity_bounds[1]")
        if lo > hi or hi > bal:
            raise ValidationError(f"{rec_id}: invalid capacity_bounds {raw_bounds} for balance {bal}")
        bounds_tuple = (lo, hi)

    cust_bounds_map: Optional[Dict[str, Tuple[int, int]]] = None
    raw_cb = qty.get("customer_bounds")
    if raw_cb is not None:
        if not isinstance(raw_cb, Mapping) or not raw_cb:
            raise ValidationError(f"{rec_id}: customer_bounds must be a non-empty object when non-null")
        parsed_cb: Dict[str, Tuple[int, int]] = {}
        for cid, pair in raw_cb.items():
            if not isinstance(cid, str) or not cid.strip():
                raise ValidationError(f"{rec_id}: customer_bounds contains blank customer key {cid!r}")
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValidationError(f"{rec_id}: customer_bounds[{cid!r}] must be a 2-element list, got {pair!r}")
            clo = _require_nonneg_int_val(pair[0], f"{rec_id}.customer_bounds[{cid!r}][0]")
            chi = _require_nonneg_int_val(pair[1], f"{rec_id}.customer_bounds[{cid!r}][1]")
            if clo > chi or chi > bal:
                raise ValidationError(
                    f"{rec_id}: invalid customer_bounds[{cid!r}]={pair} for balance {bal}"
                )
            parsed_cb[cid] = (clo, chi)
        cust_bounds_map = parsed_cb

    return bal, aff, qur, unalloc, bounds_tuple, cust_bounds_map


def _parse_customer_balances_map(raw: Any, bal: int, label: str) -> Optional[Dict[str, int]]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or not raw:
        raise ValidationError(f"{label} must be a non-empty object when non-null")
    out: Dict[str, int] = {}
    for cid, cbal in raw.items():
        if not isinstance(cid, str) or not cid.strip():
            raise ValidationError(f"{label} contains blank customer key {cid!r}")
        out[cid] = _require_nonneg_int_val(cbal, f"{label}[{cid!r}]")
    if sum(out.values()) > bal:
        raise ValidationError(f"{label}: sum of customer_balances ({sum(out.values())}) exceeds position_balance ({bal})")
    return dict(sorted(out.items()))


def validate_allocation_invariants(
    *,
    rec_id: str,
    scope: str,
    aff: Optional[int],
    unalloc: Optional[int],
    bounds: Optional[Tuple[int, int]],
    cust_bounds: Optional[Dict[str, Tuple[int, int]]],
) -> bool:
    """Validate unallocated_portion subset and omnibus context rules (E1, D3-A).

    Returns True when the record carries an omnibus allocation context.
    """
    is_omnibus = (cust_bounds is not None) or (scope in OMNIBUS_SCOPES)

    # Universal subset invariant: unallocated_portion (U) is a subset of confirmed restricted total (A).
    if aff is not None and unalloc is not None and unalloc > aff:
        raise ValidationError(
            f"{rec_id}: unallocated_portion ({unalloc}) exceeds confirmed affected_quantity ({aff})"
        )

    # Positive U is only meaningful in an omnibus / shared-wallet allocation context.
    if unalloc is not None and unalloc > 0 and not is_omnibus:
        raise ValidationError(
            f"{rec_id}: positive unallocated_portion ({unalloc}) is invalid without omnibus context "
            f"(scope={scope!r}, customer_bounds=None)"
        )

    # Customer bounds upper/lower sanity checks against wallet feasible capacity upper bound (non-additive upper bounds).
    if cust_bounds is not None and bounds is not None:
        _lo, hi = bounds
        for cid, (_clo, chi) in sorted(cust_bounds.items()):
            if chi > hi:
                raise ValidationError(
                    f"{rec_id}: customer_bounds[{cid!r}] upper bound ({chi}) exceeds wallet capacity upper bound ({hi})"
                )
        sum_low = sum(clo for clo, _chi in cust_bounds.values())
        if sum_low > hi:
            raise ValidationError(
                f"{rec_id}: sum of customer lower bounds ({sum_low}) exceeds wallet capacity upper bound ({hi})"
            )

    return is_omnibus


def validate_quantity_feasibility(
    *,
    rec_id: str,
    bal: int,
    aff: Optional[int],
    unalloc: Optional[int],
    bounds: Optional[Tuple[int, int]],
    eff_det: Any,
    cust_bounds: Optional[Dict[str, Tuple[int, int]]],
    cust_bounds_coverage: Optional[str] = None,
    record_customer_balances: Optional[Dict[str, int]] = None,
    position_customer_balances: Optional[Mapping[str, int]] = None,
    attributed_holds_by_customer: Optional[Mapping[str, int]] = None,
    unattributed_holds_total: Optional[int] = None,
    has_active_block: bool = False,
    has_unattributed_block: bool = False,
) -> None:
    """Validate joint mathematical feasibility of wallet capacity, active attributed holds, and customer bounds (F1, G1, H3).

    Feasible-interval containment contract:
    When capacity_bounds = [L, H] is present, there MUST exist at least one integer
    wallet capacity C in [L, H] and integer per-customer capacities x_i in [l_i, h_i]
    simultaneously satisfying all known constraints:
      - 0 <= C <= B
      - C == eff_det (when eff_det is an int), or C == 0 (when wallet-blocked / active block)
      - C == B - A (when confirmed restricted total A is non-null)
      - C <= B - U (when unallocated restricted subset U is non-null, even if A is null)
      - C <= B - (sum(h_i) + max(h_unattr, U)) (when net active finalized holds are known;
        attributed holds are disjoint from U while h_unattr is already included in U)
      - 0 <= l_i <= h_i <= min(H, b_i - h_i) for every customer i with known balance b_i and attributed hold h_i
      - sum(l_i) <= C <= sum(h_i) + rem_r (where rem_r is post-hold balance of omitted customers).
    """
    if cust_bounds_coverage is not None and cust_bounds_coverage not in ("complete", "partial"):
        raise ValidationError(
            f"{rec_id}: invalid customer_bounds_coverage {cust_bounds_coverage!r}; expected 'complete' or 'partial'"
        )
    if cust_bounds is None and cust_bounds_coverage is not None:
        raise ValidationError(
            f"{rec_id}: customer_bounds_coverage={cust_bounds_coverage!r} requires non-null customer_bounds"
        )

    # 1. Intersect all wallet-level capacity constraints into [c_lo, c_hi]
    c_lo, c_hi = 0, bal
    if bounds is not None:
        lo, hi = bounds
        c_lo = max(c_lo, lo)
        c_hi = min(c_hi, hi)

    if isinstance(eff_det, int):
        c_lo = max(c_lo, eff_det)
        c_hi = min(c_hi, eff_det)
    elif eff_det in ("WALLET_BLOCKED_ATTRIBUTED", "WALLET_BLOCKED_UNATTRIBUTED"):
        c_lo = max(c_lo, 0)
        c_hi = min(c_hi, 0)

    if aff is not None:
        exact_c = bal - aff
        if bounds is not None and not (bounds[0] <= exact_c <= bounds[1]):
            raise ValidationError(
                f"{rec_id}: infeasible capacity_bounds [{bounds[0]}, {bounds[1]}]; "
                f"confirmed affected_quantity ({aff}) with position_balance ({bal}) requires capacity {exact_c}"
            )
        c_lo = max(c_lo, exact_c)
        c_hi = min(c_hi, exact_c)

    if unalloc is not None:
        max_cap_from_u = bal - unalloc
        if bounds is not None and bounds[0] > max_cap_from_u:
            raise ValidationError(
                f"{rec_id}: infeasible unallocated_portion ({unalloc}) with capacity_bounds [{bounds[0]}, {bounds[1]}] "
                f"and position_balance ({bal}): L + U ({bounds[0] + unalloc}) > B ({bal})"
            )
        c_hi = min(c_hi, max_cap_from_u)

    # G1/H3: Apply net active finalized restriction constraints (wallet block or attributed/unattributed holds)
    attr_map: Dict[str, int] = {}
    if attributed_holds_by_customer is not None:
        for cid, h_val in attributed_holds_by_customer.items():
            if not isinstance(cid, str) or not cid.strip():
                raise ValidationError(f"{rec_id}: attributed_holds_by_customer contains blank key {cid!r}")
            attr_map[cid] = _require_nonneg_int_val(h_val, f"{rec_id}.attributed_holds[{cid!r}]")
    h_attr_total = sum(attr_map.values())
    h_unattr_total = (
        _require_nonneg_int_val(unattributed_holds_total, f"{rec_id}.unattributed_holds_total")
        if unattributed_holds_total is not None
        else 0
    )
    h_active_total = h_attr_total + h_unattr_total

    if has_active_block:
        c_hi = min(c_hi, 0)
        if has_unattributed_block and bal > 0 and unalloc == 0:
            raise ValidationError(
                f"{rec_id}: infeasible unallocated_portion (0) with active unattributed wallet-wide block and balance {bal}"
            )
    elif h_active_total > 0:
        if h_active_total > bal:
            raise ValidationError(
                f"{rec_id}: infeasible active holds ({h_active_total}) exceed position_balance ({bal})"
            )
        c_hi = min(c_hi, bal - h_active_total)
        if aff is not None and h_active_total > aff:
            raise ValidationError(
                f"{rec_id}: infeasible active holds ({h_active_total}) exceed confirmed affected_quantity ({aff})"
            )
        if unalloc is not None and h_unattr_total > unalloc:
            raise ValidationError(
                f"{rec_id}: infeasible unattributed active holds ({h_unattr_total}) exceed unallocated_portion ({unalloc})"
            )
        if aff is not None and unalloc is not None and h_attr_total + unalloc > aff:
            raise ValidationError(
                f"{rec_id}: infeasible attributed active holds ({h_attr_total}) + unallocated_portion ({unalloc}) "
                f"exceed confirmed affected_quantity ({aff})"
            )
        if unalloc is not None:
            # Disjoint union: attributed holds and declared unallocated portion U do not overlap,
            # while h_unattr_total <= unalloc is already included inside U (never double-counted).
            joint_restricted_min = h_attr_total + unalloc
            if joint_restricted_min > bal:
                raise ValidationError(
                    f"{rec_id}: infeasible attributed active holds ({h_attr_total}) + unallocated_portion ({unalloc}) "
                    f"exceed position_balance ({bal})"
                )
            max_cap_from_joint = bal - joint_restricted_min
            if bounds is not None and bounds[0] > max_cap_from_joint:
                raise ValidationError(
                    f"{rec_id}: infeasible capacity_bounds [{bounds[0]}, {bounds[1]}] with attributed active holds "
                    f"({h_attr_total}), unallocated_portion ({unalloc}), and position_balance ({bal}): "
                    f"L + H_attributed + U ({bounds[0] + joint_restricted_min}) > B ({bal})"
                )
            c_hi = min(c_hi, max_cap_from_joint)

    if c_lo > c_hi:
        raise ValidationError(
            f"{rec_id}: infeasible wallet capacity constraints (empty intersection [{c_lo}, {c_hi}]) "
            f"for balance={bal}, affected_quantity={aff}, unallocated_portion={unalloc}, capacity_bounds={bounds}"
        )

    # 2. Cross-check customer_balances and customer_bounds_coverage (if present / externally known)
    if record_customer_balances is not None:
        if cust_bounds is not None:
            missing_keys = sorted(set(cust_bounds) - set(record_customer_balances))
            if missing_keys:
                raise ValidationError(
                    f"{rec_id}: customer_bounds references customer(s) absent from customer_balances: {missing_keys}"
                )
            covered_sum = sum(record_customer_balances[cid] for cid in cust_bounds)
            if cust_bounds_coverage == "complete" and covered_sum != bal:
                raise ValidationError(
                    f"{rec_id}: customer_bounds_coverage='complete' contradicts sum(customer_balances)={covered_sum} != position_balance={bal}"
                )
            if cust_bounds_coverage == "partial" and covered_sum >= bal:
                raise ValidationError(
                    f"{rec_id}: customer_bounds_coverage='partial' contradicts covered customer balances ({covered_sum}) == position_balance ({bal})"
                )

    pos_cbals: Optional[Dict[str, int]] = None
    if position_customer_balances is not None:
        pos_cbals = _parse_customer_balances_map(position_customer_balances, bal, f"{rec_id}.position.customer_balances")
        if pos_cbals is not None and sum(pos_cbals.values()) != bal:
            raise ValidationError(
                f"{rec_id}: authoritative position customer_balances sum ({sum(pos_cbals.values())}) != position_balance ({bal})"
            )
        if record_customer_balances is not None and pos_cbals is not None and record_customer_balances != pos_cbals:
            raise ValidationError(
                f"{rec_id}: record customer_balances {record_customer_balances} does not match authoritative position customer_balances {pos_cbals}"
            )

    if cust_bounds is None:
        return

    # 3. Customer-level capacity feasibility (including G1 active attributed holds & blocks)
    if has_active_block:
        for cid, pair in sorted(cust_bounds.items()):
            if pair != (0, 0):
                raise ValidationError(
                    f"{rec_id}: infeasible customer_bounds[{cid!r}]={list(pair)} with active wallet-wide block (must be [0, 0])"
                )
        return

    effective_cbals: Optional[Dict[str, int]] = pos_cbals if pos_cbals is not None else record_customer_balances
    if effective_cbals is not None:
        unknown_cids = sorted(set(cust_bounds) - set(effective_cbals))
        if unknown_cids:
            raise ValidationError(
                f"{rec_id}: customer_bounds references unknown customer(s): {unknown_cids}"
            )
        unknown_attr_cids = sorted(set(attr_map) - set(effective_cbals))
        if unknown_attr_cids:
            raise ValidationError(
                f"{rec_id}: attributed hold references unknown customer(s): {unknown_attr_cids}"
            )
        for cid, h_val in sorted(attr_map.items()):
            if h_val > effective_cbals[cid]:
                raise ValidationError(
                    f"{rec_id}: infeasible attributed hold ({h_val}) exceeds customer {cid!r} balance ({effective_cbals[cid]})"
                )
        covered_bal = sum(effective_cbals[cid] for cid in cust_bounds)
        rem_bal = bal - covered_bal
        if pos_cbals is not None:
            if cust_bounds_coverage == "complete" and rem_bal != 0:
                raise ValidationError(
                    f"{rec_id}: forged customer_bounds_coverage='complete'; omitted customer balance is {rem_bal}"
                )
            if cust_bounds_coverage == "partial" and rem_bal == 0:
                raise ValidationError(
                    f"{rec_id}: forged customer_bounds_coverage='partial'; customer_bounds already covers full balance {bal}"
                )
        h_omitted = sum(h_val for cid, h_val in attr_map.items() if cid not in cust_bounds)
        if h_omitted > rem_bal:
            raise ValidationError(
                f"{rec_id}: infeasible omitted attributed holds ({h_omitted}) exceed omitted customer balance ({rem_bal})"
            )
        rem_r = rem_bal - h_omitted
        for cid, (_clo, chi) in sorted(cust_bounds.items()):
            cbal = effective_cbals[cid]
            if chi > cbal:
                raise ValidationError(
                    f"{rec_id}: customer_bounds[{cid!r}] upper bound ({chi}) exceeds customer balance ({cbal})"
                )
            h_i = attr_map.get(cid, 0)
            r_i = cbal - h_i
            if chi > r_i:
                raise ValidationError(
                    f"{rec_id}: infeasible customer_bounds[{cid!r}] upper bound ({chi}) exceeds "
                    f"post-attributed-hold capacity ({r_i} = balance {cbal} - attributed_hold {h_i})"
                )
        sum_l = sum(clo for clo, _chi in cust_bounds.values())
        c_star = max(c_lo, sum_l, max((clo for clo, _ in cust_bounds.values()), default=0))
        if c_star > c_hi:
            raise ValidationError(
                f"{rec_id}: infeasible customer_bounds for wallet capacity [{c_lo}, {c_hi}] "
                f"(sum_low={sum_l}, min_required={c_star})"
            )
        max_sum = (
            sum(
                min(chi, effective_cbals[cid] - attr_map.get(cid, 0), c_star)
                for cid, (_clo, chi) in cust_bounds.items()
            )
            + min(rem_r, c_star)
        )
        if c_star > max_sum:
            raise ValidationError(
                f"{rec_id}: infeasible customer_bounds for wallet capacity [{c_lo}, {c_hi}] "
                f"(sum_low={sum_l}, max_assignable={max_sum}, uncovered_post_hold={rem_r}, target={c_star})"
            )
    else:
        # Backward compatibility for sparse legacy records lacking customer_balances:
        # omitted coverage defaults to "complete" (rem_bal=0), because legacy generators always emitted complete customer sets.
        rem_bal = bal if cust_bounds_coverage == "partial" else 0
        sum_l = sum(clo for clo, _chi in cust_bounds.values())
        c_star = max(c_lo, sum_l, max((clo for clo, _ in cust_bounds.values()), default=0))
        if c_star > c_hi:
            raise ValidationError(
                f"{rec_id}: infeasible customer_bounds for wallet capacity [{c_lo}, {c_hi}] "
                f"(sum_low={sum_l}, min_required={c_star})"
            )
        max_sum = sum(min(chi, c_star) for _clo, chi in cust_bounds.values()) + min(rem_bal, c_star)
        if c_star > max_sum:
            raise ValidationError(
                f"{rec_id}: infeasible customer_bounds for wallet capacity [{c_lo}, {c_hi}] "
                f"(sum_low={sum_l}, max_assignable={max_sum}, uncovered_balance={rem_bal}, target={c_star})"
            )


def validate_capacity_invariants(
    *,
    rec_id: str,
    bal: int,
    cap: int,
    aff: Optional[int],
    unalloc: Optional[int],
    bounds: Optional[Tuple[int, int]],
) -> None:
    """Validate resolved numeric ordinary transfer capacity C unconditionally (E2, D3-B/C)."""
    if cap < 0 or cap > bal:
        raise ValidationError(f"{rec_id}: capacity ({cap}) out of balance range [0, {bal}]")
    if bounds is None:
        raise ValidationError(f"{rec_id}: numeric effective determination ({cap}) requires non-null capacity_bounds")
    lo, hi = bounds
    if not (lo <= cap <= hi):
        raise ValidationError(
            f"{rec_id}: effective determination ({cap}) inconsistent with capacity_bounds [{lo}, {hi}]"
        )
    if unalloc is not None and unalloc != 0:
        raise ValidationError(
            f"{rec_id}: numeric effective determination ({cap}) requires unallocated_portion=0 or null, got {unalloc}"
        )
    # Unconditional conservation invariant whenever both A and C are known (no bypass via positive U!).
    if aff is not None and (aff + cap != bal):
        raise ValidationError(
            f"{rec_id}: affected_quantity ({aff}) + effective_determination ({cap}) != position_balance ({bal})"
        )


def validate_effective_determination(
    *,
    rec_id: str,
    status: str,
    eff_det: Any,
    escalation_required: bool,
    is_omnibus: bool,
    bal: int,
    aff: Optional[int],
    qur: int,
    unalloc: Optional[int],
    bounds: Optional[Tuple[int, int]],
    cust_bounds: Optional[Dict[str, Tuple[int, int]]],
) -> None:
    """Validate alignment between record status, effective determination, escalation, and quantities."""
    # Non-AMENDED status must align with effective_determination
    if status == "UNKNOWN" and eff_det != "UNKNOWN":
        raise ValidationError(f"{rec_id}: UNKNOWN record determination must be 'UNKNOWN', got {eff_det!r}")
    if status == "RESOLVED" and not (isinstance(eff_det, int) or eff_det == "WALLET_BLOCKED_ATTRIBUTED"):
        raise ValidationError(
            f"{rec_id}: RESOLVED record determination must be an integer capacity or 'WALLET_BLOCKED_ATTRIBUTED', got {eff_det!r}"
        )
    if status == "UNALLOCATED" and eff_det != "UNALLOCATED":
        raise ValidationError(f"{rec_id}: UNALLOCATED record determination must be 'UNALLOCATED', got {eff_det!r}")
    if status == "WALLET_BLOCKED_UNATTRIBUTED" and eff_det != "WALLET_BLOCKED_UNATTRIBUTED":
        raise ValidationError(
            f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED record determination must match status, got {eff_det!r}"
        )

    # Uniform effective-determination invariants applied to ALL statuses (including AMENDED!)
    if isinstance(eff_det, int):
        validate_capacity_invariants(
            rec_id=rec_id,
            bal=bal,
            cap=eff_det,
            aff=aff,
            unalloc=unalloc,
            bounds=bounds,
        )
    elif eff_det == "UNKNOWN":
        if not escalation_required:
            raise ValidationError(f"{rec_id}: UNKNOWN determination must set escalation_required=True")
        if bounds is not None:
            raise ValidationError(f"{rec_id}: UNKNOWN determination must have null capacity_bounds")
    elif eff_det == "UNALLOCATED":
        if not escalation_required:
            raise ValidationError(f"{rec_id}: UNALLOCATED determination must set escalation_required=True")
        if not is_omnibus:
            raise ValidationError(f"{rec_id}: UNALLOCATED determination requires omnibus context")
        if bounds is None:
            raise ValidationError(f"{rec_id}: UNALLOCATED determination must have non-null capacity_bounds")
        if unalloc is None or unalloc <= 0:
            raise ValidationError(
                f"{rec_id}: UNALLOCATED determination must have positive unallocated_portion, got {unalloc!r}"
            )
        if qur < unalloc:
            raise ValidationError(
                f"{rec_id}: UNALLOCATED quantity_under_review ({qur}) < unallocated_portion ({unalloc})"
            )
    elif eff_det == "WALLET_BLOCKED_UNATTRIBUTED":
        if not escalation_required:
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED determination must set escalation_required=True"
            )
        if not is_omnibus:
            raise ValidationError(f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED determination requires omnibus context")
        if bounds != (0, 0):
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED determination requires capacity_bounds=[0, 0], got {bounds}"
            )
        if aff is not None and aff != bal:
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED affected_quantity ({aff}) must equal position_balance ({bal})"
            )
        if bal > 0 and (unalloc is None or unalloc <= 0):
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED with positive balance ({bal}) requires positive unallocated_portion, got {unalloc!r}"
            )
        if unalloc is not None and qur < unalloc:
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED quantity_under_review ({qur}) < unallocated_portion ({unalloc})"
            )
        if cust_bounds is not None:
            for cid, pair in sorted(cust_bounds.items()):
                if pair != (0, 0):
                    raise ValidationError(
                        f"{rec_id}: WALLET_BLOCKED_UNATTRIBUTED customer_bounds[{cid!r}] must be [0, 0], got {list(pair)}"
                    )
    elif eff_det == "WALLET_BLOCKED_ATTRIBUTED":
        if not is_omnibus:
            raise ValidationError(f"{rec_id}: WALLET_BLOCKED_ATTRIBUTED determination requires omnibus context")
        if bounds != (0, 0):
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_ATTRIBUTED determination requires capacity_bounds=[0, 0], got {bounds}"
            )
        if unalloc is not None and unalloc != 0:
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_ATTRIBUTED requires unallocated_portion=0 or null, got {unalloc!r}"
            )
        if aff is not None and aff != bal:
            raise ValidationError(
                f"{rec_id}: WALLET_BLOCKED_ATTRIBUTED affected_quantity ({aff}) must equal position_balance ({bal})"
            )
        if cust_bounds is not None:
            for cid, pair in sorted(cust_bounds.items()):
                if pair != (0, 0):
                    raise ValidationError(
                        f"{rec_id}: WALLET_BLOCKED_ATTRIBUTED customer_bounds[{cid!r}] must be [0, 0], got {list(pair)}"
                    )


def validate_record_quantities_and_determination(
    record: Mapping[str, Any],
    *,
    position_customer_balances: Optional[Mapping[str, int]] = None,
) -> Any:
    """Validate all quantity, allocation, status-linkage, feasibility, and effective-determination invariants."""
    qty = record["quantity_and_scope"]
    disp = record["disposition_and_corrections"]
    rec_id = str(disp["record_id"])
    scope = str(qty["scope"])

    bal, aff, qur, unalloc, bounds_tuple, cust_bounds = validate_quantity_invariants(qty, rec_id)
    rec_cbals = _parse_customer_balances_map(qty.get("customer_balances"), bal, f"{rec_id}.customer_balances")
    cov_mode = qty.get("customer_bounds_coverage")
    if cov_mode is not None and not isinstance(cov_mode, str):
        raise ValidationError(f"{rec_id}: customer_bounds_coverage must be a string, got {type(cov_mode).__name__}")

    is_omnibus = validate_allocation_invariants(
        rec_id=rec_id,
        scope=scope,
        aff=aff,
        unalloc=unalloc,
        bounds=bounds_tuple,
        cust_bounds=cust_bounds,
    )

    status = disp["status"]
    init_det = disp["initial_determination"]
    amended_det = disp.get("amended_determination")
    validate_determination_value(init_det, bal, f"{rec_id}.initial_determination")
    if amended_det is not None:
        validate_determination_value(amended_det, bal, f"{rec_id}.amended_determination")

    if status == "AMENDED":
        if not disp.get("prior_record_id"):
            raise ChainIntegrityError(f"{rec_id}: AMENDED record must link prior_record_id")
        if not disp.get("amendment_reason") or not str(disp["amendment_reason"]).strip():
            raise ChainIntegrityError(f"{rec_id}: AMENDED record must include non-empty amendment_reason")
        if amended_det is None:
            raise ValidationError(f"{rec_id}: AMENDED record must include non-null amended_determination")
    else:
        if amended_det is not None:
            raise ChainIntegrityError(
                f"{rec_id}: non-AMENDED record (status={status!r}) cannot carry amended_determination={amended_det!r}"
            )
        if disp.get("prior_record_id") is not None:
            raise ChainIntegrityError(
                f"{rec_id}: non-AMENDED record (status={status!r}) cannot link prior_record_id={disp['prior_record_id']!r}"
            )

    if disp.get("prior_record_id") is not None and disp["prior_record_id"] == rec_id:
        raise ChainIntegrityError(f"{rec_id}: self-reference in prior_record_id rejected")

    eff_det = effective_determination(record)
    escalation = disp["escalation_required"]
    if not isinstance(escalation, bool):
        raise ValidationError(f"{rec_id}: escalation_required must be a boolean")

    validate_effective_determination(
        rec_id=rec_id,
        status=status,
        eff_det=eff_det,
        escalation_required=escalation,
        is_omnibus=is_omnibus,
        bal=bal,
        aff=aff,
        qur=qur,
        unalloc=unalloc,
        bounds=bounds_tuple,
        cust_bounds=cust_bounds,
    )

    prov = record.get("evidence_provenance")
    attr_holds: Optional[Dict[str, int]] = None
    unattr_holds: Optional[int] = None
    has_active_block = False
    has_unattr_block = False
    if (
        is_omnibus
        and isinstance(prov, Mapping)
        and prov.get("coverage_complete_through_C") == "yes"
        and prov.get("coverage_status") == "complete"
        and "AMBIGUOUS_EVENT_ORDER" not in set(prov.get("reason_codes", []))
    ):
        close_ref = record.get("close_reference")
        if isinstance(close_ref, Mapping) and isinstance(close_ref.get("close_tick"), int) and not isinstance(close_ref.get("close_tick"), bool):
            active_summary = derive_active_restrictions_from_event_refs(
                prov.get("event_references", []),
                int(close_ref["close_tick"]),
                bal,
                rec_id,
            )
            if active_summary is not None:
                attr_holds = active_summary.attributed_holds_by_customer
                unattr_holds = active_summary.unattributed_holds_total
                has_active_block = bool(active_summary.active_blocks)
                has_unattr_block = bool(active_summary.unattributed_blocks)

    validate_quantity_feasibility(
        rec_id=rec_id,
        bal=bal,
        aff=aff,
        unalloc=unalloc,
        bounds=bounds_tuple,
        eff_det=eff_det,
        cust_bounds=cust_bounds,
        cust_bounds_coverage=cov_mode,
        record_customer_balances=rec_cbals,
        position_customer_balances=position_customer_balances,
        attributed_holds_by_customer=attr_holds,
        unattributed_holds_total=unattr_holds,
        has_active_block=has_active_block,
        has_unattributed_block=has_unattr_block,
    )
    return eff_det
