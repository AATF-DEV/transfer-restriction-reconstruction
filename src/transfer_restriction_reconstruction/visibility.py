"""Strict bitemporal visibility filter.

Every downstream layer (replay, omnibus, finality, reports, exception records)
MUST operate exclusively on the VisibleEvidenceView produced here for review tick R.
No event, attribute, timestamp, coverage declaration, finality confirmation, or
snapshot observed strictly after R is permitted to leak into the view.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from .errors import InputContractError
from .ordering import sort_events_canonically, validate_unique_order_keys
from .types import (
    CONFLICT_EVENT_FINALITY,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_SNAPSHOT,
    REASON_CONFLICTING_EVIDENCE,
    REASON_MISSING_CONFIRMATION_TIME,
    REASON_MISSING_HISTORY,
    REASON_PENDING_FINALITY,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    SnapshotReading,
    VisibleConflict,
    VisibleEvent,
    VisibleEvidenceView,
    VisibleFinalityEvidence,
    require_int,
    sort_unique_reasons,
)


NEUTRAL_PENDING_FINALITY_DETAIL = (
    "Finality outcome has not been established from evidence available at the review tick."
)

NEUTRAL_MISSING_FINALITY_TIME_DETAIL = (
    "Independent confirmation or reversion timestamp has not been established from evidence available at the review tick."
)


def project_event_finality_at_as_of(ev: EventRecord, as_of: int) -> VisibleFinalityEvidence:
    """Project raw event finality fields strictly to evidence visible on or before as_of (D4, E3).

    Returns a VisibleFinalityEvidence object carrying ZERO future timestamps or existence flags.
    Downstream finality determination MUST consume only this projected structure.
    """
    vis_fin_t = ev.finalized_tick if (ev.finalized_tick is not None and ev.finalized_tick <= as_of) else None
    vis_reorg_t = ev.reorg_reverted_tick if (ev.reorg_reverted_tick is not None and ev.reorg_reverted_tick <= as_of) else None
    return VisibleFinalityEvidence(
        requires_explicit_finality_time=ev.requires_explicit_finality_time,
        declared_outcome=ev.finality_outcome,
        finalization_observed_at=vis_fin_t,
        reversion_observed_at=vis_reorg_t,
    )


def determine_event_finality(vfe: VisibleFinalityEvidence) -> Tuple[str, Optional[int], Optional[str]]:
    """Determine event finality strictly from projected visible evidence (zero access to future fields).

    Invariant: Two histories with identical VisibleFinalityEvidence MUST produce identical
    (status, observed_timestamp, neutral_detail) regardless of any invisible future timestamps.
    """
    vis_fin_t = vfe.finalization_observed_at
    vis_reorg_t = vfe.reversion_observed_at
    outcome = vfe.declared_outcome

    if vis_fin_t is not None and vis_reorg_t is not None:
        return (
            "conflicting",
            max(vis_fin_t, vis_reorg_t),
            "Both finalization and reversion timestamps observed by review tick",
        )
    if vis_fin_t is not None:
        if outcome in ("reverted", "pending"):
            return (
                "conflicting",
                vis_fin_t,
                f"Declared outcome {outcome!r} conflicts with finalized_tick",
            )
        return ("finalized", vis_fin_t, "Finalization timestamp observed by review tick")
    if vis_reorg_t is not None:
        if outcome in ("finalized", "pending"):
            return (
                "conflicting",
                vis_reorg_t,
                f"Declared outcome {outcome!r} conflicts with reorg_reverted_tick",
            )
        return ("reverted", vis_reorg_t, "Reversion timestamp observed by review tick")

    # Neither timestamp is visible at as_of.
    if not vfe.requires_explicit_finality_time and outcome == "finalized":
        # Standard finalized event in legacy logs that did not opt into a finality lifecycle.
        return ("finalized", None, None)

    if outcome == "pending":
        return ("pending", None, NEUTRAL_PENDING_FINALITY_DETAIL)

    # Explicit finalized/reverted event lacks a visible independent confirmation or reversion timestamp.
    # NEVER inspect whether a future timestamp exists — emit neutral detail identically with or without it!
    return ("missing_confirmation_time", None, NEUTRAL_MISSING_FINALITY_TIME_DETAIL)


def _scrub_event_at_as_of(ev: EventRecord, close_at: int, as_of: int) -> VisibleEvent:
    """Scrub a single event already filtered by observed_tick <= as_of down to attributes known at R."""
    # Per-attribute attribution filter
    if (
        ev.attributed_customer is not None
        and ev.attribution_observed_tick is not None
        and ev.attribution_observed_tick <= as_of
    ):
        vis_attr: Optional[str] = ev.attributed_customer
        vis_attr_obs: Optional[int] = ev.attribution_observed_tick
    else:
        vis_attr = None
        vis_attr_obs = None

    vfe = project_event_finality_at_as_of(ev, as_of)
    vis_fin_status, fin_ts_obs, fin_detail = determine_event_finality(vfe)

    applies = ev.effective_tick <= close_at
    exclusion_reason: Optional[str] = None
    if not applies:
        exclusion_reason = "effective_after_close"
    elif vis_fin_status == "reverted":
        applies = False
        exclusion_reason = "reverted_by_reorg"

    return VisibleEvent(
        event_id=ev.event_id,
        restriction_id=ev.restriction_id,
        event_type=ev.event_type,
        effective_tick=ev.effective_tick,
        observed_tick=ev.observed_tick,
        amount=ev.amount,
        order_key=ev.order_key,
        source=ev.source,
        attributed_customer=vis_attr,
        attribution_observed_tick=vis_attr_obs,
        visible_finality_status=vis_fin_status,
        finality_timestamp_observed=fin_ts_obs,
        finality_detail=fin_detail,
        applies_to_close=applies,
        exclusion_reason=exclusion_reason,
    )


def _evaluate_assertions(
    assertions: Tuple[CoverageAssertion, ...],
    close_at: int,
    as_of: int,
) -> Tuple[Optional[bool], str, Optional[int], Optional[int]]:
    """Evaluate visible assertions covering close_at as of R.

    Returns (complete_flag_or_None, status, observed_tick, through_tick).
    """
    visible = [a for a in assertions if a.observed_tick <= as_of and a.through_tick >= close_at]
    if not visible:
        return (None, "missing", None, None)

    latest_obs = max(a.observed_tick for a in visible)
    latest = [a for a in visible if a.observed_tick == latest_obs]
    values = {a.complete for a in latest}
    best_through = max(a.through_tick for a in latest)
    if len(values) > 1:
        return (False, "conflicting", latest_obs, best_through)
    complete = next(iter(values))
    return (complete, "complete" if complete else "incomplete", latest_obs, best_through)


def _select_current_snapshot(
    snapshots: Tuple[SnapshotReading, ...],
    as_of: int,
) -> Tuple[Optional[SnapshotReading], bool]:
    """Select direct read-only snapshot matching at_tick == as_of and observed_tick <= as_of.

    NEVER reuses an older snapshot from at_tick < as_of!
    """
    exact = [s for s in snapshots if s.at_tick == as_of and s.observed_tick <= as_of]
    if not exact:
        return (None, False)
    latest_obs = max(s.observed_tick for s in exact)
    latest = [s for s in exact if s.observed_tick == latest_obs]
    unique_readings = {(s.balance, s.transfer_capacity) for s in latest}
    if len(unique_readings) > 1:
        return (None, True)
    chosen = sorted(latest, key=lambda s: (s.source, s.at_tick, s.observed_tick))[0]
    return (chosen, False)


def evaluate_prior_snapshot_resolutions(
    snapshots: Tuple[SnapshotReading, ...],
    prior_conflicts: Tuple[Mapping[str, Any], ...],
    as_of: int,
) -> Tuple[Tuple[str, int], ...]:
    """Check strictly causal superseding resolution evidence for prior SNAPSHOT_CONFLICT entries (F4).

    A prior snapshot conflict at subject_id='snapshot:<t>' (observed at p_obs) is resolved ONLY
    when visible snapshots for the EXACT same target tick t exist with latest observed_tick > p_obs
    (and <= as_of) and all agree on (balance, transfer_capacity).
    Leaving the current review tick window NEVER counts as resolution.
    """
    resolved: List[Tuple[str, int]] = []
    for c in prior_conflicts:
        if c.get("conflict_type") != CONFLICT_SNAPSHOT:
            continue
        subj = str(c.get("subject_id") or "")
        if not subj.startswith("snapshot:"):
            continue
        try:
            target_tick = int(subj.split(":", 1)[1])
        except ValueError:
            continue
        p_obs_raw = c.get("observed_tick")
        p_obs = int(p_obs_raw) if isinstance(p_obs_raw, int) and not isinstance(p_obs_raw, bool) else None
        matching = [s for s in snapshots if s.at_tick == target_tick and s.observed_tick <= as_of]
        if not matching:
            continue
        latest_obs = max(s.observed_tick for s in matching)
        if p_obs is not None and latest_obs <= p_obs:
            continue
        latest = [s for s in matching if s.observed_tick == latest_obs]
        unique_readings = {(s.balance, s.transfer_capacity) for s in latest}
        if len(unique_readings) == 1:
            resolved.append((subj, latest_obs))
    return tuple(sorted(set(resolved)))


def build_visible_view(
    position: PositionSpec,
    close_at: int,
    as_of: int,
    evidence: EvidenceBundle,
    *,
    finality_policy: Optional[str] = None,
    prior_conflicts: Tuple[Mapping[str, Any], ...] = (),
) -> VisibleEvidenceView:
    """Build the strictly causal, future-isolated evidence view at review tick R."""
    c = require_int(close_at, "close_at")
    r = require_int(as_of, "as_of")
    if r < c:
        raise InputContractError(f"as_of ({r}) cannot precede close_at ({c})")

    effective_policy = finality_policy if finality_policy is not None else evidence.finality_policy
    if effective_policy not in ("event_driven", "require_assertion"):
        raise InputContractError(
            f"Invalid finality_policy {effective_policy!r}; expected 'event_driven' or 'require_assertion'"
        )

    # Strictly validate & partition coverage vs finality scopes (A4)
    for fa in evidence.finality_assertions:
        if fa.scope != "finality":
            raise InputContractError(
                f"Invalid assertion scope {fa.scope!r} in finality_assertions (expected 'finality')"
            )
    history_assertions = tuple(a for a in evidence.coverage if a.scope == "history")
    finality_assertions = tuple(
        (*evidence.finality_assertions, *(a for a in evidence.coverage if a.scope == "finality"))
    )

    # Filter events strictly to observed_tick <= r so future suffixes never alter R
    raw_visible = [e for e in evidence.events if e.observed_tick <= r]

    seen_eids = set()
    for e in raw_visible:
        if e.event_id in seen_eids:
            raise InputContractError(
                f"position {position.position_id}: duplicate event_id {e.event_id} visible at as_of={r}"
            )
        seen_eids.add(e.event_id)

    scrubbed = [_scrub_event_at_as_of(e, c, r) for e in raw_visible]
    validate_unique_order_keys(scrubbed, scope_label=position.position_id)
    ordered = tuple(sort_events_canonically(scrubbed))

    pre_close = tuple(e for e in ordered if e.effective_tick <= c)
    post_close = tuple(e for e in ordered if e.effective_tick > c)

    reasons: List[str] = []
    needed: List[str] = []
    conflicts: List[VisibleConflict] = []

    cov_flag, cov_status, cov_obs, cov_through = _evaluate_assertions(history_assertions, c, r)
    if cov_status == "missing":
        coverage_complete = False
        reasons.append(REASON_MISSING_HISTORY)
        needed.append(
            f"Independent history coverage declaration covering through tick {c} observed on or before tick {r}"
        )
    elif cov_status == "incomplete":
        coverage_complete = False
        reasons.append(REASON_MISSING_HISTORY)
        needed.append(
            f"Updated complete history coverage declaration through tick {c} (latest at tick {cov_obs} is incomplete)"
        )
    elif cov_status == "conflicting":
        coverage_complete = False
        reasons.append(REASON_CONFLICTING_EVIDENCE)
        detail_msg = (
            f"Resolution of conflicting history coverage declarations through tick {c} at observation tick {cov_obs}"
        )
        needed.append(detail_msg)
        conflicts.append(
            VisibleConflict(
                conflict_type=CONFLICT_HISTORY_COVERAGE,
                scope="history",
                subject_id=f"close:{c}",
                observed_tick=cov_obs,
                detail=f"Conflicting history coverage declarations through tick {c} at tick {cov_obs}",
            )
        )
    else:
        coverage_complete = bool(cov_flag)

    # A2: NEVER inspect bool(finality_assertions) on the unfiltered raw bundle!
    fin_flag, fin_status, fin_obs, _fin_through = _evaluate_assertions(finality_assertions, c, r)
    if effective_policy == "require_assertion":
        fin_cov_status = fin_status
        fin_cov_complete: Optional[bool] = fin_flag
        if fin_status in ("incomplete", "missing"):
            reasons.append(REASON_PENDING_FINALITY)
            needed.append(f"Finality confirmation covering through tick {c}")
        elif fin_status == "conflicting":
            reasons.append(REASON_CONFLICTING_EVIDENCE)
            needed.append(
                f"Resolution of conflicting finality assertions through tick {c} at observation tick {fin_obs}"
            )
            conflicts.append(
                VisibleConflict(
                    conflict_type=CONFLICT_FINALITY_COVERAGE,
                    scope="finality",
                    subject_id=f"close:{c}",
                    observed_tick=fin_obs,
                    detail=f"Conflicting finality assertions through tick {c} at tick {fin_obs}",
                )
            )
    else:
        if fin_status == "missing":
            fin_cov_status = "not_declared"
            fin_cov_complete = None
        elif fin_status == "complete":
            fin_cov_status = "complete"
            fin_cov_complete = True
        elif fin_status == "incomplete":
            fin_cov_status = "incomplete"
            fin_cov_complete = False
            reasons.append(REASON_PENDING_FINALITY)
            needed.append(f"Finality confirmation covering through tick {c}")
        else:
            fin_cov_status = "conflicting"
            fin_cov_complete = False
            reasons.append(REASON_CONFLICTING_EVIDENCE)
            needed.append(
                f"Resolution of conflicting finality assertions through tick {c} at observation tick {fin_obs}"
            )
            conflicts.append(
                VisibleConflict(
                    conflict_type=CONFLICT_FINALITY_COVERAGE,
                    scope="finality",
                    subject_id=f"close:{c}",
                    observed_tick=fin_obs,
                    detail=f"Conflicting finality assertions through tick {c} at tick {fin_obs}",
                )
            )

    # Check visible pre-close event finality states strictly from projected statuses.
    # Note (E3): missing_confirmation_time does NOT emit CONFLICTING_EVIDENCE against
    # fin_cov_complete=True, preserving exact prefix invariance whether or not a future
    # confirmation/reversion timestamp exists in the raw input.
    for ev in pre_close:
        if ev.visible_finality_status == "pending":
            reasons.append(REASON_PENDING_FINALITY)
            needed.append(
                f"Independent finalization or reorganization timestamp for restriction {ev.restriction_id} (event {ev.event_id})"
            )
            if fin_cov_complete is True:
                reasons.append(REASON_CONFLICTING_EVIDENCE)
                needed.append(
                    f"Reconcile finality assertion claiming completeness at tick {fin_obs} with pending event {ev.event_id}"
                )
                conflicts.append(
                    VisibleConflict(
                        conflict_type=CONFLICT_EVENT_FINALITY,
                        scope="event_finality",
                        subject_id=f"event:{ev.event_id}",
                        event_id=ev.event_id,
                        restriction_id=ev.restriction_id,
                        observed_tick=fin_obs,
                        detail=f"Finality assertion claiming completeness at tick {fin_obs} conflicts with pending event {ev.event_id}",
                    )
                )
        elif ev.visible_finality_status == "missing_confirmation_time":
            reasons.append(REASON_MISSING_CONFIRMATION_TIME)
            needed.append(
                f"Independent confirmation or reversion timestamp for restriction {ev.restriction_id} (event {ev.event_id})"
            )
        elif ev.visible_finality_status == "conflicting":
            reasons.append(REASON_CONFLICTING_EVIDENCE)
            needed.append(
                f"Resolve conflicting finality outcome and timestamps for restriction {ev.restriction_id} (event {ev.event_id})"
            )
            conflicts.append(
                VisibleConflict(
                    conflict_type=CONFLICT_EVENT_FINALITY,
                    scope="event_finality",
                    subject_id=f"event:{ev.event_id}",
                    event_id=ev.event_id,
                    restriction_id=ev.restriction_id,
                    observed_tick=ev.finality_timestamp_observed,
                    detail=ev.finality_detail or f"Conflicting finality evidence for event {ev.event_id}",
                )
            )

    snap, snap_conflict = _select_current_snapshot(evidence.snapshots, r)
    if snap_conflict:
        reasons.append(REASON_CONFLICTING_EVIDENCE)
        needed.append(f"Reconcile conflicting direct snapshots observed at tick {r}")
        conflicts.append(
            VisibleConflict(
                conflict_type=CONFLICT_SNAPSHOT,
                scope="snapshot",
                subject_id=f"snapshot:{r}",
                observed_tick=r,
                detail=f"Conflicting direct snapshots observed at tick {r}",
            )
        )

    resolved_snaps = evaluate_prior_snapshot_resolutions(evidence.snapshots, prior_conflicts, r)

    return VisibleEvidenceView(
        close_at=c,
        as_of=r,
        visible_events=ordered,
        pre_close_events=pre_close,
        post_close_events=post_close,
        coverage_complete=coverage_complete,
        coverage_status=cov_status,
        coverage_observed_tick=cov_obs,
        coverage_through_tick=cov_through,
        finality_coverage_complete=fin_cov_complete,
        finality_coverage_status=fin_cov_status,
        finality_observed_tick=fin_obs,
        current_snapshot=snap,
        snapshot_conflict=snap_conflict,
        reason_codes=sort_unique_reasons(reasons),
        evidence_needed=tuple(dict.fromkeys(needed)),
        conflicts=tuple(conflicts),
        resolved_snapshot_conflicts=resolved_snaps,
    )
