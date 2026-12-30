#!/usr/bin/env python3
"""Independent differential Python <-> EVM parity bridge (pure Python stdlib).

Validates:
1. Forge JSON reports (exact expected suite counts, zero failures, zero skips).
2. Exhaustively measured EVM capacities (probesAtC == 100, probesAtV == 100) for
   SEC-01A, SEC-01B, SEC-02, SEC-03, SEC-04, SEC-05, SEC-06A, SEC-06B, and CTRL-00
   (checking P1 & P2 agree identically on CTRL-00).
3. Verbatim native log verification using pure-Python Ethereum Keccak-256 (0x01 pad):
   - P1 SEC-01A: verifies ComplianceAction hash chain AND ABI paramsHash preimages
     against separate off-chain mapping annotations, then replays via reconstruct_position.
   - P2 SEC-05: verifies FreezeStatusChanged, FastFreeze, and TempFreezeExpired native logs
     plus explicit test-layer eligibility annotation, then replays via reconstruct_position.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

THIS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = THIS_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from transfer_restriction_reconstruction import (  # noqa: E402
    CoverageAssertion,
    EvidenceBundle,
    EventRecord,
    PositionSpec,
    loads_strict_json,
    reconstruct_position,
)

# ---------------------------------------------------------------------------
# Pure-Python Ethereum Keccak-256 (padding 0x01, NOT NIST SHA3-256 0x06!)
# ---------------------------------------------------------------------------
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]
_ROT = [
    [0, 36, 3, 41, 18],
    [1, 44, 10, 45, 2],
    [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56],
    [27, 20, 39, 8, 14],
]
_M64 = (1 << 64) - 1


def _rotl64(x: int, n: int) -> int:
    return ((x << n) | (x >> (64 - n))) & _M64


def _keccak_f1600(state: List[int]) -> None:
    for rc in _RC:
        # theta
        c = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl64(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] ^= d[x]
        # rho & pi
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                nx = y
                ny = (2 * x + 3 * y) % 5
                b[nx + 5 * ny] = _rotl64(state[x + 5 * y], _ROT[x][y])
        # chi
        for y in range(5):
            row = [b[x + 5 * y] for x in range(5)]
            for x in range(5):
                state[x + 5 * y] = row[x] ^ ((~row[(x + 1) % 5] & _M64) & row[(x + 2) % 5])
        # iota
        state[0] ^= rc


def keccak256(data: bytes) -> bytes:
    """Compute Ethereum Keccak-256 (rate=136 bytes, domain pad=0x01)."""
    rate = 136
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != 0:
        padded.append(0x00)
    padded[-1] |= 0x80

    state = [0] * 25
    for off in range(0, len(padded), rate):
        block = padded[off : off + rate]
        for i in range(rate // 8):
            lane = int.from_bytes(block[8 * i : 8 * i + 8], "little")
            state[i] ^= lane
        _keccak_f1600(state)

    out = bytearray()
    for i in range(4):
        out.extend(state[i].to_bytes(8, "little"))
    return bytes(out)


def _abi_uint(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _abi_addr(addr_hex: str) -> bytes:
    raw = bytes.fromhex(addr_hex.lower().removeprefix("0x"))
    if len(raw) != 20:
        raise ValueError(f"Invalid Ethereum address: {addr_hex!r}")
    return b"\x00" * 12 + raw


def _abi_bytes32(hex_str: str) -> bytes:
    raw = bytes.fromhex(hex_str.lower().removeprefix("0x"))
    if len(raw) != 32:
        raise ValueError(f"Invalid bytes32: {hex_str!r}")
    return raw


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

MEASURED_RE = re.compile(
    r'SecMeasuredCapacity\(caseId:\s*"([^"]+)",\s*balanceAtC:\s*(\d+),\s*capAtC:\s*(\d+),'
    r'\s*balanceAtV:\s*(\d+),\s*capAtV:\s*(\d+),\s*probesAtC:\s*(\d+),\s*probesAtV:\s*(\d+)\)'
)
P1_NATIVE_RE = re.compile(
    r'SecNativeComplianceLog\(caseId:\s*"([^"]+)",\s*seq:\s*(\d+),\s*action:\s*(\d+),'
    r'\s*paramsHash:\s*(0x[0-9a-fA-F]{64}),\s*evidenceHash:\s*(0x[0-9a-fA-F]{64}),\s*newHead:\s*(0x[0-9a-fA-F]{64})\)'
)
_ADDR = r"(?:[A-Za-z0-9_]+:\s*\[)?(0x[0-9a-fA-F]{40})\]?"
P1_ANNOT_RE = re.compile(
    r'SecOffchainMappingAnnotation\(caseId:\s*"([^"]+)",\s*seq:\s*(\d+),\s*eventId:\s*(\d+),'
    r'\s*effectiveTick:\s*(-?\d+),\s*observedTick:\s*(-?\d+),\s*eventType:\s*"([^"]+)",'
    r'\s*restrictionId:\s*"([^"]+)",\s*account:\s*' + _ADDR + r',\s*level:\s*(\d+),\s*amount:\s*(\d+)\)'
)
P2_NATIVE_FREEZE_RE = re.compile(
    r'SecNativeFreezeLog\(caseId:\s*"([^"]+)",\s*target:\s*' + _ADDR + r','
    r'\s*controller:\s*' + _ADDR + r',\s*fromStatus:\s*(\d+),\s*toStatus:\s*(\d+)\)'
)
P2_NATIVE_FAST_RE = re.compile(
    r'SecNativeFastFreezeLog\(caseId:\s*"([^"]+)",\s*target:\s*' + _ADDR + r','
    r'\s*reviewDeadline:\s*(\d+),\s*blockNumber:\s*(\d+)\)'
)
P2_NATIVE_EXP_RE = re.compile(
    r'SecNativeExpiredLog\(caseId:\s*"([^"]+)",\s*target:\s*' + _ADDR + r',\s*blockNumber:\s*(\d+)\)'
)
P2_ELIG_ANNOT_RE = re.compile(
    r'SecTestEligibilityAnnotation\(caseId:\s*"([^"]+)",\s*eventId:\s*(\d+),'
    r'\s*effectiveTick:\s*(-?\d+),\s*observedTick:\s*(-?\d+),\s*observedBlock:\s*(\d+),'
    r'\s*reviewDeadline:\s*(\d+),\s*restrictionId:\s*"([^"]+)"\)'
)

EXPECTED_P1_TESTS = {
    "test_CTRL00_UnrestrictedBaseline()",
    "test_EXT_ComplianceActionHashChainAndLogReplay()",
    "test_EXT_HeterogeneousLayers_SanctionsAndCaseFrozen()",
    "test_EXT_RecipientRestrictionBlocksOutbound()",
    "test_EXT_TransferFromParityAndBlockedSpender()",
    "test_FailClosedContractInvariants()",
    "test_SEC01A_and_SEC01B_IdenticalV_DivergentC()",
    "test_SEC02_OverlapHoldAndWalletBlock_NoDoubleCount()",
    "test_SEC03_LiftOneRestrictionLeavesSecondActive()",
    "test_SEC04_HoldWithoutCustomerActivity()",
    "test_SEC06A_and_SEC06B_PreVsPostCloseOnChainState()",
}
EXPECTED_P2_TESTS = {
    "test_CTRL00_UnrestrictedBaseline()",
    "test_EXT_ConfirmFreezeEscalationPreventsExpiry()",
    "test_EXT_FreezeStatusChangedLogReplay()",
    "test_EXT_RollbackFreezeAfterCloseWithCooldown()",
    "test_SEC05_EligibleBeforeClose_ExecutedAfterClose()",
}

EXPECTED_PARITY_CASES = (
    "SEC-01A", "SEC-01B", "SEC-02", "SEC-03", "SEC-04",
    "SEC-05", "SEC-06A", "SEC-06B", "CTRL-00",
)

ACTION_HOLD = 2
ACTION_RESTRICT = 9
ACTION_LIFT = 10


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _load_csv_by_case(path: Path) -> Dict[str, Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    indexed = {r["case_id"]: r for r in rows}
    if len(indexed) != len(rows):
        raise RuntimeError(f"Duplicate case_id in {path}")
    return indexed


def _check_forge_json(path: Path, expected_tests: set[str], label: str) -> Dict[str, Any]:
    data = loads_strict_json(path.read_text(encoding="utf-8"), context=path.name)
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"{label}: empty or invalid Forge JSON report at {path}")
    passed = failed = skipped = 0
    found_tests: set[str] = set()
    for _suite_key, suite_val in data.items():
        results = suite_val.get("test_results", {})
        for tname, tinfo in results.items():
            found_tests.add(tname)
            st = tinfo.get("status")
            if st == "Success":
                passed += 1
            elif st == "Skipped":
                skipped += 1
            else:
                failed += 1
    if failed != 0 or skipped != 0 or found_tests != expected_tests:
        raise RuntimeError(
            f"{label}: Forge JSON mismatch passed={passed}, failed={failed}, skipped={skipped}, "
            f"missing={sorted(expected_tests - found_tests)}, extra={sorted(found_tests - expected_tests)}"
        )
    return {"passed": passed, "failed": failed, "skipped": skipped, "tests": sorted(found_tests)}


def verify_parity_from_logs(
    *,
    p1_json_path: Path,
    p2_json_path: Path,
    p1_log_text: str,
    p2_log_text: str,
    actual_csv: Path,
    control_csv: Path,
    expected_probes: int = 100,
) -> Dict[str, Any]:
    """Verify full EVM <-> Python parity and native log replay from explicit paths/text."""
    p1_json = _check_forge_json(p1_json_path, EXPECTED_P1_TESTS, "P1 SEC")
    p2_json = _check_forge_json(p2_json_path, EXPECTED_P2_TESTS, "P2 SEC")

    p1_log = _strip_ansi(p1_log_text)
    p2_log = _strip_ansi(p2_log_text)

    py_rows = _load_csv_by_case(actual_csv)
    py_rows.update(_load_csv_by_case(control_csv))

    evm_measured: Dict[str, Dict[str, Any]] = {}
    for src_label, log_text in (("P1_v2.0.0", p1_log), ("P2_v1.0", p2_log)):
        seen_in_src: set[str] = set()
        for m in MEASURED_RE.finditer(log_text):
            cid = m.group(1)
            bal_c, cap_c, bal_v, cap_v, p_c, p_v = (int(m.group(i)) for i in range(2, 8))
            if cid in seen_in_src:
                raise RuntimeError(f"Duplicate SecMeasuredCapacity emission for {cid} in {src_label}")
            seen_in_src.add(cid)
            if p_c != expected_probes or p_v != expected_probes:
                raise RuntimeError(
                    f"{src_label} {cid}: expected {expected_probes} exhaustive probes at C and V, got ({p_c}, {p_v})"
                )
            if cid in evm_measured:
                prev = evm_measured[cid]
                if (prev["balance_C"], prev["cap_C"], prev["balance_V"], prev["cap_V"]) != (bal_c, cap_c, bal_v, cap_v):
                    raise RuntimeError(f"Cross-repository disagreement for {cid}: P1 vs P2 differ")
                prev["sources"].append(src_label)
            else:
                evm_measured[cid] = {
                    "case_id": cid,
                    "sources": [src_label],
                    "balance_C": bal_c,
                    "cap_C": cap_c,
                    "balance_V": bal_v,
                    "cap_V": cap_v,
                    "probes_C": p_c,
                    "probes_V": p_v,
                }

    comparisons: List[Dict[str, Any]] = []
    parity_ok = True
    for cid in EXPECTED_PARITY_CASES:
        if cid not in evm_measured:
            raise RuntimeError(f"Missing SecMeasuredCapacity emission for {cid}")
        if cid not in py_rows:
            raise RuntimeError(f"Missing Python row for {cid}")
        ev = evm_measured[cid]
        py = py_rows[cid]
        match = (
            ev["balance_C"] == int(py["balance_only_V"])
            and ev["balance_V"] == int(py["balance_only_V"])
            and ev["cap_C"] == int(py["true_C"])
            and ev["cap_V"] == int(py["true_V"])
            and ev["cap_V"] == int(py["current_capacity_V"])
        )
        if not match:
            parity_ok = False
        comparisons.append(
            {
                "case_id": cid,
                "sources": ev["sources"],
                "evm_balance_C": ev["balance_C"],
                "evm_cap_C": ev["cap_C"],
                "evm_balance_V": ev["balance_V"],
                "evm_cap_V": ev["cap_V"],
                "probes_C": ev["probes_C"],
                "probes_V": ev["probes_V"],
                "py_balance_V": int(py["balance_only_V"]),
                "py_true_C": int(py["true_C"]),
                "py_true_V": int(py["true_V"]),
                "match": match,
            }
        )

    extra_cases = sorted(set(evm_measured) - set(EXPECTED_PARITY_CASES))
    if extra_cases:
        raise RuntimeError(f"Unexpected extra SecMeasuredCapacity cases: {extra_cases}")

    # 1. Verify P1 SEC-01A native ComplianceAction logs + hash chain + paramsHash preimage
    p1_native = []
    for m in P1_NATIVE_RE.finditer(p1_log):
        p1_native.append(
            {
                "case_id": m.group(1),
                "seq": int(m.group(2)),
                "action": int(m.group(3)),
                "paramsHash": m.group(4).lower(),
                "evidenceHash": m.group(5).lower(),
                "newHead": m.group(6).lower(),
            }
        )
    p1_annot = []
    for m in P1_ANNOT_RE.finditer(p1_log):
        p1_annot.append(
            {
                "case_id": m.group(1),
                "seq": int(m.group(2)),
                "event_id": int(m.group(3)),
                "effective_tick": int(m.group(4)),
                "observed_tick": int(m.group(5)),
                "event_type": m.group(6),
                "restriction_id": m.group(7),
                "account": m.group(8).lower(),
                "level": int(m.group(9)),
                "amount": int(m.group(10)),
            }
        )
    if len(p1_native) != 3 or len(p1_annot) != 3:
        raise RuntimeError(
            f"Expected 3 native P1 logs and 3 annotations, got native={len(p1_native)}, annot={len(p1_annot)}"
        )
    annot_by_seq = {a["seq"]: a for a in p1_annot}
    if len(annot_by_seq) != 3:
        raise RuntimeError("Duplicate seq in P1 annotations")

    prev_head = b"\x00" * 32
    p1_events: List[EventRecord] = []
    seen_p1_seqs: set[int] = set()
    for idx, nlog in enumerate(p1_native):
        seq = nlog["seq"]
        if seq in seen_p1_seqs or seq != idx:
            raise RuntimeError(f"P1 native log sequence violation: expected seq={idx}, got {seq}")
        seen_p1_seqs.add(seq)
        if seq not in annot_by_seq:
            raise RuntimeError(f"Missing P1 off-chain annotation for seq={seq}")
        ann = annot_by_seq[seq]
        if nlog["case_id"] != "SEC-01A" or ann["case_id"] != "SEC-01A":
            raise RuntimeError("Unexpected case_id in P1 SEC-01A replay log")

        # Verify hash chain linkage with Ethereum Keccak-256
        recomputed_head = "0x" + keccak256(
            prev_head
            + _abi_uint(seq)
            + _abi_uint(nlog["action"])
            + _abi_bytes32(nlog["paramsHash"])
            + _abi_bytes32(nlog["evidenceHash"])
        ).hex()
        if recomputed_head != nlog["newHead"]:
            raise RuntimeError(
                f"P1 hash-chain mismatch at seq={seq}: recomputed={recomputed_head}, logged={nlog['newHead']}"
            )
        prev_head = _abi_bytes32(nlog["newHead"])

        # Verify action & paramsHash preimage match the separate annotation!
        rid_hash = keccak256(ann["restriction_id"].encode("utf-8"))
        if ann["event_type"] == "hold_on":
            if nlog["action"] != ACTION_HOLD:
                raise RuntimeError(f"P1 action mismatch at seq={seq}: hold_on expects {ACTION_HOLD}, got {nlog['action']}")
            exp_params = "0x" + keccak256(rid_hash + _abi_addr(ann["account"]) + _abi_uint(ann["amount"])).hex()
            amt_opt = ann["amount"]
        elif ann["event_type"] == "block_out":
            if nlog["action"] != ACTION_RESTRICT:
                raise RuntimeError(f"P1 action mismatch at seq={seq}: block_out expects {ACTION_RESTRICT}, got {nlog['action']}")
            exp_params = "0x" + keccak256(rid_hash + _abi_addr(ann["account"]) + _abi_uint(ann["level"])).hex()
            amt_opt = None
        elif ann["event_type"] == "release":
            if nlog["action"] != ACTION_LIFT:
                raise RuntimeError(f"P1 action mismatch at seq={seq}: release expects {ACTION_LIFT}, got {nlog['action']}")
            exp_params = "0x" + keccak256(rid_hash).hex()
            amt_opt = None
        else:
            raise RuntimeError(f"Unsupported event_type in P1 annotation: {ann['event_type']!r}")

        if exp_params != nlog["paramsHash"]:
            raise RuntimeError(
                f"P1 paramsHash mismatch at seq={seq}: computed={exp_params}, logged={nlog['paramsHash']}"
            )

        p1_events.append(
            EventRecord(
                event_id=ann["event_id"],
                restriction_id=ann["restriction_id"],
                event_type=ann["event_type"],
                effective_tick=ann["effective_tick"],
                observed_tick=ann["observed_tick"],
                amount=amt_opt,
                source="evm_p1_compliance_action",
            )
        )

    p1_pos = PositionSpec("POS-SEC-01A", "SYNTH-NSCA-01", "EVM-P1", 100)
    p1_bundle = EvidenceBundle(
        events=tuple(p1_events),
        coverage=(
            CoverageAssertion(0, 100, True, "evm_replay_coverage"),
            CoverageAssertion(0, 150, True, "evm_replay_coverage"),
        ),
    )
    p1_res_v = reconstruct_position(p1_pos, 0, 100, p1_bundle)
    p1_res_w = reconstruct_position(p1_pos, 0, 150, p1_bundle)
    p1_py = py_rows["SEC-01A"]
    p1_replay_ok = (
        p1_res_v.closing_transfer_capacity == int(p1_py["replay_C_at_V"])
        and p1_res_w.closing_transfer_capacity == int(p1_py["replay_C_at_W"])
        and p1_res_v.closing_transfer_capacity == int(p1_py["true_C"])
    )

    # 2. Verify P2 SEC-05 native logs + separate test-layer eligibility annotation
    p2_freeze = [
        {
            "case_id": m.group(1),
            "target": m.group(2).lower(),
            "controller": m.group(3).lower(),
            "from_status": int(m.group(4)),
            "to_status": int(m.group(5)),
        }
        for m in P2_NATIVE_FREEZE_RE.finditer(p2_log)
    ]
    p2_fast = [
        {"case_id": m.group(1), "target": m.group(2).lower(), "deadline": int(m.group(3)), "block": int(m.group(4))}
        for m in P2_NATIVE_FAST_RE.finditer(p2_log)
    ]
    p2_exp = [
        {"case_id": m.group(1), "target": m.group(2).lower(), "block": int(m.group(3))}
        for m in P2_NATIVE_EXP_RE.finditer(p2_log)
    ]
    p2_elig = [
        {
            "case_id": m.group(1),
            "event_id": int(m.group(2)),
            "effective_tick": int(m.group(3)),
            "observed_tick": int(m.group(4)),
            "observed_block": int(m.group(5)),
            "deadline": int(m.group(6)),
            "restriction_id": m.group(7),
        }
        for m in P2_ELIG_ANNOT_RE.finditer(p2_log)
    ]

    if len(p2_freeze) != 2 or len(p2_fast) != 1 or len(p2_exp) != 1 or len(p2_elig) != 1:
        raise RuntimeError(
            f"P2 native/annotation count mismatch: freeze={len(p2_freeze)}, fast={len(p2_fast)}, "
            f"expired={len(p2_exp)}, elig_annot={len(p2_elig)}"
        )
    if (p2_freeze[0]["from_status"], p2_freeze[0]["to_status"]) != (0, 1):
        raise RuntimeError(f"P2 first FreezeStatusChanged invalid: {p2_freeze[0]}")
    if (p2_freeze[1]["from_status"], p2_freeze[1]["to_status"]) != (1, 0):
        raise RuntimeError(f"P2 second FreezeStatusChanged invalid: {p2_freeze[1]}")
    if p2_freeze[0]["target"] != p2_freeze[1]["target"] or p2_fast[0]["target"] != p2_exp[0]["target"]:
        raise RuntimeError("P2 target mismatch across native logs")
    if p2_elig[0]["deadline"] != p2_fast[0]["deadline"]:
        raise RuntimeError("P2 eligibility annotation deadline != FastFreeze native log deadline")
    if not (p2_elig[0]["observed_block"] > p2_fast[0]["deadline"] and p2_elig[0]["observed_block"] < p2_exp[0]["block"]):
        raise RuntimeError("P2 eligibility block not strictly between deadline and expireFreeze block")

    # Map relative to close block 170 (synthetic off-chain mapping explicitly disclosed)
    close_blk = 170
    p2_events = [
        EventRecord(1, "T1", "block_out", p2_fast[0]["block"] - close_blk, p2_fast[0]["block"] - close_blk + 1, source="evm_p2_native_fast_freeze"),
        EventRecord(
            p2_elig[0]["event_id"],
            p2_elig[0]["restriction_id"],
            "eligible",
            p2_elig[0]["effective_tick"],
            p2_elig[0]["observed_tick"],
            source="test_layer_eligibility_annotation",
        ),
        EventRecord(3, "T1", "release", p2_exp[0]["block"] - close_blk, p2_exp[0]["block"] - close_blk + 1, source="evm_p2_native_temp_expired"),
    ]
    p2_pos = PositionSpec("POS-SEC-05", "SYNTH-NSCA-01", "EVM-P2", 100)
    p2_bundle = EvidenceBundle(
        events=tuple(p2_events),
        coverage=(
            CoverageAssertion(0, 100, True, "evm_replay_coverage"),
            CoverageAssertion(0, 150, True, "evm_replay_coverage"),
        ),
    )
    p2_res_v = reconstruct_position(p2_pos, 0, 100, p2_bundle)
    p2_res_w = reconstruct_position(p2_pos, 0, 150, p2_bundle)
    p2_py = py_rows["SEC-05"]
    p2_replay_ok = (
        p2_res_v.closing_transfer_capacity == int(p2_py["replay_C_at_V"])
        and p2_res_w.closing_transfer_capacity == int(p2_py["replay_C_at_W"])
        and p2_res_v.closing_transfer_capacity == int(p2_py["true_C"])
    )

    all_ok = parity_ok and p1_replay_ok and p2_replay_ok
    return {
        "p1_forge_json": p1_json,
        "p2_forge_json": p2_json,
        "parity_cases_checked": len(comparisons),
        "parity_cases_matched": sum(1 for c in comparisons if c["match"]),
        "measurement_method": "exhaustive_snapshot_isolated_transfer_probes_1_to_100",
        "parity_comparisons": comparisons,
        "log_replay_closure": {
            "P1_SEC01A_ComplianceAction": {
                "native_logs_verified": len(p1_native),
                "offchain_annotations_verified": len(p1_annot),
                "keccak256_hash_chain_head_final": p1_native[-1]["newHead"],
                "replayed_C_at_V": p1_res_v.closing_transfer_capacity,
                "replayed_C_at_W": p1_res_w.closing_transfer_capacity,
                "match": p1_replay_ok,
                "provenance_separation": "SecNativeComplianceLog (verbatim) vs SecOffchainMappingAnnotation (synthetic ticks/preimages)",
            },
            "P2_SEC05_FreezeStatusChanged": {
                "native_freeze_logs_verified": len(p2_freeze),
                "native_fast_freeze_logs_verified": len(p2_fast),
                "native_expired_logs_verified": len(p2_exp),
                "test_layer_eligibility_annotations": len(p2_elig),
                "replayed_C_at_V": p2_res_v.closing_transfer_capacity,
                "replayed_C_at_W": p2_res_w.closing_transfer_capacity,
                "match": p2_replay_ok,
                "provenance_separation": "Native FreezeStatusChanged/FastFreeze/TempFreezeExpired vs SecTestEligibilityAnnotation",
            },
        },
        "all_checks_passed": all_ok,
        "python_only_out_of_scope": ["SEC-06C", "off-chain observed_tick", "SEC-07A/B", "SEC-08A/B"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Python <-> EVM measured parity and native log replay.")
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--actual-csv", type=Path, required=True)
    parser.add_argument("--control-csv", type=Path, required=True)
    parser.add_argument("--out-json", type=Path, required=True)
    args = parser.parse_args()

    res_dir = args.results_dir.resolve()
    report = verify_parity_from_logs(
        p1_json_path=res_dir / "p1_sec_crosscheck.json",
        p2_json_path=res_dir / "p2_sec_crosscheck.json",
        p1_log_text=(res_dir / "p1_sec_crosscheck.log").read_text(encoding="utf-8", errors="replace"),
        p2_log_text=(res_dir / "p2_sec_crosscheck.log").read_text(encoding="utf-8", errors="replace"),
        actual_csv=args.actual_csv.resolve(),
        control_csv=args.control_csv.resolve(),
    )
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        f"Parity bridge: {report['parity_cases_matched']}/{report['parity_cases_checked']} measured cases matched | "
        f"log-replay: P1={report['log_replay_closure']['P1_SEC01A_ComplianceAction']['match']}, "
        f"P2={report['log_replay_closure']['P2_SEC05_FreezeStatusChanged']['match']} | "
        f"ALL_OK={report['all_checks_passed']}"
    )
    return 0 if report["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
