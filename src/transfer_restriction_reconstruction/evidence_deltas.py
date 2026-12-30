"""Unified visible evidence snapshots and typed, provenance-backed evidence delta calculator (D5, E4, E5).

Guarantees:
1. No new evidence => zero fabricated delta events or conflict resolutions.
2. Already-observed pre-close events (including reverted/excluded events) are retained in
   persisted event_references and NEVER re-reported as LATE_PRE_CLOSE_EVENT_OBSERVED.
3. Conflicts are tracked and resolved strictly by typed (conflict_type, scope, subject_id) —
   a generic CONFLICTING_EVIDENCE reason code is NEVER assumed to be a finality conflict.
4. Sparse legacy prior records lacking typed conflict/finality metadata report honest
   scope-limited explanations instead of inventing transitions.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import ChainIntegrityError
from .quantities import effective_determination
from .types import (
    CONFLICT_ATTRIBUTION,
    CONFLICT_EVENT_FINALITY,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_SNAPSHOT,
    OmnibusDetails,
    VisibleConflict,
    VisibleEvidenceView,
    ReconstructionResult,
    record_scope_key,
)


def _normalize_conflict_subject(c: Mapping[str, Any]) -> str:
    raw_subj = c.get("subject_id")
    if isinstance(raw_subj, str) and raw_subj:
        return raw_subj
    eid_raw = c.get("event_id")
    if isinstance(eid_raw, int) and not isinstance(eid_raw, bool):
        return f"event:{eid_raw}"
    return ""


def _conflict_key(c: Mapping[str, Any]) -> Tuple[str, str, str]:
    ctype = str(c.get("conflict_type", "UNKNOWN_CONFLICT"))
    scope = str(c.get("scope", "unknown"))
    subj = _normalize_conflict_subject(c)
    return (ctype, scope, subj)


def _conflict_identity_key(c: Mapping[str, Any]) -> Tuple[str, str, str, str]:
    """Canonical 4-tuple conflict identity separating distinct restriction_ids on the same event_id (H4)."""
    ctype, scope, subj = _conflict_key(c)
    raw_rid = c.get("restriction_id")
    rid = raw_rid.strip() if isinstance(raw_rid, str) else ""
    return (ctype, scope, subj, rid)


def _conflict_key_matches(
    a: Tuple[str, str, str, str],
    b: Tuple[str, str, str, str],
) -> bool:
    return a[:3] == b[:3] and (a[3] == b[3] or not a[3] or not b[3])


def _same_event_object(
    prior_ev: Optional[Mapping[str, Any]],
    curr_ev: Optional[Mapping[str, Any]],
    *,
    expected_restriction_id: Optional[str] = None,
) -> bool:
    """Verify curr_ev refers to the same business event object as prior_ev / expected_restriction_id (H4)."""
    if curr_ev is None:
        return False
    curr_rid = str(curr_ev.get("restriction_id") or "")
    if expected_restriction_id is not None and str(expected_restriction_id).strip():
        if curr_rid != str(expected_restriction_id).strip():
            return False
    if prior_ev is not None:
        if "event_id" in prior_ev and prior_ev["event_id"] is not None:
            if int(prior_ev["event_id"]) != int(curr_ev["event_id"]):
                return False
        prior_rid = str(prior_ev.get("restriction_id") or "").strip()
        if prior_rid and curr_rid != prior_rid:
            return False
        prior_etype = str(prior_ev.get("event_type") or "").strip()
        curr_etype = str(curr_ev.get("event_type") or "").strip()
        if prior_etype and curr_etype and prior_etype != curr_etype:
            return False
        if prior_ev.get("effective_tick") is not None and curr_ev.get("effective_tick") is not None:
            if int(prior_ev["effective_tick"]) != int(curr_ev["effective_tick"]):
                return False
    return True


_ORIGIN_EVENT_TYPES = frozenset({"hold_on", "block_out", "release", "eligible"})
_ORIGIN_FIN_COV_STATUSES = frozenset({"complete", "incomplete", "missing", "conflicting", "not_declared"})


def _build_origin_context(
    ev: Optional[Mapping[str, Any]],
    fin_cov_status: Optional[str],
    fin_obs_tick: Optional[int],
) -> Dict[str, Any]:
    """Build minimal schema-valid origin_context preserving conflict evidence across review gaps (H5)."""
    ctx: Dict[str, Any] = {}
    if ev is not None:
        etype = ev.get("event_type")
        if isinstance(etype, str) and etype in _ORIGIN_EVENT_TYPES:
            ctx["event_type"] = etype
        eff_t = ev.get("effective_tick")
        if isinstance(eff_t, int) and not isinstance(eff_t, bool):
            ctx["effective_tick"] = eff_t
        obs_t = ev.get("observed_tick")
        if isinstance(obs_t, int) and not isinstance(obs_t, bool):
            ctx["observed_tick"] = obs_t
        fstat = ev.get("finality_status")
        if isinstance(fstat, str) and fstat.strip():
            ctx["finality_status"] = fstat.strip()
        fts = ev.get("finality_timestamp_observed")
        if fts is None or (isinstance(fts, int) and not isinstance(fts, bool)):
            ctx["finality_timestamp_observed"] = fts
    if fin_cov_status is None or (isinstance(fin_cov_status, str) and fin_cov_status in _ORIGIN_FIN_COV_STATUSES):
        ctx["finality_coverage_status"] = fin_cov_status
    if fin_obs_tick is None or (isinstance(fin_obs_tick, int) and not isinstance(fin_obs_tick, bool)):
        ctx["finality_observed_tick"] = fin_obs_tick
    return ctx


def _filter_scoped_ancestors(
    prior_record: Optional[Mapping[str, Any]],
    prior_history: Optional[Sequence[Mapping[str, Any]]],
) -> Tuple[Dict[str, Any], ...]:
    """Defense-in-depth scope/time/ancestor filter so direct callers never leak foreign or future records (H2)."""
    if not prior_history or not isinstance(prior_record, Mapping):
        return ()
    target_scope = record_scope_key(prior_record)
    obs = prior_record.get("observation_time")
    disp = prior_record.get("disposition_and_corrections")
    if not isinstance(obs, Mapping) or not isinstance(disp, Mapping):
        return ()
    prior_review_raw = obs.get("review_tick")
    if isinstance(prior_review_raw, bool) or not isinstance(prior_review_raw, int):
        return ()
    prior_review = prior_review_raw
    prior_id = str(disp.get("record_id") or "")
    if not prior_id:
        return ()

    by_id: Dict[str, Dict[str, Any]] = {}
    for rec in prior_history:
        if not isinstance(rec, Mapping):
            continue
        if record_scope_key(rec) != target_scope:
            continue
        r_obs = rec.get("observation_time")
        r_disp = rec.get("disposition_and_corrections")
        if not isinstance(r_obs, Mapping) or not isinstance(r_disp, Mapping):
            continue
        r_rev = r_obs.get("review_tick")
        if isinstance(r_rev, bool) or not isinstance(r_rev, int):
            continue
        if r_rev > prior_review:
            continue
        rid = str(r_disp.get("record_id") or "")
        if not rid:
            continue
        rec_copy = copy.deepcopy(dict(rec))
        if rid in by_id:
            if json.dumps(by_id[rid], sort_keys=True) != json.dumps(rec_copy, sort_keys=True):
                raise ChainIntegrityError(f"Duplicate conflicting record_id {rid!r} in prior_history")
            continue
        by_id[rid] = rec_copy

    if prior_id in by_id:
        if json.dumps(copy.deepcopy(dict(prior_record)), sort_keys=True) != json.dumps(by_id[prior_id], sort_keys=True):
            raise ChainIntegrityError(
                f"prior_record {prior_id!r} does not match record with the same ID in prior_history"
            )

    chain: List[Dict[str, Any]] = []
    visited: set[str] = set()
    curr: Optional[Mapping[str, Any]] = prior_record
    curr_id: Optional[str] = prior_id
    while curr is not None and curr_id is not None:
        if curr_id in visited:
            raise ChainIntegrityError(f"Cycle detected in amendment chain involving {curr_id!r}")
        visited.add(curr_id)
        if curr_id in by_id:
            chain.append(by_id[curr_id])
        c_disp = curr.get("disposition_and_corrections")
        if not isinstance(c_disp, Mapping):
            break
        p_raw = c_disp.get("prior_record_id")
        if p_raw is None:
            break
        p_id = str(p_raw)
        if p_id not in by_id:
            break
        p_rec = by_id[p_id]
        c_rev = int(curr["observation_time"]["review_tick"])
        p_rev = int(p_rec["observation_time"]["review_tick"])
        if c_rev <= p_rev:
            raise ChainIntegrityError(
                f"{curr_id}: reversed or duplicate review_tick rejected ({c_rev} <= prior {p_rev})"
            )
        curr = p_rec
        curr_id = p_id

    chain.reverse()
    return tuple(chain)


_DETECTED_CODE = {
    CONFLICT_HISTORY_COVERAGE: "HISTORY_COVERAGE_CONFLICT_DETECTED",
    CONFLICT_FINALITY_COVERAGE: "FINALITY_COVERAGE_CONFLICT_DETECTED",
    CONFLICT_EVENT_FINALITY: "EVENT_FINALITY_CONFLICT_DETECTED",
    CONFLICT_SNAPSHOT: "SNAPSHOT_CONFLICT_DETECTED",
    CONFLICT_ATTRIBUTION: "ATTRIBUTION_CONFLICT_DETECTED",
}

_RESOLVED_CODE = {
    CONFLICT_HISTORY_COVERAGE: "HISTORY_COVERAGE_CONFLICT_RESOLVED",
    CONFLICT_FINALITY_COVERAGE: "FINALITY_COVERAGE_CONFLICT_RESOLVED",
    CONFLICT_EVENT_FINALITY: "EVENT_FINALITY_CONFLICT_RESOLVED",
    CONFLICT_SNAPSHOT: "SNAPSHOT_CONFLICT_RESOLVED",
    CONFLICT_ATTRIBUTION: "ATTRIBUTION_CONFLICT_RESOLVED",
}

_RESOLVED_CODE_TO_CONFLICT = {v: k for k, v in _RESOLVED_CODE.items()}

_CONFLICT_SCOPE_BY_TYPE = {
    CONFLICT_HISTORY_COVERAGE: "history",
    CONFLICT_FINALITY_COVERAGE: "finality",
    CONFLICT_EVENT_FINALITY: "event_finality",
    CONFLICT_SNAPSHOT: "snapshot",
    CONFLICT_ATTRIBUTION: "attribution",
}

_OUT_OF_SCOPE_CODE = {
    CONFLICT_SNAPSHOT: "SNAPSHOT_CONFLICT_OUT_OF_SCOPE",
}

_SCOPE_LIMITED_CODE = {
    CONFLICT_HISTORY_COVERAGE: "HISTORY_COVERAGE_CONFLICT_COMPARISON_SCOPE_LIMITED",
    CONFLICT_FINALITY_COVERAGE: "FINALITY_COVERAGE_CONFLICT_COMPARISON_SCOPE_LIMITED",
    CONFLICT_EVENT_FINALITY: "EVENT_FINALITY_CONFLICT_COMPARISON_SCOPE_LIMITED",
    CONFLICT_SNAPSHOT: "SNAPSHOT_CONFLICT_OUT_OF_SCOPE",
    CONFLICT_ATTRIBUTION: "ATTRIBUTION_CONFLICT_COMPARISON_SCOPE_LIMITED",
}

_SUBJ_RE = re.compile(r"subject=([^,@]+)")
_EID_RE = re.compile(r"event_id=(-?[0-9]+)")
_RID_RE = re.compile(r"restriction_id=([^,@]+)")


def collect_prior_unresolved_conflicts(
    prior_record: Optional[Mapping[str, Any]],
    prior_history: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[Dict[str, Any], ...]:
    """Recover still-unresolved out-of-scope historical conflicts from scoped validated ancestors (G5, H2, H4, H5)."""
    if prior_record is None or not isinstance(prior_record, Mapping):
        return ()

    active_keys: List[Tuple[str, str, str, str]] = []
    p_prov = prior_record.get("evidence_provenance")
    if isinstance(p_prov, Mapping) and isinstance(p_prov.get("active_conflicts"), list):
        for c in p_prov["active_conflicts"]:
            if isinstance(c, Mapping):
                active_keys.append(_conflict_identity_key(c))

    scoped_ancestors = _filter_scoped_ancestors(prior_record, prior_history)
    open_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    def _apply_record(rec: Mapping[str, Any]) -> None:
        disp = rec.get("disposition_and_corrections", {})
        if isinstance(disp, Mapping):
            for dt in disp.get("evidence_delta", []):
                if not isinstance(dt, str):
                    continue
                head = dt.split(",", 1)[0].split(":", 1)[0].split("@", 1)[0]
                ctype = _RESOLVED_CODE_TO_CONFLICT.get(head)
                if ctype is None:
                    continue
                scope = _CONFLICT_SCOPE_BY_TYPE[ctype]
                m_subj = _SUBJ_RE.search(dt)
                m_eid = _EID_RE.search(dt)
                m_rid = _RID_RE.search(dt)
                subj = m_subj.group(1) if m_subj else (f"event:{m_eid.group(1)}" if m_eid else None)
                if subj is None:
                    continue
                rid = m_rid.group(1) if m_rid else ""
                target = (ctype, scope, subj, rid)
                for existing_k in [k for k in open_map if _conflict_key_matches(k, target)]:
                    open_map.pop(existing_k, None)
        prov = rec.get("evidence_provenance", {})
        if isinstance(prov, Mapping):
            for field_name in ("active_conflicts", "unresolved_historical_conflicts"):
                raw_list = prov.get(field_name)
                if isinstance(raw_list, list):
                    for c in raw_list:
                        if isinstance(c, Mapping):
                            cd = copy.deepcopy(dict(c))
                            ck4 = _conflict_identity_key(cd)
                            prev_cd = open_map.get(ck4)
                            if prev_cd is not None and "origin_context" in prev_cd and "origin_context" not in cd:
                                cd["origin_context"] = copy.deepcopy(prev_cd["origin_context"])
                            open_map[ck4] = cd

    if scoped_ancestors:
        for rec in scoped_ancestors:
            _apply_record(rec)
        prior_disp = prior_record.get("disposition_and_corrections", {})
        prior_id = str(prior_disp.get("record_id") or "") if isinstance(prior_disp, Mapping) else ""
        if not any(str((r.get("disposition_and_corrections") or {}).get("record_id") or "") == prior_id for r in scoped_ancestors):
            _apply_record(prior_record)
    else:
        _apply_record(prior_record)

    for ak in active_keys:
        for existing_k in [k for k in open_map if _conflict_key_matches(k, ak)]:
            open_map.pop(existing_k, None)
    return tuple(open_map[k] for k in sorted(open_map))


def _evaluate_event_finality_conflict_resolution(
    eid: Optional[int],
    prior_obs: Optional[int],
    pev: Optional[Mapping[str, Any]],
    cev: Optional[Mapping[str, Any]],
    prev: "VisibleEvidenceSnapshot",
    curr: "VisibleEvidenceSnapshot",
    *,
    expected_restriction_id: Optional[str] = None,
    origin_fin_cov_status: Optional[str] = None,
) -> Tuple[bool, Optional[int], str, str]:
    """Verify strict superseding corrective evidence for the SAME business object before resolving (G4, H4, H5).

    Merely deleting a conflicting finality assertion, removing a conflicting timestamp, or replacing
    the event with a different restriction_id NEVER counts as resolution.
    Returns (resolved, observed_tick, status_label, detail).
    """
    if eid is None or pev is None:
        return (
            False,
            None,
            "comparison_scope_limited",
            "Prior event finality conflict lacks comparable prior event evidence; resolution cannot be proved",
        )

    if cev is None:
        return (
            False,
            None,
            "prior_evidence_missing",
            f"Previously conflicting event {eid} is no longer present in visible pre-close evidence; resolution cannot be proved",
        )

    if not _same_event_object(pev, cev, expected_restriction_id=expected_restriction_id):
        target_rid = expected_restriction_id or pev.get("restriction_id")
        return (
            False,
            None,
            "comparison_scope_limited",
            f"Current event {eid} ({cev.get('restriction_id')!r}) does not match previously conflicting "
            f"restriction {target_rid!r}; without superseding evidence for the same object or a verifiable "
            "replacement link, resolution cannot be proved",
        )

    curr_fin = str(cev.get("finality_status", "unknown"))
    curr_fin_ts_raw = cev.get("finality_timestamp_observed")
    curr_fin_ts = (
        int(curr_fin_ts_raw)
        if isinstance(curr_fin_ts_raw, int) and not isinstance(curr_fin_ts_raw, bool)
        else None
    )

    # Case 1: Genuine superseding confirmation or reversion timestamp strictly newer than prior_obs
    if (
        curr_fin in ("finalized", "reverted")
        and curr_fin_ts is not None
        and (prior_obs is None or curr_fin_ts > prior_obs)
    ):
        return (
            True,
            curr_fin_ts,
            "resolved",
            f"Superseding {curr_fin} timestamp observed at tick {curr_fin_ts} for event {eid}",
        )

    # Case 2: Pending-event-vs-complete-assertion conflict explicitly reconciled by a newer incomplete assertion
    eff_origin_fin_cov = origin_fin_cov_status if origin_fin_cov_status is not None else prev.finality_coverage_status
    if (
        str(pev.get("finality_status", "unknown")) == "pending"
        and eff_origin_fin_cov == "complete"
        and curr.finality_coverage_status == "incomplete"
        and curr.finality_observed_tick is not None
        and (prior_obs is None or curr.finality_observed_tick > prior_obs)
    ):
        return (
            True,
            int(curr.finality_observed_tick),
            "resolved",
            f"Superseding incomplete finality assertion observed at tick {curr.finality_observed_tick} reconciled pending event {eid}",
        )

    # Otherwise resolution is NOT proved — distinguish missing prior evidence from scope-limited change.
    prev_had_fin_ts = pev.get("finality_timestamp_observed") is not None
    assert_withdrawn = (
        eff_origin_fin_cov == "complete"
        and curr.finality_coverage_status in ("not_declared", "missing")
    )
    if (prev_had_fin_ts and curr_fin_ts is None) or assert_withdrawn:
        return (
            False,
            None,
            "prior_evidence_missing",
            f"Prior conflicting finality evidence for event {eid} is missing from current input without superseding corrective proof",
        )

    return (
        False,
        None,
        "comparison_scope_limited",
        f"Prior event finality conflict for event {eid} is no longer active, but no superseding corrective evidence proves resolution",
    )


@dataclass(frozen=True)
class VisibleEvidenceSnapshot:
    """Canonical point-in-time visible evidence summary for deterministic delta comparison."""

    coverage_complete: bool
    coverage_status: str
    coverage_observed_tick: Optional[int]
    finality_coverage_complete: Optional[bool]
    finality_coverage_status: Optional[str]
    finality_observed_tick: Optional[int]
    finality_status: str
    effective_determination: Any
    status: str
    capacity_bounds: Optional[Tuple[int, int]]
    pre_close_events: Dict[int, Dict[str, Any]]
    active_conflicts: Dict[Tuple[str, ...], Dict[str, Any]]
    has_untyped_prior_conflict: bool = False
    has_legacy_pending_reason: bool = False
    omnibus_status: Optional[str] = None
    omnibus_unallocated_qty: Optional[int] = None
    review_tick: Optional[int] = None
    resolved_snapshot_conflicts: Tuple[Tuple[str, int], ...] = ()
    unresolved_historical_conflicts: Dict[Tuple[str, ...], Dict[str, Any]] = field(default_factory=dict)
    historical_pre_close_events: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    historical_conflict_contexts: Dict[Tuple[str, str, str, str], Dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidenceDeltaReport:
    """Result of comparing previous and current VisibleEvidenceSnapshot objects."""

    amendment_reason: str
    evidence_delta: Tuple[str, ...]
    evidence_changes: Tuple[Dict[str, Any], ...]
    changed: bool
    remaining_unresolved_conflicts: Tuple[Dict[str, Any], ...] = ()


def snapshot_from_view(
    *,
    view: VisibleEvidenceView,
    finality_status: str,
    closing_capacity: Optional[int],
    base_status: str,
    cap_bounds: Optional[Tuple[int, int]],
    omnibus: Optional[OmnibusDetails],
) -> VisibleEvidenceSnapshot:
    if omnibus is not None and omnibus.omnibus_status in (
        "UNALLOCATED",
        "WALLET_BLOCKED_UNATTRIBUTED",
        "WALLET_BLOCKED_ATTRIBUTED",
    ):
        curr_det: Any = omnibus.omnibus_status
    else:
        curr_det = "UNKNOWN" if closing_capacity is None else closing_capacity

    pre_map: Dict[int, Dict[str, Any]] = {}
    for ev in view.pre_close_events:
        pre_map[int(ev.event_id)] = {
            "event_id": int(ev.event_id),
            "restriction_id": str(ev.restriction_id),
            "event_type": str(ev.event_type),
            "effective_tick": int(ev.effective_tick),
            "observed_tick": int(ev.observed_tick),
            "amount": ev.amount,
            "source": str(ev.source),
            "finality_status": str(ev.visible_finality_status),
            "finality_timestamp_observed": ev.finality_timestamp_observed,
            "finality_detail": ev.finality_detail,
            "attributed_customer": ev.attributed_customer,
            "attribution_observed_tick": ev.attribution_observed_tick,
            "excluded_from_replay": ev.visible_finality_status == "reverted",
            "exclusion_reason": ev.exclusion_reason,
        }

    conf_map: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for c in view.conflicts:
        cd = c.to_dict()
        conf_map[_conflict_key(cd)] = cd

    return VisibleEvidenceSnapshot(
        coverage_complete=bool(view.coverage_complete),
        coverage_status=str(view.coverage_status),
        coverage_observed_tick=view.coverage_observed_tick,
        finality_coverage_complete=view.finality_coverage_complete,
        finality_coverage_status=str(view.finality_coverage_status),
        finality_observed_tick=view.finality_observed_tick,
        finality_status=str(finality_status),
        effective_determination=curr_det,
        status=str(base_status),
        capacity_bounds=cap_bounds,
        pre_close_events=pre_map,
        active_conflicts=conf_map,
        has_untyped_prior_conflict=False,
        has_legacy_pending_reason=False,
        omnibus_status=omnibus.omnibus_status if omnibus is not None else None,
        omnibus_unallocated_qty=omnibus.unallocated_restricted_qty if omnibus is not None else None,
        review_tick=int(view.as_of),
        resolved_snapshot_conflicts=tuple(view.resolved_snapshot_conflicts),
    )


def snapshot_from_result(result: ReconstructionResult) -> VisibleEvidenceSnapshot:
    if result.omnibus is not None and result.omnibus.omnibus_status in (
        "UNALLOCATED",
        "WALLET_BLOCKED_UNATTRIBUTED",
        "WALLET_BLOCKED_ATTRIBUTED",
    ):
        curr_det: Any = result.omnibus.omnibus_status
    else:
        curr_det = "UNKNOWN" if result.closing_transfer_capacity is None else result.closing_transfer_capacity

    pre_map: Dict[int, Dict[str, Any]] = {}
    for ev in result.included_events:
        eid = int(ev["event_id"])
        pre_map[eid] = {
            "event_id": eid,
            "restriction_id": str(ev["restriction_id"]),
            "event_type": str(ev["event_type"]),
            "effective_tick": int(ev["effective_tick"]),
            "observed_tick": int(ev["observed_tick"]),
            "amount": ev.get("amount"),
            "source": str(ev.get("source", "unknown")),
            "finality_status": str(ev.get("finality_status", "unknown")),
            "finality_timestamp_observed": ev.get("finality_timestamp_observed"),
            "finality_detail": ev.get("finality_detail"),
            "attributed_customer": ev.get("attributed_customer"),
            "attribution_observed_tick": ev.get("attribution_observed_tick"),
            "excluded_from_replay": False,
            "exclusion_reason": None,
        }
    for ev in result.excluded_events:
        if ev.get("reason") == "reverted_by_reorg":
            eid = int(ev["event_id"])
            pre_map[eid] = {
                "event_id": eid,
                "restriction_id": str(ev["restriction_id"]),
                "event_type": str(ev["event_type"]),
                "effective_tick": int(ev["effective_tick"]),
                "observed_tick": int(ev["observed_tick"]),
                "amount": ev.get("amount"),
                "source": str(ev.get("source", "unknown")),
                "finality_status": str(ev.get("finality_status", "reverted")),
                "finality_timestamp_observed": ev.get("finality_timestamp_observed"),
                "finality_detail": ev.get("finality_detail"),
                "attributed_customer": ev.get("attributed_customer"),
                "attribution_observed_tick": ev.get("attribution_observed_tick"),
                "excluded_from_replay": True,
                "exclusion_reason": "reverted_by_reorg",
            }

    conf_map: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for c in result.conflicts:
        cd = dict(c)
        conf_map[_conflict_key(cd)] = cd

    return VisibleEvidenceSnapshot(
        coverage_complete=bool(result.coverage_complete),
        coverage_status=str(result.coverage_status),
        coverage_observed_tick=result.coverage_observed_tick,
        finality_coverage_complete=result.finality_coverage_complete,
        finality_coverage_status=str(result.finality_coverage_status),
        finality_observed_tick=result.finality_observed_tick,
        finality_status=str(result.finality_status),
        effective_determination=curr_det,
        status=str(result.status),
        capacity_bounds=result.capacity_bounds,
        pre_close_events=pre_map,
        active_conflicts=conf_map,
        has_untyped_prior_conflict=False,
        has_legacy_pending_reason=False,
        omnibus_status=result.omnibus.omnibus_status if result.omnibus is not None else None,
        omnibus_unallocated_qty=result.omnibus.unallocated_restricted_qty if result.omnibus is not None else None,
        review_tick=int(result.reviewed_at),
        resolved_snapshot_conflicts=(),
    )


def snapshot_from_prior_record(
    prior_record: Mapping[str, Any],
    close_at: int,
    *,
    prior_history: Optional[Sequence[Mapping[str, Any]]] = None,
) -> VisibleEvidenceSnapshot:
    """Reconstruct prior visible snapshot purely from a validated linked exception record (no guessing!)."""
    prov = prior_record["evidence_provenance"]
    qty = prior_record["quantity_and_scope"]
    disp = prior_record["disposition_and_corrections"]
    eff = prior_record["effective_time"]
    obs = prior_record["observation_time"]

    prior_cov_complete = prov.get("coverage_complete_through_C") == "yes"
    prior_cov_status = str(prov.get("coverage_status", "missing"))
    prior_fin_cov_status = prov.get("finality_coverage_status")
    prior_fin_obs = prov.get("finality_observed_tick")
    prior_fin_cov_complete: Optional[bool]
    if prior_fin_cov_status == "complete":
        prior_fin_cov_complete = True
    elif prior_fin_cov_status in ("incomplete", "conflicting"):
        prior_fin_cov_complete = False
    else:
        prior_fin_cov_complete = None

    prior_reasons = set(prov.get("reason_codes", []))
    raw_bounds = qty.get("capacity_bounds")
    bounds_t = (int(raw_bounds[0]), int(raw_bounds[1])) if raw_bounds is not None else None

    pre_map: Dict[int, Dict[str, Any]] = {}
    for ref in prov.get("event_references", []):
        if isinstance(ref, Mapping) and "event_id" in ref:
            if int(ref.get("effective_tick", close_at)) <= close_at:
                eid = int(ref["event_id"])
                pre_map[eid] = {
                    "event_id": eid,
                    "restriction_id": str(ref.get("restriction_id", "")),
                    "event_type": str(ref.get("event_type", "")),
                    "effective_tick": int(ref["effective_tick"]),
                    "observed_tick": int(ref["observed_tick"]),
                    "amount": ref.get("amount"),
                    "source": str(ref.get("source", "prior_record")),
                    "finality_status": str(ref.get("finality_status", "unknown")),
                    "finality_timestamp_observed": ref.get("finality_timestamp_observed"),
                    "attributed_customer": ref.get("attributed_customer"),
                    "attribution_observed_tick": ref.get("attribution_observed_tick"),
                    "excluded_from_replay": bool(ref.get("excluded_from_replay", ref.get("finality_status") == "reverted")),
                    "exclusion_reason": ref.get("exclusion_reason"),
                }

    scoped_ancestors = _filter_scoped_ancestors(prior_record, prior_history)
    hist_pre_map: Dict[int, Dict[str, Any]] = {}
    for anc in scoped_ancestors:
        a_prov = anc.get("evidence_provenance", {})
        if not isinstance(a_prov, Mapping):
            continue
        for ref in a_prov.get("event_references", []):
            if isinstance(ref, Mapping) and "event_id" in ref and int(ref.get("effective_tick", close_at)) <= close_at:
                r_eid = int(ref["event_id"])
                hist_pre_map[r_eid] = {
                    "event_id": r_eid,
                    "restriction_id": str(ref.get("restriction_id", "")),
                    "event_type": str(ref.get("event_type", "")),
                    "effective_tick": int(ref["effective_tick"]),
                    "observed_tick": int(ref["observed_tick"]),
                    "amount": ref.get("amount"),
                    "source": str(ref.get("source", "prior_record")),
                    "finality_status": str(ref.get("finality_status", "unknown")),
                    "finality_timestamp_observed": ref.get("finality_timestamp_observed"),
                    "attributed_customer": ref.get("attributed_customer"),
                    "attribution_observed_tick": ref.get("attribution_observed_tick"),
                    "excluded_from_replay": bool(ref.get("excluded_from_replay", ref.get("finality_status") == "reverted")),
                    "exclusion_reason": ref.get("exclusion_reason"),
                }
    for eid, ev_d in pre_map.items():
        hist_pre_map[eid] = dict(ev_d)

    conf_map: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    has_untyped = False
    if "active_conflicts" in prov and isinstance(prov["active_conflicts"], list):
        for c in prov["active_conflicts"]:
            if isinstance(c, Mapping):
                cd = copy.deepcopy(dict(c))
                conf_map[_conflict_identity_key(cd)] = cd
    else:
        # Legacy prior record without explicit active_conflicts: reconstruct ONLY provable sources!
        if prior_cov_status == "conflicting":
            cd = VisibleConflict(
                conflict_type=CONFLICT_HISTORY_COVERAGE,
                scope="history",
                subject_id=f"close:{close_at}",
                detail="Reconstructed from legacy coverage_status='conflicting'",
            ).to_dict()
            conf_map[_conflict_identity_key(cd)] = cd
        if prior_fin_cov_status == "conflicting":
            cd = VisibleConflict(
                conflict_type=CONFLICT_FINALITY_COVERAGE,
                scope="finality",
                subject_id=f"close:{close_at}",
                detail="Reconstructed from legacy finality_coverage_status='conflicting'",
            ).to_dict()
            conf_map[_conflict_identity_key(cd)] = cd
        for eid, er in pre_map.items():
            if er.get("finality_status") == "conflicting":
                cd = VisibleConflict(
                    conflict_type=CONFLICT_EVENT_FINALITY,
                    scope="event_finality",
                    subject_id=f"event:{eid}",
                    event_id=eid,
                    restriction_id=er.get("restriction_id"),
                    observed_tick=er.get("finality_timestamp_observed"),
                    detail="Reconstructed from legacy event finality_status='conflicting'",
                ).to_dict()
                conf_map[_conflict_identity_key(cd)] = cd
        if "CONFLICTING_EVIDENCE" in prior_reasons and not conf_map:
            # Cannot prove which conflict type existed in legacy record — never guess!
            has_untyped = True

    unresolved_map: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    hist_conflict_ctx: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for uc in collect_prior_unresolved_conflicts(prior_record, scoped_ancestors or None):
        uk4 = _conflict_identity_key(uc)
        if any(_conflict_key_matches(uk4, ak) for ak in conf_map if len(ak) == 4):
            continue
        uc_copy = copy.deepcopy(dict(uc))
        unresolved_map[uk4] = uc_copy

        origin_ctx: Dict[str, Any] = {}
        # Prefer latest scoped ancestor where this conflict was active (captures exact originating evidence).
        for anc in reversed(scoped_ancestors):
            a_prov = anc.get("evidence_provenance", {})
            if not isinstance(a_prov, Mapping):
                continue
            a_active = a_prov.get("active_conflicts")
            if not isinstance(a_active, list):
                continue
            matched_c = None
            for ac in a_active:
                if isinstance(ac, Mapping) and _conflict_key_matches(_conflict_identity_key(ac), uk4):
                    matched_c = ac
                    break
            if matched_c is None:
                continue
            match_ev: Optional[Mapping[str, Any]] = None
            c_eid = matched_c.get("event_id")
            if c_eid is None and uk4[2].startswith("event:"):
                try:
                    c_eid = int(uk4[2].split(":", 1)[1])
                except ValueError:
                    c_eid = None
            if isinstance(c_eid, int) and not isinstance(c_eid, bool):
                for ref in a_prov.get("event_references", []):
                    if (
                        isinstance(ref, Mapping)
                        and int(ref.get("event_id", -999999999)) == c_eid
                        and int(ref.get("effective_tick", close_at)) <= close_at
                        and (not uk4[3] or str(ref.get("restriction_id") or "") == uk4[3])
                    ):
                        match_ev = ref
                        break
            origin_ctx = _build_origin_context(
                match_ev,
                a_prov.get("finality_coverage_status"),
                a_prov.get("finality_observed_tick"),
            )
            break

        if not origin_ctx and isinstance(uc_copy.get("origin_context"), Mapping):
            origin_ctx = copy.deepcopy(dict(uc_copy["origin_context"]))

        if origin_ctx:
            hist_conflict_ctx[uk4] = origin_ctx
            if uk4[0] == CONFLICT_EVENT_FINALITY and uk4[2].startswith("event:"):
                try:
                    ctx_eid = int(uk4[2].split(":", 1)[1])
                except ValueError:
                    ctx_eid = None
                if ctx_eid is not None and ctx_eid not in hist_pre_map:
                    rebuilt: Dict[str, Any] = {
                        "event_id": ctx_eid,
                        "restriction_id": uk4[3],
                        "event_type": origin_ctx.get("event_type", ""),
                        "effective_tick": origin_ctx.get("effective_tick"),
                        "observed_tick": origin_ctx.get("observed_tick"),
                        "amount": None,
                        "source": "prior_record",
                        "finality_status": origin_ctx.get("finality_status", "unknown"),
                        "finality_timestamp_observed": origin_ctx.get("finality_timestamp_observed"),
                        "attributed_customer": None,
                        "attribution_observed_tick": None,
                        "excluded_from_replay": origin_ctx.get("finality_status") == "reverted",
                        "exclusion_reason": None,
                    }
                    hist_pre_map[ctx_eid] = rebuilt

    eff_det = effective_determination(prior_record)
    return VisibleEvidenceSnapshot(
        coverage_complete=prior_cov_complete,
        coverage_status=prior_cov_status,
        coverage_observed_tick=None,
        finality_coverage_complete=prior_fin_cov_complete,
        finality_coverage_status=str(prior_fin_cov_status) if prior_fin_cov_status is not None else None,
        finality_observed_tick=int(prior_fin_obs) if prior_fin_obs is not None else None,
        finality_status=str(eff.get("finality_status", "unknown")),
        effective_determination=eff_det,
        status=str(disp["status"]),
        capacity_bounds=bounds_t,
        pre_close_events=pre_map,
        active_conflicts=conf_map,
        has_untyped_prior_conflict=has_untyped,
        has_legacy_pending_reason=("PENDING_FINALITY" in prior_reasons and prior_fin_cov_status is None),
        omnibus_status=str(eff_det) if isinstance(eff_det, str) and eff_det in ("UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED", "WALLET_BLOCKED_ATTRIBUTED") else None,
        omnibus_unallocated_qty=qty.get("unallocated_portion"),
        review_tick=int(obs["review_tick"]) if obs.get("review_tick") is not None else None,
        resolved_snapshot_conflicts=(),
        unresolved_historical_conflicts=unresolved_map,
        historical_pre_close_events=hist_pre_map,
        historical_conflict_contexts=hist_conflict_ctx,
    )


def compare_visible_evidence(
    prev: VisibleEvidenceSnapshot,
    curr: VisibleEvidenceSnapshot,
) -> EvidenceDeltaReport:
    """Compare two visible evidence snapshots strictly without suppressing independent facts (E4, E5, F3, F4)."""
    primary_changes: List[Dict[str, Any]] = []
    secondary_changes: List[Dict[str, Any]] = []
    deltas: List[str] = []
    seen_keys: set[Tuple[str, str, Optional[str], Optional[int], Optional[str]]] = set()

    def _add(
        *,
        change_type: str,
        evidence_scope: str,
        delta_text: str,
        primary: bool = True,
        subject_id: Optional[str] = None,
        event_id: Optional[int] = None,
        restriction_id: Optional[str] = None,
        previous_status: Optional[str] = None,
        current_status: Optional[str] = None,
        previous_value: Any = None,
        current_value: Any = None,
        evidence_observed_tick: Optional[int] = None,
        evidence_source: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        dedup_key = (
            evidence_scope,
            change_type,
            subject_id,
            int(event_id) if event_id is not None else None,
            str(restriction_id) if restriction_id is not None else None,
        )
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)

        item: Dict[str, Any] = {
            "change_type": change_type,
            "evidence_scope": evidence_scope,
        }
        if subject_id is not None:
            item["subject_id"] = str(subject_id)
        if event_id is not None:
            item["event_id"] = int(event_id)
        if restriction_id is not None:
            item["restriction_id"] = str(restriction_id)
        if previous_status is not None:
            item["previous_status"] = str(previous_status)
        if current_status is not None:
            item["current_status"] = str(current_status)
        if previous_value is not None:
            item["previous_value"] = previous_value
        if current_value is not None:
            item["current_value"] = current_value
        if evidence_observed_tick is not None:
            item["evidence_observed_tick"] = int(evidence_observed_tick)
        if evidence_source is not None:
            item["evidence_source"] = str(evidence_source)
        if detail is not None:
            item["detail"] = str(detail)
        if primary:
            primary_changes.append(item)
        else:
            secondary_changes.append(item)
        deltas.append(delta_text)

    # Normalize active/unresolved conflict maps to canonical 4-tuple identities (supports 3-tuple legacy callers).
    prev_active_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {
        _conflict_identity_key(c): c for c in prev.active_conflicts.values()
    }
    curr_active_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {
        _conflict_identity_key(c): c for c in curr.active_conflicts.values()
    }
    prev_unresolved_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {
        _conflict_identity_key(c): c for c in prev.unresolved_historical_conflicts.values()
    }

    def _find_matching_conflict(
        cmap: Mapping[Tuple[str, str, str, str], Dict[str, Any]],
        target: Tuple[str, str, str, str],
    ) -> Tuple[Optional[Tuple[str, str, str, str]], Optional[Dict[str, Any]]]:
        if target in cmap:
            return (target, cmap[target])
        for k, v in cmap.items():
            if _conflict_key_matches(k, target):
                return (k, v)
        return (None, None)

    def _emit_new_event_facts(eid: int, ev: Mapping[str, Any]) -> None:
        nonlocal saw_event_attr_received
        ev_rid = str(ev["restriction_id"])
        _add(
            change_type="LATE_PRE_CLOSE_EVENT_OBSERVED",
            evidence_scope="event",
            subject_id=f"event:{eid}",
            delta_text=f"LATE_PRE_CLOSE_EVENT_OBSERVED:event_id={eid},restriction_id={ev_rid}@tick={ev['observed_tick']}",
            event_id=eid,
            restriction_id=ev_rid,
            current_status=ev["finality_status"],
            evidence_observed_tick=ev["observed_tick"],
            evidence_source=ev.get("source"),
            detail=f"Pre-close {ev['event_type']} event (effective {ev['effective_tick']}) first observed at tick {ev['observed_tick']}",
        )
        # G3: Also report independent timestamped finality / conflict / attribution facts arriving with the same late event!
        ev_fin = str(ev.get("finality_status", "unknown"))
        ev_fin_ts = ev.get("finality_timestamp_observed")
        if ev_fin == "finalized" and ev_fin_ts is not None:
            _add(
                change_type="FINALITY_CONFIRMED",
                evidence_scope="event_finality",
                subject_id=f"event:{eid}",
                delta_text=f"FINALITY_CONFIRMED:event_id={eid},restriction_id={ev_rid},unobserved->finalized@tick={int(ev_fin_ts)}",
                event_id=eid,
                restriction_id=ev_rid,
                previous_status="unobserved",
                current_status="finalized",
                evidence_observed_tick=int(ev_fin_ts),
                evidence_source=ev.get("source"),
                detail=ev.get("finality_detail") or f"Finalization timestamp observed at tick {ev_fin_ts} for newly observed event {eid}",
            )
        elif ev_fin == "reverted" and ev_fin_ts is not None:
            _add(
                change_type="FINALITY_REVERTED",
                evidence_scope="event_finality",
                subject_id=f"event:{eid}",
                delta_text=f"FINALITY_REVERTED:event_id={eid},restriction_id={ev_rid},unobserved->reverted@tick={int(ev_fin_ts)}",
                event_id=eid,
                restriction_id=ev_rid,
                previous_status="unobserved",
                current_status="reverted",
                evidence_observed_tick=int(ev_fin_ts),
                evidence_source=ev.get("source"),
                detail=ev.get("finality_detail") or f"Reversion timestamp observed at tick {ev_fin_ts} for newly observed event {eid}",
            )
        elif ev_fin == "conflicting":
            reported_event_conflicts_detected.add((eid, ev_rid))
            tick_s = f"@tick={int(ev_fin_ts)}" if ev_fin_ts is not None else ""
            _add(
                change_type="EVENT_FINALITY_CONFLICT_DETECTED",
                evidence_scope="event_finality",
                subject_id=f"event:{eid}",
                delta_text=f"EVENT_FINALITY_CONFLICT_DETECTED:event_id={eid},restriction_id={ev_rid},unobserved->conflicting{tick_s}",
                event_id=eid,
                restriction_id=ev_rid,
                previous_status="unobserved",
                current_status="conflicting",
                evidence_observed_tick=int(ev_fin_ts) if ev_fin_ts is not None else None,
                evidence_source=ev.get("source"),
                detail=ev.get("finality_detail") or f"Conflicting finality evidence observed for newly observed event {eid}",
            )
        if ev.get("attributed_customer") is not None and ev.get("attribution_observed_tick") is not None:
            saw_event_attr_received = True
            attr_ts = int(ev["attribution_observed_tick"])
            _add(
                change_type="CUSTOMER_ATTRIBUTION_RECEIVED",
                evidence_scope="attribution",
                subject_id=f"event:{eid}",
                delta_text=f"CUSTOMER_ATTRIBUTION_RECEIVED:event_id={eid},restriction_id={ev_rid},customer={ev['attributed_customer']}@tick={attr_ts}",
                event_id=eid,
                restriction_id=ev_rid,
                current_value=ev["attributed_customer"],
                evidence_observed_tick=attr_ts,
                evidence_source=ev.get("source"),
                detail=f"Event attributed to customer {ev['attributed_customer']}",
            )

    def _emit_attr_and_amount_deltas(eid: int, base_ev: Mapping[str, Any], curr_ev: Mapping[str, Any]) -> None:
        nonlocal saw_event_attr_received
        c_rid = str(curr_ev["restriction_id"])
        prev_attr = base_ev.get("attributed_customer")
        curr_attr = curr_ev.get("attributed_customer")
        if prev_attr is None and curr_attr is not None:
            saw_event_attr_received = True
            tick_s = f"@tick={curr_ev.get('attribution_observed_tick')}" if curr_ev.get("attribution_observed_tick") is not None else ""
            _add(
                change_type="CUSTOMER_ATTRIBUTION_RECEIVED",
                evidence_scope="attribution",
                subject_id=f"event:{eid}",
                delta_text=f"CUSTOMER_ATTRIBUTION_RECEIVED:event_id={eid},restriction_id={c_rid},customer={curr_attr}{tick_s}",
                event_id=eid,
                restriction_id=c_rid,
                current_value=curr_attr,
                evidence_observed_tick=curr_ev.get("attribution_observed_tick"),
                evidence_source=curr_ev.get("source"),
                detail=f"Event attributed to customer {curr_attr}",
            )
        elif prev_attr is not None and curr_attr != prev_attr:
            tick_s = f"@tick={curr_ev.get('attribution_observed_tick')}" if curr_ev.get("attribution_observed_tick") is not None else ""
            _add(
                change_type="CUSTOMER_ATTRIBUTION_UPDATED",
                evidence_scope="attribution",
                subject_id=f"event:{eid}",
                delta_text=f"CUSTOMER_ATTRIBUTION_UPDATED:event_id={eid},restriction_id={c_rid},{prev_attr}->{curr_attr}{tick_s}",
                event_id=eid,
                restriction_id=c_rid,
                previous_value=prev_attr,
                current_value=curr_attr,
                evidence_observed_tick=curr_ev.get("attribution_observed_tick"),
                evidence_source=curr_ev.get("source"),
                detail="Customer attribution changed for previously visible event",
            )

        prev_amt = base_ev.get("amount")
        curr_amt = curr_ev.get("amount")
        if prev_amt is not None and prev_amt != curr_amt:
            _add(
                change_type="RESTRICTION_AMOUNT_UPDATED",
                evidence_scope="event_amount",
                subject_id=f"event:{eid}",
                delta_text=f"RESTRICTION_AMOUNT_UPDATED:event_id={eid},restriction_id={c_rid},{prev_amt}->{curr_amt}",
                event_id=eid,
                restriction_id=c_rid,
                previous_value=prev_amt,
                current_value=curr_amt,
                evidence_observed_tick=curr_ev.get("observed_tick"),
                evidence_source=curr_ev.get("source"),
                detail="Restriction amount changed for previously visible event",
            )

    def _with_origin_context(
        conflict_dict: Mapping[str, Any],
        ev: Optional[Mapping[str, Any]],
        fin_cov_status: Optional[str],
        fin_obs_tick: Optional[int],
    ) -> Dict[str, Any]:
        out = copy.deepcopy(dict(conflict_dict))
        if out.get("conflict_type") == CONFLICT_EVENT_FINALITY and "origin_context" not in out:
            ctx = _build_origin_context(ev, fin_cov_status, fin_obs_tick)
            if ctx:
                out["origin_context"] = ctx
        return out

    # 1. History coverage transitions (conflict resolution handled in section 3 by typed conflict diff!)
    if not prev.coverage_complete and curr.coverage_complete:
        tick_s = f"@tick={curr.coverage_observed_tick}" if curr.coverage_observed_tick is not None else ""
        _add(
            change_type="HISTORY_COVERAGE_COMPLETED",
            evidence_scope="history",
            subject_id="history_coverage",
            delta_text=f"HISTORY_COVERAGE_COMPLETED{tick_s}",
            previous_status=prev.coverage_status,
            current_status=curr.coverage_status,
            evidence_observed_tick=curr.coverage_observed_tick,
            evidence_source="history_coverage",
            detail="History coverage declaration became complete through closing tick",
        )
    elif prev.coverage_complete and not curr.coverage_complete:
        tick_s = f"@tick={curr.coverage_observed_tick}" if curr.coverage_observed_tick is not None else ""
        _add(
            change_type="PRIOR_COVERAGE_SUPERSEDED",
            evidence_scope="history",
            subject_id="history_coverage",
            delta_text=f"PRIOR_COVERAGE_SUPERSEDED:{prev.coverage_status}->{curr.coverage_status}{tick_s}",
            previous_status=prev.coverage_status,
            current_status=curr.coverage_status,
            evidence_observed_tick=curr.coverage_observed_tick,
            evidence_source="history_coverage",
            detail="Prior complete history coverage was superseded or conflicted by newer evidence",
        )
    elif prev.coverage_status != curr.coverage_status:
        tick_s = f"@tick={curr.coverage_observed_tick}" if curr.coverage_observed_tick is not None else ""
        _add(
            change_type="HISTORY_COVERAGE_STATUS_CHANGED",
            evidence_scope="history",
            subject_id="history_coverage",
            delta_text=f"HISTORY_COVERAGE_STATUS_CHANGED:{prev.coverage_status}->{curr.coverage_status}{tick_s}",
            previous_status=prev.coverage_status,
            current_status=curr.coverage_status,
            evidence_observed_tick=curr.coverage_observed_tick,
            evidence_source="history_coverage",
            detail="History coverage status changed without changing completeness flag",
        )

    # 2. Per-event attribute-level diff over ALL visible pre-close events (including reverted!)
    saw_event_attr_received = False
    reported_event_conflicts_detected: set[Tuple[int, str]] = set()
    handled_event_conflicts: set[Tuple[int, str]] = set()
    remaining_unresolved: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    for eid in sorted(set(curr.pre_close_events) - set(prev.pre_close_events)):
        ev = curr.pre_close_events[eid]
        hist_ev = prev.historical_pre_close_events.get(eid)
        if hist_ev is not None and _same_event_object(hist_ev, ev):
            # H5: Previously observed event reappeared after an intermediate missing-evidence review (NOT late!).
            ev_rid = str(ev["restriction_id"])
            _add(
                change_type="PRIOR_PRE_CLOSE_EVENT_REAPPEARED",
                evidence_scope="event",
                subject_id=f"event:{eid}",
                delta_text=f"PRIOR_PRE_CLOSE_EVENT_REAPPEARED:event_id={eid},restriction_id={ev_rid}",
                event_id=eid,
                restriction_id=ev_rid,
                previous_status="absent_in_prior_review",
                current_status=ev["finality_status"],
                evidence_observed_tick=None,
                evidence_source=ev.get("source"),
                detail=f"Previously observed pre-close event {eid} ({ev_rid}) reappeared after being absent in prior review",
            )
            h_fin = str(hist_ev.get("finality_status", "unknown"))
            c_fin = str(ev.get("finality_status", "unknown"))
            c_fin_ts = ev.get("finality_timestamp_observed")
            if h_fin in ("pending", "missing_confirmation_time", "unknown"):
                if c_fin == "finalized" and c_fin_ts is not None:
                    _add(
                        change_type="FINALITY_CONFIRMED",
                        evidence_scope="event_finality",
                        subject_id=f"event:{eid}",
                        delta_text=f"FINALITY_CONFIRMED:event_id={eid},restriction_id={ev_rid},{h_fin}->{c_fin}@tick={int(c_fin_ts)}",
                        event_id=eid,
                        restriction_id=ev_rid,
                        previous_status=h_fin,
                        current_status="finalized",
                        evidence_observed_tick=int(c_fin_ts),
                        evidence_source=ev.get("source"),
                        detail=ev.get("finality_detail") or f"Finalization timestamp observed at tick {c_fin_ts} for reappearing event {eid}",
                    )
                elif c_fin == "reverted" and c_fin_ts is not None:
                    _add(
                        change_type="FINALITY_REVERTED",
                        evidence_scope="event_finality",
                        subject_id=f"event:{eid}",
                        delta_text=f"FINALITY_REVERTED:event_id={eid},restriction_id={ev_rid},{h_fin}->{c_fin}@tick={int(c_fin_ts)}",
                        event_id=eid,
                        restriction_id=ev_rid,
                        previous_status=h_fin,
                        current_status="reverted",
                        evidence_observed_tick=int(c_fin_ts),
                        evidence_source=ev.get("source"),
                        detail=ev.get("finality_detail") or f"Reversion timestamp observed at tick {c_fin_ts} for reappearing event {eid}",
                    )
                elif c_fin == "conflicting":
                    reported_event_conflicts_detected.add((eid, ev_rid))
                    tick_s = f"@tick={int(c_fin_ts)}" if c_fin_ts is not None else ""
                    _add(
                        change_type="EVENT_FINALITY_CONFLICT_DETECTED",
                        evidence_scope="event_finality",
                        subject_id=f"event:{eid}",
                        delta_text=f"EVENT_FINALITY_CONFLICT_DETECTED:event_id={eid},restriction_id={ev_rid},{h_fin}->conflicting{tick_s}",
                        event_id=eid,
                        restriction_id=ev_rid,
                        previous_status=h_fin,
                        current_status="conflicting",
                        evidence_observed_tick=int(c_fin_ts) if c_fin_ts is not None else None,
                        evidence_source=ev.get("source"),
                        detail=ev.get("finality_detail") or f"Conflicting finality evidence observed for reappearing event {eid}",
                    )
            _emit_attr_and_amount_deltas(eid, hist_ev, ev)
        else:
            _emit_new_event_facts(eid, ev)

    for eid in sorted(set(prev.pre_close_events) - set(curr.pre_close_events)):
        pev = prev.pre_close_events[eid]
        _add(
            change_type="PRIOR_PRE_CLOSE_EVENT_REMOVED",
            evidence_scope="event",
            subject_id=f"event:{eid}",
            delta_text=f"PRIOR_PRE_CLOSE_EVENT_REMOVED:event_id={eid},restriction_id={pev.get('restriction_id')}",
            event_id=eid,
            restriction_id=pev.get("restriction_id"),
            previous_status=pev.get("finality_status"),
            evidence_source=pev.get("source"),
            detail="Previously referenced pre-close event is absent from current visible pre-close view",
        )

    for eid in sorted(set(curr.pre_close_events) & set(prev.pre_close_events)):
        pev = prev.pre_close_events[eid]
        cev = curr.pre_close_events[eid]
        if not _same_event_object(pev, cev):
            # H4: Same numeric event_id reused for a different restriction/event object — never merge or resolve!
            _add(
                change_type="PRIOR_PRE_CLOSE_EVENT_REMOVED",
                evidence_scope="event",
                subject_id=f"event:{eid}",
                delta_text=f"PRIOR_PRE_CLOSE_EVENT_REMOVED:event_id={eid},restriction_id={pev.get('restriction_id')}",
                event_id=eid,
                restriction_id=pev.get("restriction_id"),
                previous_status=pev.get("finality_status"),
                evidence_source=pev.get("source"),
                detail="Previously referenced pre-close event object is no longer present (event_id reused by a different object)",
            )
            _emit_new_event_facts(eid, cev)
            continue

        c_rid = str(cev["restriction_id"])
        prev_fin = str(pev.get("finality_status", "unknown"))
        curr_fin = str(cev.get("finality_status", "unknown"))
        prev_fin_ts = pev.get("finality_timestamp_observed")
        curr_fin_ts = cev.get("finality_timestamp_observed")

        if prev_fin != curr_fin:
            if prev_fin == "conflicting" and curr_fin != "conflicting":
                # G4/H4: Leaving 'conflicting' status NEVER implies resolution without superseding proof for the same object!
                handled_event_conflicts.add((eid, c_rid))
                ckey4 = (CONFLICT_EVENT_FINALITY, "event_finality", f"event:{eid}", c_rid)
                matched_k, prior_c = _find_matching_conflict(prev_active_map, ckey4)
                if prior_c is None:
                    matched_k, prior_c = _find_matching_conflict(prev_unresolved_map, ckey4)
                prior_obs_raw = prior_c.get("observed_tick") if prior_c is not None else prev_fin_ts
                prior_obs = (
                    int(prior_obs_raw)
                    if isinstance(prior_obs_raw, int) and not isinstance(prior_obs_raw, bool)
                    else None
                )
                origin_ctx = (
                    prev.historical_conflict_contexts.get(matched_k)
                    if matched_k is not None
                    else None
                ) or (prior_c.get("origin_context") if isinstance(prior_c, Mapping) else None)
                resolved, res_tick, status_lbl, res_detail = _evaluate_event_finality_conflict_resolution(
                    eid,
                    prior_obs,
                    pev,
                    cev,
                    prev,
                    curr,
                    expected_restriction_id=c_rid,
                    origin_fin_cov_status=(
                        origin_ctx.get("finality_coverage_status")
                        if isinstance(origin_ctx, Mapping)
                        else None
                    ),
                )
                if resolved:
                    ctype = "EVENT_FINALITY_CONFLICT_RESOLVED"
                    tick_s = f"@tick={res_tick}" if res_tick is not None else ""
                    _add(
                        change_type=ctype,
                        evidence_scope="event_finality",
                        subject_id=f"event:{eid}",
                        delta_text=f"{ctype}:event_id={eid},restriction_id={c_rid},{prev_fin}->{curr_fin}{tick_s}",
                        event_id=eid,
                        restriction_id=c_rid,
                        previous_status=prev_fin,
                        current_status="resolved",
                        evidence_observed_tick=res_tick,
                        evidence_source=cev.get("source"),
                        detail=res_detail,
                    )
                else:
                    ctype = _SCOPE_LIMITED_CODE[CONFLICT_EVENT_FINALITY]
                    _add(
                        change_type=ctype,
                        evidence_scope="event_finality",
                        subject_id=f"event:{eid}",
                        delta_text=f"{ctype},subject=event:{eid},restriction_id={c_rid}",
                        event_id=eid,
                        restriction_id=c_rid,
                        previous_status="conflicting",
                        current_status=status_lbl,
                        evidence_observed_tick=None,
                        evidence_source=cev.get("source"),
                        detail=res_detail,
                    )
                    base_c = prior_c if prior_c is not None else {
                        "conflict_type": CONFLICT_EVENT_FINALITY,
                        "scope": "event_finality",
                        "subject_id": f"event:{eid}",
                        "event_id": eid,
                        "restriction_id": c_rid,
                        "observed_tick": prior_obs,
                        "detail": res_detail,
                    }
                    remaining_unresolved[ckey4] = _with_origin_context(
                        base_c, pev, prev.finality_coverage_status, prev.finality_observed_tick
                    )
            else:
                if curr_fin == "finalized" and prev_fin in ("pending", "missing_confirmation_time", "unknown"):
                    ctype = "FINALITY_CONFIRMED"
                elif curr_fin == "reverted" and prev_fin in ("pending", "missing_confirmation_time", "unknown"):
                    ctype = "FINALITY_REVERTED"
                elif curr_fin == "conflicting":
                    ctype = "EVENT_FINALITY_CONFLICT_DETECTED"
                    reported_event_conflicts_detected.add((eid, c_rid))
                else:
                    ctype = "FINALITY_EVIDENCE_UPDATED"
                tick_s = f"@tick={curr_fin_ts}" if curr_fin_ts is not None else ""
                _add(
                    change_type=ctype,
                    evidence_scope="event_finality",
                    subject_id=f"event:{eid}",
                    delta_text=f"{ctype}:event_id={eid},restriction_id={c_rid},{prev_fin}->{curr_fin}{tick_s}",
                    event_id=eid,
                    restriction_id=c_rid,
                    previous_status=prev_fin,
                    current_status=curr_fin,
                    evidence_observed_tick=curr_fin_ts,
                    evidence_source=cev.get("source"),
                    detail=cev.get("finality_detail"),
                )
        elif prev_fin_ts != curr_fin_ts:
            tick_s = f"@tick={curr_fin_ts}" if curr_fin_ts is not None else ""
            _add(
                change_type="FINALITY_EVIDENCE_UPDATED",
                evidence_scope="event_finality",
                subject_id=f"event:{eid}",
                delta_text=f"FINALITY_EVIDENCE_UPDATED:event_id={eid},restriction_id={c_rid}{tick_s}",
                event_id=eid,
                restriction_id=c_rid,
                previous_status=prev_fin,
                current_status=curr_fin,
                previous_value=prev_fin_ts,
                current_value=curr_fin_ts,
                evidence_observed_tick=curr_fin_ts,
                evidence_source=cev.get("source"),
                detail="Observed finality timestamp changed for previously visible event",
            )

        prev_attr = pev.get("attributed_customer")
        curr_attr = cev.get("attributed_customer")
        if prev_attr is None and curr_attr is not None:
            saw_event_attr_received = True
            tick_s = f"@tick={cev.get('attribution_observed_tick')}" if cev.get("attribution_observed_tick") is not None else ""
            _add(
                change_type="CUSTOMER_ATTRIBUTION_RECEIVED",
                evidence_scope="attribution",
                subject_id=f"event:{eid}",
                delta_text=f"CUSTOMER_ATTRIBUTION_RECEIVED:event_id={eid},restriction_id={c_rid},customer={curr_attr}{tick_s}",
                event_id=eid,
                restriction_id=c_rid,
                current_value=curr_attr,
                evidence_observed_tick=cev.get("attribution_observed_tick"),
                evidence_source=cev.get("source"),
                detail=f"Event attributed to customer {curr_attr}",
            )
        elif prev_attr is not None and curr_attr != prev_attr:
            tick_s = f"@tick={cev.get('attribution_observed_tick')}" if cev.get("attribution_observed_tick") is not None else ""
            _add(
                change_type="CUSTOMER_ATTRIBUTION_UPDATED",
                evidence_scope="attribution",
                subject_id=f"event:{eid}",
                delta_text=f"CUSTOMER_ATTRIBUTION_UPDATED:event_id={eid},restriction_id={c_rid},{prev_attr}->{curr_attr}{tick_s}",
                event_id=eid,
                restriction_id=c_rid,
                previous_value=prev_attr,
                current_value=curr_attr,
                evidence_observed_tick=cev.get("attribution_observed_tick"),
                evidence_source=cev.get("source"),
                detail="Customer attribution changed for previously visible event",
            )

        prev_amt = pev.get("amount")
        curr_amt = cev.get("amount")
        if prev_amt != curr_amt:
            _add(
                change_type="RESTRICTION_AMOUNT_UPDATED",
                evidence_scope="event_amount",
                subject_id=f"event:{eid}",
                delta_text=f"RESTRICTION_AMOUNT_UPDATED:event_id={eid},restriction_id={c_rid},{prev_amt}->{curr_amt}",
                event_id=eid,
                restriction_id=c_rid,
                previous_value=prev_amt,
                current_value=curr_amt,
                evidence_observed_tick=cev.get("observed_tick"),
                evidence_source=cev.get("source"),
                detail="Restriction amount changed for previously visible event",
            )

    # 3. Typed conflict lifecycle diffing strictly by 4-tuple (conflict_type, scope, subject_id, restriction_id) (E4, F4, G4, G5, H4)
    resolved_snap_map = dict(curr.resolved_snapshot_conflicts)

    for key in sorted(set(curr_active_map) - set(prev_active_map)):
        cd = curr_active_map[key]
        ctype, scope, subj, crid = key
        eid_opt = cd.get("event_id")
        if ctype == CONFLICT_EVENT_FINALITY and eid_opt is not None and (int(eid_opt), crid) in reported_event_conflicts_detected:
            continue
        code = _DETECTED_CODE.get(ctype, "CONFLICT_DETECTED")
        obs_t = cd.get("observed_tick")
        tick_s = f"@tick={obs_t}" if obs_t is not None else ""
        subj_s = f",subject={subj}" if subj else ""
        rid_s = f",restriction_id={crid}" if crid else ""
        _add(
            change_type=code,
            evidence_scope=scope,
            subject_id=subj or None,
            delta_text=f"{code}{subj_s}{rid_s}{tick_s}",
            event_id=int(eid_opt) if eid_opt is not None else None,
            restriction_id=cd.get("restriction_id"),
            previous_status="non_conflicting",
            current_status="conflicting",
            evidence_observed_tick=int(obs_t) if obs_t is not None else None,
            evidence_source=scope,
            detail=cd.get("detail") or f"Conflict detected for {ctype}",
        )

    for key in sorted(set(prev_active_map) - set(curr_active_map)):
        cd = prev_active_map[key]
        ctype, scope, subj, crid = key
        eid_opt = cd.get("event_id")
        prior_obs_raw = cd.get("observed_tick")
        prior_obs = int(prior_obs_raw) if isinstance(prior_obs_raw, int) and not isinstance(prior_obs_raw, bool) else None
        subj_s = f",subject={subj}" if subj else ""
        rid_s = f",restriction_id={crid}" if crid else ""

        if ctype == CONFLICT_EVENT_FINALITY and eid_opt is not None and (int(eid_opt), crid) in handled_event_conflicts:
            continue

        # Absence of a prior conflict NEVER proves resolution by itself (F4, G4)!
        if ctype == CONFLICT_SNAPSHOT:
            if subj in resolved_snap_map:
                res_tick = resolved_snap_map[subj]
                code = _RESOLVED_CODE[CONFLICT_SNAPSHOT]
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}@tick={res_tick}",
                    previous_status="conflicting",
                    current_status="resolved",
                    evidence_observed_tick=res_tick,
                    evidence_source=scope,
                    detail=f"Superseding consistent snapshot evidence observed at tick {res_tick} for {subj}",
                )
            else:
                code = _OUT_OF_SCOPE_CODE[CONFLICT_SNAPSHOT]
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}",
                    previous_status="conflicting",
                    current_status="out_of_scope",
                    evidence_observed_tick=None,
                    evidence_source=scope,
                    detail=f"Prior {ctype} ({subj}) is outside the current review's direct-snapshot window; no superseding corrective evidence was observed",
                )
                remaining_unresolved[key] = copy.deepcopy(dict(cd))
        elif ctype == CONFLICT_HISTORY_COVERAGE:
            has_superseding = (
                curr.coverage_status in ("complete", "incomplete")
                and curr.coverage_observed_tick is not None
                and (prior_obs is None or curr.coverage_observed_tick > prior_obs)
            )
            if has_superseding:
                code = _RESOLVED_CODE[ctype]
                tick_s = f"@tick={curr.coverage_observed_tick}" if curr.coverage_observed_tick is not None else ""
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}{tick_s}",
                    previous_status="conflicting",
                    current_status="resolved",
                    evidence_observed_tick=curr.coverage_observed_tick,
                    evidence_source=scope,
                    detail=f"Superseding history coverage declaration observed at tick {curr.coverage_observed_tick}",
                )
            else:
                code = _SCOPE_LIMITED_CODE[ctype]
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}",
                    previous_status="conflicting",
                    current_status="comparison_scope_limited",
                    evidence_observed_tick=None,
                    evidence_source=scope,
                    detail=f"Prior {ctype} is no longer active, but no superseding corrective declaration proves resolution",
                )
                remaining_unresolved[key] = copy.deepcopy(dict(cd))
        elif ctype == CONFLICT_FINALITY_COVERAGE:
            has_superseding = (
                curr.finality_coverage_status in ("complete", "incomplete")
                and curr.finality_observed_tick is not None
                and (prior_obs is None or curr.finality_observed_tick > prior_obs)
            )
            if has_superseding:
                code = _RESOLVED_CODE[ctype]
                tick_s = f"@tick={curr.finality_observed_tick}" if curr.finality_observed_tick is not None else ""
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}{tick_s}",
                    previous_status="conflicting",
                    current_status="resolved",
                    evidence_observed_tick=curr.finality_observed_tick,
                    evidence_source=scope,
                    detail=f"Superseding finality assertion observed at tick {curr.finality_observed_tick}",
                )
            else:
                code = _SCOPE_LIMITED_CODE[ctype]
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}",
                    previous_status="conflicting",
                    current_status="comparison_scope_limited",
                    evidence_observed_tick=None,
                    evidence_source=scope,
                    detail=f"Prior {ctype} is no longer active, but no superseding corrective assertion proves resolution",
                )
                remaining_unresolved[key] = copy.deepcopy(dict(cd))
        elif ctype == CONFLICT_EVENT_FINALITY:
            eid_i = int(eid_opt) if eid_opt is not None else None
            if eid_i is None and subj.startswith("event:"):
                try:
                    eid_i = int(subj.split(":", 1)[1])
                except ValueError:
                    eid_i = None
            pev = prev.pre_close_events.get(eid_i) if eid_i is not None else None
            cev = curr.pre_close_events.get(eid_i) if eid_i is not None else None
            expected_rid = crid or (str(pev.get("restriction_id") or "") if pev is not None else None)
            resolved, res_tick, status_lbl, res_detail = _evaluate_event_finality_conflict_resolution(
                eid_i,
                prior_obs,
                pev,
                cev,
                prev,
                curr,
                expected_restriction_id=expected_rid or None,
            )
            if resolved:
                code = _RESOLVED_CODE[ctype]
                tick_s = f"@tick={res_tick}" if res_tick is not None else ""
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}{rid_s}{tick_s}",
                    event_id=eid_i,
                    restriction_id=cd.get("restriction_id"),
                    previous_status="conflicting",
                    current_status="resolved",
                    evidence_observed_tick=res_tick,
                    evidence_source=scope,
                    detail=res_detail,
                )
            else:
                code = _SCOPE_LIMITED_CODE[ctype]
                _add(
                    change_type=code,
                    evidence_scope=scope,
                    subject_id=subj or None,
                    delta_text=f"{code}{subj_s}{rid_s}",
                    event_id=eid_i,
                    restriction_id=cd.get("restriction_id"),
                    previous_status="conflicting",
                    current_status=status_lbl,
                    evidence_observed_tick=None,
                    evidence_source=scope,
                    detail=res_detail,
                )
                remaining_unresolved[key] = _with_origin_context(
                    cd, pev, prev.finality_coverage_status, prev.finality_observed_tick
                )
        else:
            code = _SCOPE_LIMITED_CODE.get(ctype, "PRIOR_CONFLICT_COMPARISON_SCOPE_LIMITED")
            _add(
                change_type=code,
                evidence_scope=scope,
                subject_id=subj or None,
                delta_text=f"{code}{subj_s}{rid_s}",
                event_id=int(eid_opt) if eid_opt is not None else None,
                restriction_id=cd.get("restriction_id"),
                previous_status="conflicting",
                current_status="comparison_scope_limited",
                evidence_observed_tick=None,
                evidence_source=scope,
                detail=f"Previously active {ctype} is no longer in visible scope; resolution cannot be proved",
            )
            remaining_unresolved[key] = copy.deepcopy(dict(cd))

    # 3b. Re-evaluate previously out-of-scope / unresolved historical conflicts carried across intermediate reviews (G5, H4, H5)
    for key in sorted(set(prev_unresolved_map) - set(prev_active_map) - set(curr_active_map)):
        cd = prev_unresolved_map[key]
        ctype, scope, subj, crid = key
        eid_opt = cd.get("event_id")
        prior_obs_raw = cd.get("observed_tick")
        prior_obs = int(prior_obs_raw) if isinstance(prior_obs_raw, int) and not isinstance(prior_obs_raw, bool) else None
        subj_s = f",subject={subj}" if subj else ""
        rid_s = f",restriction_id={crid}" if crid else ""

        if ctype == CONFLICT_EVENT_FINALITY and eid_opt is not None and (int(eid_opt), crid) in handled_event_conflicts:
            continue

        resolved_now = False
        res_tick_now: Optional[int] = None
        res_detail_now = ""
        res_eid: Optional[int] = int(eid_opt) if eid_opt is not None else None
        origin_ctx: Dict[str, Any] = {}

        if ctype == CONFLICT_SNAPSHOT:
            if subj in resolved_snap_map:
                resolved_now = True
                res_tick_now = resolved_snap_map[subj]
                res_detail_now = f"Superseding consistent snapshot evidence observed at tick {res_tick_now} for {subj}"
        elif ctype == CONFLICT_HISTORY_COVERAGE:
            if (
                curr.coverage_status in ("complete", "incomplete")
                and curr.coverage_observed_tick is not None
                and (prior_obs is None or curr.coverage_observed_tick > prior_obs)
            ):
                resolved_now = True
                res_tick_now = curr.coverage_observed_tick
                res_detail_now = f"Superseding history coverage declaration observed at tick {curr.coverage_observed_tick}"
        elif ctype == CONFLICT_FINALITY_COVERAGE:
            if (
                curr.finality_coverage_status in ("complete", "incomplete")
                and curr.finality_observed_tick is not None
                and (prior_obs is None or curr.finality_observed_tick > prior_obs)
            ):
                resolved_now = True
                res_tick_now = curr.finality_observed_tick
                res_detail_now = f"Superseding finality assertion observed at tick {curr.finality_observed_tick}"
        elif ctype == CONFLICT_EVENT_FINALITY:
            eid_i = res_eid
            if eid_i is None and subj.startswith("event:"):
                try:
                    eid_i = int(subj.split(":", 1)[1])
                except ValueError:
                    eid_i = None
            res_eid = eid_i
            origin_ctx = (
                prev.historical_conflict_contexts.get(key)
                or (cd.get("origin_context") if isinstance(cd.get("origin_context"), Mapping) else {})
            )
            pev_curr = prev.pre_close_events.get(eid_i) if eid_i is not None else None
            origin_ev: Optional[Mapping[str, Any]] = None
            if pev_curr is not None and _same_event_object(None, pev_curr, expected_restriction_id=crid or None):
                origin_ev = pev_curr
            elif origin_ctx and any(k in origin_ctx for k in ("finality_status", "event_type", "effective_tick")):
                origin_ev = {
                    "event_id": eid_i,
                    "restriction_id": crid,
                    "event_type": origin_ctx.get("event_type", ""),
                    "effective_tick": origin_ctx.get("effective_tick"),
                    "observed_tick": origin_ctx.get("observed_tick"),
                    "finality_status": origin_ctx.get("finality_status", "unknown"),
                    "finality_timestamp_observed": origin_ctx.get("finality_timestamp_observed"),
                }
            elif eid_i is not None:
                h_ev = prev.historical_pre_close_events.get(eid_i)
                if h_ev is not None and _same_event_object(None, h_ev, expected_restriction_id=crid or None):
                    origin_ev = h_ev
            cev = curr.pre_close_events.get(eid_i) if eid_i is not None else None
            resolved_now, res_tick_now, _lbl, res_detail_now = _evaluate_event_finality_conflict_resolution(
                eid_i,
                prior_obs,
                origin_ev,
                cev,
                prev,
                curr,
                expected_restriction_id=crid or None,
                origin_fin_cov_status=(
                    origin_ctx.get("finality_coverage_status")
                    if origin_ctx and "finality_coverage_status" in origin_ctx
                    else None
                ),
            )

        if resolved_now:
            code = _RESOLVED_CODE[ctype]
            tick_s = f"@tick={res_tick_now}" if res_tick_now is not None else ""
            _add(
                change_type=code,
                evidence_scope=scope,
                subject_id=subj or None,
                delta_text=f"{code}{subj_s}{rid_s}{tick_s}",
                event_id=res_eid,
                restriction_id=cd.get("restriction_id"),
                previous_status="conflicting",
                current_status="resolved",
                evidence_observed_tick=res_tick_now,
                evidence_source=scope,
                detail=res_detail_now,
            )
        else:
            rem_cd = copy.deepcopy(dict(cd))
            if ctype == CONFLICT_EVENT_FINALITY and "origin_context" not in rem_cd and origin_ctx:
                rem_cd["origin_context"] = copy.deepcopy(dict(origin_ctx))
            remaining_unresolved[key] = rem_cd

    # Honest fallback ONLY when a legacy prior record had untyped CONFLICTING_EVIDENCE and it cleared
    if prev.has_untyped_prior_conflict and not curr_active_map:
        _add(
            change_type="PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED",
            evidence_scope="legacy_untyped_conflict",
            subject_id="legacy_conflict",
            delta_text="PRIOR_CONFLICT_RESOLVED_COMPARISON_SCOPE_LIMITED",
            previous_status="conflicting_untyped",
            current_status="comparison_scope_limited",
            detail="Legacy prior record did not record typed conflict source; conflict is no longer active",
        )

    # 4. Independent position-level finality coverage transitions (NEVER suppressed by event-level finality!) (F3)
    prior_had_fin_tracking = (
        prev.finality_coverage_status is not None
        or prev.has_legacy_pending_reason
        or (
            curr.finality_observed_tick is not None
            and prev.review_tick is not None
            and curr.finality_observed_tick > prev.review_tick
        )
    )
    if (
        prev.finality_coverage_complete is not True
        and curr.finality_coverage_complete is True
        and prior_had_fin_tracking
    ):
        tick_s = f"@tick={curr.finality_observed_tick}" if curr.finality_observed_tick is not None else ""
        _add(
            change_type="FINALITY_COVERAGE_COMPLETED",
            evidence_scope="finality",
            subject_id="finality_coverage",
            delta_text=f"FINALITY_COVERAGE_COMPLETED{tick_s}",
            previous_status=str(prev.finality_coverage_status or "pending"),
            current_status=str(curr.finality_coverage_status or "complete"),
            evidence_observed_tick=curr.finality_observed_tick,
            evidence_source="finality_coverage",
            detail="Position-level finality assertion completed through closing tick",
        )
    elif (
        prev.finality_coverage_complete is True
        and curr.finality_coverage_complete is False
        and curr.finality_coverage_status == "incomplete"
    ):
        tick_s = f"@tick={curr.finality_observed_tick}" if curr.finality_observed_tick is not None else ""
        _add(
            change_type="FINALITY_COVERAGE_SUPERSEDED",
            evidence_scope="finality",
            subject_id="finality_coverage",
            delta_text=f"FINALITY_COVERAGE_SUPERSEDED{tick_s}",
            previous_status="complete",
            current_status="incomplete",
            evidence_observed_tick=curr.finality_observed_tick,
            evidence_source="finality_coverage",
            detail="Prior complete finality assertion was superseded by incomplete assertion",
        )
    elif (
        prev.finality_coverage_complete is True
        and curr.finality_coverage_status in ("not_declared", "missing")
    ):
        _add(
            change_type="PRIOR_FINALITY_ASSERTION_MISSING",
            evidence_scope="finality",
            subject_id="finality_coverage",
            delta_text=f"PRIOR_FINALITY_ASSERTION_MISSING:complete->{curr.finality_coverage_status}",
            previous_status="complete",
            current_status=str(curr.finality_coverage_status),
            evidence_observed_tick=None,
            evidence_source="finality_coverage",
            detail="Previously present complete finality assertion is absent from current input without superseding proof",
        )

    # 5. Omnibus attribution fallback (only if not already captured per event)
    prev_omni_unalloc = (
        prev.effective_determination in ("UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED")
        or prev.status in ("UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED")
    )
    if (
        not saw_event_attr_received
        and prev_omni_unalloc
        and curr.omnibus_unallocated_qty == 0
        and curr.omnibus_status in ("RESOLVED", "WALLET_BLOCKED_ATTRIBUTED")
    ):
        _add(
            change_type="CUSTOMER_ATTRIBUTION_RECEIVED",
            evidence_scope="attribution",
            subject_id="omnibus_wallet",
            delta_text="CUSTOMER_ATTRIBUTION_RECEIVED",
            previous_status=str(prev.effective_determination if prev.effective_determination in ("UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED") else prev.status),
            current_status=curr.omnibus_status,
            evidence_source="omnibus_attribution",
            detail="Previously unallocated omnibus restriction is now attributed",
        )

    # 6. Secondary summary: capacity bounds transition
    prev_b_list = list(prev.capacity_bounds) if prev.capacity_bounds is not None else None
    curr_b_list = list(curr.capacity_bounds) if curr.capacity_bounds is not None else None
    if prev_b_list != curr_b_list:
        _add(
            change_type="CAPACITY_BOUNDS_UPDATED",
            evidence_scope="capacity",
            subject_id="wallet_capacity",
            delta_text=f"CAPACITY_BOUNDS_UPDATED:{prev_b_list}->{curr_b_list}",
            primary=False,
            previous_value=prev_b_list,
            current_value=curr_b_list,
            detail="Feasible ordinary transfer capacity bounds updated",
        )

    all_changes = primary_changes + secondary_changes
    primary_types = list(dict.fromkeys(ch["change_type"] for ch in primary_changes))

    if primary_types:
        reason = "+".join(primary_types)
    elif prev.effective_determination != curr.effective_determination:
        reason = "determination_updated_comparison_scope_limited"
        deltas.append("comparison_scope_limited_prior_record_lacks_detailed_evidence_delta")
    else:
        reason = "none"

    changed = (
        prev.effective_determination != curr.effective_determination
        or bool(primary_changes)
        or (prev.status == "UNKNOWN" and curr.status != "UNKNOWN")
        or (prev.status == "UNALLOCATED" and curr.omnibus_status == "RESOLVED")
    )
    if not deltas:
        deltas.append("review_reconfirmed_no_new_pre_close_delta")

    return EvidenceDeltaReport(
        amendment_reason=reason,
        evidence_delta=tuple(deltas),
        evidence_changes=tuple(all_changes),
        changed=changed,
        remaining_unresolved_conflicts=tuple(remaining_unresolved[k] for k in sorted(remaining_unresolved)),
    )
