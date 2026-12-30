"""Metadata-driven 7-field linked exception record generator, validator, and append-only history store.

Zero case-ID hardcoding and zero oracle/expected-table dependencies. Every record is derived
strictly from ReconstructionResult objects computed at the stated review tick R.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .errors import ChainIntegrityError, InputContractError, ValidationError
from .evidence_deltas import compare_visible_evidence, snapshot_from_result
from .fs_safety import _check_no_symlink_components, _mkdir_parents_safely, assert_safe_file_path
from .ordering import canonical_event_sort_key, extract_order_key_from_mapping
from .quantities import (
    OMNIBUS_SCOPES,
    VALID_STRING_DETERMINATIONS,
    effective_determination,
    validate_allocation_invariants,
    validate_capacity_invariants,
    validate_determination_value,
    validate_effective_determination,
    validate_quantity_feasibility,
    validate_quantity_invariants,
    validate_record_quantities_and_determination,
)
from .reconstruct import reconstruct_position
from .schema_validation import SchemaCheckReport, assert_structural_valid, validate_structural
from .strict_json import loads_strict_json
from .types import (
    ALL_CONFLICT_TYPES,
    CONFLICT_ATTRIBUTION,
    CONFLICT_EVENT_FINALITY,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_SNAPSHOT,
    SCHEMA_VERSION_RECORD,
    PositionSpec,
    RecordScope,
    ReconstructionResult,
    canonical_scope_digest,
    default_record_id,
    record_scope_key,
    require_int,
)

_EXPECTED_CONFLICT_SCOPE = {
    CONFLICT_HISTORY_COVERAGE: "history",
    CONFLICT_FINALITY_COVERAGE: "finality",
    CONFLICT_EVENT_FINALITY: "event_finality",
    CONFLICT_SNAPSHOT: "snapshot",
    CONFLICT_ATTRIBUTION: "attribution",
}


@dataclass(frozen=True)
class AppendRecordResult:
    """Structured result returned by append_exception_record_with_result under the history lock (F5)."""

    operation: str  # "created" | "appended" | "idempotent_noop"
    effective_record: Dict[str, Any]
    created: bool
    appended: bool
    idempotent: bool


def _legacy_default_record_id(position_id: str, review_tick: int, label_suffix: Optional[str] = None) -> str:
    """Legacy default record ID format (kept strictly for backward-compatible idempotency checks)."""
    stem = position_id[4:] if position_id.startswith("POS-") else position_id
    suffix = label_suffix if label_suffix is not None else f"R{review_tick}"
    return f"EX-{stem}-{suffix}"


def _derive_event_times(result: ReconstructionResult) -> Tuple[Optional[int], Optional[int], List[Dict[str, Any]]]:
    """Derive effective_tick, observed_tick, and per-event references purely from visible events.

    Always retains BOTH applied pre-close events AND reverted pre-close events (E5, D5-B) so
    subsequent reviews never forget already-observed reverted events or re-report them as late.
    """
    reverted_pre = [e for e in result.excluded_events if e.get("reason") == "reverted_by_reorg"]
    combined: List[Tuple[bool, Mapping[str, Any]]] = [
        (False, e) for e in result.included_events
    ] + [
        (True, e) for e in reverted_pre
    ]
    combined.sort(
        key=lambda item: canonical_event_sort_key(
            int(item[1]["effective_tick"]),
            extract_order_key_from_mapping(item[1]),
            int(item[1]["event_id"]),
        )
    )
    pre_close_events = [ev for _is_rev, ev in combined]

    refs: List[Dict[str, Any]] = []
    for is_reverted, ev in combined:
        ref: Dict[str, Any] = {
            "event_id": int(ev["event_id"]),
            "restriction_id": str(ev["restriction_id"]),
            "event_type": str(ev["event_type"]),
            "effective_tick": int(ev["effective_tick"]),
            "observed_tick": int(ev["observed_tick"]),
            "amount": ev.get("amount"),
            "source": str(ev["source"]),
            "finality_status": str(ev.get("finality_status", "finalized")),
            "excluded_from_replay": bool(is_reverted),
        }
        if is_reverted:
            ref["exclusion_reason"] = "reverted_by_reorg"
        if ev.get("attributed_customer") is not None:
            ref["attributed_customer"] = str(ev["attributed_customer"])
        if ev.get("attribution_observed_tick") is not None:
            ref["attribution_observed_tick"] = int(ev["attribution_observed_tick"])
        if ev.get("finality_timestamp_observed") is not None:
            ref["finality_timestamp_observed"] = int(ev["finality_timestamp_observed"])
        ok = extract_order_key_from_mapping(ev)
        if ok is not None:
            ref["block_number"] = ok[0]
            ref["transaction_index"] = ok[1]
            ref["log_index"] = ok[2]
        refs.append(ref)

    if not pre_close_events:
        if not result.coverage_complete or result.status == "UNKNOWN":
            return (None, None, [])
        post_events = [e for e in result.excluded_events if e.get("reason") == "effective_after_close"]
        if len(post_events) == 1:
            pe = post_events[0]
            pe_ref: Dict[str, Any] = {
                "event_id": int(pe["event_id"]),
                "restriction_id": str(pe["restriction_id"]),
                "event_type": str(pe["event_type"]),
                "effective_tick": int(pe["effective_tick"]),
                "observed_tick": int(pe["observed_tick"]),
                "amount": pe.get("amount"),
                "source": str(pe["source"]),
                "finality_status": str(pe.get("finality_status", "finalized")),
                "excluded_from_replay": True,
                "exclusion_reason": "effective_after_close",
            }
            pe_ok = extract_order_key_from_mapping(pe)
            if pe_ok is not None:
                pe_ref["block_number"] = pe_ok[0]
                pe_ref["transaction_index"] = pe_ok[1]
                pe_ref["log_index"] = pe_ok[2]
            return (int(pe["effective_tick"]), int(pe["observed_tick"]), [pe_ref])
        return (None, result.coverage_observed_tick, [])

    if len(pre_close_events) == 1:
        ev = pre_close_events[0]
        eff_tick = int(ev["effective_tick"])
        obs_tick = int(ev["observed_tick"])
        attr_obs = ev.get("attribution_observed_tick")
        fin_obs = ev.get("finality_timestamp_observed")
        for cand in (attr_obs, fin_obs):
            if cand is not None and int(cand) <= result.reviewed_at and int(cand) > obs_tick:
                obs_tick = int(cand)
        return (eff_tick, obs_tick, refs)

    latest_ev = max(pre_close_events, key=lambda e: (int(e["observed_tick"]), int(e["effective_tick"]), int(e["event_id"])))
    obs_tick = int(latest_ev["observed_tick"])
    for ev in pre_close_events:
        for key in ("attribution_observed_tick", "finality_timestamp_observed"):
            cand = ev.get(key)
            if cand is not None and int(cand) <= result.reviewed_at and int(cand) > obs_tick:
                obs_tick = int(cand)
    return (int(latest_ev["effective_tick"]), obs_tick, refs)


def build_exception_record(
    result: ReconstructionResult,
    *,
    record_id: Optional[str] = None,
    prior_record: Optional[Mapping[str, Any]] = None,
    source_ref: Optional[str] = None,
    label_suffix: Optional[str] = None,
    amendment_reason_override: Optional[str] = None,
    evidence_delta_override: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Construct one 7-field linked exception record purely from ReconstructionResult."""
    scope_obj = RecordScope(
        position_id=result.position_id,
        asset_identifier=result.asset_id,
        custody_location_ref=result.custody_ref,
        wallet_address=result.wallet_address,
        network=result.network,
        close_tick=result.close_at,
    )
    rec_id = record_id or default_record_id(scope_obj, result.reviewed_at, label_suffix)
    eff_tick, obs_tick, event_refs = _derive_event_times(result)

    if result.omnibus is not None and result.omnibus.omnibus_status in (
        "UNALLOCATED",
        "WALLET_BLOCKED_UNATTRIBUTED",
        "WALLET_BLOCKED_ATTRIBUTED",
    ):
        det_value: Any = result.omnibus.omnibus_status
        base_status = (
            result.omnibus.omnibus_status
            if result.omnibus.omnibus_status in ("UNALLOCATED", "WALLET_BLOCKED_UNATTRIBUTED")
            else "RESOLVED"
        )
        affected_qty: Optional[int] = result.omnibus.wallet_restricted_total
        unalloc_qty: Optional[int] = result.omnibus.unallocated_restricted_qty
        cap_bounds: Optional[List[int]] = (
            [result.omnibus.wallet_capacity_C, result.omnibus.wallet_capacity_C]
            if result.omnibus.wallet_capacity_C is not None
            else None
        )
    elif result.closing_transfer_capacity is None:
        det_value = "UNKNOWN"
        base_status = "UNKNOWN"
        affected_qty = None
        unalloc_qty = 0 if result.omnibus is None else None
        cap_bounds = None
    else:
        det_value = result.closing_transfer_capacity
        base_status = "RESOLVED"
        affected_qty = result.confirmed_restricted_quantity
        unalloc_qty = 0
        cap_bounds = [result.closing_transfer_capacity, result.closing_transfer_capacity]

    if eff_tick is None:
        basis = "insufficient_visible_evidence"
    elif result.omnibus is not None and any(r.get("attributed_customer") for r in event_refs) and prior_record is not None:
        basis = "late_custodian_attribution_confirmation"
    elif result.finality_coverage_complete is not None and prior_record is not None:
        basis = "post_review_finality_confirmation"
    elif result.finality_coverage_complete is not None:
        basis = "finality_aware_event_log"
    elif prior_record is not None:
        basis = "late_custodian_or_ledger_confirmation"
    else:
        basis = result.source_type

    if eff_tick is None and result.finality_status == "unknown":
        fin_status_field = "unknown"
    elif result.finality_status in ("finalized", "pending", "reverted", "conflicting", "missing_confirmation_time", "unknown"):
        fin_status_field = result.finality_status
    else:
        fin_status_field = "not_applicable"

    prior_id: Optional[str] = None
    initial_det: Any = det_value
    amended_det: Any = None
    amend_reason: Optional[str] = None
    evidence_delta: List[str] = []
    status_out = base_status

    if prior_record is not None:
        p_disp = prior_record["disposition_and_corrections"]
        prior_id = str(p_disp["record_id"])
        initial_det = p_disp["initial_determination"]
        prior_effective_det = (
            p_disp["amended_determination"]
            if p_disp["amended_determination"] is not None
            else p_disp["initial_determination"]
        )
        status_out = "AMENDED"
        amended_det = det_value
        if result.amendment is not None:
            amend_reason = amendment_reason_override or result.amendment.amendment_reason
            evidence_delta = list(evidence_delta_override or result.amendment.evidence_delta)
        else:
            amend_reason = amendment_reason_override or (
                f"updated_determination_from_{prior_effective_det}_to_{det_value}"
            )
            evidence_delta = list(evidence_delta_override or ["new_review_snapshot"])

    cust_bounds_map: Optional[Dict[str, List[int]]] = None
    qty_scope: Dict[str, Any] = {
        "position_balance": result.initial_balance,
        "affected_quantity": affected_qty,
        "quantity_under_review": result.quantity_under_review,
        "scope": result.scope,
        "unallocated_portion": unalloc_qty,
        "capacity_bounds": cap_bounds,
        "customer_bounds": cust_bounds_map,
    }
    if result.omnibus is not None and result.omnibus.customer_bounds is not None:
        cust_bounds_map = {k: list(v) for k, v in sorted(result.omnibus.customer_bounds.items())}
        qty_scope["customer_bounds"] = cust_bounds_map
        qty_scope["customer_bounds_coverage"] = result.omnibus.customer_bounds_coverage or "complete"
        if result.omnibus.customer_balances is not None:
            qty_scope["customer_balances"] = dict(sorted(result.omnibus.customer_balances.items()))

    prov_out: Dict[str, Any] = {
        "source_type": result.source_type,
        "source_ref": source_ref or result.source_label,
        "coverage_complete_through_C": "yes" if result.coverage_complete else "no",
        "coverage_status": result.coverage_status,
        "verification_method": result.verification_method,
        "reason_codes": list(result.reason_codes),
        "event_references": event_refs,
        "finality_coverage_status": result.finality_coverage_status,
        "finality_observed_tick": result.finality_observed_tick,
        "active_conflicts": [dict(c) for c in result.conflicts],
    }
    if result.unresolved_historical_conflicts:
        prov_out["unresolved_historical_conflicts"] = [
            copy.deepcopy(dict(c)) for c in result.unresolved_historical_conflicts
        ]

    return {
        "schema_version": SCHEMA_VERSION_RECORD,
        "position_and_custody_ref": {
            "position_id": result.position_id,
            "custody_location_ref": result.custody_ref,
            "network": result.network,
            "wallet_address": result.wallet_address,
            "asset_identifier": result.asset_id,
        },
        "close_reference": {
            "close_tick": result.close_at,
            "close_label": result.close_label,
            "timezone": result.timezone,
        },
        "effective_time": {
            "effective_tick": eff_tick,
            "basis": basis,
            "finality_status": fin_status_field,
        },
        "observation_time": {
            "observed_tick": obs_tick,
            "review_tick": result.reviewed_at,
        },
        "quantity_and_scope": qty_scope,
        "evidence_provenance": prov_out,
        "disposition_and_corrections": {
            "record_id": rec_id,
            "initial_determination": initial_det,
            "status": status_out,
            "amended_determination": amended_det,
            "amendment_reason": amend_reason,
            "prior_record_id": prior_id,
            "evidence_delta": evidence_delta,
            "escalation_required": bool(result.escalation_required),
        },
    }


