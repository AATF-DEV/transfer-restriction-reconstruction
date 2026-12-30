"""Unified single-query historical transfer-restriction reconstruction API."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import ChainIntegrityError, InputContractError
from .omnibus import compute_omnibus_details
from .ordering import detect_same_tick_ties
from .state_machine import has_order_sensitive_tie, replay_events
from .types import (
    REASON_AMBIGUOUS_EVENT_ORDER,
    REASON_CONFLICTING_EVIDENCE,
    REASON_MISSING_CONFIRMATION_TIME,
    REASON_MISSING_HISTORY,
    REASON_PENDING_FINALITY,
    REASON_UNRESOLVED_ALLOCATION,
    VALID_ORDERING_MODES,
    AmendmentSummary,
    EvidenceBundle,
    OmnibusDetails,
    PositionSpec,
    ReconstructionResult,
    ReplayState,
    VisibleEvent,
    VisibleEvidenceView,
    position_scope_key,
    record_scope_key,
    require_int,
    sort_unique_reasons,
)
from .visibility import build_visible_view


def _infer_scope(
    pre_close: Tuple[VisibleEvent, ...],
    replay_state: Optional[ReplayState],
    *,
    is_omnibus: bool,
    finality_status: str,
    is_known: bool,
) -> str:
    """Derive exception scope purely from visible evidence (zero case-ID hardcoding)."""
    if finality_status == "reverted":
        return "reorg_reverted"
    if finality_status in ("pending", "conflicting", "missing_confirmation_time"):
        return "pending_finality"
    if not is_known or replay_state is None:
        return "unknown"

    if is_omnibus:
        if replay_state.active_blocks:
            return "omnibus_wallet_block"
        if replay_state.active_holds:
            return "omnibus_partial_hold"
        if any(e.event_type == "block_out" for e in pre_close):
            return "omnibus_wallet_block"
        if any(e.event_type == "hold_on" for e in pre_close):
            return "omnibus_partial_hold"
        return "unrestricted"

    if replay_state.eligible_blocks:
        return "temp_freeze_eligible"
    if replay_state.active_blocks and replay_state.active_holds:
        return "overlapping"
    if replay_state.active_blocks:
        return "wallet_block"
    if replay_state.active_holds:
        return "amount_hold"
    if any(e.event_type == "eligible" for e in pre_close):
        return "temp_freeze_eligible"
    has_block = any(e.event_type == "block_out" for e in pre_close)
    has_hold = any(e.event_type == "hold_on" for e in pre_close)
    if has_block and has_hold:
        return "overlapping"
    if has_block:
        return "wallet_block"
    if has_hold:
        return "amount_hold"
    return "unrestricted"


def _compute_finality_summary(
    pre_close: Tuple[VisibleEvent, ...],
    fin_cov_complete: Optional[bool],
    fin_cov_status: str,
) -> str:
    if fin_cov_status == "conflicting":
        return "conflicting"
    statuses = {e.visible_finality_status for e in pre_close}
    if "conflicting" in statuses:
        return "conflicting"
    if "missing_confirmation_time" in statuses:
        return "missing_confirmation_time"
    if "pending" in statuses:
        return "pending"
    if fin_cov_complete is False:
        return "pending"
    if pre_close and all(e.visible_finality_status == "reverted" for e in pre_close):
        return "reverted"
    if pre_close:
        return "finalized"
    if fin_cov_complete is True:
        return "finalized"
    return "unknown"


def _evaluate_amendment(
    position: PositionSpec,
    view: VisibleEvidenceView,
    current_capacity: Optional[int],
    current_status: str,
    finality_status: str,
    cap_bounds: Optional[Tuple[int, int]],
    omnibus: Optional[OmnibusDetails],
    prior_record: Mapping[str, Any],
    *,
    prior_verification_scope: str = "single_prior_record_only_ancestors_not_verified",
    prior_history: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[AmendmentSummary, bool, Tuple[Dict[str, Any], ...]]:
    """Validate (structural + semantic + 6D scope) and diff strictly visible evidence vs prior_record (D2, D3, D5, E4, E5, G5)."""
    from .adapters import get_resource_root
    from .evidence_deltas import compare_visible_evidence, snapshot_from_prior_record, snapshot_from_view
    from .records import effective_determination, resolve_validated_prior_history
    from .schema_validation import load_schema

    close_at = view.close_at
    as_of = view.as_of
    target_scope = position_scope_key(position, close_at)
    rec_schema = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
    validated_history = resolve_validated_prior_history(
        target_scope,
        as_of,
        prior_record,
        prior_history,
        schema=rec_schema,
        position_customer_balances=position.customer_balances,
    )

    obs_ref = prior_record["observation_time"]
    disp = prior_record["disposition_and_corrections"]
    prior_review = require_int(obs_ref.get("review_tick"), "prior_record.observation_time.review_tick")
    prior_rec_id = str(disp["record_id"])
    prior_det = effective_determination(prior_record)
    prior_status = str(disp["status"])

    prev_snap = snapshot_from_prior_record(
        prior_record,
        close_at,
        prior_history=validated_history or None,
    )
    curr_snap = snapshot_from_view(
        view=view,
        finality_status=finality_status,
        closing_capacity=current_capacity,
        base_status=current_status,
        cap_bounds=cap_bounds,
        omnibus=omnibus,
    )
    delta_report = compare_visible_evidence(prev_snap, curr_snap)

    return (
        AmendmentSummary(
            prior_record_id=prior_rec_id,
            prior_review_tick=prior_review,
            prior_determination=prior_det,
            prior_status=prior_status,
            amendment_reason=delta_report.amendment_reason,
            evidence_delta=delta_report.evidence_delta,
            prior_verification_scope=prior_verification_scope,
            evidence_changes=delta_report.evidence_changes,
        ),
        delta_report.changed,
        delta_report.remaining_unresolved_conflicts,
    )


def reconstruct_position(
    position: PositionSpec,
    close_at: int,
    as_of: int,
    evidence: EvidenceBundle,
    *,
    prior_record: Optional[Mapping[str, Any]] = None,
    ordering_mode: str = "strict",
    finality_policy: Optional[str] = None,
    prior_verification_scope: str = "single_prior_record_only_ancestors_not_verified",
    prior_history: Optional[Sequence[Mapping[str, Any]]] = None,
) -> ReconstructionResult:
    """Reconstruct ordinary transfer capacity at close_at using ONLY evidence visible at as_of."""
    from .evidence_deltas import _conflict_identity_key, collect_prior_unresolved_conflicts
    from .records import resolve_validated_prior_history

    if ordering_mode not in VALID_ORDERING_MODES:
        raise InputContractError(f"Unsupported ordering_mode {ordering_mode!r}")

    c = require_int(close_at, "close_at")
    r = require_int(as_of, "as_of")
    if r < c:
        raise InputContractError(f"as_of ({r}) cannot precede close_at ({c})")

    target_scope = position_scope_key(position, c)
    validated_history = resolve_validated_prior_history(
        target_scope,
        r,
        prior_record,
        prior_history,
        position_customer_balances=position.customer_balances,
    )
    scoped_history_opt: Optional[Sequence[Mapping[str, Any]]] = (
        validated_history if validated_history else None
    )

    effective_policy = finality_policy if finality_policy is not None else evidence.finality_policy
    # Extract prior active AND carried-over unresolved historical conflicts safely (G5, H2, H4)
    prior_conflict_map: Dict[Tuple[str, str, str, str], Mapping[str, Any]] = {}
    if isinstance(prior_record, Mapping):
        prov = prior_record.get("evidence_provenance")
        if isinstance(prov, Mapping) and isinstance(prov.get("active_conflicts"), list):
            for conf in prov["active_conflicts"]:
                if isinstance(conf, Mapping):
                    prior_conflict_map[_conflict_identity_key(conf)] = conf
    for uc in collect_prior_unresolved_conflicts(prior_record, scoped_history_opt):
        uk = _conflict_identity_key(uc)
        if uk not in prior_conflict_map:
            prior_conflict_map[uk] = uc
    prior_conflicts: Tuple[Mapping[str, Any], ...] = tuple(
        prior_conflict_map[k] for k in sorted(prior_conflict_map)
    )
    view = build_visible_view(
        position,
        c,
        r,
        evidence,
        finality_policy=effective_policy,
        prior_conflicts=prior_conflicts,
    )

    reasons: List[str] = list(view.reason_codes)
    needed: List[str] = list(view.evidence_needed)

    # Filter out reverted events before replay (they remain documented in excluded_events).
    active_pre_close = tuple(e for e in view.pre_close_events if e.visible_finality_status != "reverted")
    included_dicts = tuple(e.to_dict() for e in active_pre_close)
    excluded_list: List[Dict[str, Any]] = []
    for ev in view.pre_close_events:
        if ev.visible_finality_status == "reverted":
            excluded_list.append(ev.to_dict())
    for ev in view.post_close_events:
        excluded_list.append(ev.to_dict())
    excluded_dicts = tuple(excluded_list)

    ties = tuple(detect_same_tick_ties(active_pre_close))
    finality_status = _compute_finality_summary(
        view.pre_close_events,
        view.finality_coverage_complete,
        view.finality_coverage_status,
    )

    # Check whether same-tick ties without order_key are order-sensitive in strict mode
    ambiguous_order = False
    if ordering_mode == "strict" and active_pre_close:
        sensitive, amb_ticks = has_order_sensitive_tie(active_pre_close, position.initial_balance)
        if sensitive:
            ambiguous_order = True
            reasons.append(REASON_AMBIGUOUS_EVENT_ORDER)
            needed.append(
                f"Authoritative (block_number, transaction_index, log_index) ordering keys for tied effective tick(s) {amb_ticks}"
            )

    blocking_reasons = {
        REASON_MISSING_HISTORY,
        REASON_PENDING_FINALITY,
        REASON_CONFLICTING_EVIDENCE,
        REASON_AMBIGUOUS_EVENT_ORDER,
        REASON_MISSING_CONFIRMATION_TIME,
    }
    can_resolve_close = (
        view.coverage_complete
        and not ambiguous_order
        and not any(r in blocking_reasons for r in reasons)
        and (view.finality_coverage_complete is not False)
        and finality_status in ("finalized", "reverted", "unknown")
    )
    if finality_status in ("pending", "conflicting", "missing_confirmation_time"):
        can_resolve_close = False

    replay_state: Optional[ReplayState] = None
    if can_resolve_close:
        replay_state = replay_events(
            active_pre_close,
            initial_balance=position.initial_balance,
            position_label=position.position_id,
        )
        closing_cap: Optional[int] = replay_state.ordinary_capacity
        confirmed_restricted: Optional[int] = replay_state.restricted_amount
        qty_under_review = 0
        cap_bounds: Optional[Tuple[int, int]] = (closing_cap, closing_cap)
    else:
        closing_cap = None
        confirmed_restricted = None
        qty_under_review = position.initial_balance
        cap_bounds = None

    omnibus_details: Optional[OmnibusDetails] = None
    if position.customer_balances is not None:
        omnibus_details, omni_reasons, omni_needed = compute_omnibus_details(
            position,
            replay_state,
            active_pre_close,
            is_known=can_resolve_close,
        )
        reasons.extend(omni_reasons)
        needed.extend(omni_needed)
        if omnibus_details.unallocated_restricted_qty is not None and omnibus_details.unallocated_restricted_qty > 0:
            qty_under_review = omnibus_details.unallocated_restricted_qty
            if can_resolve_close:
                confirmed_restricted = (
                    (replay_state.restricted_amount - omnibus_details.unallocated_restricted_qty)
                    if replay_state is not None
                    else 0
                )

    final_reasons = sort_unique_reasons(reasons)
    final_needed = tuple(dict.fromkeys(needed))

    escalation = (not can_resolve_close) or (
        omnibus_details is not None and omnibus_details.mapping_escalation_required
    )
    base_status = "RESOLVED" if can_resolve_close else "UNKNOWN"

    amendment: Optional[AmendmentSummary] = None
    unresolved_hist_conflicts: Tuple[Dict[str, Any], ...] = ()
    final_status = base_status
    if prior_record is not None:
        amendment, changed, unresolved_hist_conflicts = _evaluate_amendment(
            position,
            view,
            closing_cap,
            base_status,
            finality_status,
            cap_bounds,
            omnibus_details,
            prior_record,
            prior_verification_scope=prior_verification_scope,
            prior_history=scoped_history_opt,
        )
        if changed:
            final_status = "AMENDED"

    snap_dict: Optional[Dict[str, Any]] = None
    curr_cap: Optional[int] = None
    if view.current_snapshot is not None:
        s = view.current_snapshot
        curr_cap = s.transfer_capacity
        snap_dict = {
            "at_tick": s.at_tick,
            "observed_tick": s.observed_tick,
            "balance": s.balance,
            "transfer_capacity": s.transfer_capacity,
            "source": s.source,
            "scope": "point_in_time_current_observation_only",
        }

    scope = _infer_scope(
        view.pre_close_events,
        replay_state,
        is_omnibus=position.customer_balances is not None,
        finality_status=finality_status,
        is_known=can_resolve_close,
    )

    # A2: Derive verification_method strictly from explicit policy, never raw future assertions!
    if position.customer_balances is not None:
        v_method = f"bitemporal_omnibus_replay_as_of_{view.as_of}"
    elif effective_policy == "require_assertion":
        v_method = f"bitemporal_finality_replay_as_of_{view.as_of}"
    else:
        v_method = f"bitemporal_replay_as_of_{view.as_of}"

    return ReconstructionResult(
        position_id=position.position_id,
        asset_id=position.asset_id,
        custody_ref=position.custody_ref,
        wallet_address=position.wallet_address or position.custody_ref,
        network=position.network,
        timezone=position.timezone,
        close_label=position.close_label,
        close_at=view.close_at,
        reviewed_at=view.as_of,
        initial_balance=position.initial_balance,
        status=final_status,
        closing_transfer_capacity=closing_cap,
        current_transfer_capacity=curr_cap,
        current_snapshot=snap_dict,
        confirmed_restricted_quantity=confirmed_restricted,
        quantity_under_review=qty_under_review,
        coverage_complete=view.coverage_complete,
        coverage_status=view.coverage_status,
        coverage_observed_tick=view.coverage_observed_tick,
        finality_status=finality_status,
        finality_coverage_complete=view.finality_coverage_complete,
        reason_codes=final_reasons,
        evidence_needed=final_needed,
        escalation_required=escalation,
        included_events=included_dicts,
        excluded_events=excluded_dicts,
        same_tick_ties=ties,
        scope=scope,
        source_type=evidence.source_type,
        source_label=evidence.source_label,
        verification_method=v_method,
        omnibus=omnibus_details,
        amendment=amendment,
        capacity_bounds=cap_bounds,
        replay_state=replay_state,
        finality_policy=effective_policy,
        conflicts=tuple(c.to_dict() for c in view.conflicts),
        finality_coverage_status=view.finality_coverage_status,
        finality_observed_tick=view.finality_observed_tick,
        unresolved_historical_conflicts=unresolved_hist_conflicts,
    )
