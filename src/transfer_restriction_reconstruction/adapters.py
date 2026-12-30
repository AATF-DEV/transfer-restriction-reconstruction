"""Input/output adapters for CSV datasets, external JSON specs, and bundled fixtures."""

from __future__ import annotations

import csv
import importlib.resources as pkg_resources
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .errors import InputContractError
from .ordering import validate_unique_order_keys
from .state_machine import (
    INITIAL_BALANCE_DEFAULT,
    TICK_C_DEFAULT,
    TICK_V_DEFAULT,
    TICK_W_DEFAULT,
    derive_oracle_and_snapshots,
    method_a_balance_only,
    method_b_current_capacity,
)
from .strict_json import load_strict_json_file
from .types import (
    SCHEMA_VERSION_INPUT,
    VALID_COVERAGE_VALUES,
    VALID_EVENT_TYPES,
    VALID_FINALITY_OUTCOMES,
    VALID_FINALITY_POLICIES,
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    SnapshotReading,
    parse_strict_int_str,
    require_bool,
    require_int,
    require_non_empty_str,
    require_optional_int,
    validate_order_key,
)


def get_resource_root() -> Path:
    """Resolve bundled resources root (supports both source checkout and installed wheel)."""
    res = pkg_resources.files("transfer_restriction_reconstruction").joinpath("resources")
    return Path(str(res))


def _parse_bool_csv(raw: str, field_name: str, context: str) -> bool:
    val = raw.strip().lower()
    if val in ("true", "yes"):
        return True
    if val in ("false", "no"):
        return False
    raise InputContractError(f"{context}: invalid boolean {raw!r} for {field_name} (expected true/false/yes/no)")


def load_coverage_csv(path: Path) -> Dict[str, Dict[str, str]]:
    """Load legacy coverage CSV (case_id, complete_through_C_at_V, complete_through_C_at_W)."""
    required = {"case_id", "complete_through_C_at_V", "complete_through_C_at_W"}
    records: Dict[str, Dict[str, str]] = {}
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise InputContractError(f"Coverage file {path.name} missing required columns: {sorted(required)}")
        for row_num, row in enumerate(reader, start=2):
            cid = (row.get("case_id") or "").strip()
            if not cid:
                raise InputContractError(f"{path.name} row {row_num}: blank case_id")
            if cid in records:
                raise InputContractError(f"{path.name} row {row_num}: duplicate case_id {cid!r}")
            cov_v = (row.get("complete_through_C_at_V") or "").strip()
            cov_w = (row.get("complete_through_C_at_W") or "").strip()
            if cov_v not in VALID_COVERAGE_VALUES:
                raise InputContractError(
                    f"{path.name} row {row_num}: invalid complete_through_C_at_V {cov_v!r} for {cid!r}"
                )
            if cov_w not in VALID_COVERAGE_VALUES:
                raise InputContractError(
                    f"{path.name} row {row_num}: invalid complete_through_C_at_W {cov_w!r} for {cid!r}"
                )
            records[cid] = {
                "case_id": cid,
                "complete_through_C_at_V": cov_v,
                "complete_through_C_at_W": cov_w,
            }
    if not records:
        raise InputContractError(f"Coverage file {path.name} contains no cases")
    return records