def _require_record_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{label} must be an integer (not bool/float/str/null), got {type(value).__name__} ({value!r})")
    return value


_VALID_EVENT_FINALITY_STATUSES = frozenset(
    {"finalized", "pending", "reverted", "conflicting", "missing_confirmation_time", "unknown"}
)
_BLOCKING_REASON_CODES = frozenset(
    {
        "MISSING_HISTORY",
        "PENDING_FINALITY",
        "CONFLICTING_EVIDENCE",
        "AMBIGUOUS_EVENT_ORDER",
        "MISSING_CONFIRMATION_TIME",
    }
)


_EVENT_SUBJ_RE = re.compile(r"^event:(-?[0-9]+)$")
_SNAP_SUBJ_RE = re.compile(r"^snapshot:(-?[0-9]+)$")
_ALLOWED_ORIGIN_CTX_KEYS = frozenset(
    {
        "event_type",
        "effective_tick",
        "observed_tick",
        "finality_status",
        "finality_timestamp_observed",
        "finality_coverage_status",
        "finality_observed_tick",
    }
)
_VALID_ORIGIN_EVENT_TYPES = frozenset({"hold_on", "block_out", "release", "eligible"})
_VALID_ORIGIN_FIN_COV = frozenset({"complete", "incomplete", "missing", "conflicting", "not_declared"})


def _validate_origin_context(
    ctx: Any,
    idx: int,
    field_name: str,
    rec_id: str,
    review_tick: int,
    close_tick: Optional[int],
) -> None:
    label = f"{rec_id}.evidence_provenance.{field_name}[{idx}].origin_context"
    if field_name != "unresolved_historical_conflicts":
        raise ValidationError(f"{label} is only permitted on unresolved_historical_conflicts")
    if not isinstance(ctx, Mapping):
        raise ValidationError(f"{label} must be an object")
    extra = sorted(set(ctx.keys()) - _ALLOWED_ORIGIN_CTX_KEYS)
    if extra:
        raise ValidationError(f"{label} contains unexpected properties {extra}")

    eff_t: Optional[int] = None
    if "effective_tick" in ctx and ctx["effective_tick"] is not None:
        eff_t = _require_record_int(ctx["effective_tick"], f"{label}.effective_tick")
        if close_tick is not None and eff_t > close_tick:
            raise ChainIntegrityError(
                f"{rec_id}: invalid origin_context effective_tick ({eff_t}) > close_tick ({close_tick})"
            )
        if eff_t > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future origin_context effective_tick ({eff_t}) > review_tick ({review_tick})"
            )

    if "event_type" in ctx and ctx["event_type"] is not None:
        if ctx["event_type"] not in _VALID_ORIGIN_EVENT_TYPES:
            raise ValidationError(f"{label}.event_type={ctx['event_type']!r} is invalid")

    if "observed_tick" in ctx and ctx["observed_tick"] is not None:
        obs_t = _require_record_int(ctx["observed_tick"], f"{label}.observed_tick")
        if obs_t > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future origin_context timestamp rejected: {label}.observed_tick ({obs_t}) > review_tick ({review_tick})"
            )
        if eff_t is not None and obs_t < eff_t:
            raise ChainIntegrityError(
                f"{rec_id}: {label}.observed_tick ({obs_t}) cannot precede effective_tick ({eff_t})"
            )

    if "finality_status" in ctx and ctx["finality_status"] is not None:
        fs = ctx["finality_status"]
        if not isinstance(fs, str) or fs not in _VALID_EVENT_FINALITY_STATUSES:
            raise ValidationError(f"{label}.finality_status={fs!r} is invalid")

    if "finality_timestamp_observed" in ctx and ctx["finality_timestamp_observed"] is not None:
        ft = _require_record_int(ctx["finality_timestamp_observed"], f"{label}.finality_timestamp_observed")
        if ft > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future origin_context timestamp rejected: {label}.finality_timestamp_observed ({ft}) > review_tick ({review_tick})"
            )
        if eff_t is not None and ft < eff_t:
            raise ChainIntegrityError(
                f"{rec_id}: {label}.finality_timestamp_observed ({ft}) cannot precede effective_tick ({eff_t})"
            )

    if "finality_coverage_status" in ctx and ctx["finality_coverage_status"] is not None:
        fcs = ctx["finality_coverage_status"]
        if not isinstance(fcs, str) or fcs not in _VALID_ORIGIN_FIN_COV:
            raise ValidationError(f"{label}.finality_coverage_status={fcs!r} is invalid")

    if "finality_observed_tick" in ctx and ctx["finality_observed_tick"] is not None:
        fobs = _require_record_int(ctx["finality_observed_tick"], f"{label}.finality_observed_tick")
        if fobs > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future origin_context timestamp rejected: {label}.finality_observed_tick ({fobs}) > review_tick ({review_tick})"
            )


