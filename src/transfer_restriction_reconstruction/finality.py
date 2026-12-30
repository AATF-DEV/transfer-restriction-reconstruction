"""Ledger finality & consensus reorganization evaluator reusing unified visibility rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .errors import InputContractError
from .strict_json import load_strict_json_file
from .types import (
    VALID_COVERAGE_VALUES,
    VALID_FINALITY_OUTCOMES,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    require_int,
    require_non_empty_str,
    require_optional_int,
)


def _evaluate_finality_case_dict(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Evaluate a single finality case dict strictly without defaulting missing confirmation times."""
    from .reconstruct import reconstruct_position

    cid = require_non_empty_str(item["case_id"], "case_id")
    bal = require_int(item["initial_balance"], f"{cid}.initial_balance", minimum=0)
    tick_c = require_int(item["close_tick"], f"{cid}.close_tick")
    tick_v = require_int(item["verify_tick"], f"{cid}.verify_tick")
    tick_w = require_int(item["amend_tick"], f"{cid}.amend_tick")
    if tick_v < tick_c or tick_w < tick_v:
        raise InputContractError(
            f"{cid}: ticks must satisfy close_tick ({tick_c}) <= verify_tick ({tick_v}) <= amend_tick ({tick_w})"
        )

    fin_v = require_non_empty_str(item["finalized_through_C_at_V"], f"{cid}.finalized_through_C_at_V")
    fin_w = require_non_empty_str(item["finalized_through_C_at_W"], f"{cid}.finalized_through_C_at_W")
    if fin_v not in VALID_COVERAGE_VALUES or fin_w not in VALID_COVERAGE_VALUES:
        raise InputContractError(f"{cid}: finalized_through_C flags must be 'yes' or 'no'")

    ev = item["event"]
    if not isinstance(ev, Mapping):
        raise InputContractError(f"{cid}: event must be an object")
    rid = require_non_empty_str(ev["restriction_id"], f"{cid}.event.restriction_id")
    etype = require_non_empty_str(ev["event_type"], f"{cid}.event.event_type")
    if etype != "block_out":
        raise InputContractError(f"{cid}: unsupported finality event_type {etype!r}")
    eff_tick = require_int(ev["effective_tick"], f"{cid}.event.effective_tick")
    obs_tick = require_int(ev["observed_tick"], f"{cid}.event.observed_tick")
    if obs_tick < eff_tick:
        raise InputContractError(f"{cid}: observed_tick ({obs_tick}) cannot precede effective_tick ({eff_tick})")

    finality_at_c = require_non_empty_str(ev["finality_at_C"], f"{cid}.event.finality_at_C")
    outcome = require_non_empty_str(ev["outcome"], f"{cid}.event.outcome")
    if finality_at_c not in VALID_FINALITY_OUTCOMES or outcome not in VALID_FINALITY_OUTCOMES:
        raise InputContractError(f"{cid}: invalid finality state ({finality_at_c!r}, {outcome!r})")

    reorg_tick = require_optional_int(ev.get("reorg_reverted_tick"), f"{cid}.event.reorg_reverted_tick")
    fin_tick = require_optional_int(ev.get("finalized_tick"), f"{cid}.event.finalized_tick")

    event_rec = EventRecord(
        event_id=1,
        restriction_id=rid,
        event_type=etype,
        effective_tick=eff_tick,
        observed_tick=obs_tick,
        amount=None,
        source="synthetic_finality_log",
        finality_outcome=outcome,
        finalized_tick=fin_tick,
        reorg_reverted_tick=reorg_tick,
        finality_at_close=finality_at_c,
        requires_explicit_finality_time=True,
    )

    position = PositionSpec(
        position_id=f"POS-{cid}",
        asset_id=require_non_empty_str(item["asset_identifier"], f"{cid}.asset_identifier"),
        custody_ref=f"LOC-{item['wallet_address']}",
        wallet_address=require_non_empty_str(item["wallet_address"], f"{cid}.wallet_address"),
        network=require_non_empty_str(item["network"], f"{cid}.network"),
        timezone=require_non_empty_str(item["timezone"], f"{cid}.timezone"),
        initial_balance=bal,
    )

    # Coverage declaration for history is present (complete), while finality is declared independently
    # under an explicit pre-committed finality_policy="require_assertion".
    bundle = EvidenceBundle(
        events=(event_rec,),
        coverage=(
            CoverageAssertion(tick_c, tick_v, True, "synthetic_finality_history_coverage", scope="history"),
            CoverageAssertion(tick_c, tick_w, True, "synthetic_finality_history_coverage", scope="history"),
        ),
        finality_assertions=(
            CoverageAssertion(tick_c, tick_v, fin_v == "yes", "synthetic_finality_assertion", scope="finality"),
            CoverageAssertion(tick_c, tick_w, fin_w == "yes", "synthetic_finality_assertion", scope="finality"),
        ),
        source_label=f"ext_finality#{cid}",
        source_type="synthetic_finality_model",
        finality_policy="require_assertion",
    )

    res_v = reconstruct_position(position, tick_c, tick_v, bundle)
    res_w = reconstruct_position(position, tick_c, tick_w, bundle)

    replay_v: Any = "UNKNOWN" if res_v.closing_transfer_capacity is None else res_v.closing_transfer_capacity
    replay_w: Any = "UNKNOWN" if res_w.closing_transfer_capacity is None else res_w.closing_transfer_capacity

    # Naive unfinalized close snapshot treats pre-close pending block as active
    unfinalized_c = 0 if eff_tick <= tick_c else bal

    # Ground-truth finalized state as of C (strictly unresolved when outcome is pending,
    # missing required timestamp, or conflicting!).
    has_conflict = (
        (fin_tick is not None and reorg_tick is not None)
        or (outcome == "finalized" and reorg_tick is not None)
        or (outcome == "reverted" and fin_tick is not None)
        or (outcome == "pending" and (fin_tick is not None or reorg_tick is not None))
    )
    missing_time = (
        (outcome == "finalized" and fin_tick is None)
        or (outcome == "reverted" and reorg_tick is None)
    )
    if eff_tick > tick_c:
        true_c: Any = bal
        benchmark_resolved = True
    elif has_conflict or missing_time or outcome == "pending":
        true_c = "UNKNOWN"
        benchmark_resolved = False
    elif outcome == "finalized":
        true_c = 0
        benchmark_resolved = True
    elif outcome == "reverted":
        true_c = bal
        benchmark_resolved = True
    else:
        true_c = "UNKNOWN"
        benchmark_resolved = False

    naive_fp: Optional[bool] = (unfinalized_c != true_c) if benchmark_resolved else None

    amended = replay_v != replay_w
    if amended and fin_v == "no" and fin_w == "yes":
        reason = "finality_established_post_V_for_pre_close_event"
    elif amended:
        reason = "finality_status_updated"
    elif res_v.finality_status == "reverted" and eff_tick <= tick_c:
        reason = "pending_event_reverted_by_reorg_before_V"
    else:
        reason = "none"

    return {
        "case_id": cid,
        "network": position.network,
        "wallet_address": position.wallet_address,
        "asset_identifier": position.asset_id,
        "close_tick": tick_c,
        "verify_tick": tick_v,
        "amend_tick": tick_w,
        "timezone": position.timezone,
        "initial_balance": bal,
        "event": dict(ev),
        "finalized_through_C_at_V": fin_v,
        "finalized_through_C_at_W": fin_w,
        "unfinalized_snapshot_C": unfinalized_c,
        "true_C": true_c,
        "benchmark_resolved": benchmark_resolved,
        "replay_C_at_V": replay_v,
        "replay_C_at_W": replay_w,
        "reason_codes_at_V": list(res_v.reason_codes),
        "reason_codes_at_W": list(res_w.reason_codes),
        "finality_status_at_V": res_v.finality_status,
        "finality_status_at_W": res_w.finality_status,
        "naive_false_positive_if_treated_final": naive_fp,
        "report_at_V": res_v.to_json_dict(),
        "report_at_W": res_w.to_json_dict(),
        "amended_at_W": amended,
        "amendment_reason": reason,
    }


