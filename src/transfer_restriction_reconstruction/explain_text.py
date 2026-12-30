"""Human-readable English report generator driven strictly by ReconstructionResult."""

from __future__ import annotations

from .types import ReconstructionResult


def format_text_report(result: ReconstructionResult) -> str:
    """Render a concise plain-English explanation strictly from result (zero external lookups)."""
    lines = [
        f"Position Reconstruction Report: {result.position_id}",
        "=" * 60,
        f"Asset / Custody : {result.asset_id} | {result.custody_ref} ({result.wallet_address})",
        f"Network / Clock : {result.network} | {result.timezone}",
        f"Target Close ({result.close_label}): tick {result.close_at}",
        f"Reviewed As Of  : tick {result.reviewed_at}",
        f"Initial Balance : {result.initial_balance}",
        "",
        "Determination",
        "-------------",
        f"Status                    : {result.status}",
        f"Closing Transfer Capacity : {'UNKNOWN' if result.closing_transfer_capacity is None else result.closing_transfer_capacity}",
        f"Current Transfer Capacity : {'null (no independent snapshot at review tick)' if result.current_transfer_capacity is None else result.current_transfer_capacity}",
        f"Coverage Complete at {result.close_label}    : {result.coverage_complete} ({result.coverage_status})",
        f"Ledger Finality Status    : {result.finality_status}",
        f"Confirmed Restricted Qty  : {'UNKNOWN' if result.confirmed_restricted_quantity is None else result.confirmed_restricted_quantity}",
        f"Quantity Under Review     : {result.quantity_under_review}",
        f"Escalation Required       : {result.escalation_required}",
        f"Reason Codes              : {', '.join(result.reason_codes) if result.reason_codes else 'none'}",
    ]
    if result.conflicts:
        conflict_labels = [
            f"{c.get('conflict_type')}({c.get('subject_id') or c.get('scope')})"
            for c in result.conflicts
        ]
        lines.append(f"Active Conflicts          : {', '.join(conflict_labels)}")

    if result.current_snapshot is not None:
        s = result.current_snapshot
        lines.extend(
            [
                "",
                "What Was Directly Observed at Review Tick",
                "-----------------------------------------",
                f"Independent snapshot at tick {s['at_tick']} (observed {s['observed_tick']}): "
                f"balance={s['balance']}, transfer_capacity={s['transfer_capacity']}, source={s['source']}.",
                "A point-in-time snapshot does not establish historical restriction state at close.",
            ]
        )

    lines.extend(["", "Events Included for Close Reconstruction"])
    lines.append("----------------------------------------")
    if result.included_events:
        for ev in result.included_events:
            amt_txt = f", amount={ev['amount']}" if ev.get("amount") is not None else ""
            attr_txt = f", attributed={ev['attributed_customer']}" if ev.get("attributed_customer") else ""
            lines.append(
                f"  - event_id={ev['event_id']} restriction_id={ev['restriction_id']} "
                f"type={ev['event_type']} effective={ev['effective_tick']} observed={ev['observed_tick']}"
                f"{amt_txt}{attr_txt} finality={ev['finality_status']} source={ev['source']}"
            )
    else:
        lines.append("  (none visible and effective at or before close)")

    lines.extend(["", "Events Visible But Excluded From Close"])
    lines.append("--------------------------------------")
    if result.excluded_events:
        for ev in result.excluded_events:
            lines.append(
                f"  - event_id={ev['event_id']} restriction_id={ev['restriction_id']} "
                f"type={ev['event_type']} effective={ev['effective_tick']} observed={ev['observed_tick']} "
                f"reason={ev.get('reason', 'excluded')}"
            )
    else:
        lines.append("  (none)")

    if result.omnibus is not None:
        od = result.omnibus
        lines.extend(
            [
                "",
                "Shared-Wallet (Omnibus) Attribution Layer",
                "-----------------------------------------",
                f"Omnibus Status            : {od.omnibus_status}",
                f"Wallet Balance            : {od.wallet_balance}",
                f"Wallet Capacity at Close  : {'UNKNOWN' if od.wallet_capacity_C is None else od.wallet_capacity_C}",
                f"Wallet Restricted Total   : {'UNKNOWN' if od.wallet_restricted_total is None else od.wallet_restricted_total}",
                f"Unallocated Restricted    : {'UNKNOWN' if od.unallocated_restricted_qty is None else od.unallocated_restricted_qty}",
            ]
        )
        if od.customer_bounds is not None:
            lines.append("Customer Capacity Bounds (NOT additive across upper bounds):")
            for cid, bounds in sorted(od.customer_bounds.items()):
                lines.append(f"  - {cid}: [{bounds[0]}, {bounds[1]}]")

    lines.extend(["", "What Evidence Is Missing / Next Action"])
    lines.append("--------------------------------------")
    if result.evidence_needed:
        for item in result.evidence_needed:
            lines.append(f"  - {item}")
    else:
        lines.append("  None. Visible evidence was sufficient and consistent for this review tick.")

    if result.amendment is not None:
        am = result.amendment
        curr_det_txt = "UNKNOWN" if result.closing_transfer_capacity is None else str(result.closing_transfer_capacity)
        lines.extend(
            [
                "",
                "Amendment / Prior Record Link",
                "-----------------------------",
                f"Prior Record ID       : {am.prior_record_id} (reviewed at tick {am.prior_review_tick})",
                f"Prior Determination   : {am.prior_determination} ({am.prior_status})",
                f"Current Determination : {curr_det_txt} ({result.status})",
                f"Amendment Reason      : {am.amendment_reason}",
                f"Evidence Delta        : {', '.join(am.evidence_delta)}",
                f"Prior Verification    : {am.prior_verification_scope}",
            ]
        )
        if am.evidence_changes:
            lines.append("Evidence Changes      :")
            for ch in am.evidence_changes:
                parts = [str(ch.get("change_type", "CHANGE"))]
                if ch.get("event_id") is not None:
                    parts.append(f"event_id={ch['event_id']}")
                if ch.get("restriction_id") is not None:
                    parts.append(f"restriction_id={ch['restriction_id']}")
                if ch.get("previous_status") is not None or ch.get("current_status") is not None:
                    parts.append(f"{ch.get('previous_status')}->{ch.get('current_status')}")
                if ch.get("previous_value") is not None or ch.get("current_value") is not None:
                    parts.append(f"{ch.get('previous_value')}->{ch.get('current_value')}")
                if ch.get("evidence_observed_tick") is not None:
                    parts.append(f"observed_tick={ch['evidence_observed_tick']}")
                lines.append("  - " + " | ".join(parts))

    lines.extend(
        [
            "",
            "Scope Note",
            "----------",
            "This report describes a synthetic ordinary outbound transfer path only.",
            "It does not establish financial loss, redeemability, legal possession or control, or industry rates.",
        ]
    )
    return "\n".join(lines) + "\n"