def _validate_conflict_entry(
    conf: Any,
    idx: int,
    field_name: str,
    rec_id: str,
    review_tick: int,
    *,
    close_tick: Optional[int] = None,
) -> Tuple[str, str, str, str]:
    """Validate a single conflict entry inside active_conflicts or unresolved_historical_conflicts (F2, G2, H4, H5)."""
    if not isinstance(conf, Mapping):
        raise ValidationError(f"{rec_id}: evidence_provenance.{field_name}[{idx}] must be an object")
    ctype = conf.get("conflict_type")
    cscope = conf.get("scope")
    if ctype not in ALL_CONFLICT_TYPES:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.{field_name}[{idx}].conflict_type={ctype!r} is invalid"
        )
    expected_scope = _EXPECTED_CONFLICT_SCOPE[ctype]
    if cscope != expected_scope:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.{field_name}[{idx}].scope={cscope!r} does not match "
            f"conflict_type={ctype!r} (expected {expected_scope!r})"
        )

    c_obs = conf.get("observed_tick")
    c_obs_i: Optional[int] = None
    if c_obs is None:
        if ctype in (CONFLICT_HISTORY_COVERAGE, CONFLICT_FINALITY_COVERAGE, CONFLICT_EVENT_FINALITY, CONFLICT_SNAPSHOT):
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}].observed_tick is required for {ctype}"
            )
    else:
        c_obs_i = _require_record_int(c_obs, f"{rec_id}.evidence_provenance.{field_name}[{idx}].observed_tick")
        if c_obs_i > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future conflict timestamp rejected: evidence_provenance.{field_name}[{idx}].observed_tick ({c_obs_i}) > review_tick ({review_tick})"
            )

    raw_subj = conf.get("subject_id")
    raw_eid = conf.get("event_id")
    raw_rid = conf.get("restriction_id")

    rid_str = ""
    if raw_rid is not None:
        if not isinstance(raw_rid, str) or not raw_rid.strip():
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}].restriction_id={raw_rid!r} must be a non-empty string or null"
            )
        rid_str = raw_rid.strip()

    normalized_subj = ""
    if ctype in (CONFLICT_HISTORY_COVERAGE, CONFLICT_FINALITY_COVERAGE):
        if raw_eid is not None:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {ctype} must have null event_id, got {raw_eid!r}"
            )
        if rid_str:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {ctype} must have null restriction_id, got {raw_rid!r}"
            )
        if not isinstance(raw_subj, str) or not raw_subj:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {ctype} requires subject_id"
            )
        if close_tick is not None and raw_subj != f"close:{close_tick}":
            raise ValidationError(
                f"{rec_id}: {ctype} subject_id={raw_subj!r} does not match close:{close_tick}"
            )
        normalized_subj = raw_subj
    elif ctype == CONFLICT_SNAPSHOT:
        if raw_eid is not None:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {CONFLICT_SNAPSHOT} must have null event_id, got {raw_eid!r}"
            )
        if rid_str:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {CONFLICT_SNAPSHOT} must have null restriction_id, got {raw_rid!r}"
            )
        if not isinstance(raw_subj, str):
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] invalid snapshot conflict subject_id {raw_subj!r}"
            )
        m_snap = _SNAP_SUBJ_RE.match(raw_subj)
        if not m_snap:
            raise ValidationError(
                f"{rec_id}: invalid snapshot conflict subject_id {raw_subj!r}"
            )
        snap_at = int(m_snap.group(1))
        if snap_at > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future snapshot conflict target tick ({snap_at}) > review_tick ({review_tick})"
            )
        if c_obs_i is not None and c_obs_i < snap_at:
            raise ChainIntegrityError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}].observed_tick ({c_obs_i}) cannot precede snapshot target tick ({snap_at})"
            )
        normalized_subj = raw_subj
    elif ctype == CONFLICT_EVENT_FINALITY:
        eid_field: Optional[int] = None
        if raw_eid is not None:
            eid_field = _require_record_int(raw_eid, f"{rec_id}.evidence_provenance.{field_name}[{idx}].event_id")
        eid_from_subj: Optional[int] = None
        if raw_subj is not None:
            if not isinstance(raw_subj, str):
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.{field_name}[{idx}] invalid event finality conflict subject_id {raw_subj!r}"
                )
            m_ev = _EVENT_SUBJ_RE.match(raw_subj)
            if not m_ev:
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.{field_name}[{idx}] invalid event finality conflict subject_id {raw_subj!r}"
                )
            eid_from_subj = int(m_ev.group(1))
        if eid_field is None and eid_from_subj is None:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] {CONFLICT_EVENT_FINALITY} requires event_id or subject_id='event:<id>'"
            )
        if eid_field is not None and eid_from_subj is not None and eid_field != eid_from_subj:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.{field_name}[{idx}] conflicting event identity: "
                f"subject_id={raw_subj!r} contradicts event_id={eid_field}"
            )
        canon_eid = eid_field if eid_field is not None else eid_from_subj
        normalized_subj = f"event:{canon_eid}"
    elif ctype == CONFLICT_ATTRIBUTION:
        eid_field = None
        if raw_eid is not None:
            eid_field = _require_record_int(raw_eid, f"{rec_id}.evidence_provenance.{field_name}[{idx}].event_id")
        if raw_subj is not None:
            if not isinstance(raw_subj, str) or not raw_subj:
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.{field_name}[{idx}] invalid attribution conflict subject_id {raw_subj!r}"
                )
            if raw_subj.startswith("event:"):
                m_ev = _EVENT_SUBJ_RE.match(raw_subj)
                if not m_ev:
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.{field_name}[{idx}] invalid attribution conflict subject_id {raw_subj!r}"
                    )
                if eid_field is not None and int(m_ev.group(1)) != eid_field:
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.{field_name}[{idx}] conflicting event identity: "
                        f"subject_id={raw_subj!r} contradicts event_id={eid_field}"
                    )
            elif eid_field is not None:
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.{field_name}[{idx}] conflicting event identity: "
                    f"subject_id={raw_subj!r} contradicts event_id={eid_field}"
                )
            normalized_subj = raw_subj
        elif eid_field is not None:
            normalized_subj = f"event:{eid_field}"

    if "origin_context" in conf and conf["origin_context"] is not None:
        _validate_origin_context(conf["origin_context"], idx, field_name, rec_id, review_tick, close_tick)

    return (str(ctype), str(cscope), normalized_subj, rid_str)