def load_coverage_assertions_csv(
    path: Path,
) -> Tuple[str, Dict[str, Tuple[Tuple[CoverageAssertion, ...], Tuple[CoverageAssertion, ...]]]]:
    """Load coverage CSV into authentic time-stamped (history_assertions, finality_assertions).

    Supports two formats strictly without EVER using user query time as observed_tick:
    1. Legacy 3-column format (case_id, complete_through_C_at_V, complete_through_C_at_W):
       Converts strictly using the fixed legacy benchmark clock (C=0, V=100, W=150).
    2. Explicit bitemporal format (case_id, through_tick, observed_tick, complete[, scope, source, assertion_id]):
       Uses authentic per-row timestamps and partitions 'history' vs 'finality' scopes strictly.
    """
    legacy_required = {"case_id", "complete_through_C_at_V", "complete_through_C_at_W"}
    explicit_required = {"case_id", "through_tick", "observed_tick", "complete"}
    explicit_allowed = explicit_required | {"scope", "source", "assertion_id"}

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise InputContractError(f"Coverage file {path.name} is empty or missing header")
        fields = set(reader.fieldnames)
        if legacy_required.issubset(fields) and fields == legacy_required:
            legacy_map = load_coverage_csv(path)
            out: Dict[str, Tuple[Tuple[CoverageAssertion, ...], Tuple[CoverageAssertion, ...]]] = {}
            for cid, row in legacy_map.items():
                hist = (
                    CoverageAssertion(
                        through_tick=TICK_C_DEFAULT,
                        observed_tick=TICK_V_DEFAULT,
                        complete=(row["complete_through_C_at_V"] == "yes"),
                        source=path.name,
                        assertion_id=f"{cid}-LEGACY-V",
                        scope="history",
                    ),
                    CoverageAssertion(
                        through_tick=TICK_C_DEFAULT,
                        observed_tick=TICK_W_DEFAULT,
                        complete=(row["complete_through_C_at_W"] == "yes"),
                        source=path.name,
                        assertion_id=f"{cid}-LEGACY-W",
                        scope="history",
                    ),
                )
                out[cid] = (hist, ())
            return ("legacy_fixed_clock", out)

        if explicit_required.issubset(fields):
            extra = sorted(fields - explicit_allowed)
            if extra:
                raise InputContractError(f"Coverage file {path.name}: unexpected columns {extra}")
            hist_by_cid: Dict[str, List[CoverageAssertion]] = {}
            fin_by_cid: Dict[str, List[CoverageAssertion]] = {}
            for row_num, row in enumerate(reader, start=2):
                ctx = f"{path.name} row {row_num}"
                cid = (row.get("case_id") or "").strip()
                if not cid:
                    raise InputContractError(f"{ctx}: blank case_id")
                through_t = parse_strict_int_str(row.get("through_tick") or "", "through_tick", context=ctx)
                obs_t = parse_strict_int_str(row.get("observed_tick") or "", "observed_tick", context=ctx)
                complete = _parse_bool_csv(row.get("complete") or "", "complete", ctx)
                scope = ((row.get("scope") or "").strip() or "history")
                if scope not in ("history", "finality"):
                    raise InputContractError(f"{ctx}: invalid scope {scope!r} (expected 'history' or 'finality')")
                src = (row.get("source") or "").strip() or path.name
                aid_raw = (row.get("assertion_id") or "").strip()
                aid = aid_raw if aid_raw else None
                assertion = CoverageAssertion(
                    through_tick=through_t,
                    observed_tick=obs_t,
                    complete=complete,
                    source=src,
                    assertion_id=aid,
                    scope=scope,
                )
                hist_by_cid.setdefault(cid, [])
                fin_by_cid.setdefault(cid, [])
                if scope == "history":
                    hist_by_cid[cid].append(assertion)
                else:
                    fin_by_cid[cid].append(assertion)
            if not hist_by_cid and not fin_by_cid:
                raise InputContractError(f"Coverage file {path.name} contains no coverage rows")
            out = {
                cid: (tuple(hist_by_cid[cid]), tuple(fin_by_cid[cid]))
                for cid in sorted(set(hist_by_cid) | set(fin_by_cid))
            }
            return ("explicit_bitemporal", out)

        raise InputContractError(
            f"Coverage file {path.name} has unrecognized columns {reader.fieldnames}; "
            f"expected legacy {sorted(legacy_required)} or explicit {sorted(explicit_required)} "
            "(optional: scope, source, assertion_id)"
        )


def _parse_csv_order_key(row: Mapping[str, Optional[str]], row_num: int, filename: str) -> Optional[Tuple[int, int, int]]:
    has_cols = ("block_number" in row, "transaction_index" in row, "log_index" in row)
    if not any(has_cols):
        return None
    if not all(has_cols):
        raise InputContractError(
            f"{filename} row {row_num}: CSV must provide all three ordering columns "
            "(block_number, transaction_index, log_index) or none"
        )
    raw_bn = (row.get("block_number") or "").strip()
    raw_tx = (row.get("transaction_index") or "").strip()
    raw_li = (row.get("log_index") or "").strip()
    if raw_bn == "" and raw_tx == "" and raw_li == "":
        return None
    if raw_bn == "" or raw_tx == "" or raw_li == "":
        raise InputContractError(
            f"{filename} row {row_num}: incomplete ordering key (block_number={raw_bn!r}, "
            f"transaction_index={raw_tx!r}, log_index={raw_li!r})"
        )
    bn = parse_strict_int_str(raw_bn, "block_number", context=f"{filename} row {row_num}", minimum=0)
    tx = parse_strict_int_str(raw_tx, "transaction_index", context=f"{filename} row {row_num}", minimum=0)
    li = parse_strict_int_str(raw_li, "log_index", context=f"{filename} row {row_num}", minimum=0)
    return (bn, tx, li)


