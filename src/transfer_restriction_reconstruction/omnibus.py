"""Two-layer shared/omnibus wallet evaluation reusing the unified bitemporal model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import InputContractError, ValidationError
from .strict_json import load_strict_json_file
from .types import (
    REASON_MISSING_HISTORY,
    REASON_UNRESOLVED_ALLOCATION,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    OmnibusDetails,
    PositionSpec,
    ReplayState,
    VisibleEvent,
    require_bool,
    require_int,
    require_non_empty_str,
    require_optional_int,
)
from .visibility import build_visible_view


def compute_omnibus_details(
    position: PositionSpec,
    replay_state: Optional[ReplayState],
    applied_events: Sequence[VisibleEvent],
    *,
    is_known: bool,
) -> Tuple[OmnibusDetails, List[str], List[str]]:
    """Compute two-layer omnibus wallet totals and per-customer bounds strictly from visible state."""
    if position.customer_balances is None:
        raise InputContractError("compute_omnibus_details requires position.customer_balances")

    bal = position.initial_balance
    cust_bals = position.customer_balances
    reasons: List[str] = []
    needed: List[str] = []

    if not is_known or replay_state is None:
        return (
            OmnibusDetails(
                wallet_balance=bal,
                wallet_capacity_C=None,
                wallet_restricted_total=None,
                unallocated_restricted_qty=None,
                attributed_customers={},
                customer_bounds=None,
                upper_bounds_additive=False,
                omnibus_status="UNKNOWN",
                mapping_escalation_required=True,
                customer_balances=dict(sorted(cust_bals.items())),
                customer_bounds_coverage=None,
            ),
            reasons,
            needed,
        )

    wallet_capacity = replay_state.ordinary_capacity
    wallet_restricted = replay_state.restricted_amount

    # Validate invariant: never double-count beyond wallet balance
    if wallet_restricted > bal or wallet_capacity + wallet_restricted != bal:
        raise ValidationError(
            f"{position.position_id}: omnibus invariant violated "
            f"(capacity={wallet_capacity}, restricted={wallet_restricted}, balance={bal})"
        )

    # Identify active restriction events from applied pre-close events
    active_hold_ids = set(replay_state.active_holds.keys())
    active_block_ids = set(replay_state.active_blocks)
    attr_by_rid: Dict[str, str] = {}
    for ev in applied_events:
        if ev.restriction_id in active_hold_ids or ev.restriction_id in active_block_ids:
            if ev.attributed_customer is not None:
                if ev.attributed_customer not in cust_bals:
                    raise ValidationError(
                        f"{position.position_id}: unknown attributed customer {ev.attributed_customer!r}"
                    )
                attr_by_rid[ev.restriction_id] = ev.attributed_customer

    # Wallet-wide block restricts every customer to 0 without double counting
    if active_block_ids:
        bounds = {cid: [0, 0] for cid in sorted(cust_bals)}
        all_attributed = all(rid in attr_by_rid for rid in active_block_ids)
        if all_attributed:
            return (
                OmnibusDetails(
                    wallet_balance=bal,
                    wallet_capacity_C=0,
                    wallet_restricted_total=bal,
                    unallocated_restricted_qty=0,
                    attributed_customers=dict(sorted(attr_by_rid.items())),
                    customer_bounds=bounds,
                    upper_bounds_additive=False,
                    omnibus_status="WALLET_BLOCKED_ATTRIBUTED",
                    mapping_escalation_required=False,
                    customer_balances=dict(sorted(cust_bals.items())),
                    customer_bounds_coverage="complete",
                ),
                reasons,
                needed,
            )
        reasons.append(REASON_UNRESOLVED_ALLOCATION)
        needed.append(
            f"Customer attribution for active wallet-wide block(s) {sorted(active_block_ids)}"
        )
        return (
            OmnibusDetails(
                wallet_balance=bal,
                wallet_capacity_C=0,
                wallet_restricted_total=bal,
                unallocated_restricted_qty=bal,
                attributed_customers=dict(sorted(attr_by_rid.items())),
                customer_bounds=bounds,
                upper_bounds_additive=False,
                omnibus_status="WALLET_BLOCKED_UNATTRIBUTED",
                mapping_escalation_required=True,
                customer_balances=dict(sorted(cust_bals.items())),
                customer_bounds_coverage="complete",
            ),
            reasons,
            needed,
        )

    # No active holds and no active blocks -> full capacity for every customer
    if not active_hold_ids:
        bounds = {cid: [cbal, cbal] for cid, cbal in sorted(cust_bals.items())}
        return (
            OmnibusDetails(
                wallet_balance=bal,
                wallet_capacity_C=bal,
                wallet_restricted_total=0,
                unallocated_restricted_qty=0,
                attributed_customers={},
                customer_bounds=bounds,
                upper_bounds_additive=False,
                omnibus_status="RESOLVED",
                mapping_escalation_required=False,
                customer_balances=dict(sorted(cust_bals.items())),
                customer_bounds_coverage="complete",
            ),
            reasons,
            needed,
        )

    # Partial holds: separate attributed holds from unallocated holds
    allocated_by_customer: Dict[str, int] = {cid: 0 for cid in cust_bals}
    unallocated_total = 0
    for rid, amt in sorted(replay_state.active_holds.items()):
        if rid in attr_by_rid:
            cid = attr_by_rid[rid]
            allocated_by_customer[cid] += amt
            if allocated_by_customer[cid] > cust_bals[cid]:
                raise ValidationError(
                    f"{position.position_id}: attributed hold ({allocated_by_customer[cid]}) exceeds "
                    f"{cid} balance ({cust_bals[cid]})"
                )
        else:
            unallocated_total += amt

    if unallocated_total == 0:
        bounds = {
            cid: [cbal - allocated_by_customer[cid], cbal - allocated_by_customer[cid]]
            for cid, cbal in sorted(cust_bals.items())
        }
        return (
            OmnibusDetails(
                wallet_balance=bal,
                wallet_capacity_C=wallet_capacity,
                wallet_restricted_total=wallet_restricted,
                unallocated_restricted_qty=0,
                attributed_customers=dict(sorted(attr_by_rid.items())),
                customer_bounds=bounds,
                upper_bounds_additive=False,
                omnibus_status="RESOLVED",
                mapping_escalation_required=False,
                customer_balances=dict(sorted(cust_bals.items())),
                customer_bounds_coverage="complete",
            ),
            reasons,
            needed,
        )

    # Deterministic per-customer min/max feasible capacity bounds when unallocated holds remain.
    # Individual upper bounds are NOT additive across customers (cannot exceed wallet_capacity).
    remaining_after_allocated = {
        cid: cbal - allocated_by_customer[cid] for cid, cbal in sorted(cust_bals.items())
    }
    bounds = {
        cid: [
            max(0, rem - unallocated_total),
            min(rem, wallet_capacity),
        ]
        for cid, rem in sorted(remaining_after_allocated.items())
    }
    unattributed_rids = sorted(rid for rid in active_hold_ids if rid not in attr_by_rid)
    reasons.append(REASON_UNRESOLVED_ALLOCATION)
    needed.append(
        f"Customer attribution for unallocated hold(s) {unattributed_rids} totaling {unallocated_total} units"
    )
    return (
        OmnibusDetails(
            wallet_balance=bal,
            wallet_capacity_C=wallet_capacity,
            wallet_restricted_total=wallet_restricted,
            unallocated_restricted_qty=unallocated_total,
            attributed_customers=dict(sorted(attr_by_rid.items())),
            customer_bounds=bounds,
            upper_bounds_additive=False,
            omnibus_status="UNALLOCATED",
            mapping_escalation_required=True,
            customer_balances=dict(sorted(cust_bals.items())),
            customer_bounds_coverage="complete",
        ),
        reasons,
        needed,
    )


def _evaluate_omnibus_case_dict(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Evaluate a single omnibus case dict using the unified reconstruct_position pipeline."""
    from .reconstruct import reconstruct_position

    cid = require_non_empty_str(item["case_id"], "case_id")
    wallet_balance = require_int(item["wallet_balance"], f"{cid}.wallet_balance", minimum=0)
    raw_cust = item.get("customer_balances")
    if not isinstance(raw_cust, Mapping) or not raw_cust:
        raise InputContractError(f"{cid}: customer_balances must be a non-empty object")
    cust_balances = {
        require_non_empty_str(k, f"{cid}.customer_balances key"): require_int(
            v, f"{cid}.customer_balances[{k!r}]", minimum=0
        )
        for k, v in raw_cust.items()
    }
    if sum(cust_balances.values()) != wallet_balance:
        raise InputContractError(
            f"{cid}: sum(customer_balances)={sum(cust_balances.values())} != wallet_balance={wallet_balance}"
        )

    close_tick = require_int(item["close_tick"], f"{cid}.close_tick")
    verify_tick = require_int(item["verify_tick"], f"{cid}.verify_tick")
    amend_tick = require_int(item["amend_tick"], f"{cid}.amend_tick")
    if verify_tick < close_tick or amend_tick < verify_tick:
        raise InputContractError(
            f"{cid}: ticks must satisfy close_tick ({close_tick}) <= verify_tick ({verify_tick}) <= amend_tick ({amend_tick})"
        )

    r = item["restriction"]
    if not isinstance(r, Mapping):
        raise InputContractError(f"{cid}: restriction must be an object")
    rid = require_non_empty_str(r.get("restriction_id", "R1"), f"{cid}.restriction.restriction_id")
    rtype = require_non_empty_str(r["type"], f"{cid}.restriction.type")
    if rtype not in ("hold_on", "block_out"):
        raise InputContractError(f"{cid}: unsupported restriction type {rtype!r}")
    eff_tick = require_int(r["effective_tick"], f"{cid}.restriction.effective_tick")
    obs_tick = require_int(r["observed_tick"], f"{cid}.restriction.observed_tick")
    if obs_tick < eff_tick:
        raise InputContractError(f"{cid}: observed_tick ({obs_tick}) cannot precede effective_tick ({eff_tick})")

    amt: Optional[int]
    if rtype == "hold_on":
        amt = require_int(r.get("amount"), f"{cid}.restriction.amount", minimum=1, maximum=wallet_balance)
    else:
        if r.get("amount") is not None:
            raise InputContractError(f"{cid}: block_out must have null amount")
        amt = None

    attr_init = r.get("attributed_customer_initial")
    attr_res = r.get("attributed_customer_resolved")
    attr_obs = require_optional_int(r.get("attribution_observed_tick"), f"{cid}.restriction.attribution_observed_tick")
    if attr_obs is not None and attr_obs < eff_tick:
        raise InputContractError(
            f"{cid}: attribution_observed_tick ({attr_obs}) precedes effective_tick ({eff_tick})"
        )
    if attr_init is not None:
        attr_init_s = require_non_empty_str(attr_init, f"{cid}.restriction.attributed_customer_initial")
        if attr_init_s not in cust_balances:
            raise InputContractError(f"{cid}: unknown attributed_customer_initial {attr_init_s!r}")
        attr_customer: Optional[str] = attr_init_s
        attr_obs_eff: Optional[int] = obs_tick
    elif attr_res is not None:
        attr_res_s = require_non_empty_str(attr_res, f"{cid}.restriction.attributed_customer_resolved")
        if attr_res_s not in cust_balances:
            raise InputContractError(f"{cid}: unknown attributed_customer_resolved {attr_res_s!r}")
        attr_customer = attr_res_s
        attr_obs_eff = attr_obs
    else:
        attr_customer = None
        attr_obs_eff = None

    event = EventRecord(
        event_id=1,
        restriction_id=rid,
        event_type=rtype,
        effective_tick=eff_tick,
        observed_tick=obs_tick,
        amount=amt,
        source="synthetic_omnibus_event",
        attributed_customer=attr_customer,
        attribution_observed_tick=attr_obs_eff,
    )

    # Coverage declarations: if caller supplies explicit coverage array, use it directly.
    # For legacy ext_omnibus.json fixtures that omit coverage, apply explicit documented
    # fixture-level assumptions ("yes" at V and W) — NEVER derived from event presence!
    cov_assertions: List[CoverageAssertion] = []
    if "coverage" in item and item["coverage"] is not None:
        raw_cov = item["coverage"]
        if not isinstance(raw_cov, list):
            raise InputContractError(f"{cid}: coverage must be a list")
        for cobj in raw_cov:
            cov_assertions.append(
                CoverageAssertion(
                    through_tick=require_int(cobj["through_tick"], f"{cid}.coverage.through_tick"),
                    observed_tick=require_int(cobj["observed_tick"], f"{cid}.coverage.observed_tick"),
                    complete=require_bool(cobj["complete"], f"{cid}.coverage.complete"),
                    source=str(cobj.get("source", "omnibus_coverage_declaration")),
                )
            )
    elif "complete_through_C_at_V" in item or "complete_through_C_at_W" in item:
        cov_v_str = str(item.get("complete_through_C_at_V", "no"))
        cov_w_str = str(item.get("complete_through_C_at_W", cov_v_str))
        if cov_v_str not in ("yes", "no") or cov_w_str not in ("yes", "no"):
            raise InputContractError(f"{cid}: coverage flags must be 'yes' or 'no'")
        cov_assertions.append(CoverageAssertion(close_tick, verify_tick, cov_v_str == "yes", "explicit_fixture_coverage"))
        cov_assertions.append(CoverageAssertion(close_tick, amend_tick, cov_w_str == "yes", "explicit_fixture_coverage"))
    else:
        # Legacy ext_omnibus.json omits coverage flags; apply explicit fixture baseline assumption.
        cov_assertions.append(CoverageAssertion(close_tick, verify_tick, True, "legacy_omnibus_fixture_assumption"))
        cov_assertions.append(CoverageAssertion(close_tick, amend_tick, True, "legacy_omnibus_fixture_assumption"))

    position = PositionSpec(
        position_id=f"POS-{cid}-{item['wallet_address']}",
        asset_id=require_non_empty_str(item["asset_identifier"], f"{cid}.asset_identifier"),
        custody_ref=f"OMNIBUS-{item['wallet_address']}",
        wallet_address=require_non_empty_str(item["wallet_address"], f"{cid}.wallet_address"),
        network=require_non_empty_str(item["network"], f"{cid}.network"),
        timezone=require_non_empty_str(item["timezone"], f"{cid}.timezone"),
        initial_balance=wallet_balance,
        customer_balances=cust_balances,
    )
    bundle = EvidenceBundle(
        events=(event,),
        coverage=tuple(cov_assertions),
        source_label=f"ext_omnibus#{cid}",
        source_type="synthetic_omnibus_model",
    )

    res_v = reconstruct_position(position, close_tick, verify_tick, bundle)
    res_w = reconstruct_position(position, close_tick, amend_tick, bundle)

    assert res_v.omnibus is not None and res_w.omnibus is not None

    def _snap_dict(res: Any) -> Dict[str, Any]:
        od = res.omnibus
        # Preserve UNKNOWN explicitly as "UNKNOWN" in legacy omnibus snapshot view when unresolved by history
        if od.omnibus_status == "UNKNOWN":
            return {
                "wallet_capacity_C": "UNKNOWN",
                "wallet_restricted_total": None,
                "unallocated_restricted_qty": None,
                "attributed_customer": None,
                "status": "UNKNOWN",
                "mapping_escalation_required": True,
                "customer_bounds": None,
                "upper_bounds_additive": False,
                "reason_codes": list(res.reason_codes),
            }
        # Single attributed customer convenience field (if exactly one active restriction is attributed)
        unique_attrs = sorted(set(od.attributed_customers.values()))
        single_attr = unique_attrs[0] if len(unique_attrs) == 1 else None
        return {
            "wallet_capacity_C": od.wallet_capacity_C,
            "wallet_restricted_total": od.wallet_restricted_total,
            "unallocated_restricted_qty": od.unallocated_restricted_qty,
            "attributed_customer": single_attr,
            "status": od.omnibus_status,
            "mapping_escalation_required": od.mapping_escalation_required,
            "customer_bounds": {k: list(v) for k, v in sorted(od.customer_bounds.items())}
            if od.customer_bounds is not None
            else None,
            "upper_bounds_additive": od.upper_bounds_additive,
            "reason_codes": list(res.reason_codes),
        }

    snap_v = _snap_dict(res_v)
    snap_w = _snap_dict(res_w)

    amended = (
        snap_v["wallet_capacity_C"] != snap_w["wallet_capacity_C"]
        or snap_v["status"] != snap_w["status"]
        or snap_v["customer_bounds"] != snap_w["customer_bounds"]
    )
    if amended:
        if snap_v["status"] == "UNKNOWN" and snap_w["status"] != "UNKNOWN":
            reason = "coverage_completed_and_late_pre_close_event_observed"
        elif snap_v["wallet_capacity_C"] != snap_w["wallet_capacity_C"]:
            reason = "late_pre_close_event_observed_after_V"
        else:
            reason = "custodian_attribution_received"
    else:
        reason = "none"

    # Scrub restriction metadata inside at_V-derived report references
    return {
        "case_id": cid,
        "network": position.network,
        "wallet_address": position.wallet_address,
        "asset_identifier": position.asset_id,
        "close_tick": close_tick,
        "verify_tick": verify_tick,
        "amend_tick": amend_tick,
        "timezone": position.timezone,
        "wallet_balance": wallet_balance,
        "customer_balances": dict(sorted(cust_balances.items())),
        "restriction": dict(r),
        "at_V": snap_v,
        "at_W": snap_w,
        "report_at_V": res_v.to_json_dict(),
        "report_at_W": res_w.to_json_dict(),
        "amended_at_W": amended,
        "amendment_reason": reason,
    }