def validate_provenance_timestamps_and_consistency(record: Mapping[str, Any]) -> None:
    """Validate ALL historical observation timestamps and bidirectional provenance-state consistency relative to record.review_tick (F2, G2).

    Every evidence observation timestamp stored inside a historical record MUST satisfy:
        evidence_observed_tick <= record.observation_time.review_tick
    regardless of any later current_review_tick querying that history.
    """
    eff = record["effective_time"]
    obs = record["observation_time"]
    prov = record["evidence_provenance"]
    disp = record["disposition_and_corrections"]
    rec_id = str(disp["record_id"])
    close_tick = _require_record_int(record["close_reference"]["close_tick"], f"{rec_id}.close_reference.close_tick")
    review_tick = _require_record_int(obs["review_tick"], f"{rec_id}.observation_time.review_tick")
    if review_tick < close_tick:
        raise ChainIntegrityError(f"{rec_id}: review_tick ({review_tick}) cannot precede close_tick ({close_tick})")

    eff_tick = eff.get("effective_tick")
    if eff_tick is not None:
        eff_tick_i = _require_record_int(eff_tick, f"{rec_id}.effective_time.effective_tick")
        if eff_tick_i > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future effective_time.effective_tick ({eff_tick_i}) > review_tick ({review_tick})"
            )
    else:
        eff_tick_i = None

    obs_tick = obs.get("observed_tick")
    if obs_tick is not None:
        obs_tick_i = _require_record_int(obs_tick, f"{rec_id}.observation_time.observed_tick")
        if obs_tick_i > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future observation rejected: observation_time.observed_tick ({obs_tick_i}) > review_tick ({review_tick})"
            )
        if eff_tick_i is not None and obs_tick_i < eff_tick_i:
            raise ChainIntegrityError(
                f"{rec_id}: observation_time.observed_tick ({obs_tick_i}) cannot precede effective_time.effective_tick ({eff_tick_i})"
            )

    reasons = set(prov.get("reason_codes", []))
    cov_flag = prov.get("coverage_complete_through_C")
    cov_status = prov.get("coverage_status")
    if cov_flag == "yes" and cov_status != "complete":
        raise ValidationError(
            f"{rec_id}: evidence_provenance.coverage_complete_through_C='yes' inconsistent with coverage_status={cov_status!r}"
        )
    if cov_flag == "no" and cov_status == "complete":
        raise ValidationError(
            f"{rec_id}: evidence_provenance.coverage_complete_through_C='no' inconsistent with coverage_status='complete'"
        )
    if cov_status == "complete" and "MISSING_HISTORY" in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.coverage_status='complete' contradicts MISSING_HISTORY in reason_codes"
        )
    if cov_status in ("missing", "incomplete") and "MISSING_HISTORY" not in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.coverage_status={cov_status!r} requires MISSING_HISTORY in reason_codes"
        )
    if "MISSING_HISTORY" in reasons and cov_status not in ("missing", "incomplete"):
        raise ValidationError(
            f"{rec_id}: MISSING_HISTORY in reason_codes contradicts coverage_status={cov_status!r}"
        )
    if cov_status == "conflicting" and "CONFLICTING_EVIDENCE" not in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.coverage_status='conflicting' requires CONFLICTING_EVIDENCE in reason_codes"
        )

    # Event reference timestamps, canonical order keys, finality statuses, and exclusion consistency
    event_refs = prov.get("event_references", [])
    pre_close_refs: List[Mapping[str, Any]] = []
    pre_fin_statuses: Set[str] = set()
    seen_order_keys: Set[Tuple[str, Tuple[int, int, int]]] = set()
    for idx, eref in enumerate(event_refs):
        e_eff = _require_record_int(eref["effective_tick"], f"{rec_id}.event_references[{idx}].effective_tick")
        e_obs = _require_record_int(eref["observed_tick"], f"{rec_id}.event_references[{idx}].observed_tick")
        if e_obs > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future event reference rejected: evidence_provenance.event_references[{idx}].observed_tick ({e_obs}) > review_tick ({review_tick})"
            )
        if e_obs < e_eff:
            raise ChainIntegrityError(
                f"{rec_id}: evidence_provenance.event_references[{idx}].observed_tick ({e_obs}) cannot precede effective_tick ({e_eff})"
            )
        ok = extract_order_key_from_mapping(eref, context=f"{rec_id}.event_references[{idx}]")
        if ok is not None:
            src_key = (str(eref.get("source", "")), ok)
            if src_key in seen_order_keys:
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}] duplicate ordering key {ok} in source {src_key[0]!r}"
                )
            seen_order_keys.add(src_key)
        e_fin_status = str(eref.get("finality_status", "unknown"))
        if e_fin_status not in _VALID_EVENT_FINALITY_STATUSES:
            raise ValidationError(
                f"{rec_id}: evidence_provenance.event_references[{idx}].finality_status={e_fin_status!r} is invalid"
            )
        if e_eff <= close_tick:
            pre_close_refs.append(eref)
            pre_fin_statuses.add(e_fin_status)

        if "attribution_observed_tick" in eref and eref["attribution_observed_tick"] is not None:
            attr_obs = _require_record_int(
                eref["attribution_observed_tick"],
                f"{rec_id}.event_references[{idx}].attribution_observed_tick",
            )
            if attr_obs > review_tick:
                raise ChainIntegrityError(
                    f"{rec_id}: future attribution rejected: evidence_provenance.event_references[{idx}].attribution_observed_tick ({attr_obs}) > review_tick ({review_tick})"
                )
            if attr_obs < e_eff:
                raise ChainIntegrityError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}].attribution_observed_tick ({attr_obs}) cannot precede effective_tick ({e_eff})"
                )
            if not str(eref.get("attributed_customer") or "").strip():
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}].attribution_observed_tick requires attributed_customer"
                )

        if "finality_timestamp_observed" in eref and eref["finality_timestamp_observed"] is not None:
            fin_obs = _require_record_int(
                eref["finality_timestamp_observed"],
                f"{rec_id}.event_references[{idx}].finality_timestamp_observed",
            )
            if fin_obs > review_tick:
                raise ChainIntegrityError(
                    f"{rec_id}: future finality timestamp rejected: evidence_provenance.event_references[{idx}].finality_timestamp_observed ({fin_obs}) > review_tick ({review_tick})"
                )
            if fin_obs < e_eff:
                raise ChainIntegrityError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}].finality_timestamp_observed ({fin_obs}) cannot precede effective_tick ({e_eff})"
                )
            if e_fin_status in ("pending", "missing_confirmation_time"):
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}].finality_timestamp_observed ({fin_obs}) contradicts finality_status={e_fin_status!r}"
                )

        if "excluded_from_replay" in eref:
            ex_flag = eref["excluded_from_replay"]
            if not isinstance(ex_flag, bool):
                raise ValidationError(
                    f"{rec_id}: evidence_provenance.event_references[{idx}].excluded_from_replay must be a boolean"
                )
            ex_reason = eref.get("exclusion_reason")
            if ex_flag:
                if ex_reason is None or not str(ex_reason).strip():
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.event_references[{idx}].excluded_from_replay=True requires exclusion_reason"
                    )
                if ex_reason == "reverted_by_reorg" and e_fin_status != "reverted":
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.event_references[{idx}].exclusion_reason='reverted_by_reorg' contradicts finality_status={e_fin_status!r}"
                    )
                if ex_reason == "effective_after_close" and e_eff <= close_tick:
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.event_references[{idx}].exclusion_reason='effective_after_close' contradicts effective_tick ({e_eff}) <= close_tick ({close_tick})"
                    )
            else:
                if ex_reason is not None:
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.event_references[{idx}].excluded_from_replay=False cannot carry exclusion_reason={ex_reason!r}"
                    )
                if e_eff <= close_tick and e_fin_status == "reverted":
                    raise ValidationError(
                        f"{rec_id}: evidence_provenance.event_references[{idx}] reverted pre-close event must set excluded_from_replay=True"
                    )

    has_pending_event_ref = "pending" in pre_fin_statuses
    has_missing_conf_event_ref = "missing_confirmation_time" in pre_fin_statuses
    has_conflicting_event_ref = "conflicting" in pre_fin_statuses

    # Position-level finality coverage status & observation timestamp (F2-A, F2-C)
    has_fin_status_key = "finality_coverage_status" in prov
    has_fin_obs_key = "finality_observed_tick" in prov
    fin_cov_status = prov.get("finality_coverage_status")
    fin_obs_tick = prov.get("finality_observed_tick")
    if fin_obs_tick is not None:
        fin_obs_i = _require_record_int(fin_obs_tick, f"{rec_id}.evidence_provenance.finality_observed_tick")
        if fin_obs_i > review_tick:
            raise ChainIntegrityError(
                f"{rec_id}: future finality assertion rejected: evidence_provenance.finality_observed_tick ({fin_obs_i}) > review_tick ({review_tick})"
            )
        if has_fin_status_key and fin_cov_status in ("missing", "not_declared"):
            raise ValidationError(
                f"{rec_id}: evidence_provenance.finality_observed_tick ({fin_obs_i}) contradicts finality_coverage_status={fin_cov_status!r}"
            )
    elif has_fin_status_key and fin_cov_status in ("complete", "incomplete", "conflicting"):
        raise ValidationError(
            f"{rec_id}: evidence_provenance.finality_coverage_status={fin_cov_status!r} requires non-null integer finality_observed_tick"
        )
    elif has_fin_obs_key and has_fin_status_key and fin_cov_status in ("complete", "incomplete", "conflicting"):
        raise ValidationError(
            f"{rec_id}: evidence_provenance.finality_coverage_status={fin_cov_status!r} cannot have null finality_observed_tick"
        )

    if fin_cov_status in ("incomplete", "missing") and "PENDING_FINALITY" not in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.finality_coverage_status={fin_cov_status!r} requires PENDING_FINALITY in reason_codes"
        )
    if fin_cov_status == "complete" and not has_pending_event_ref and "PENDING_FINALITY" in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.finality_coverage_status='complete' contradicts PENDING_FINALITY in reason_codes"
        )
    if fin_cov_status == "conflicting" and "CONFLICTING_EVIDENCE" not in reasons:
        raise ValidationError(
            f"{rec_id}: evidence_provenance.finality_coverage_status='conflicting' requires CONFLICTING_EVIDENCE in reason_codes"
        )

    # G2: Bidirectional consistency between effective_time.finality_status, event_references, and reason_codes
    eff_fin_status = str(eff.get("finality_status", "unknown"))
    if has_missing_conf_event_ref and "MISSING_CONFIRMATION_TIME" not in reasons:
        raise ValidationError(
            f"{rec_id}: pre-close event with finality_status='missing_confirmation_time' requires MISSING_CONFIRMATION_TIME in reason_codes"
        )
    if "MISSING_CONFIRMATION_TIME" in reasons and not has_missing_conf_event_ref:
        raise ValidationError(
            f"{rec_id}: MISSING_CONFIRMATION_TIME in reason_codes contradicts event_references (no pre-close event has finality_status='missing_confirmation_time')"
        )
    if eff_fin_status == "missing_confirmation_time" and (
        not has_missing_conf_event_ref or "MISSING_CONFIRMATION_TIME" not in reasons
    ):
        raise ValidationError(
            f"{rec_id}: effective_time.finality_status='missing_confirmation_time' contradicts event_references or reason_codes"
        )
    if (
        has_missing_conf_event_ref
        and not has_conflicting_event_ref
        and fin_cov_status != "conflicting"
        and eff_fin_status != "missing_confirmation_time"
    ):
        raise ValidationError(
            f"{rec_id}: pre-close event finality_status='missing_confirmation_time' contradicts effective_time.finality_status={eff_fin_status!r}"
        )

    if has_pending_event_ref and "PENDING_FINALITY" not in reasons:
        raise ValidationError(
            f"{rec_id}: pre-close pending event requires PENDING_FINALITY in reason_codes"
        )
    if has_fin_status_key and "PENDING_FINALITY" in reasons and not (
        has_pending_event_ref or fin_cov_status in ("incomplete", "missing")
    ):
        raise ValidationError(
            f"{rec_id}: PENDING_FINALITY in reason_codes contradicts finality_coverage_status={fin_cov_status!r} and event_references"
        )
    if eff_fin_status == "pending" and "PENDING_FINALITY" not in reasons:
        raise ValidationError(
            f"{rec_id}: effective_time.finality_status='pending' requires PENDING_FINALITY in reason_codes"
        )
    if eff_fin_status == "pending" and has_fin_status_key and not (
        has_pending_event_ref or fin_cov_status == "incomplete"
    ):
        raise ValidationError(
            f"{rec_id}: effective_time.finality_status='pending' contradicts finality_coverage_status={fin_cov_status!r} and event_references"
        )
    if (
        has_pending_event_ref
        and not has_conflicting_event_ref
        and not has_missing_conf_event_ref
        and fin_cov_status != "conflicting"
        and eff_fin_status != "pending"
    ):
        raise ValidationError(
            f"{rec_id}: pre-close pending event contradicts effective_time.finality_status={eff_fin_status!r}"
        )

    if has_conflicting_event_ref:
        if "CONFLICTING_EVIDENCE" not in reasons:
            raise ValidationError(
                f"{rec_id}: pre-close conflicting event requires CONFLICTING_EVIDENCE in reason_codes"
            )
        if eff_fin_status != "conflicting":
            raise ValidationError(
                f"{rec_id}: pre-close conflicting event contradicts effective_time.finality_status={eff_fin_status!r}"
            )
    if has_pending_event_ref and fin_cov_status == "complete" and "CONFLICTING_EVIDENCE" not in reasons:
        raise ValidationError(
            f"{rec_id}: pending pre-close event with finality_coverage_status='complete' requires CONFLICTING_EVIDENCE in reason_codes"
        )
    if eff_fin_status == "conflicting":
        if "CONFLICTING_EVIDENCE" not in reasons:
            raise ValidationError(
                f"{rec_id}: effective_time.finality_status='conflicting' requires CONFLICTING_EVIDENCE in reason_codes"
            )
        if has_fin_status_key and not (has_conflicting_event_ref or fin_cov_status == "conflicting"):
            raise ValidationError(
                f"{rec_id}: effective_time.finality_status='conflicting' contradicts event_references and finality_coverage_status={fin_cov_status!r}"
            )

    if eff_fin_status == "reverted" and (not pre_close_refs or pre_fin_statuses != {"reverted"}):
        raise ValidationError(
            f"{rec_id}: effective_time.finality_status='reverted' contradicts pre-close event finality statuses {sorted(pre_fin_statuses)}"
        )
    if eff_fin_status == "finalized":
        if pre_fin_statuses & {"pending", "conflicting", "missing_confirmation_time"}:
            raise ValidationError(
                f"{rec_id}: effective_time.finality_status='finalized' contradicts pre-close event finality statuses {sorted(pre_fin_statuses)}"
            )
        if fin_cov_status in ("incomplete", "conflicting"):
            raise ValidationError(
                f"{rec_id}: effective_time.finality_status='finalized' contradicts finality_coverage_status={fin_cov_status!r}"
            )
        if pre_close_refs and pre_fin_statuses == {"reverted"}:
            raise ValidationError(
                f"{rec_id}: effective_time.finality_status='finalized' contradicts all-reverted pre-close event_references"
            )
    if eff_fin_status == "unknown" and pre_close_refs and pre_fin_statuses <= _VALID_EVENT_FINALITY_STATUSES - {"unknown"}:
        raise ValidationError(
            f"{rec_id}: effective_time.finality_status='unknown' contradicts pre-close event finality statuses {sorted(pre_fin_statuses)}"
        )

    # Typed active conflicts observation timestamps and bidirectional consistency (F2-B, G2, H4)
    pre_ref_by_eid: Dict[int, Mapping[str, Any]] = {int(r["event_id"]): r for r in pre_close_refs}
    active_conflict_keys: Set[Tuple[str, str, str, str]] = set()
    if "active_conflicts" in prov:
        active_conflicts = prov["active_conflicts"]
        if not isinstance(active_conflicts, list):
            raise ValidationError(f"{rec_id}: evidence_provenance.active_conflicts must be a list")
        present_types: Set[str] = set()
        present_ev_conflict_eids: Set[int] = set()
        for idx, conf in enumerate(active_conflicts):
            ckey = _validate_conflict_entry(
                conf, idx, "active_conflicts", rec_id, review_tick, close_tick=close_tick
            )
            if ckey in active_conflict_keys:
                raise ValidationError(
                    f"{rec_id}: duplicate conflict {ckey} in evidence_provenance.active_conflicts"
                )
            ctype, _cscope, csubj, crid = ckey
            active_conflict_keys.add(ckey)
            present_types.add(ctype)
            if ctype == CONFLICT_HISTORY_COVERAGE:
                if cov_status != "conflicting" or cov_flag != "no":
                    raise ValidationError(
                        f"{rec_id}: {CONFLICT_HISTORY_COVERAGE} in active_conflicts contradicts "
                        f"coverage_status={cov_status!r}, coverage_complete_through_C={cov_flag!r}"
                    )
            elif ctype == CONFLICT_FINALITY_COVERAGE:
                if has_fin_status_key and fin_cov_status != "conflicting":
                    raise ValidationError(
                        f"{rec_id}: {CONFLICT_FINALITY_COVERAGE} in active_conflicts contradicts "
                        f"finality_coverage_status={fin_cov_status!r}"
                    )
            elif ctype == CONFLICT_EVENT_FINALITY:
                eid_i = int(csubj.split(":", 1)[1])
                present_ev_conflict_eids.add(eid_i)
                if crid and eid_i in pre_ref_by_eid:
                    expected_rid = str(pre_ref_by_eid[eid_i].get("restriction_id") or "")
                    if crid != expected_rid:
                        raise ValidationError(
                            f"{rec_id}: active {CONFLICT_EVENT_FINALITY} for event {eid_i} has "
                            f"restriction_id={crid!r} contradicting event_references restriction_id={expected_rid!r}"
                        )

        if active_conflicts and "CONFLICTING_EVIDENCE" not in reasons:
            raise ValidationError(
                f"{rec_id}: non-empty evidence_provenance.active_conflicts requires CONFLICTING_EVIDENCE in reason_codes"
            )
        if "CONFLICTING_EVIDENCE" in reasons and not active_conflicts:
            raise ValidationError(
                f"{rec_id}: CONFLICTING_EVIDENCE in reason_codes requires non-empty evidence_provenance.active_conflicts"
            )
        if cov_status == "conflicting" and CONFLICT_HISTORY_COVERAGE not in present_types:
            raise ValidationError(
                f"{rec_id}: coverage_status='conflicting' requires a {CONFLICT_HISTORY_COVERAGE} entry in active_conflicts"
            )
        if fin_cov_status == "conflicting" and CONFLICT_FINALITY_COVERAGE not in present_types:
            raise ValidationError(
                f"{rec_id}: finality_coverage_status='conflicting' requires a {CONFLICT_FINALITY_COVERAGE} entry in active_conflicts"
            )

        expected_ev_conflict_eids = {
            int(eref["event_id"])
            for eref in pre_close_refs
            if eref.get("finality_status") == "conflicting"
            or (eref.get("finality_status") == "pending" and fin_cov_status == "complete")
        }
        if present_ev_conflict_eids != expected_ev_conflict_eids:
            raise ValidationError(
                f"{rec_id}: active {CONFLICT_EVENT_FINALITY} event IDs {sorted(present_ev_conflict_eids)} "
                f"contradict expected conflicting pre-close event IDs {sorted(expected_ev_conflict_eids)}"
            )

    # G5/H4/H5: Validate optional unresolved_historical_conflicts timestamps, identity, duplicates, and non-overlap
    if "unresolved_historical_conflicts" in prov:
        unresolved_list = prov["unresolved_historical_conflicts"]
        if not isinstance(unresolved_list, list):
            raise ValidationError(f"{rec_id}: evidence_provenance.unresolved_historical_conflicts must be a list")
        seen_unresolved: Set[Tuple[str, str, str, str]] = set()
        for idx, conf in enumerate(unresolved_list):
            ukey = _validate_conflict_entry(
                conf, idx, "unresolved_historical_conflicts", rec_id, review_tick, close_tick=close_tick
            )
            if ukey in seen_unresolved:
                raise ValidationError(
                    f"{rec_id}: duplicate conflict {ukey} in evidence_provenance.unresolved_historical_conflicts"
                )
            seen_unresolved.add(ukey)
            for akey in active_conflict_keys:
                if ukey == akey or (ukey[:3] == akey[:3] and (not ukey[3] or not akey[3])):
                    raise ValidationError(
                        f"{rec_id}: conflict {ukey} cannot appear simultaneously in active_conflicts and unresolved_historical_conflicts"
                    )

    # G2: Blocking reasons, incomplete coverage, pending/conflicting finality, or active conflicts cannot resolve to a numeric capacity
    eff_det = effective_determination(record)
    has_active_conflicts = bool("active_conflicts" in prov and prov["active_conflicts"])
    if (
        (reasons & _BLOCKING_REASON_CODES)
        or cov_flag == "no"
        or cov_status != "complete"
        or eff_fin_status in ("pending", "conflicting", "missing_confirmation_time")
        or has_active_conflicts
    ):
        if eff_det != "UNKNOWN":
            raise ValidationError(
                f"{rec_id}: blocking provenance state (reasons={sorted(reasons)}, coverage_status={cov_status!r}, "
                f"finality_status={eff_fin_status!r}, active_conflicts={has_active_conflicts}) "
                f"contradicts non-UNKNOWN effective determination {eff_det!r}"
            )