def load_events_csv(
    path: Path,
    coverage: Optional[Mapping[str, Any]] = None,
    *,
    source_name: Optional[str] = None,
) -> Dict[str, List[EventRecord]]:
    """Load events CSV with strict integer checks and optional (block_number, transaction_index, log_index)."""
    required = {
        "case_id",
        "event_id",
        "effective_tick",
        "observed_tick",
        "event_type",
        "restriction_id",
        "amount",
    }
    grouped: Dict[str, List[EventRecord]] = {cid: [] for cid in coverage} if coverage is not None else {}
    seen_case_event_ids: Set[Tuple[str, int]] = set()
    src = source_name or path.name

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise InputContractError(f"Events file {path.name} missing required columns: {sorted(required)}")
        field_set = set(reader.fieldnames)
        order_cols = {"block_number", "transaction_index", "log_index"}
        present_order = field_set & order_cols
        if present_order and present_order != order_cols:
            raise InputContractError(
                f"Events file {path.name}: partial ordering columns {sorted(present_order)}; "
                f"must include all of {sorted(order_cols)} or none"
            )

        for row_num, row in enumerate(reader, start=2):
            ctx = f"{path.name} row {row_num}"
            cid = (row.get("case_id") or "").strip()
            if not cid:
                raise InputContractError(f"{ctx}: blank case_id")
            if coverage is not None and cid not in coverage:
                raise InputContractError(f"{ctx}: case_id {cid!r} missing from coverage file")
            grouped.setdefault(cid, [])

            eid = parse_strict_int_str(row.get("event_id") or "", "event_id", context=ctx)
            if (cid, eid) in seen_case_event_ids:
                raise InputContractError(f"{ctx}: duplicate event_id {eid} in case {cid!r}")
            seen_case_event_ids.add((cid, eid))

            eff = parse_strict_int_str(row.get("effective_tick") or "", "effective_tick", context=ctx)
            obs = parse_strict_int_str(row.get("observed_tick") or "", "observed_tick", context=ctx)
            if obs < eff:
                raise InputContractError(f"{ctx}: observed_tick ({obs}) cannot precede effective_tick ({eff})")

            etype = (row.get("event_type") or "").strip()
            if etype not in VALID_EVENT_TYPES:
                raise InputContractError(f"{ctx}: unknown event_type {etype!r}")

            rid = (row.get("restriction_id") or "").strip()
            if not rid:
                raise InputContractError(f"{ctx}: blank restriction_id for {cid!r} event {eid}")

            raw_amt = (row.get("amount") or "").strip()
            if etype == "hold_on":
                amount: Optional[int] = parse_strict_int_str(raw_amt, "amount", context=ctx, minimum=1)
            else:
                if raw_amt != "":
                    raise InputContractError(
                        f"{ctx}: event_type {etype!r} must have blank amount, got {raw_amt!r}"
                    )
                amount = None

            order_key = _parse_csv_order_key(row, row_num, path.name)
            row_src = (row.get("source") or "").strip() or src

            grouped[cid].append(
                EventRecord(
                    event_id=eid,
                    restriction_id=rid,
                    event_type=etype,
                    effective_tick=eff,
                    observed_tick=obs,
                    amount=amount,
                    order_key=order_key,
                    source=row_src,
                    position_id=cid,
                )
            )

    for cid, evs in grouped.items():
        validate_unique_order_keys(evs, scope_label=cid)
    return grouped