def evaluate_omnibus(
    path: Path,
    *,
    expected_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate omnibus cases from JSON input. Verification is NOT_CHECKED unless expected data exists."""
    payload = load_strict_json_file(path)
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise InputContractError(f"{path.name}: omnibus dataset contains no cases")

    expected_by_id: Dict[str, Dict[str, Any]] = {}
    has_expected = False
    if expected_path is not None:
        exp_payload = load_strict_json_file(expected_path)
        exp_cases = exp_payload.get("cases")
        if not isinstance(exp_cases, list) or not exp_cases:
            raise InputContractError(f"{expected_path.name}: expected file contains no cases")
        for ec in exp_cases:
            ecid = require_non_empty_str(ec["case_id"], "expected case_id")
            if ecid in expected_by_id:
                raise InputContractError(f"{expected_path.name}: duplicate case_id {ecid!r}")
            expected_by_id[ecid] = ec["expected"]
        has_expected = True

    seen_ids = set()
    cases_out: List[Dict[str, Any]] = []
    any_checked = False
    all_ok = True
    mismatches: List[str] = []

    for item in raw_cases:
        cid = require_non_empty_str(item["case_id"], "case_id")
        if cid in seen_ids:
            raise InputContractError(f"{path.name}: duplicate case_id {cid!r}")
        seen_ids.add(cid)
        out = _evaluate_omnibus_case_dict(item)

        exp = expected_by_id.get(cid) if has_expected else item.get("expected")
        if exp is not None:
            any_checked = True
            ok = True
            for label, snap in (("at_V", out["at_V"]), ("at_W", out["at_W"])):
                el = exp[label]
                if (
                    snap["wallet_capacity_C"] != exp["wallet_capacity_C"]
                    or snap["unallocated_restricted_qty"] != el["unallocated_restricted_qty"]
                    or snap["status"] != el["status"]
                    or snap["mapping_escalation_required"] != el["mapping_escalation_required"]
                    or snap["customer_bounds"] != el["customer_bounds"]
                ):
                    ok = False
                    mismatches.append(f"{cid}.{label}: expected {el} / cap {exp['wallet_capacity_C']}, got {snap}")
            out["verification_status"] = "PASS" if ok else "FAIL"
            out["matches_expected"] = ok
            all_ok = all_ok and ok
        else:
            out["verification_status"] = "NOT_CHECKED"
            out["matches_expected"] = None
        cases_out.append(out)

    if has_expected and set(seen_ids) != set(expected_by_id.keys()):
        diff = sorted(set(seen_ids) ^ set(expected_by_id.keys()))
        raise InputContractError(f"Omnibus case ID mismatch vs expected: {diff}")

    verification_status = "NOT_CHECKED"
    all_match_flag: Optional[bool] = None
    if any_checked:
        if has_expected or all(c["verification_status"] != "NOT_CHECKED" for c in cases_out):
            all_match_flag = all_ok
            verification_status = "PASS" if all_ok else "FAIL"
        else:
            all_match_flag = None
            verification_status = "PARTIAL"

    return {
        "module": "ext_omnibus",
        "n_cases": len(cases_out),
        "verification_status": verification_status,
        "all_match_expected": all_match_flag,
        "mismatches": mismatches,
        "cases": cases_out,
    }