def validate_record_semantics(
    record: Mapping[str, Any],
    *,
    position_customer_balances: Optional[Mapping[str, int]] = None,
) -> None:
    """Validate single-record business invariants uniformly across all statuses including AMENDED (D2, D3, E1, E2, F1, F2, G1, G2)."""
    close_ref = record["close_reference"]
    disp = record["disposition_and_corrections"]
    rec_id = str(disp["record_id"])
    # D2: Validate all 6 business scope dimensions
    record_scope_key(record)
    # Check immutable non-AMENDED link rules before interpreting effective_determination()
    status = disp.get("status")
    if status != "AMENDED":
        if disp.get("amended_determination") is not None:
            raise ChainIntegrityError(
                f"{rec_id}: non-AMENDED record (status={status!r}) cannot carry amended_determination={disp['amended_determination']!r}"
            )
        if disp.get("prior_record_id") is not None:
            raise ChainIntegrityError(
                f"{rec_id}: non-AMENDED record (status={status!r}) cannot link prior_record_id={disp['prior_record_id']!r}"
            )
    # F2, G2: Validate all observation timestamps and bidirectional provenance consistency against record.review_tick
    validate_provenance_timestamps_and_consistency(record)
    # E1, E2, D3, F1, G1: Unified quantity, allocation, status-linkage, feasibility, and effective-determination invariants
    validate_record_quantities_and_determination(record, position_customer_balances=position_customer_balances)
    if not str(close_ref.get("close_label", "")).strip():
        raise ValidationError(f"{rec_id}: missing close_label")


def validate_record_set(
    records: Sequence[Mapping[str, Any]],
    schema: Mapping[str, Any],
    *,
    require_full_validator: bool = False,
    position_customer_balances_by_scope: Optional[Mapping[RecordScope, Mapping[str, int]]] = None,
) -> Dict[str, Any]:
    """Validate structural schema (Draft 2020-12) AND full 6D scope / semantic / feasibility / chain invariants."""
    last_report: Optional[SchemaCheckReport] = None
    by_id: Dict[str, Mapping[str, Any]] = {}
    scopes_by_id: Dict[str, RecordScope] = {}
    for idx, rec in enumerate(records):
        last_report = assert_structural_valid(
            rec,
            schema,
            label=f"record[{idx}]",
            require_full_validator=require_full_validator,
        )
        scope = record_scope_key(rec)
        pos_cbals = position_customer_balances_by_scope.get(scope) if position_customer_balances_by_scope else None
        validate_record_semantics(rec, position_customer_balances=pos_cbals)
        rid = str(rec["disposition_and_corrections"]["record_id"])
        if rid in by_id:
            raise ChainIntegrityError(f"Duplicate record_id {rid!r}")
        by_id[rid] = rec
        scopes_by_id[rid] = scope

    # Chain-level checks across ALL records using full 6-dimensional RecordScope (D2)
    children_by_prior: Dict[str, List[str]] = {}
    roots_by_seq: Dict[RecordScope, List[str]] = {}

    for rid, rec in by_id.items():
        seq_key = scopes_by_id[rid]
        prior_id = rec["disposition_and_corrections"]["prior_record_id"]

        if prior_id is None:
            roots_by_seq.setdefault(seq_key, []).append(rid)
            continue

        prior_id_s = str(prior_id)
        if prior_id_s == rid:
            raise ChainIntegrityError(f"{rid}: self-reference in prior_record_id rejected")
        if prior_id_s not in by_id:
            raise ChainIntegrityError(f"{rid}: prior_record_id {prior_id_s!r} does not exist in record set")

        prior = by_id[prior_id_s]
        prior_scope = scopes_by_id[prior_id_s]
        if prior_scope != seq_key:
            diffs = ", ".join(seq_key.diff_fields(prior_scope))
            raise ChainIntegrityError(
                f"{rid}: cross-scope prior_record_id {prior_id_s!r} rejected ({diffs})"
            )

        rec_review = int(rec["observation_time"]["review_tick"])
        prior_review = int(prior["observation_time"]["review_tick"])
        if rec_review <= prior_review:
            raise ChainIntegrityError(
                f"{rid}: reversed or duplicate review_tick rejected ({rec_review} <= prior {prior_review})"
            )

        rec_init = rec["disposition_and_corrections"]["initial_determination"]
        prior_init = prior["disposition_and_corrections"]["initial_determination"]
        if rec_init != prior_init:
            raise ChainIntegrityError(
                f"{rid}: initial_determination mismatch vs prior {prior_id_s!r} ({rec_init!r} != {prior_init!r})"
            )

        children_by_prior.setdefault(prior_id_s, []).append(rid)

    for seq_key, roots in roots_by_seq.items():
        if len(roots) > 1:
            raise ChainIntegrityError(
                f"Implicit fork rejected for sequence {seq_key.as_dict()}: multiple root records {sorted(roots)}"
            )
    for prior_id_s, children in children_by_prior.items():
        if len(children) > 1:
            raise ChainIntegrityError(
                f"Implicit fork rejected: multiple amendments {sorted(children)} reference prior_record_id {prior_id_s!r}"
            )

    for rid in by_id:
        origin_scope = scopes_by_id[rid]
        visited: Set[str] = set()
        curr: Optional[str] = rid
        while curr is not None:
            if curr in visited:
                raise ChainIntegrityError(f"Cycle detected in amendment chain involving {curr!r}")
            visited.add(curr)
            if scopes_by_id[curr] != origin_scope:
                diffs = ", ".join(origin_scope.diff_fields(scopes_by_id[curr]))
                raise ChainIntegrityError(
                    f"{rid}: ancestor {curr!r} scope mismatch ({diffs})"
                )
            p = by_id[curr]["disposition_and_corrections"]["prior_record_id"]
            curr = str(p) if p is not None else None

    return {
        "total_records": len(records),
        "structural_validation": last_report.to_dict() if last_report is not None else None,
        "semantic_validation": "PASS",
    }