def evaluate_finality(
    path: Path,
    *,
    expected_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate finality/reorg cases. Missing expected data reports verification_status='NOT_CHECKED'."""
    payload = load_strict_json_file(path)
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise InputContractError(f"{path.name}: finality dataset contains no cases")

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
        out = _evaluate_finality_case_dict(item)

        exp = expected_by_id.get(cid) if has_expected else item.get("expected")
        if exp is not None:
            any_checked = True
            ok = (
                out["unfinalized_snapshot_C"] == exp["unfinalized_snapshot_C"]
                and out["true_C"] == exp["true_C"]
                and out["replay_C_at_V"] == exp["replay_C_at_V"]
                and out["replay_C_at_W"] == exp["replay_C_at_W"]
                and out["amended_at_W"] == exp["amended_at_W"]
            )
            if not ok:
                mismatches.append(f"{cid}: expected {exp}, got true_C={out['true_C']}, V={out['replay_C_at_V']}, W={out['replay_C_at_W']}")
            out["verification_status"] = "PASS" if ok else "FAIL"
            out["matches_expected"] = ok
            all_ok = all_ok and ok
        else:
            out["verification_status"] = "NOT_CHECKED"
            out["matches_expected"] = None
        cases_out.append(out)

    if has_expected and set(seen_ids) != set(expected_by_id.keys()):
        diff = sorted(set(seen_ids) ^ set(expected_by_id.keys()))
        raise InputContractError(f"Finality case ID mismatch vs expected: {diff}")

    resolved_benchmarks = sum(1 for c in cases_out if c["benchmark_resolved"])
    unresolved_benchmarks = sum(1 for c in cases_out if not c["benchmark_resolved"])
    naive_fp_count = sum(1 for c in cases_out if c["naive_false_positive_if_treated_final"] is True)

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
        "module": "ext_finality",
        "n_cases": len(cases_out),
        "resolved_benchmarks": resolved_benchmarks,
        "unresolved_benchmarks_excluded_from_accuracy": unresolved_benchmarks,
        "naive_false_positives_among_resolved": naive_fp_count,
        "verification_status": verification_status,
        "all_match_expected": all_match_flag,
        "mismatches": mismatches,
        "cases": cases_out,
    }