def load_position_input_json(path: Path) -> Tuple[PositionSpec, EvidenceBundle, Dict[str, Any]]:
    """Load and validate an external position input JSON document (schema_version 1.0)."""
    raw = load_strict_json_file(path)
    if not isinstance(raw, dict):
        raise InputContractError(f"{path.name}: top-level JSON must be an object")

    ver = require_non_empty_str(raw.get("schema_version"), "schema_version")
    if ver != SCHEMA_VERSION_INPUT:
        raise InputContractError(
            f"{path.name}: unsupported schema_version {ver!r} (expected {SCHEMA_VERSION_INPUT!r})"
        )

    pos_id = require_non_empty_str(raw.get("position_id"), "position_id")
    asset_id = require_non_empty_str(raw.get("asset_id"), "asset_id")
    custody_ref = require_non_empty_str(raw.get("custody_ref"), "custody_ref")
    initial_balance = require_int(raw.get("initial_balance"), "initial_balance", minimum=0)
    network = require_non_empty_str(raw.get("network", "synthetic-evm"), "network")
    timezone = require_non_empty_str(raw.get("timezone", "UTC (abstract tick)"), "timezone")
    finality_policy = require_non_empty_str(raw.get("finality_policy", "event_driven"), "finality_policy")
    if finality_policy not in VALID_FINALITY_POLICIES:
        raise InputContractError(
            f"{path.name}: invalid finality_policy {finality_policy!r} (expected one of {sorted(VALID_FINALITY_POLICIES)})"
        )
    wallet_address = (
        require_non_empty_str(raw["wallet_address"], "wallet_address")
        if raw.get("wallet_address") is not None
        else custody_ref
    )
    cust_bals_raw = raw.get("customer_balances")
    cust_bals: Optional[Dict[str, int]] = None
    if cust_bals_raw is not None:
        if not isinstance(cust_bals_raw, Mapping) or not cust_bals_raw:
            raise InputContractError("customer_balances must be a non-empty object")
        cust_bals = {
            require_non_empty_str(k, "customer_balances key"): require_int(
                v, f"customer_balances[{k!r}]", minimum=0
            )
            for k, v in cust_bals_raw.items()
        }

    position = PositionSpec(
        position_id=pos_id,
        asset_id=asset_id,
        custody_ref=custody_ref,
        wallet_address=wallet_address,
        network=network,
        timezone=timezone,
        initial_balance=initial_balance,
        customer_balances=cust_bals,
    )

    events_raw = raw.get("events", [])
    if not isinstance(events_raw, list):
        raise InputContractError("events must be a list")
    events: List[EventRecord] = []
    seen_eids: Set[int] = set()
    for idx, item in enumerate(events_raw):
        if not isinstance(item, Mapping):
            raise InputContractError(f"events[{idx}] must be an object")
        ctx = f"events[{idx}]"
        eid = require_int(item.get("event_id"), f"{ctx}.event_id")
        if eid in seen_eids:
            raise InputContractError(f"{ctx}: duplicate event_id {eid}")
        seen_eids.add(eid)
        order_key = validate_order_key(
            item.get("block_number"),
            item.get("transaction_index"),
            item.get("log_index"),
            context=ctx,
        )
        # E3: Lifecycle opt-in MUST come from static explicit policy fields — never inferred
        # from whether a future finalized_tick or reorg_reverted_tick is present on the raw event.
        explicit_flag = item.get("requires_explicit_finality_time", False)
        if not isinstance(explicit_flag, bool):
            raise InputContractError(f"{ctx}.requires_explicit_finality_time must be a boolean")
        has_static_finality_opt_in = (
            ("finality_outcome" in item)
            or (item.get("finality_at_close") is not None)
            or explicit_flag
        )
        if "finality_outcome" in item:
            outcome = require_non_empty_str(item.get("finality_outcome"), f"{ctx}.finality_outcome")
        else:
            outcome = "finalized"
        if outcome not in VALID_FINALITY_OUTCOMES:
            raise InputContractError(f"{ctx}.finality_outcome invalid: {outcome!r}")
        fin_t = require_optional_int(item.get("finalized_tick"), f"{ctx}.finalized_tick")
        reorg_t = require_optional_int(item.get("reorg_reverted_tick"), f"{ctx}.reorg_reverted_tick")
        if not has_static_finality_opt_in and (fin_t is not None or reorg_t is not None):
            raise InputContractError(
                f"{ctx}: finalized_tick/reorg_reverted_tick requires explicit finality_outcome "
                "or requires_explicit_finality_time=true"
            )
        if item.get("finality_at_close") is not None:
            fac = require_non_empty_str(item.get("finality_at_close"), f"{ctx}.finality_at_close")
            if fac not in VALID_FINALITY_OUTCOMES:
                raise InputContractError(f"{ctx}.finality_at_close invalid: {fac!r}")
        else:
            fac = None
        events.append(
            EventRecord(
                event_id=eid,
                restriction_id=require_non_empty_str(item.get("restriction_id"), f"{ctx}.restriction_id"),
                event_type=require_non_empty_str(item.get("event_type"), f"{ctx}.event_type"),
                effective_tick=require_int(item.get("effective_tick"), f"{ctx}.effective_tick"),
                observed_tick=require_int(item.get("observed_tick"), f"{ctx}.observed_tick"),
                amount=item.get("amount"),
                order_key=order_key,
                source=require_non_empty_str(item.get("source", "external_json_input"), f"{ctx}.source"),
                position_id=pos_id,
                attributed_customer=item.get("attributed_customer"),
                attribution_observed_tick=require_optional_int(
                    item.get("attribution_observed_tick"), f"{ctx}.attribution_observed_tick"
                ),
                finality_outcome=outcome,
                finalized_tick=fin_t,
                reorg_reverted_tick=reorg_t,
                finality_at_close=fac,
                requires_explicit_finality_time=has_static_finality_opt_in,
                notice_tick=require_optional_int(item.get("notice_tick"), f"{ctx}.notice_tick"),
            )
        )
    validate_unique_order_keys(events, scope_label=pos_id)

    # A4: Strictly separate historical coverage assertions from ledger finality assertions
    cov_raw = raw.get("coverage", [])
    if not isinstance(cov_raw, list):
        raise InputContractError("coverage must be a list")
    cov_assertions: List[CoverageAssertion] = []
    fin_assertions: List[CoverageAssertion] = []
    for idx, cobj in enumerate(cov_raw):
        if not isinstance(cobj, Mapping):
            raise InputContractError(f"coverage[{idx}] must be an object")
        scope_raw = cobj.get("scope", "history")
        scope = require_non_empty_str(scope_raw, f"coverage[{idx}].scope")
        if scope not in ("history", "finality"):
            raise InputContractError(f"coverage[{idx}].scope invalid: {scope!r} (expected 'history' or 'finality')")
        assertion = CoverageAssertion(
            through_tick=require_int(cobj.get("through_tick"), f"coverage[{idx}].through_tick"),
            observed_tick=require_int(cobj.get("observed_tick"), f"coverage[{idx}].observed_tick"),
            complete=require_bool(cobj.get("complete"), f"coverage[{idx}].complete"),
            source=require_non_empty_str(cobj.get("source", "external_coverage_declaration"), f"coverage[{idx}].source"),
            assertion_id=cobj.get("assertion_id"),
            scope=scope,
        )
        if scope == "history":
            cov_assertions.append(assertion)
        else:
            fin_assertions.append(assertion)

    fin_raw = raw.get("finality_assertions", [])
    if not isinstance(fin_raw, list):
        raise InputContractError("finality_assertions must be a list")
    for idx, fobj in enumerate(fin_raw):
        if not isinstance(fobj, Mapping):
            raise InputContractError(f"finality_assertions[{idx}] must be an object")
        if "scope" in fobj and fobj["scope"] != "finality":
            raise InputContractError(
                f"finality_assertions[{idx}].scope must be 'finality', got {fobj['scope']!r}"
            )
        fin_assertions.append(
            CoverageAssertion(
                through_tick=require_int(fobj.get("through_tick"), f"finality_assertions[{idx}].through_tick"),
                observed_tick=require_int(fobj.get("observed_tick"), f"finality_assertions[{idx}].observed_tick"),
                complete=require_bool(fobj.get("complete"), f"finality_assertions[{idx}].complete"),
                source=require_non_empty_str(
                    fobj.get("source", "external_finality_declaration"), f"finality_assertions[{idx}].source"
                ),
                assertion_id=fobj.get("assertion_id"),
                scope="finality",
            )
        )

    snaps_raw = raw.get("snapshots", [])
    if not isinstance(snaps_raw, list):
        raise InputContractError("snapshots must be a list")
    snapshots: List[SnapshotReading] = []
    for idx, sobj in enumerate(snaps_raw):
        if not isinstance(sobj, Mapping):
            raise InputContractError(f"snapshots[{idx}] must be an object")
        snapshots.append(
            SnapshotReading(
                at_tick=require_int(sobj.get("at_tick"), f"snapshots[{idx}].at_tick"),
                observed_tick=require_int(sobj.get("observed_tick"), f"snapshots[{idx}].observed_tick"),
                balance=sobj.get("balance"),
                transfer_capacity=sobj.get("transfer_capacity"),
                source=require_non_empty_str(sobj.get("source", "independent_snapshot"), f"snapshots[{idx}].source"),
            )
        )

    bundle = EvidenceBundle(
        events=tuple(events),
        coverage=tuple(cov_assertions),
        snapshots=tuple(snapshots),
        finality_assertions=tuple(fin_assertions),
        source_label=path.name,
        source_type="external_json_input",
        finality_policy=finality_policy,
    )
    return position, bundle, raw