def resolve_validated_prior_history(
    target_scope: RecordScope,
    as_of: int,
    prior_record: Optional[Mapping[str, Any]],
    prior_history: Optional[Sequence[Mapping[str, Any]]],
    *,
    schema: Optional[Mapping[str, Any]] = None,
    position_customer_balances: Optional[Mapping[str, int]] = None,
) -> Tuple[Dict[str, Any], ...]:
    """Validate prior_record and filter/verify prior_history to the exact 6D scope and ancestor chain (H2).

    Shared by both CLI and public Python API entrypoints so foreign-scope records and future records
    (review_tick > prior_record.review_tick) can never leak into reconstruction results.
    """
    from .adapters import get_resource_root
    from .schema_validation import load_schema

    if prior_record is None:
        if prior_history is not None:
            if isinstance(prior_history, (str, bytes, Mapping)) or not isinstance(prior_history, Sequence):
                raise ChainIntegrityError("prior_history must be a sequence of linked exception records")
            if len(prior_history) > 0:
                raise ChainIntegrityError("prior_history requires an explicit prior_record")
        return ()

    if not isinstance(prior_record, Mapping):
        raise ChainIntegrityError("prior_record must be a valid linked exception record object")

    rec_schema = (
        schema
        if schema is not None
        else load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
    )
    assert_structural_valid(dict(prior_record), rec_schema, label="prior_record")
    validate_record_semantics(prior_record, position_customer_balances=position_customer_balances)

    prior_scope = record_scope_key(prior_record)
    if prior_scope.position_id != target_scope.position_id:
        raise ChainIntegrityError(
            f"Cross-position amendment rejected: prior position_id={prior_scope.position_id!r} "
            f"!= {target_scope.position_id!r}"
        )
    if prior_scope.asset_identifier != target_scope.asset_identifier:
        raise ChainIntegrityError(
            f"Cross-asset amendment rejected: prior asset_identifier={prior_scope.asset_identifier!r} "
            f"!= {target_scope.asset_identifier!r}"
        )
    if prior_scope.custody_location_ref != target_scope.custody_location_ref:
        raise ChainIntegrityError(
            f"Cross-custody amendment rejected: prior custody_location_ref={prior_scope.custody_location_ref!r} "
            f"!= {target_scope.custody_location_ref!r}"
        )
    if prior_scope.wallet_address != target_scope.wallet_address:
        raise ChainIntegrityError(
            f"Cross-wallet amendment rejected: prior wallet_address={prior_scope.wallet_address!r} "
            f"!= {target_scope.wallet_address!r}"
        )
    if prior_scope.network != target_scope.network:
        raise ChainIntegrityError(
            f"Cross-network amendment rejected: prior network={prior_scope.network!r} "
            f"!= {target_scope.network!r}"
        )
    if prior_scope.close_tick != target_scope.close_tick:
        raise ChainIntegrityError(
            f"Cross-close amendment rejected: prior close_tick={prior_scope.close_tick!r} != {target_scope.close_tick!r}"
        )

    prior_review = require_int(
        prior_record["observation_time"].get("review_tick"),
        "prior_record.observation_time.review_tick",
    )
    if as_of <= prior_review:
        raise ChainIntegrityError(
            f"Non-monotonic review_tick rejected: new reviewed_at ({as_of}) must exceed prior review_tick ({prior_review})"
        )

    if prior_history is None:
        return ()
    if isinstance(prior_history, (str, bytes, Mapping)) or not isinstance(prior_history, Sequence):
        raise ChainIntegrityError("prior_history must be a sequence of linked exception records")
    if len(prior_history) == 0:
        return ()

    for idx, item in enumerate(prior_history):
        if not isinstance(item, Mapping):
            raise ChainIntegrityError(f"prior_history[{idx}] must be a linked exception record object")

    cb_by_scope = (
        {target_scope: position_customer_balances}
        if position_customer_balances is not None
        else None
    )
    validate_record_set(prior_history, rec_schema, position_customer_balances_by_scope=cb_by_scope)

    eligible: List[Dict[str, Any]] = [
        copy.deepcopy(dict(r))
        for r in prior_history
        if record_scope_key(r) == target_scope
        and int(r["observation_time"]["review_tick"]) <= prior_review
    ]
    if not eligible:
        return ()

    by_id: Dict[str, Dict[str, Any]] = {
        str(r["disposition_and_corrections"]["record_id"]): r for r in eligible
    }
    prior_id = str(prior_record["disposition_and_corrections"]["record_id"])
    prior_copy = copy.deepcopy(dict(prior_record))

    if prior_id in by_id:
        if json.dumps(prior_copy, sort_keys=True) != json.dumps(by_id[prior_id], sort_keys=True):
            raise ChainIntegrityError(
                f"prior_record {prior_id!r} does not match record with the same ID in prior_history"
            )

    for rid, rec in by_id.items():
        if int(rec["observation_time"]["review_tick"]) == prior_review and rid != prior_id:
            raise ChainIntegrityError(
                f"Conflicting same-tick record {rid!r} at review_tick={prior_review} alongside prior_record {prior_id!r}"
            )

    # Walk exact ancestor lineage from prior_record backwards via prior_record_id.
    prior_init = prior_record["disposition_and_corrections"]["initial_determination"]
    chain: List[Dict[str, Any]] = []
    visited_ids: Set[str] = set()
    curr: Mapping[str, Any] = prior_copy
    curr_id = prior_id
    while True:
        if curr_id in visited_ids:
            raise ChainIntegrityError(f"Cycle detected in amendment chain involving {curr_id!r}")
        visited_ids.add(curr_id)
        if curr_id in by_id:
            chain.append(by_id[curr_id])
        p_raw = curr["disposition_and_corrections"].get("prior_record_id")
        if p_raw is None:
            break
        p_id = str(p_raw)
        if p_id not in by_id:
            raise ChainIntegrityError(
                f"{curr_id}: prior_record_id {p_id!r} missing from scoped prior_history"
            )
        p_rec = by_id[p_id]
        c_rev = int(curr["observation_time"]["review_tick"])
        p_rev = int(p_rec["observation_time"]["review_tick"])
        if c_rev <= p_rev:
            raise ChainIntegrityError(
                f"{curr_id}: reversed or duplicate review_tick rejected ({c_rev} <= prior {p_rev})"
            )
        if p_rec["disposition_and_corrections"]["initial_determination"] != prior_init:
            raise ChainIntegrityError(
                f"{curr_id}: initial_determination mismatch vs ancestor {p_id!r}"
            )
        curr = p_rec
        curr_id = p_id

    unvisited = sorted(set(by_id.keys()) - visited_ids)
    if unvisited:
        raise ChainIntegrityError(
            f"Disconnected or forked same-scope records in prior_history not on prior_record lineage: {unvisited}"
        )

    chain.reverse()
    return tuple(chain)


