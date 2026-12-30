"""Tests for P1-4 EVM parity bridge: Ethereum Keccak-256 vectors and single-field perturbations."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVM_DIR = ROOT / "evm_crosscheck"
SRC = ROOT / "src"
for p in (str(SRC), str(EVM_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import parity_bridge as pb  # noqa: E402
from transfer_restriction_reconstruction.adapters import evaluate_csv_dataset, get_resource_root  # noqa: E402
from transfer_restriction_reconstruction.compare import write_csv  # noqa: E402
from transfer_restriction_reconstruction.state_machine import OUTPUT_COLUMNS  # noqa: E402

FIXTURES = get_resource_root() / "fixtures"


class TestEVMParityBridge(unittest.TestCase):
    def test_ethereum_keccak256_known_vectors(self) -> None:
        # Ethereum Keccak-256("") == c5d24601... (distinct from NIST SHA3-256 a7ffc6f8...)
        self.assertEqual(
            pb.keccak256(b"").hex(),
            "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470",
        )
        self.assertEqual(
            pb.keccak256(b"abc").hex(),
            "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45",
        )

    def _make_synthetic_valid_artifacts(self, tmp: Path):
        actual_p = tmp / "actual.csv"
        ctrl_p = tmp / "control_actual.csv"
        c_rows, _ = evaluate_csv_dataset(FIXTURES / "core" / "events.csv", FIXTURES / "core" / "coverage.csv")
        k_rows, _ = evaluate_csv_dataset(FIXTURES / "control" / "control_events.csv", FIXTURES / "control" / "control_coverage.csv")
        write_csv(actual_p, c_rows, OUTPUT_COLUMNS)
        write_csv(ctrl_p, k_rows, OUTPUT_COLUMNS)

        p1_j = tmp / "p1.json"
        p2_j = tmp / "p2.json"
        p1_j.write_text(json.dumps({"s": {"test_results": {n: {"status": "Success"} for n in sorted(pb.EXPECTED_P1_TESTS)}}}), encoding="utf-8")
        p2_j.write_text(json.dumps({"s": {"test_results": {n: {"status": "Success"} for n in sorted(pb.EXPECTED_P2_TESTS)}}}), encoding="utf-8")

        ev_hash = "0x" + pb.keccak256(b"SEC-S7-2026-41-SYNTHETIC").hex()
        acct = "0x0000000000000000000000000000000000000b0b"
        steps = [
            (0, 2, 1, -80, -79, "hold_on", "H1", 0, 30, "0x" + pb.keccak256(pb.keccak256(b"H1") + pb._abi_addr(acct) + pb._abi_uint(30)).hex()),
            (1, 9, 2, -10, -9, "block_out", "W1", 1, 0, "0x" + pb.keccak256(pb.keccak256(b"W1") + pb._abi_addr(acct) + pb._abi_uint(1)).hex()),
            (2, 10, 3, 30, 31, "release", "W1", 0, 0, "0x" + pb.keccak256(pb.keccak256(b"W1")).hex()),
        ]
        prev = b"\x00" * 32
        p1_lines = [
            'SecMeasuredCapacity(caseId: "SEC-01A", balanceAtC: 100, capAtC: 0, balanceAtV: 100, capAtV: 70, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-01B", balanceAtC: 100, capAtC: 70, balanceAtV: 100, capAtV: 70, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-02", balanceAtC: 100, capAtC: 0, balanceAtV: 100, capAtV: 0, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-03", balanceAtC: 100, capAtC: 0, balanceAtV: 100, capAtV: 100, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-04", balanceAtC: 100, capAtC: 75, balanceAtV: 100, capAtV: 75, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-06A", balanceAtC: 100, capAtC: 0, balanceAtV: 100, capAtV: 0, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "SEC-06B", balanceAtC: 100, capAtC: 100, balanceAtV: 100, capAtV: 0, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "CTRL-00", balanceAtC: 100, capAtC: 100, balanceAtV: 100, capAtV: 100, probesAtC: 100, probesAtV: 100)',
        ]
        for seq, act, eid, eff, obs, et, rid, lvl, amt, ph in steps:
            head = "0x" + pb.keccak256(prev + pb._abi_uint(seq) + pb._abi_uint(act) + pb._abi_bytes32(ph) + pb._abi_bytes32(ev_hash)).hex()
            prev = pb._abi_bytes32(head)
            p1_lines.append(f'SecNativeComplianceLog(caseId: "SEC-01A", seq: {seq}, action: {act}, paramsHash: {ph}, evidenceHash: {ev_hash}, newHead: {head})')
            p1_lines.append(f'SecOffchainMappingAnnotation(caseId: "SEC-01A", seq: {seq}, eventId: {eid}, effectiveTick: {eff}, observedTick: {obs}, eventType: "{et}", restrictionId: "{rid}", account: {acct}, level: {lvl}, amount: {amt})')

        p2_lines = [
            'SecMeasuredCapacity(caseId: "SEC-05", balanceAtC: 100, capAtC: 0, balanceAtV: 100, capAtV: 100, probesAtC: 100, probesAtV: 100)',
            'SecMeasuredCapacity(caseId: "CTRL-00", balanceAtC: 100, capAtC: 100, balanceAtV: 100, capAtV: 100, probesAtC: 100, probesAtV: 100)',
            'SecNativeFastFreezeLog(caseId: "SEC-05", target: 0x0000000000000000000000000000000000000201, reviewDeadline: 164, blockNumber: 100)',
            'SecNativeFreezeLog(caseId: "SEC-05", target: 0x0000000000000000000000000000000000000201, controller: 0x0000000000000000000000000000000000000999, fromStatus: 0, toStatus: 1)',
            'SecTestEligibilityAnnotation(caseId: "SEC-05", eventId: 2, effectiveTick: -5, observedTick: -5, observedBlock: 165, reviewDeadline: 164, restrictionId: "T1")',
            'SecNativeExpiredLog(caseId: "SEC-05", target: 0x0000000000000000000000000000000000000201, blockNumber: 182)',
            'SecNativeFreezeLog(caseId: "SEC-05", target: 0x0000000000000000000000000000000000000201, controller: 0x0000000000000000000000000000000000000999, fromStatus: 1, toStatus: 0)',
        ]
        return p1_j, p2_j, "\n".join(p1_lines), "\n".join(p2_lines), actual_p, ctrl_p

    def test_single_field_perturbations_all_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1_j, p2_j, p1_log, p2_log, act_p, ctrl_p = self._make_synthetic_valid_artifacts(Path(tmp))
            ok = pb.verify_parity_from_logs(
                p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=p1_log, p2_log_text=p2_log,
                actual_csv=act_p, control_csv=ctrl_p,
            )
            self.assertTrue(ok["all_checks_passed"])

            # 1. capAtC mismatch returns all_checks_passed=False
            bad_cap = p1_log.replace('caseId: "SEC-01A", balanceAtC: 100, capAtC: 0', 'caseId: "SEC-01A", balanceAtC: 100, capAtC: 1')
            r_bad_cap = pb.verify_parity_from_logs(
                p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=bad_cap, p2_log_text=p2_log,
                actual_csv=act_p, control_csv=ctrl_p,
            )
            self.assertFalse(r_bad_cap["all_checks_passed"])

            # 2. Insufficient probe count raises
            bad_probe = p1_log.replace("probesAtC: 100, probesAtV: 100", "probesAtC: 5, probesAtV: 100", 1)
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=bad_probe, p2_log_text=p2_log,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 3. P1 hash chain head tamper raises
            bad_head = p1_log.replace("newHead: 0x", "newHead: 0x00", 1)
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=bad_head, p2_log_text=p2_log,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 4. P1 paramsHash tamper / annotation amount mismatch raises
            bad_amt = p1_log.replace("amount: 30", "amount: 31", 1)
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=bad_amt, p2_log_text=p2_log,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 5. P1 deleted native log raises
            del_log = "\n".join(line for line in p1_log.splitlines() if "seq: 1, action:" not in line)
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=del_log, p2_log_text=p2_log,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 6. P1 duplicated SecMeasuredCapacity raises
            dup_p1 = p1_log + "\n" + p1_log.splitlines()[0]
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=dup_p1, p2_log_text=p2_log,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 7. P2 fromStatus tamper raises
            bad_p2 = p2_log.replace("fromStatus: 0, toStatus: 1", "fromStatus: 2, toStatus: 1")
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=p1_log, p2_log_text=bad_p2,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

            # 8. P1/P2 CTRL-00 disagreement raises
            bad_ctrl = p2_log.replace('caseId: "CTRL-00", balanceAtC: 100, capAtC: 100', 'caseId: "CTRL-00", balanceAtC: 100, capAtC: 99')
            with self.assertRaises(RuntimeError):
                pb.verify_parity_from_logs(
                    p1_json_path=p1_j, p2_json_path=p2_j, p1_log_text=p1_log, p2_log_text=bad_ctrl,
                    actual_csv=act_p, control_csv=ctrl_p,
                )

    def test_same_name_file_conflict_and_failure_exit_leave_upstream_untouched(self) -> None:
        import hashlib, subprocess
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            p1 = t / "p1"
            p2 = t / "p2"
            (p1 / "test").mkdir(parents=True)
            (p2 / "contracts" / "test").mkdir(parents=True)
            sentinel_p1 = p1 / "test" / "SecS7202641EnforcedToken.t.sol"
            sentinel_p2 = p2 / "contracts" / "test" / "SecS7202641FastGuardian.t.sol"
            sentinel_bytes_1 = b"// SENTINEL P1 MUST NEVER BE OVERWRITTEN OR DELETED\n"
            sentinel_bytes_2 = b"// SENTINEL P2 MUST NEVER BE OVERWRITTEN OR DELETED\n"
            sentinel_p1.write_bytes(sentinel_bytes_1)
            sentinel_p2.write_bytes(sentinel_bytes_2)

            # Write valid SNAPSHOT.sha256 for both fake dirs so failure happens cleanly (no forge files)
            # -> runner fails non-zero while operating strictly on disposable temp copies.
            for root_dir, rel_path, content in [
                (p1, "test/SecS7202641EnforcedToken.t.sol", sentinel_bytes_1),
                (p2, "contracts/test/SecS7202641FastGuardian.t.sol", sentinel_bytes_2),
            ]:
                h = hashlib.sha256(content).hexdigest()
                (root_dir / "SNAPSHOT.sha256").write_text(f"{h}  {rel_path}\n", encoding="utf-8")

            act = t / "actual.csv"
            ctrl = t / "control_actual.csv"
            act.write_text("case_id\n", encoding="utf-8")
            ctrl.write_text("case_id\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(EVM_DIR / "run_evm_crosscheck.py"),
                    "--p1-dir", str(p1),
                    "--p2-dir", str(p2),
                    "--actual-csv", str(act),
                    "--control-csv", str(ctrl),
                    "--out-dir", str(t / "out"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(sentinel_p1.read_bytes(), sentinel_bytes_1)
            self.assertEqual(sentinel_p2.read_bytes(), sentinel_bytes_2)


if __name__ == "__main__":
    unittest.main()