def build_case_bundle_from_csv(
    case_id: str,
    events: Sequence[EventRecord],
    cov_row: Mapping[str, str],
    *,
    initial_balance: int = INITIAL_BALANCE_DEFAULT,
    tick_c: int = TICK_C_DEFAULT,
    tick_v: int = TICK_V_DEFAULT,
    tick_w: int = TICK_W_DEFAULT,
    include_simulated_snapshot_v: bool = True,
    source_label: str = "synthetic_csv",
) -> Tuple[PositionSpec, EvidenceBundle, Dict[str, Any]]:
    """Adapt one CSV case into (PositionSpec, EvidenceBundle, oracle_dict).

    Oracle snapshots are computed separately and exposed ONLY as a SnapshotReading
    at at_tick=tick_v (never revealing true_C or post-V state).
    """
    oracle = derive_oracle_and_snapshots(
        events,
        initial_balance=initial_balance,
        tick_c=tick_c,
        tick_v=tick_v,
    )
    snapshots: Tuple[SnapshotReading, ...] = ()
    if include_simulated_snapshot_v:
        snapshots = (
            SnapshotReading(
                at_tick=tick_v,
                observed_tick=tick_v,
                balance=int(oracle["balance_at_V"]),
                transfer_capacity=int(oracle["current_capacity_at_V"]),
                source="simulated_read_only_snapshot_at_V",
            ),
        )
    cov_assertions = (
        CoverageAssertion(
            through_tick=tick_c,
            observed_tick=tick_v,
            complete=(cov_row["complete_through_C_at_V"] == "yes"),
            source="coverage_declaration_at_V",
        ),
        CoverageAssertion(
            through_tick=tick_c,
            observed_tick=tick_w,
            complete=(cov_row["complete_through_C_at_W"] == "yes"),
            source="coverage_declaration_at_W",
        ),
    )
    position = PositionSpec(
        position_id=f"POS-{case_id}",
        asset_id="SYNTH-NSCA-01",
        custody_ref=f"LOC-W_{case_id}",
        wallet_address=f"W_{case_id}",
        network="synthetic-evm",
        timezone="UTC (abstract tick)",
        initial_balance=initial_balance,
    )
    bundle = EvidenceBundle(
        events=tuple(events),
        coverage=cov_assertions,
        snapshots=snapshots,
        source_label=f"{source_label}#{case_id}",
        source_type="synthetic_replay_audit",
    )
    return position, bundle, oracle