def _dict_to_result_stub(
    report_dict: Mapping[str, Any],
    *,
    customer_balances: Optional[Mapping[str, int]] = None,
) -> ReconstructionResult:
    """Reconstruct ReconstructionResult from a serialized report dict (without oracle/future data)."""
    from .types import OmnibusDetails, AmendmentSummary

    od = report_dict.get("omnibus")
    omnibus_obj = (
        OmnibusDetails(
            wallet_balance=int(od["wallet_balance"]),
            wallet_capacity_C=od["wallet_capacity_C"],
            wallet_restricted_total=od["wallet_restricted_total"],
            unallocated_restricted_qty=od["unallocated_restricted_qty"],
            attributed_customers=dict(od.get("attributed_customers", {})),
            customer_bounds=od["customer_bounds"],
            upper_bounds_additive=bool(od.get("upper_bounds_additive", False)),
            omnibus_status=str(od["omnibus_status"]),
            mapping_escalation_required=bool(od["mapping_escalation_required"]),
            customer_balances=dict(sorted(customer_balances.items())) if customer_balances is not None else None,
            customer_bounds_coverage="complete" if od["customer_bounds"] is not None else None,
        )
        if od is not None
        else None
    )
    am = report_dict.get("amendment")
    amend_obj = (
        AmendmentSummary(
            prior_record_id=str(am["prior_record_id"]),
            prior_review_tick=int(am["prior_review_tick"]),
            prior_determination=am["prior_determination"],
            prior_status=str(am["prior_status"]),
            amendment_reason=str(am["amendment_reason"]),
            evidence_delta=tuple(am.get("evidence_delta", [])),
            prior_verification_scope=str(
                am.get("prior_verification_scope", "single_prior_record_only_ancestors_not_verified")
            ),
            evidence_changes=tuple(am.get("evidence_changes", [])),
        )
        if am is not None
        else None
    )
    bounds = report_dict.get("capacity_bounds")
    prov = report_dict.get("provenance", {})
    conflicts_raw = tuple(dict(c) for c in report_dict.get("conflicts", []))
    fin_cov_complete = report_dict.get("finality_coverage_complete")
    if "finality_coverage_status" in report_dict:
        fin_cov_status = str(report_dict["finality_coverage_status"])
    elif "finality_coverage_status" in prov:
        fin_cov_status = str(prov["finality_coverage_status"])
    elif fin_cov_complete is True:
        fin_cov_status = "complete"
    elif any(c.get("conflict_type") == "FINALITY_COVERAGE_CONFLICT" for c in conflicts_raw):
        fin_cov_status = "conflicting"
    elif fin_cov_complete is False:
        fin_cov_status = "incomplete"
    elif prov.get("finality_policy") == "require_assertion" and fin_cov_complete is None:
        fin_cov_status = "missing"
    else:
        fin_cov_status = "not_declared"

    return ReconstructionResult(
        position_id=str(report_dict["position_id"]),
        asset_id=str(report_dict["asset_id"]),
        custody_ref=str(report_dict["custody_ref"]),
        wallet_address=str(report_dict.get("wallet_address", report_dict["custody_ref"])),
        network=str(report_dict.get("network", "synthetic-evm")),
        timezone=str(report_dict.get("timezone", "UTC (abstract tick)")),
        close_label=str(report_dict.get("close_label", "C")),
        close_at=int(report_dict["close_at"]),
        reviewed_at=int(report_dict["reviewed_at"]),
        initial_balance=int(report_dict["initial_balance"]),
        status=str(report_dict["status"]),
        closing_transfer_capacity=report_dict["closing_transfer_capacity"],
        current_transfer_capacity=report_dict["current_transfer_capacity"],
        current_snapshot=report_dict["current_snapshot"],
        confirmed_restricted_quantity=report_dict["confirmed_restricted_quantity"],
        quantity_under_review=int(report_dict["quantity_under_review"]),
        coverage_complete=bool(report_dict["coverage_complete"]),
        coverage_status=str(report_dict["coverage_status"]),
        coverage_observed_tick=report_dict["coverage_observed_tick"],
        finality_status=str(report_dict["finality_status"]),
        finality_coverage_complete=fin_cov_complete,
        reason_codes=tuple(report_dict.get("reason_codes", [])),
        evidence_needed=tuple(report_dict.get("evidence_needed", [])),
        escalation_required=bool(report_dict["escalation_required"]),
        included_events=tuple(report_dict.get("included_events", [])),
        excluded_events=tuple(report_dict.get("excluded_events", [])),
        same_tick_ties=tuple(report_dict.get("same_tick_ties", [])),
        scope=str(report_dict.get("scope", "unknown")),
        source_type=str(prov.get("source_type", "synthetic_evidence")),
        source_label=str(prov.get("source_label", "synthetic")),
        verification_method=str(prov.get("verification_method", "bitemporal_replay")),
        omnibus=omnibus_obj,
        amendment=amend_obj,
        capacity_bounds=(int(bounds[0]), int(bounds[1])) if bounds is not None else None,
        finality_policy=str(prov.get("finality_policy", "event_driven")),
        conflicts=conflicts_raw,
        finality_coverage_status=fin_cov_status,
        finality_observed_tick=report_dict.get("finality_observed_tick"),
        unresolved_historical_conflicts=tuple(
            dict(c) for c in report_dict.get("unresolved_historical_conflicts", [])
        ),
    )


def _derive_base_rec_id_for_case(case_id: str, suffix: str) -> str:
    return f"EX-{case_id}-{suffix}"


def _derive_event_attr_deltas(rep_v: ReconstructionResult, rep_w: ReconstructionResult) -> List[str]:
    """Derive attribute-level evidence deltas strictly via the unified evidence_deltas module (E4, E5, F3, F4)."""
    delta_rep = compare_visible_evidence(snapshot_from_result(rep_v), snapshot_from_result(rep_w))
    return list(delta_rep.evidence_delta)


