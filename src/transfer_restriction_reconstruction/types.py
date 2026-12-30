"""Core data types, reason codes, and strict input coercion helpers (stdlib only)."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import InputContractError, ValidationError

SCHEMA_VERSION_INPUT = "1.0"
SCHEMA_VERSION_REPORT = "1.0"
SCHEMA_VERSION_RECORD = "2.0"

REASON_MISSING_HISTORY = "MISSING_HISTORY"
REASON_PENDING_FINALITY = "PENDING_FINALITY"
REASON_UNRESOLVED_ALLOCATION = "UNRESOLVED_ALLOCATION"
REASON_CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"
REASON_AMBIGUOUS_EVENT_ORDER = "AMBIGUOUS_EVENT_ORDER"
REASON_MISSING_CONFIRMATION_TIME = "MISSING_CONFIRMATION_TIME"

CONFLICT_HISTORY_COVERAGE = "HISTORY_COVERAGE_CONFLICT"
CONFLICT_FINALITY_COVERAGE = "FINALITY_COVERAGE_CONFLICT"
CONFLICT_EVENT_FINALITY = "EVENT_FINALITY_CONFLICT"
CONFLICT_SNAPSHOT = "SNAPSHOT_CONFLICT"
CONFLICT_ATTRIBUTION = "ATTRIBUTION_CONFLICT"

ALL_CONFLICT_TYPES: Tuple[str, ...] = (
    CONFLICT_HISTORY_COVERAGE,
    CONFLICT_FINALITY_COVERAGE,
    CONFLICT_EVENT_FINALITY,
    CONFLICT_SNAPSHOT,
    CONFLICT_ATTRIBUTION,
)

ALL_REASON_CODES: Tuple[str, ...] = (
    REASON_MISSING_HISTORY,
    REASON_PENDING_FINALITY,
    REASON_UNRESOLVED_ALLOCATION,
    REASON_CONFLICTING_EVIDENCE,
    REASON_AMBIGUOUS_EVENT_ORDER,
    REASON_MISSING_CONFIRMATION_TIME,
)

VALID_EVENT_TYPES = frozenset({"hold_on", "block_out", "release", "eligible"})
VALID_COVERAGE_VALUES = frozenset({"yes", "no"})
VALID_FINALITY_OUTCOMES = frozenset({"pending", "finalized", "reverted"})
VALID_ORDERING_MODES = frozenset({"strict", "legacy_event_id"})
VALID_FINALITY_POLICIES = frozenset({"event_driven", "require_assertion"})

_STRICT_INT_RE = re.compile(r"^-?[0-9]+$")


def require_int(
    value: Any,
    field_name: str,
    *,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    """Require a strict Python int (rejecting bool, float, str, None)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputContractError(
            f"{field_name} must be an integer (not bool/float/str/null), got {type(value).__name__} ({value!r})"
        )
    if minimum is not None and value < minimum:
        raise InputContractError(f"{field_name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise InputContractError(f"{field_name} must be <= {maximum}, got {value}")
    return value


def require_optional_int(
    value: Any,
    field_name: str,
    *,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> Optional[int]:
    """Require either None or a strict Python int."""
    if value is None:
        return None
    return require_int(value, field_name, minimum=minimum, maximum=maximum)


def parse_strict_int_str(
    raw: Any,
    field_name: str,
    *,
    context: str = "",
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    """Parse a base-10 integer string strictly (rejects decimals, signs '+', blanks)."""
    prefix = f"{context}: " if context else ""
    if not isinstance(raw, str):
        raise InputContractError(f"{prefix}expected string integer for {field_name}, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise InputContractError(f"{prefix}missing integer for {field_name}")
    if not _STRICT_INT_RE.match(text):
        raise InputContractError(f"{prefix}invalid integer {raw!r} for {field_name}")
    val = int(text, 10)
    if minimum is not None and val < minimum:
        raise InputContractError(f"{prefix}{field_name} must be >= {minimum}, got {val}")
    if maximum is not None and val > maximum:
        raise InputContractError(f"{prefix}{field_name} must be <= {maximum}, got {val}")
    return val


def require_non_empty_str(value: Any, field_name: str) -> str:
    """Require a non-empty, non-whitespace string."""
    if not isinstance(value, str) or not value.strip():
        raise InputContractError(f"{field_name} must be a non-empty string, got {value!r}")
    return value.strip()


def require_bool(value: Any, field_name: str) -> bool:
    """Require a strict boolean (rejecting 0/1/strings)."""
    if not isinstance(value, bool):
        raise InputContractError(f"{field_name} must be a boolean, got {type(value).__name__} ({value!r})")
    return value


def validate_order_key(
    block_number: Any,
    transaction_index: Any,
    log_index: Any,
    *,
    context: str = "",
) -> Optional[Tuple[int, int, int]]:
    """Validate optional 3-part canonical ordering key (all present or all absent)."""
    prefix = f"{context}: " if context else ""
    parts = (block_number, transaction_index, log_index)
    if all(p is None for p in parts):
        return None
    if any(p is None for p in parts):
        raise InputContractError(
            f"{prefix}incomplete ordering key: block_number, transaction_index, and log_index "
            "must all be provided or all omitted"
        )
    bn = require_int(block_number, f"{prefix}block_number", minimum=0)
    txi = require_int(transaction_index, f"{prefix}transaction_index", minimum=0)
    li = require_int(log_index, f"{prefix}log_index", minimum=0)
    return (bn, txi, li)


@dataclass(frozen=True)
class PositionSpec:
    """Static metadata and starting balance for a synthetic position."""

    position_id: str
    asset_id: str
    custody_ref: str
    initial_balance: int
    network: str = "synthetic-evm"
    timezone: str = "UTC (abstract tick)"
    wallet_address: Optional[str] = None
    customer_balances: Optional[Dict[str, int]] = None
    close_label: str = "C"

    def __post_init__(self) -> None:
        pos_id = require_non_empty_str(self.position_id, "position_id")
        asset_id = require_non_empty_str(self.asset_id, "asset_id")
        custody_ref = require_non_empty_str(self.custody_ref, "custody_ref")
        bal = require_int(self.initial_balance, "initial_balance", minimum=0)
        network = require_non_empty_str(self.network, "network")
        tz = require_non_empty_str(self.timezone, "timezone")
        wallet = require_non_empty_str(self.wallet_address, "wallet_address") if self.wallet_address is not None else custody_ref
        label = require_non_empty_str(self.close_label, "close_label")

        object.__setattr__(self, "position_id", pos_id)
        object.__setattr__(self, "asset_id", asset_id)
        object.__setattr__(self, "custody_ref", custody_ref)
        object.__setattr__(self, "initial_balance", bal)
        object.__setattr__(self, "network", network)
        object.__setattr__(self, "timezone", tz)
        object.__setattr__(self, "wallet_address", wallet)
        object.__setattr__(self, "close_label", label)

        if self.customer_balances is not None:
            if not isinstance(self.customer_balances, Mapping) or not self.customer_balances:
                raise InputContractError("customer_balances must be a non-empty mapping when provided")
            cleaned: Dict[str, int] = {}
            for cid, cbal in self.customer_balances.items():
                cid_clean = require_non_empty_str(cid, "customer_balances key")
                cbal_clean = require_int(cbal, f"customer_balances[{cid_clean!r}]", minimum=0)
                cleaned[cid_clean] = cbal_clean
            if sum(cleaned.values()) != bal:
                raise InputContractError(
                    f"position {pos_id}: sum(customer_balances)={sum(cleaned.values())} != initial_balance={bal}"
                )
            object.__setattr__(self, "customer_balances", dict(sorted(cleaned.items())))


@dataclass(frozen=True)
class RecordScope:
    """Immutable 6-dimensional business scope identifying an amendment-chain sequence (D2)."""

    position_id: str
    asset_identifier: str
    custody_location_ref: str
    wallet_address: str
    network: str
    close_tick: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "position_id": self.position_id,
            "asset_identifier": self.asset_identifier,
            "custody_location_ref": self.custody_location_ref,
            "wallet_address": self.wallet_address,
            "network": self.network,
            "close_tick": self.close_tick,
        }

    def diff_fields(self, other: "RecordScope") -> List[str]:
        diffs: List[str] = []
        for field_name in (
            "position_id",
            "asset_identifier",
            "custody_location_ref",
            "wallet_address",
            "network",
            "close_tick",
        ):
            a = getattr(self, field_name)
            b = getattr(other, field_name)
            if a != b:
                diffs.append(f"{field_name}: {a!r} != {b!r}")
        return diffs


def position_scope_key(position: PositionSpec, close_at: int) -> RecordScope:
    """Build canonical 6-dimensional RecordScope for a PositionSpec and closing tick."""
    return RecordScope(
        position_id=position.position_id,
        asset_identifier=position.asset_id,
        custody_location_ref=position.custody_ref,
        wallet_address=position.wallet_address or position.custody_ref,
        network=position.network,
        close_tick=require_int(close_at, "close_at"),
    )


def record_scope_key(record: Mapping[str, Any]) -> RecordScope:
    """Extract and strictly validate the 6-dimensional RecordScope from a linked exception record."""
    pos = record["position_and_custody_ref"]
    close_ref = record["close_reference"]
    return RecordScope(
        position_id=require_non_empty_str(pos.get("position_id"), "position_and_custody_ref.position_id"),
        asset_identifier=require_non_empty_str(pos.get("asset_identifier"), "position_and_custody_ref.asset_identifier"),
        custody_location_ref=require_non_empty_str(
            pos.get("custody_location_ref"), "position_and_custody_ref.custody_location_ref"
        ),
        wallet_address=require_non_empty_str(pos.get("wallet_address"), "position_and_custody_ref.wallet_address"),
        network=require_non_empty_str(pos.get("network"), "position_and_custody_ref.network"),
        close_tick=require_int(close_ref.get("close_tick"), "close_reference.close_tick"),
    )


def canonical_scope_digest(scope: RecordScope, *, length: int = 12) -> str:
    """Return a deterministic, platform-independent SHA-256 hex prefix for a 6D RecordScope (E6).

    Uses canonical JSON array serialization (no separator ambiguity, no Python hash(), no UUIDs,
    no future evidence, no OS path or wall-clock dependencies).
    """
    payload = json.dumps(
        [
            scope.position_id,
            scope.asset_identifier,
            scope.custody_location_ref,
            scope.wallet_address,
            scope.network,
            scope.close_tick,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:length]


def default_record_id(scope: RecordScope, review_tick: int, label_suffix: Optional[str] = None) -> str:
    """Generate a deterministic, scope-unique default record ID for a (RecordScope, review_tick) pair (E6)."""
    stem = scope.position_id[4:] if scope.position_id.startswith("POS-") else scope.position_id
    safe_stem = re.sub(r"\s+", "_", stem.strip())
    digest = canonical_scope_digest(scope, length=12)
    suffix = label_suffix if label_suffix is not None else f"R{require_int(review_tick, 'review_tick')}"
    return f"EX-{safe_stem}-{digest}-{suffix}"


@dataclass(frozen=True)
class EventRecord:
    """Raw input restriction event with bitemporal timestamps and optional attributes."""

    event_id: int
    restriction_id: str
    event_type: str
    effective_tick: int
    observed_tick: int
    amount: Optional[int] = None
    order_key: Optional[Tuple[int, int, int]] = None
    source: str = "synthetic_event_log"
    position_id: Optional[str] = None
    # Omnibus customer attribution (per-attribute visibility gated by attribution_observed_tick)
    attributed_customer: Optional[str] = None
    attribution_observed_tick: Optional[int] = None
    # Ledger finality lifecycle (per-attribute visibility gated by finalized_tick / reorg_reverted_tick)
    finality_outcome: str = "finalized"
    finalized_tick: Optional[int] = None
    reorg_reverted_tick: Optional[int] = None
    finality_at_close: Optional[str] = None
    # Tracks whether finality_outcome came with an explicit confirmation/reversion timestamp rule
    requires_explicit_finality_time: bool = False
    # Optional explicit advance-notice field (not used as post-effective event)
    notice_tick: Optional[int] = None

    def __post_init__(self) -> None:
        eid = require_int(self.event_id, "event_id")
        rid = require_non_empty_str(self.restriction_id, "restriction_id")
        etype = require_non_empty_str(self.event_type, "event_type")
        if etype not in VALID_EVENT_TYPES:
            raise InputContractError(f"event {eid}: unknown event_type {etype!r}")
        eff = require_int(self.effective_tick, f"event {eid}.effective_tick")
        obs = require_int(self.observed_tick, f"event {eid}.observed_tick")
        if obs < eff:
            raise InputContractError(
                f"event {eid}: observed_tick ({obs}) cannot precede effective_tick ({eff})"
            )
        if etype == "hold_on":
            amt = require_int(self.amount, f"event {eid}.amount", minimum=1)
        else:
            if self.amount is not None:
                raise InputContractError(
                    f"event {eid}: event_type {etype!r} must have null/empty amount, got {self.amount!r}"
                )
            amt = None

        if self.order_key is not None:
            if not isinstance(self.order_key, tuple) or len(self.order_key) != 3:
                raise InputContractError(f"event {eid}: order_key must be a 3-tuple")
            ok = tuple(require_int(x, f"event {eid}.order_key[{i}]", minimum=0) for i, x in enumerate(self.order_key))
            object.__setattr__(self, "order_key", ok)

        src = require_non_empty_str(self.source, f"event {eid}.source")
        outcome = require_non_empty_str(self.finality_outcome, f"event {eid}.finality_outcome")
        if outcome not in VALID_FINALITY_OUTCOMES:
            raise InputContractError(f"event {eid}: invalid finality_outcome {outcome!r}")

        attr = require_non_empty_str(self.attributed_customer, f"event {eid}.attributed_customer") if self.attributed_customer is not None else None
        attr_obs = require_optional_int(self.attribution_observed_tick, f"event {eid}.attribution_observed_tick")
        if attr_obs is not None and attr_obs < eff:
            raise InputContractError(
                f"event {eid}: attribution_observed_tick ({attr_obs}) cannot precede effective_tick ({eff})"
            )

        fin_t = require_optional_int(self.finalized_tick, f"event {eid}.finalized_tick")
        if fin_t is not None and fin_t < eff:
            raise InputContractError(
                f"event {eid}: finalized_tick ({fin_t}) cannot precede effective_tick ({eff})"
            )
        reorg_t = require_optional_int(self.reorg_reverted_tick, f"event {eid}.reorg_reverted_tick")
        if reorg_t is not None and reorg_t < eff:
            raise InputContractError(
                f"event {eid}: reorg_reverted_tick ({reorg_t}) cannot precede effective_tick ({eff})"
            )
        if self.finality_at_close is not None and self.finality_at_close not in VALID_FINALITY_OUTCOMES:
            raise InputContractError(f"event {eid}: invalid finality_at_close {self.finality_at_close!r}")

        notice_t = require_optional_int(self.notice_tick, f"event {eid}.notice_tick")
        require_bool(self.requires_explicit_finality_time, f"event {eid}.requires_explicit_finality_time")

        object.__setattr__(self, "event_id", eid)
        object.__setattr__(self, "restriction_id", rid)
        object.__setattr__(self, "event_type", etype)
        object.__setattr__(self, "effective_tick", eff)
        object.__setattr__(self, "observed_tick", obs)
        object.__setattr__(self, "amount", amt)
        object.__setattr__(self, "source", src)
        object.__setattr__(self, "attributed_customer", attr)
        object.__setattr__(self, "attribution_observed_tick", attr_obs)
        object.__setattr__(self, "finality_outcome", outcome)
        object.__setattr__(self, "finalized_tick", fin_t)
        object.__setattr__(self, "reorg_reverted_tick", reorg_t)
        object.__setattr__(self, "notice_tick", notice_t)


@dataclass(frozen=True)
class CoverageAssertion:
    """Time-stamped independent declaration about history or finality completeness through through_tick."""

    through_tick: int
    observed_tick: int
    complete: bool
    source: str = "coverage_declaration"
    assertion_id: Optional[str] = None
    scope: str = "history"  # "history" or "finality"

    def __post_init__(self) -> None:
        object.__setattr__(self, "through_tick", require_int(self.through_tick, "coverage.through_tick"))
        object.__setattr__(self, "observed_tick", require_int(self.observed_tick, "coverage.observed_tick"))
        object.__setattr__(self, "complete", require_bool(self.complete, "coverage.complete"))
        object.__setattr__(self, "source", require_non_empty_str(self.source, "coverage.source"))
        scope = require_non_empty_str(self.scope, "coverage.scope")
        if scope not in ("history", "finality"):
            raise InputContractError(f"coverage.scope must be 'history' or 'finality', got {scope!r}")
        object.__setattr__(self, "scope", scope)


@dataclass(frozen=True)
class SnapshotReading:
    """Direct point-in-time read-only snapshot at at_tick, observed at observed_tick."""

    at_tick: int
    observed_tick: int
    balance: Optional[int]
    transfer_capacity: Optional[int]
    source: str = "independent_snapshot"

    def __post_init__(self) -> None:
        at_t = require_int(self.at_tick, "snapshot.at_tick")
        obs_t = require_int(self.observed_tick, "snapshot.observed_tick")
        if obs_t < at_t:
            raise InputContractError(
                f"snapshot.observed_tick ({obs_t}) cannot precede snapshot.at_tick ({at_t})"
            )
        bal = require_optional_int(self.balance, "snapshot.balance", minimum=0)
        cap = require_optional_int(self.transfer_capacity, "snapshot.transfer_capacity", minimum=0)
        if bal is not None and cap is not None and cap > bal:
            raise InputContractError(
                f"snapshot.transfer_capacity ({cap}) cannot exceed snapshot.balance ({bal})"
            )
        object.__setattr__(self, "at_tick", at_t)
        object.__setattr__(self, "observed_tick", obs_t)
        object.__setattr__(self, "balance", bal)
        object.__setattr__(self, "transfer_capacity", cap)
        object.__setattr__(self, "source", require_non_empty_str(self.source, "snapshot.source"))


@dataclass(frozen=True)
class EvidenceBundle:
    """Collection of raw evidence supplied to reconstruct_position (before as-of filtering)."""

    events: Tuple[EventRecord, ...] = ()
    coverage: Tuple[CoverageAssertion, ...] = ()
    snapshots: Tuple[SnapshotReading, ...] = ()
    finality_assertions: Tuple[CoverageAssertion, ...] = ()
    source_label: str = "synthetic_evidence"
    source_type: str = "synthetic_event_log"
    # Explicit pre-committed finality policy applicable at review cutoff R.
    # Never inferred from whether future finality assertions exist in the raw bundle!
    finality_policy: str = "event_driven"
    # Deprecated compatibility flag kept only so existing callers do not break; ignored in favor of finality_policy.
    finality_coverage_not_required_when_all_finalized: bool = False

    def __post_init__(self) -> None:
        if self.finality_policy not in VALID_FINALITY_POLICIES:
            raise InputContractError(
                f"Invalid finality_policy {self.finality_policy!r}; expected one of {sorted(VALID_FINALITY_POLICIES)}"
            )


@dataclass(frozen=True)
class VisibleEvent:
    """Strictly scrubbed event view visible at review tick R (contains zero post-R attributes)."""

    event_id: int
    restriction_id: str
    event_type: str
    effective_tick: int
    observed_tick: int
    amount: Optional[int]
    order_key: Optional[Tuple[int, int, int]]
    source: str
    # Visible attribution only if attribution_observed_tick <= R
    attributed_customer: Optional[str]
    attribution_observed_tick: Optional[int]
    # Visible finality state scrubbed strictly to R
    visible_finality_status: str  # finalized | reverted | pending | conflicting | missing_confirmation_time
    finality_timestamp_observed: Optional[int]
    finality_detail: Optional[str]
    # Kept strictly for conversion back to EventRecord when replaying; contains NO future data
    applies_to_close: bool = False
    exclusion_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "event_id": self.event_id,
            "restriction_id": self.restriction_id,
            "event_type": self.event_type,
            "effective_tick": self.effective_tick,
            "observed_tick": self.observed_tick,
            "amount": self.amount,
            "source": self.source,
            "finality_status": self.visible_finality_status,
        }
        if self.order_key is not None:
            d["block_number"] = self.order_key[0]
            d["transaction_index"] = self.order_key[1]
            d["log_index"] = self.order_key[2]
        if self.attributed_customer is not None:
            d["attributed_customer"] = self.attributed_customer
            d["attribution_observed_tick"] = self.attribution_observed_tick
        if self.finality_timestamp_observed is not None:
            d["finality_timestamp_observed"] = self.finality_timestamp_observed
        if self.finality_detail is not None:
            d["finality_detail"] = self.finality_detail
        if self.exclusion_reason is not None:
            d["reason"] = self.exclusion_reason
        else:
            d["reason"] = "effective_at_or_before_close_and_observed_by_review"
        return d


@dataclass(frozen=True)
class ReplayState:
    """Deterministic balance and restriction state after applying ordered events."""

    balance: int
    held_total: int
    active_holds: Dict[str, int]
    active_blocks: List[str]
    eligible_blocks: List[str]
    ordinary_capacity: int
    restricted_amount: int
    applied_event_ids: List[int]


@dataclass(frozen=True)
class VisibleConflict:
    """Typed, source-attributed conflict visible on or before review tick R (E4, D5-A)."""

    conflict_type: str
    scope: str
    subject_id: Optional[str] = None
    event_id: Optional[int] = None
    restriction_id: Optional[str] = None
    observed_tick: Optional[int] = None
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conflict_type": self.conflict_type,
            "scope": self.scope,
            "subject_id": self.subject_id,
            "event_id": self.event_id,
            "restriction_id": self.restriction_id,
            "observed_tick": self.observed_tick,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class VisibleFinalityEvidence:
    """Strictly projected finality evidence for a single event at review tick R (E3, D4).

    Contains ZERO future timestamps or future-existence boolean flags.
    """

    requires_explicit_finality_time: bool
    declared_outcome: str
    finalization_observed_at: Optional[int]
    reversion_observed_at: Optional[int]


@dataclass(frozen=True)
class VisibleEvidenceView:
    """All evidence strictly visible at review tick R for closing tick C."""

    close_at: int
    as_of: int
    visible_events: Tuple[VisibleEvent, ...]
    pre_close_events: Tuple[VisibleEvent, ...]
    post_close_events: Tuple[VisibleEvent, ...]
    coverage_complete: bool
    coverage_status: str  # complete | incomplete | missing | conflicting
    coverage_observed_tick: Optional[int]
    coverage_through_tick: Optional[int]
    finality_coverage_complete: Optional[bool]
    finality_coverage_status: str  # complete | incomplete | missing | conflicting | not_declared
    finality_observed_tick: Optional[int]
    current_snapshot: Optional[SnapshotReading]
    snapshot_conflict: bool
    reason_codes: Tuple[str, ...]
    evidence_needed: Tuple[str, ...]
    conflicts: Tuple[VisibleConflict, ...] = ()
    resolved_snapshot_conflicts: Tuple[Tuple[str, int], ...] = ()


@dataclass(frozen=True)
class OmnibusDetails:
    """Two-layer shared-wallet capacity & customer-attribution bounds."""

    wallet_balance: int
    wallet_capacity_C: Optional[int]
    wallet_restricted_total: Optional[int]
    unallocated_restricted_qty: Optional[int]
    attributed_customers: Dict[str, str]
    customer_bounds: Optional[Dict[str, List[int]]]
    upper_bounds_additive: bool
    omnibus_status: str  # RESOLVED | UNALLOCATED | WALLET_BLOCKED_UNATTRIBUTED | WALLET_BLOCKED_ATTRIBUTED | UNKNOWN
    mapping_escalation_required: bool
    customer_balances: Optional[Dict[str, int]] = None
    customer_bounds_coverage: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "wallet_balance": self.wallet_balance,
            "wallet_capacity_C": self.wallet_capacity_C,
            "wallet_restricted_total": self.wallet_restricted_total,
            "unallocated_restricted_qty": self.unallocated_restricted_qty,
            "attributed_customers": dict(sorted(self.attributed_customers.items())),
            "customer_bounds": {k: list(v) for k, v in sorted(self.customer_bounds.items())}
            if self.customer_bounds is not None
            else None,
            "upper_bounds_additive": self.upper_bounds_additive,
            "omnibus_status": self.omnibus_status,
            "mapping_escalation_required": self.mapping_escalation_required,
        }


@dataclass(frozen=True)
class AmendmentSummary:
    """Explicit comparison against a caller-supplied prior record."""

    prior_record_id: str
    prior_review_tick: int
    prior_determination: Any
    prior_status: str
    amendment_reason: str
    evidence_delta: Tuple[str, ...]
    prior_verification_scope: str = "single_prior_record_only_ancestors_not_verified"
    evidence_changes: Tuple[Dict[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "prior_record_id": self.prior_record_id,
            "prior_review_tick": self.prior_review_tick,
            "prior_determination": self.prior_determination,
            "prior_status": self.prior_status,
            "amendment_reason": self.amendment_reason,
            "evidence_delta": list(self.evidence_delta),
            "prior_verification_scope": self.prior_verification_scope,
        }
        if self.evidence_changes:
            payload["evidence_changes"] = [dict(c) for c in self.evidence_changes]
        return payload


@dataclass(frozen=True)
class ReconstructionResult:
    """Unified output of reconstruct_position (source of truth for JSON, text, and exception records)."""

    position_id: str
    asset_id: str
    custody_ref: str
    wallet_address: str
    network: str
    timezone: str
    close_label: str
    close_at: int
    reviewed_at: int
    initial_balance: int
    status: str  # RESOLVED | UNKNOWN | AMENDED
    closing_transfer_capacity: Optional[int]
    current_transfer_capacity: Optional[int]
    current_snapshot: Optional[Dict[str, Any]]
    confirmed_restricted_quantity: Optional[int]
    quantity_under_review: int
    coverage_complete: bool
    coverage_status: str
    coverage_observed_tick: Optional[int]
    finality_status: str
    finality_coverage_complete: Optional[bool]
    reason_codes: Tuple[str, ...]
    evidence_needed: Tuple[str, ...]
    escalation_required: bool
    included_events: Tuple[Dict[str, Any], ...]
    excluded_events: Tuple[Dict[str, Any], ...]
    same_tick_ties: Tuple[Dict[str, Any], ...]
    scope: str
    source_type: str
    source_label: str
    verification_method: str
    omnibus: Optional[OmnibusDetails] = None
    amendment: Optional[AmendmentSummary] = None
    capacity_bounds: Optional[Tuple[int, int]] = None
    replay_state: Optional[ReplayState] = None
    finality_policy: str = "event_driven"
    conflicts: Tuple[Dict[str, Any], ...] = ()
    finality_coverage_status: str = "not_declared"
    finality_observed_tick: Optional[int] = None
    unresolved_historical_conflicts: Tuple[Dict[str, Any], ...] = ()

    def to_json_dict(self) -> Dict[str, Any]:
        """Return deterministic, JSON-serializable report dictionary (no clock time, no random IDs, no abs paths)."""
        payload: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_REPORT,
            "position_id": self.position_id,
            "asset_id": self.asset_id,
            "custody_ref": self.custody_ref,
            "wallet_address": self.wallet_address,
            "network": self.network,
            "timezone": self.timezone,
            "close_label": self.close_label,
            "close_at": self.close_at,
            "reviewed_at": self.reviewed_at,
            "initial_balance": self.initial_balance,
            "status": self.status,
            "closing_transfer_capacity": self.closing_transfer_capacity,
            "current_transfer_capacity": self.current_transfer_capacity,
            "current_snapshot": self.current_snapshot,
            "confirmed_restricted_quantity": self.confirmed_restricted_quantity,
            "quantity_under_review": self.quantity_under_review,
            "capacity_bounds": list(self.capacity_bounds) if self.capacity_bounds is not None else None,
            "coverage_complete": self.coverage_complete,
            "coverage_status": self.coverage_status,
            "coverage_observed_tick": self.coverage_observed_tick,
            "finality_status": self.finality_status,
            "finality_coverage_complete": self.finality_coverage_complete,
            "finality_coverage_status": self.finality_coverage_status,
            "finality_observed_tick": self.finality_observed_tick,
            "reason_codes": list(self.reason_codes),
            "evidence_needed": list(self.evidence_needed),
            "escalation_required": self.escalation_required,
            "scope": self.scope,
            "included_events": list(self.included_events),
            "excluded_events": list(self.excluded_events),
            "same_tick_ties": list(self.same_tick_ties),
            "omnibus": self.omnibus.to_dict() if self.omnibus is not None else None,
            "amendment": self.amendment.to_dict() if self.amendment is not None else None,
            "conflicts": [dict(c) for c in self.conflicts],
            "provenance": {
                "source_type": self.source_type,
                "source_label": self.source_label,
                "verification_method": self.verification_method,
                "finality_policy": self.finality_policy,
            },
            "scope_disclaimer": (
                "Synthetic ordinary outbound transfer capacity only; does not represent "
                "financial loss, redeemability, legal possession or control, or industry rates."
            ),
        }
        if self.unresolved_historical_conflicts:
            payload["unresolved_historical_conflicts"] = [
                copy.deepcopy(dict(c)) for c in self.unresolved_historical_conflicts
            ]
        return payload


def raise_validation_error(msg: str) -> None:
    raise ValidationError(msg)


def sort_unique_reasons(reasons: Sequence[str]) -> Tuple[str, ...]:
    seen: Dict[str, None] = {}
    order = {code: idx for idx, code in enumerate(ALL_REASON_CODES)}
    for r in reasons:
        if r not in seen:
            seen[r] = None
    return tuple(sorted(seen.keys(), key=lambda c: (order.get(c, 999), c)))