def evaluate_csv_dataset(
    events_path: Path,
    coverage_path: Path,
    *,
    initial_balance: int = INITIAL_BALANCE_DEFAULT,
    tick_c: int = TICK_C_DEFAULT,
    tick_v: int = TICK_V_DEFAULT,
    tick_w: int = TICK_W_DEFAULT,
    ordering_mode: str = "legacy_event_id",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Evaluate a CSV dataset using unified reconstruct_position for V and W, separate from oracle."""
    from .reconstruct import reconstruct_position

    coverage = load_coverage_csv(coverage_path)
    grouped = load_events_csv(events_path, coverage)

    rows: List[Dict[str, Any]] = []
    audit: Dict[str, Any] = {
        "constants": {
            "initial_balance": initial_balance,
            "tick_C": tick_c,
            "tick_V": tick_v,
            "tick_W": tick_w,
        },
        "ordering_mode": ordering_mode,
        "cases": {},
    }

    for cid in sorted(coverage):
        cov_row = coverage[cid]
        evs = grouped[cid]
        position, bundle, oracle = build_case_bundle_from_csv(
            cid,
            evs,
            cov_row,
            initial_balance=initial_balance,
            tick_c=tick_c,
            tick_v=tick_v,
            tick_w=tick_w,
            source_label=events_path.name,
        )

        # Inference methods receive strictly restricted inputs
        bal_only_v = method_a_balance_only(int(oracle["balance_at_V"]))
        curr_cap_v = method_b_current_capacity(int(oracle["current_capacity_at_V"]))

        res_v = reconstruct_position(position, tick_c, tick_v, bundle, ordering_mode=ordering_mode)
        res_w = reconstruct_position(position, tick_c, tick_w, bundle, ordering_mode=ordering_mode)

        rep_v: Any = "UNKNOWN" if res_v.closing_transfer_capacity is None else res_v.closing_transfer_capacity
        rep_w: Any = "UNKNOWN" if res_w.closing_transfer_capacity is None else res_w.closing_transfer_capacity

        ids_v = {e["event_id"] for e in res_v.included_events}
        ids_w = [e["event_id"] for e in res_w.included_events]
        new_pre_close_ids = [eid for eid in ids_w if eid not in ids_v]
        cov_completed = cov_row["complete_through_C_at_V"] == "no" and cov_row["complete_through_C_at_W"] == "yes"
        amended = rep_v != rep_w
        if cov_completed and new_pre_close_ids:
            reason = "coverage_completed_and_late_pre_close_event_observed"
        elif cov_completed:
            reason = "coverage_completed_no_new_pre_close_events"
        elif new_pre_close_ids:
            reason = "late_pre_close_event_observed"
        else:
            reason = "none"

        rows.append(
            {
                "case_id": cid,
                "complete_through_C_at_V": cov_row["complete_through_C_at_V"],
                "complete_through_C_at_W": cov_row["complete_through_C_at_W"],
                "true_C": oracle["true_C"],
                "true_V": oracle["true_V"],
                "balance_only_V": bal_only_v,
                "current_capacity_V": curr_cap_v,
                "replay_C_at_V": rep_v,
                "replay_C_at_W": rep_w,
            }
        )

        # Keep V report strictly separate from oracle and W data!
        audit["cases"][cid] = {
            "position": {
                "position_id": position.position_id,
                "asset_id": position.asset_id,
                "custody_ref": position.custody_ref,
                "wallet_address": position.wallet_address,
                "network": position.network,
                "timezone": position.timezone,
                "initial_balance": position.initial_balance,
            },
            "coverage": dict(cov_row),
            "same_tick_ties": list(res_w.same_tick_ties),
            "method_A_balance_only_V": bal_only_v,
            "method_B_current_capacity_V": curr_cap_v,
            "report_at_V": res_v.to_json_dict(),
            "report_at_W": res_w.to_json_dict(),
            "method_C_replay": {
                "replay_C_at_V": rep_v,
                "replay_C_at_W": rep_w,
                "pre_close_event_ids_at_V": [e["event_id"] for e in res_v.included_events],
                "pre_close_event_ids_at_W": ids_w,
                "newly_observed_pre_close_event_ids_at_W": new_pre_close_ids,
                "post_close_event_ids_excluded_from_C_at_W": [e["event_id"] for e in res_w.excluded_events],
                "amended_at_W": amended,
                "amendment_reason": reason,
            },
            # Oracle stored strictly in isolated post-hoc block (never read by records.py!)
            "oracle": {
                "true_C": oracle["true_C"],
                "true_V": oracle["true_V"],
                "restricted_C": oracle["restricted_C"],
                "restricted_V": oracle["restricted_V"],
            },
        }

    return rows, audit


def load_named_case(case_id: str) -> Tuple[PositionSpec, EvidenceBundle, int]:
    """Load a built-in benchmark or extension case by case_id (using bundled resources only)."""
    res_root = get_resource_root()
    fixtures = res_root / "fixtures"

    # 1. Core 9 histories
    core_cov = load_coverage_csv(fixtures / "core" / "coverage.csv")
    if case_id in core_cov:
        core_evs = load_events_csv(fixtures / "core" / "events.csv", core_cov)
        pos, bundle, _oracle = build_case_bundle_from_csv(
            case_id, core_evs[case_id], core_cov[case_id], source_label="core/events.csv"
        )
        return pos, bundle, TICK_C_DEFAULT

    # 2. Control CTRL-00
    ctrl_cov = load_coverage_csv(fixtures / "control" / "control_coverage.csv")
    if case_id in ctrl_cov:
        ctrl_evs = load_events_csv(fixtures / "control" / "control_events.csv", ctrl_cov)
        pos, bundle, _oracle = build_case_bundle_from_csv(
            case_id, ctrl_evs[case_id], ctrl_cov[case_id], source_label="control/control_events.csv"
        )
        return pos, bundle, TICK_C_DEFAULT

    # 3. Extra CHECK-PRE / CHECK-POST
    extra_cov = load_coverage_csv(fixtures / "extra" / "coverage.csv")
    if case_id in extra_cov:
        extra_evs = load_events_csv(fixtures / "extra" / "events.csv", extra_cov)
        pos, bundle, _oracle = build_case_bundle_from_csv(
            case_id, extra_evs[case_id], extra_cov[case_id], source_label="extra/events.csv"
        )
        return pos, bundle, TICK_C_DEFAULT

    # 4. Omnibus extensions (SEC-07A/B)
    omni_data = load_strict_json_file(fixtures / "extensions" / "ext_omnibus_inputs.json")
    for item in omni_data.get("cases", []):
        if item["case_id"] == case_id:
            r = item["restriction"]
            attr_res = r.get("attributed_customer_resolved")
            attr_init = r.get("attributed_customer_initial")
            ev = EventRecord(
                event_id=1,
                restriction_id=r.get("restriction_id", "R1"),
                event_type=r["type"],
                effective_tick=r["effective_tick"],
                observed_tick=r["observed_tick"],
                amount=r.get("amount"),
                source="synthetic_omnibus_event",
                attributed_customer=attr_init or attr_res,
                attribution_observed_tick=r["observed_tick"] if attr_init else r.get("attribution_observed_tick"),
            )
            pos = PositionSpec(
                position_id=f"POS-{case_id}-{item['wallet_address']}",
                asset_id=item["asset_identifier"],
                custody_ref=f"OMNIBUS-{item['wallet_address']}",
                wallet_address=item["wallet_address"],
                network=item["network"],
                timezone=item["timezone"],
                initial_balance=item["wallet_balance"],
                customer_balances=item["customer_balances"],
            )
            bundle = EvidenceBundle(
                events=(ev,),
                coverage=(
                    CoverageAssertion(item["close_tick"], item["verify_tick"], True, "legacy_omnibus_fixture_assumption"),
                    CoverageAssertion(item["close_tick"], item["amend_tick"], True, "legacy_omnibus_fixture_assumption"),
                ),
                source_label=f"ext_omnibus#{case_id}",
                source_type="synthetic_omnibus_model",
            )
            return pos, bundle, int(item["close_tick"])

    # 5. Finality extensions (SEC-08A/B)
    fin_data = load_strict_json_file(fixtures / "extensions" / "ext_finality_inputs.json")
    for item in fin_data.get("cases", []):
        if item["case_id"] == case_id:
            ev_obj = item["event"]
            ev = EventRecord(
                event_id=1,
                restriction_id=ev_obj["restriction_id"],
                event_type=ev_obj["event_type"],
                effective_tick=ev_obj["effective_tick"],
                observed_tick=ev_obj["observed_tick"],
                amount=None,
                source="synthetic_finality_log",
                finality_outcome=ev_obj["outcome"],
                finalized_tick=ev_obj.get("finalized_tick"),
                reorg_reverted_tick=ev_obj.get("reorg_reverted_tick"),
                finality_at_close=ev_obj.get("finality_at_C"),
                requires_explicit_finality_time=True,
            )
            pos = PositionSpec(
                position_id=f"POS-{case_id}",
                asset_id=item["asset_identifier"],
                custody_ref=f"LOC-{item['wallet_address']}",
                wallet_address=item["wallet_address"],
                network=item["network"],
                timezone=item["timezone"],
                initial_balance=item["initial_balance"],
            )
            bundle = EvidenceBundle(
                events=(ev,),
                coverage=(
                    CoverageAssertion(item["close_tick"], item["verify_tick"], True, "synthetic_finality_history_coverage"),
                    CoverageAssertion(item["close_tick"], item["amend_tick"], True, "synthetic_finality_history_coverage"),
                ),
                finality_assertions=(
                    CoverageAssertion(
                        item["close_tick"],
                        item["verify_tick"],
                        item["finalized_through_C_at_V"] == "yes",
                        "synthetic_finality_assertion",
                        scope="finality",
                    ),
                    CoverageAssertion(
                        item["close_tick"],
                        item["amend_tick"],
                        item["finalized_through_C_at_W"] == "yes",
                        "synthetic_finality_assertion",
                        scope="finality",
                    ),
                ),
                source_label=f"ext_finality#{case_id}",
                source_type="synthetic_finality_model",
                finality_policy="require_assertion",
            )
            return pos, bundle, int(item["close_tick"])

    raise InputContractError(f"Unknown built-in case_id: {case_id!r}")