def generate_exception_records(
    core_audit: Mapping[str, Any],
    omnibus_out: Mapping[str, Any],
    finality_out: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Generate 7-field linked exception records strictly from audit reports (ZERO oracle reads!)."""
    records: List[Dict[str, Any]] = []

    for case_id in sorted(core_audit["cases"]):
        entry = core_audit["cases"][case_id]
        rep_v = _dict_to_result_stub(entry["report_at_V"])
        rec_v = build_exception_record(
            rep_v,
            record_id=_derive_base_rec_id_for_case(case_id, "V"),
            source_ref=f"results/audit_trail.json#{case_id}@V",
        )
        records.append(rec_v)

        mc = entry["method_C_replay"]
        if mc["amended_at_W"]:
            rep_w = _dict_to_result_stub(entry["report_at_W"])
            deltas = _derive_event_attr_deltas(rep_v, rep_w)
            rec_w = build_exception_record(
                rep_w,
                record_id=_derive_base_rec_id_for_case(case_id, "W"),
                prior_record=rec_v,
                source_ref=f"results/audit_trail.json#{case_id}@W",
                amendment_reason_override=str(mc["amendment_reason"]),
                evidence_delta_override=deltas,
            )
            records.append(rec_w)

    for item in omnibus_out["cases"]:
        cid = str(item["case_id"])
        cbals = item.get("customer_balances")
        rep_v = _dict_to_result_stub(item["report_at_V"], customer_balances=cbals)
        rec_v = build_exception_record(
            rep_v,
            record_id=_derive_base_rec_id_for_case(cid, "V"),
            source_ref=f"results/ext_omnibus_actual.json#{cid}@V",
        )
        records.append(rec_v)

        if item["amended_at_W"]:
            rep_w = _dict_to_result_stub(item["report_at_W"], customer_balances=cbals)
            deltas = _derive_event_attr_deltas(rep_v, rep_w)
            rec_w = build_exception_record(
                rep_w,
                record_id=_derive_base_rec_id_for_case(cid, "W"),
                prior_record=rec_v,
                source_ref=f"results/ext_omnibus_actual.json#{cid}@W",
                amendment_reason_override=str(item["amendment_reason"]),
                evidence_delta_override=deltas,
            )
            records.append(rec_w)

    for item in finality_out["cases"]:
        cid = str(item["case_id"])
        rep_v = _dict_to_result_stub(item["report_at_V"])
        rec_v = build_exception_record(
            rep_v,
            record_id=_derive_base_rec_id_for_case(cid, "V"),
            source_ref=f"results/ext_finality_actual.json#{cid}@V",
        )
        records.append(rec_v)

        if item["amended_at_W"]:
            rep_w = _dict_to_result_stub(item["report_at_W"])
            deltas = _derive_event_attr_deltas(rep_v, rep_w)
            rec_w = build_exception_record(
                rep_w,
                record_id=_derive_base_rec_id_for_case(cid, "W"),
                prior_record=rec_v,
                source_ref=f"results/ext_finality_actual.json#{cid}@W",
                amendment_reason_override=str(item["amendment_reason"]),
                evidence_delta_override=deltas,
            )
            records.append(rec_w)

    return records


def _strip_optional_forward_fields(
    old_rec: Mapping[str, Any],
    new_rec: Mapping[str, Any],
    *,
    ignore_record_id: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Copy old_rec and new_rec, removing ONLY optional forward-compatible metadata absent on old_rec."""
    old_c = copy.deepcopy(dict(old_rec))
    new_c = copy.deepcopy(dict(new_rec))
    if ignore_record_id:
        old_c["disposition_and_corrections"].pop("record_id", None)
        new_c["disposition_and_corrections"].pop("record_id", None)
    for k in (
        "finality_coverage_status",
        "finality_observed_tick",
        "active_conflicts",
        "unresolved_historical_conflicts",
    ):
        if k not in old_c["evidence_provenance"]:
            new_c["evidence_provenance"].pop(k, None)
    old_refs = old_c["evidence_provenance"].get("event_references", [])
    new_refs = new_c["evidence_provenance"].get("event_references", [])
    if len(old_refs) == len(new_refs):
        old_ids = [r.get("event_id") for r in old_refs]
        new_ids = [r.get("event_id") for r in new_refs]
        if (
            all(isinstance(i, int) and not isinstance(i, bool) for i in old_ids)
            and len(set(old_ids)) == len(old_ids)
            and set(old_ids) == set(new_ids)
        ):
            new_by_id = {r["event_id"]: r for r in new_refs}
            ordered_new = [new_by_id[eid] for eid in old_ids]
            new_c["evidence_provenance"]["event_references"] = ordered_new
            new_refs = ordered_new
        for o_ref, n_ref in zip(old_refs, new_refs):
            for k in (
                "excluded_from_replay",
                "exclusion_reason",
                "block_number",
                "transaction_index",
                "log_index",
            ):
                if k not in o_ref:
                    n_ref.pop(k, None)
    old_uhc = old_c["evidence_provenance"].get("unresolved_historical_conflicts")
    new_uhc = new_c["evidence_provenance"].get("unresolved_historical_conflicts")
    if isinstance(old_uhc, list) and isinstance(new_uhc, list) and len(old_uhc) == len(new_uhc):
        for o_u, n_u in zip(old_uhc, new_uhc):
            if isinstance(o_u, Mapping) and isinstance(n_u, dict) and "origin_context" not in o_u:
                n_u.pop("origin_context", None)
    for k in ("customer_bounds_coverage", "customer_balances"):
        if k not in old_c["quantity_and_scope"]:
            new_c["quantity_and_scope"].pop(k, None)
    return old_c, new_c


def _records_match_legacy_default_id(
    existing_rec: Mapping[str, Any],
    new_rec: Mapping[str, Any],
    seq_key: RecordScope,
    review_tick: int,
) -> bool:
    """Return True only when existing_rec is a legacy-default-ID record substantively identical to new_rec."""
    old_id = str(existing_rec["disposition_and_corrections"]["record_id"])
    new_id = str(new_rec["disposition_and_corrections"]["record_id"])
    if old_id != _legacy_default_record_id(seq_key.position_id, review_tick):
        return False
    if new_id != default_record_id(seq_key, review_tick):
        return False
    old_prov = existing_rec.get("evidence_provenance", {})
    if "active_conflicts" in old_prov:
        return False
    old_c, new_c = _strip_optional_forward_fields(existing_rec, new_rec, ignore_record_id=True)
    return json.dumps(old_c, sort_keys=True) == json.dumps(new_c, sort_keys=True)


def _records_match_pre_rc5_optional_fields(
    existing_rec: Mapping[str, Any],
    new_rec: Mapping[str, Any],
) -> bool:
    """Return True when existing_rec is an earlier record with identical ID missing only optional forward fields."""
    if str(existing_rec["disposition_and_corrections"]["record_id"]) != str(
        new_rec["disposition_and_corrections"]["record_id"]
    ):
        return False
    old_qty = existing_rec.get("quantity_and_scope", {})
    old_prov = existing_rec.get("evidence_provenance", {})
    new_prov = new_rec.get("evidence_provenance", {})
    missing_rc5 = "customer_bounds_coverage" not in old_qty or "customer_balances" not in old_qty
    missing_rc6 = "unresolved_historical_conflicts" not in old_prov

    missing_rc7_order_keys = False
    old_refs = old_prov.get("event_references", [])
    new_refs = new_prov.get("event_references", [])
    if len(old_refs) == len(new_refs):
        old_by_id = {
            r["event_id"]: r
            for r in old_refs
            if isinstance(r, Mapping) and isinstance(r.get("event_id"), int) and not isinstance(r.get("event_id"), bool)
        }
        new_by_id = {
            r["event_id"]: r
            for r in new_refs
            if isinstance(r, Mapping) and isinstance(r.get("event_id"), int) and not isinstance(r.get("event_id"), bool)
        }
        if len(old_by_id) == len(old_refs) and set(old_by_id) == set(new_by_id):
            for eid, n_ref in new_by_id.items():
                o_ref = old_by_id[eid]
                if any(k in n_ref and k not in o_ref for k in ("block_number", "transaction_index", "log_index")):
                    missing_rc7_order_keys = True
                    break

    missing_rc7_origin_ctx = False
    old_uhc = old_prov.get("unresolved_historical_conflicts")
    new_uhc = new_prov.get("unresolved_historical_conflicts")
    if isinstance(old_uhc, list) and isinstance(new_uhc, list) and len(old_uhc) == len(new_uhc):
        for o_u, n_u in zip(old_uhc, new_uhc):
            if isinstance(o_u, Mapping) and isinstance(n_u, Mapping) and "origin_context" in n_u and "origin_context" not in o_u:
                missing_rc7_origin_ctx = True
                break

    if not (missing_rc5 or missing_rc6 or missing_rc7_order_keys or missing_rc7_origin_ctx):
        return False
    old_c, new_c = _strip_optional_forward_fields(existing_rec, new_rec, ignore_record_id=False)
    return json.dumps(old_c, sort_keys=True) == json.dumps(new_c, sort_keys=True)


def load_jsonl_history(path: Path) -> List[Dict[str, Any]]:
    """Load existing JSONL records strictly (rejects symlinks anywhere in path, duplicate keys, NaN/Inf) (D6)."""
    _check_no_symlink_components(path)
    if not path.exists():
        return []
    if not path.is_file():
        raise ChainIntegrityError(f"JSONL history path is not a regular file: {path}")
    records: List[Dict[str, Any]] = []
    for line_num, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        obj = loads_strict_json(line, context=f"{path.name} line {line_num}")
        if not isinstance(obj, dict):
            raise ChainIntegrityError(f"{path.name} line {line_num}: expected JSON object")
        records.append(obj)
    return records


def _atomic_replace_file(tmp_path: Path, target_path: Path) -> None:
    """Replace target_path atomically with tmp_path (extracted as helper for write-failure testing)."""
    os.replace(str(tmp_path), str(target_path))


def _acquire_persistent_lock(lock_path: Path) -> tuple[int, tuple[int, int]]:
    """Open and lock a persistent non-symlink regular lock file without ever truncating or unlinking it (D1, D6)."""
    safe_lock = assert_safe_file_path(lock_path)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        lock_fd = os.open(str(safe_lock), flags, 0o600)
    except PermissionError:
        ro_flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            ro_flags |= os.O_NOFOLLOW
        try:
            lock_fd = os.open(str(safe_lock), ro_flags)
        except OSError as exc:
            raise ChainIntegrityError(f"Cannot open lock file {safe_lock}: {exc}") from exc
    except OSError as exc:
        raise ChainIntegrityError(f"Cannot safely open lock file {safe_lock}: {exc}") from exc

    try:
        st_fd = os.fstat(lock_fd)
        if not stat.S_ISREG(st_fd.st_mode):
            raise ChainIntegrityError(f"Lock path is not a regular file: {safe_lock}")
        st_path = os.lstat(str(safe_lock))
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            raise ChainIntegrityError(f"Lock path inode changed concurrently before locking: {safe_lock}")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ChainIntegrityError(
                f"History file lock {safe_lock.name} is held by another writer; "
                "this version supports a single writer at a time."
            ) from exc
        st_after = os.lstat(str(safe_lock))
        if (st_fd.st_dev, st_fd.st_ino) != (st_after.st_dev, st_after.st_ino):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            raise ChainIntegrityError(f"Lock path inode changed concurrently during lock acquisition: {safe_lock}")
        return lock_fd, (st_fd.st_dev, st_fd.st_ino)
    except BaseException:
        os.close(lock_fd)
        raise


def append_exception_record_with_result(
    history_path: Path,
    new_record: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    require_full_validator: bool = False,
    position_customer_balances_by_scope: Optional[Mapping[RecordScope, Mapping[str, int]]] = None,
) -> AppendRecordResult:
    """Append a record atomically and return both operation status and the actual effective record (F5).

    On ``idempotent_noop``, ``effective_record`` is a deep copy of the EXACT persisted record
    read under the same persistent lock — NEVER the newly built candidate record.
    """
    raw_history = Path(history_path)
    safe_history = assert_safe_file_path(raw_history)
    _mkdir_parents_safely(raw_history.parent)
    lock_path = raw_history.parent / f".{raw_history.name}.lock"

    lock_fd, _lock_id = _acquire_persistent_lock(lock_path)
    try:
        existed = safe_history.exists()
        old_bytes = safe_history.read_bytes() if existed else b""
        existing = load_jsonl_history(raw_history) if existed else []
        if existing:
            validate_record_set(
                existing,
                schema,
                require_full_validator=require_full_validator,
                position_customer_balances_by_scope=position_customer_balances_by_scope,
            )

        assert_structural_valid(dict(new_record), schema, label="new_record", require_full_validator=require_full_validator)
        seq_key = record_scope_key(new_record)
        pos_cbals = position_customer_balances_by_scope.get(seq_key) if position_customer_balances_by_scope else None
        validate_record_semantics(new_record, position_customer_balances=pos_cbals)

        review_tick = int(new_record["observation_time"]["review_tick"])
        same_seq = [r for r in existing if record_scope_key(r) == seq_key]

        for r in same_seq:
            if int(r["observation_time"]["review_tick"]) == review_tick:
                if json.dumps(r, sort_keys=True) == json.dumps(new_record, sort_keys=True):
                    return AppendRecordResult(
                        operation="idempotent_noop",
                        effective_record=copy.deepcopy(dict(r)),
                        created=False,
                        appended=False,
                        idempotent=True,
                    )
                if _records_match_legacy_default_id(r, new_record, seq_key, review_tick):
                    return AppendRecordResult(
                        operation="idempotent_noop",
                        effective_record=copy.deepcopy(dict(r)),
                        created=False,
                        appended=False,
                        idempotent=True,
                    )
                if _records_match_pre_rc5_optional_fields(r, new_record):
                    return AppendRecordResult(
                        operation="idempotent_noop",
                        effective_record=copy.deepcopy(dict(r)),
                        created=False,
                        appended=False,
                        idempotent=True,
                    )
                raise ChainIntegrityError(
                    f"Conflicting immutable history entry for {seq_key.as_dict()} at review_tick={review_tick}; "
                    "prior records cannot be rewritten."
                )

        candidate_dict = copy.deepcopy(dict(new_record))
        candidate_set = list(existing) + [candidate_dict]
        validate_record_set(
            candidate_set,
            schema,
            require_full_validator=require_full_validator,
            position_customer_balances_by_scope=position_customer_balances_by_scope,
        )

        line_str = json.dumps(candidate_dict, sort_keys=False, ensure_ascii=False)
        if not old_bytes:
            payload = (line_str + "\n").encode("utf-8")
        elif old_bytes.endswith(b"\r\n"):
            payload = old_bytes + (line_str + "\r\n").encode("utf-8")
        elif old_bytes.endswith(b"\n"):
            payload = old_bytes + (line_str + "\n").encode("utf-8")
        else:
            payload = old_bytes + (b"\n" + (line_str + "\n").encode("utf-8"))

        if not payload.startswith(old_bytes):
            raise ChainIntegrityError("Internal invariant failure: candidate payload would alter prior bytes")

        fd, tmp_name = tempfile.mkstemp(prefix=f".{safe_history.name}.tmp_", dir=str(safe_history.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            verify_bytes = tmp_path.read_bytes()
            if not verify_bytes.startswith(old_bytes):
                raise ChainIntegrityError("Written temp history failed exact prefix verification")
            reparsed = load_jsonl_history(tmp_path)
            if len(reparsed) != len(candidate_set):
                raise ChainIntegrityError(
                    f"Written temp history record count mismatch: got {len(reparsed)}, expected {len(candidate_set)}"
                )
            validate_record_set(
                reparsed,
                schema,
                require_full_validator=require_full_validator,
                position_customer_balances_by_scope=position_customer_balances_by_scope,
            )
            _atomic_replace_file(tmp_path, safe_history)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        op = "created" if not existed else "appended"
        return AppendRecordResult(
            operation=op,
            effective_record=candidate_dict,
            created=not existed,
            appended=True,
            idempotent=False,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def append_exception_record(
    history_path: Path,
    new_record: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    require_full_validator: bool = False,
    position_customer_balances_by_scope: Optional[Mapping[RecordScope, Mapping[str, int]]] = None,
) -> str:
    """Append a record to an append-only JSONL history file (backward-compatible str return API)."""
    return append_exception_record_with_result(
        history_path,
        new_record,
        schema,
        require_full_validator=require_full_validator,
        position_customer_balances_by_scope=position_customer_balances_by_scope,
    ).operation
