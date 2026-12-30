// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {TestBase, Vm} from "./TestBase.sol";
import {FreezablePaymentToken} from "../src/FreezablePaymentToken.sol";
import {FastGuardianController} from "../src/FastGuardianController.sol";

/// @dev Local cheatcode extension declared here so frozen upstream TestBase.sol is NEVER modified.
interface IVmSnapshot {
    function snapshotState() external returns (uint256);
    function revertToState(uint256) external returns (bool);
}

/// @title Independent offline EVM cross-check for Paper 2 (v1.0)
/// @notice Exercises unmodified FreezablePaymentToken.sol and FastGuardianController.sol.
///         Exhaustively probes transfer(1..100) on isolated snapshots to measure ordinary
///         outbound transfer capacity without altering TestBase.sol or any src/ contract.
///         Separates verbatim native logs (FreezeStatusChanged, FastFreeze, TempFreezeExpired)
///         from test-layer eligibility annotations.
contract SecS7202641FastGuardianTest is TestBase {
    IVmSnapshot internal constant vmSnap = IVmSnapshot(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address internal constant GUARDIAN = address(0x101);
    address internal constant COMMITTEE = address(0x102);
    address internal constant CUSTOMER = address(0x201);
    address internal constant RECIPIENT = address(0x202);
    address internal constant ANY_CALLER = address(0x303);

    uint256 internal constant INITIAL_BALANCE = 100;
    uint256 internal constant REVIEW_WINDOW = 64; // 100 + 64 = 164 -> eligible at 165 (t = -5 vs C=170)

    bytes32 internal constant FREEZE_STATUS_SIG =
        keccak256("FreezeStatusChanged(address,uint8,uint8,address)");
    bytes32 internal constant FAST_FREEZE_SIG =
        keccak256("FastFreeze(address,uint256)");
    bytes32 internal constant TEMP_EXPIRED_SIG =
        keccak256("TempFreezeExpired(address)");

    /// Measured capacity derived solely from snapshot-isolated transfer probes (1..100).
    event SecMeasuredCapacity(
        string caseId,
        uint256 balanceAtC,
        uint256 capAtC,
        uint256 balanceAtV,
        uint256 capAtV,
        uint256 probesAtC,
        uint256 probesAtV
    );

    /// Verbatim native logs emitted by unmodified Paper 2 contracts.
    event SecNativeFreezeLog(string caseId, address target, address controller, uint8 fromStatus, uint8 toStatus);
    event SecNativeFastFreezeLog(string caseId, address target, uint256 reviewDeadline, uint256 blockNumber);
    event SecNativeExpiredLog(string caseId, address target, uint256 blockNumber);

    /// Explicit test-layer annotation for unexecuted eligibility observation (NOT a native log).
    event SecTestEligibilityAnnotation(
        string caseId,
        uint256 eventId,
        int256 effectiveTick,
        int256 observedTick,
        uint256 observedBlock,
        uint256 reviewDeadline,
        string restrictionId
    );

    function _deploy() internal returns (FreezablePaymentToken token, FastGuardianController controller) {
        token = new FreezablePaymentToken();
        controller = new FastGuardianController(token, GUARDIAN, COMMITTEE, REVIEW_WINDOW, 50, 100);
        token.setController(address(controller), true);
        token.mint(CUSTOMER, INITIAL_BALANCE);
    }

    function _isAllowedTransferRevert(bytes memory reason, address expectedFrom) internal pure returns (bool) {
        if (reason.length < 4) return false;
        bytes4 sel;
        assembly {
            sel := mload(add(reason, 32))
        }
        if (sel == FreezablePaymentToken.InsufficientBalance.selector) {
            return reason.length == 4;
        }
        if (sel == FreezablePaymentToken.Frozen.selector) {
            if (reason.length != 36) return false;
            bytes memory payload = new bytes(32);
            for (uint256 i = 0; i < 32; i++) {
                payload[i] = reason[i + 4];
            }
            address acct = abi.decode(payload, (address));
            return acct == expectedFrom;
        }
        return false;
    }

    function _measureOrdinaryTransferCapacity(
        FreezablePaymentToken token,
        address from,
        address to,
        uint256 maxBalance
    ) internal returns (uint256 measuredCap, uint256 probesRun) {
        uint256 balBefore = token.balanceOf(from);
        uint256 toBefore = token.balanceOf(to);
        bool sawFailure = false;
        measuredCap = 0;
        probesRun = 0;

        for (uint256 amt = 1; amt <= maxBalance; amt++) {
            uint256 snap = vmSnap.snapshotState();
            vm.prank(from);
            try token.transfer(to, amt) returns (bool ok) {
                require(ok, "transfer returned false");
                require(!sawFailure, "non-monotonic transfer outcome");
                require(token.balanceOf(from) == balBefore - amt, "sender balance delta mismatch");
                require(token.balanceOf(to) == toBefore + amt, "recipient balance delta mismatch");
                measuredCap = amt;
            } catch (bytes memory reason) {
                require(
                    _isAllowedTransferRevert(reason, from),
                    "unexpected revert selector or account (refusing to treat as capacity 0)"
                );
                sawFailure = true;
            }
            require(vmSnap.revertToState(snap), "snapshot revert failed");
            probesRun += 1;
        }
    }

    function test_SEC05_EligibleBeforeClose_ExecutedAfterClose() public {
        (FreezablePaymentToken token, FastGuardianController controller) = _deploy();

        vm.roll(100);
        vm.prank(GUARDIAN);
        controller.fastFreeze(CUSTOMER);
        _assertEq(controller.reviewDeadline(CUSTOMER), 164, "deadline should be 164");

        // Boundary check: block 164 still open
        vm.roll(164);
        vm.prank(ANY_CALLER);
        vm.expectRevert(FastGuardianController.ReviewWindowStillOpen.selector);
        controller.expireFreeze(CUSTOMER);

        // Eligible at block 165, still unexecuted
        vm.roll(165);
        _assertTrue(block.number > controller.reviewDeadline(CUSTOMER), "eligible after 164");
        _assertEq(
            uint256(token.freezeStatus(CUSTOMER)),
            uint256(FreezablePaymentToken.Status.TEMP_FROZEN),
            "still TEMP_FROZEN when unexecuted"
        );

        // C = 0 (block 170): measure capacity exhaustively
        vm.roll(170);
        uint256 balC = token.balanceOf(CUSTOMER);
        (uint256 capC, uint256 probesC) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(balC, 100, "balance unchanged at C");
        _assertEq(capC, 0, "measured capacity at C must be 0");

        // t = +12 (block 182): affirmative expireFreeze
        vm.roll(182);
        vm.prank(ANY_CALLER);
        controller.expireFreeze(CUSTOMER);

        // V = 100 (block 270): measure capacity exhaustively
        vm.roll(270);
        uint256 balV = token.balanceOf(CUSTOMER);
        (uint256 capV, uint256 probesV) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(balV, 100, "balance unchanged at V");
        _assertEq(capV, 100, "measured capacity at V must be 100");

        emit SecMeasuredCapacity("SEC-05", balC, capC, balV, capV, probesC, probesV);
    }

    function test_CTRL00_UnrestrictedBaseline() public {
        (FreezablePaymentToken token,) = _deploy();
        uint256 bal = token.balanceOf(CUSTOMER);
        (uint256 cap, uint256 probes) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(bal, 100, "baseline balance 100");
        _assertEq(cap, 100, "baseline measured capacity 100");

        emit SecMeasuredCapacity("CTRL-00", bal, cap, bal, cap, probes, probes);
    }

    function test_EXT_ConfirmFreezeEscalationPreventsExpiry() public {
        (FreezablePaymentToken token, FastGuardianController controller) = _deploy();

        vm.roll(100);
        vm.prank(GUARDIAN);
        controller.fastFreeze(CUSTOMER);

        vm.roll(150);
        vm.prank(COMMITTEE);
        controller.confirmFreeze(CUSTOMER);
        _assertEq(
            uint256(token.freezeStatus(CUSTOMER)),
            uint256(FreezablePaymentToken.Status.CONFIRMED_FROZEN),
            "status CONFIRMED_FROZEN"
        );

        vm.roll(165);
        vm.prank(ANY_CALLER);
        vm.expectRevert(FastGuardianController.NotTempFrozen.selector);
        controller.expireFreeze(CUSTOMER);

        vm.roll(170);
        (uint256 capC,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(capC, 0, "confirmed freeze blocks transfers");

        token.setUnfreezer(address(controller), true);
        vm.roll(182);
        vm.prank(COMMITTEE);
        controller.unfreezeConfirmed(CUSTOMER);

        vm.roll(270);
        (uint256 capV,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(capV, 100, "full transfer restored after unfreezeConfirmed");
    }

    function test_EXT_RollbackFreezeAfterCloseWithCooldown() public {
        (FreezablePaymentToken token, FastGuardianController controller) = _deploy();

        vm.roll(100);
        vm.prank(GUARDIAN);
        controller.fastFreeze(CUSTOMER);

        vm.roll(170);
        (uint256 capC,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(capC, 0, "blocked while TEMP_FROZEN");

        vm.roll(175);
        vm.prank(COMMITTEE);
        controller.rollbackFreeze(CUSTOMER);
        _assertEq(controller.cooldownUntil(CUSTOMER), 239, "cooldownUntil should be 239");

        vm.roll(176);
        vm.prank(GUARDIAN);
        vm.expectRevert(FastGuardianController.TargetInCooldown.selector);
        controller.fastFreeze(CUSTOMER);

        vm.roll(270);
        (uint256 capV,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        _assertEq(capV, 100, "full transfer restored after rollback");
    }

    function test_EXT_FreezeStatusChangedLogReplay() public {
        (, FastGuardianController controller) = _deploy();

        vm.recordLogs();
        vm.roll(100);
        vm.prank(GUARDIAN);
        controller.fastFreeze(CUSTOMER);
        Vm.Log[] memory freezeLogs = vm.getRecordedLogs();

        uint256 freezeDeadline = 0;
        for (uint256 i = 0; i < freezeLogs.length; i++) {
            Vm.Log memory entry = freezeLogs[i];
            if (entry.topics.length == 2 && entry.topics[0] == FAST_FREEZE_SIG) {
                address target = address(uint160(uint256(entry.topics[1])));
                freezeDeadline = abi.decode(entry.data, (uint256));
                emit SecNativeFastFreezeLog("SEC-05", target, freezeDeadline, 100);
            } else if (entry.topics.length == 3 && entry.topics[0] == FREEZE_STATUS_SIG) {
                address target = address(uint160(uint256(entry.topics[1])));
                address ctl = address(uint160(uint256(entry.topics[2])));
                (uint8 fromSt, uint8 toSt) = abi.decode(entry.data, (uint8, uint8));
                emit SecNativeFreezeLog("SEC-05", target, ctl, fromSt, toSt);
            }
        }
        _assertEq(freezeDeadline, 164, "deadline must be 164");

        // Explicit test-layer annotation of unexecuted eligibility (block 165 > deadline 164)
        vm.roll(165);
        _assertTrue(block.number > freezeDeadline, "eligibility boundary check");
        emit SecTestEligibilityAnnotation("SEC-05", 2, -5, -5, 165, freezeDeadline, "T1");

        vm.recordLogs();
        vm.roll(182);
        vm.prank(ANY_CALLER);
        controller.expireFreeze(CUSTOMER);
        Vm.Log[] memory expireLogs = vm.getRecordedLogs();

        uint256 expiredSeen = 0;
        uint256 statusSeen = 0;
        for (uint256 i = 0; i < expireLogs.length; i++) {
            Vm.Log memory entry = expireLogs[i];
            if (entry.topics.length == 2 && entry.topics[0] == TEMP_EXPIRED_SIG) {
                address target = address(uint160(uint256(entry.topics[1])));
                emit SecNativeExpiredLog("SEC-05", target, 182);
                expiredSeen += 1;
            } else if (entry.topics.length == 3 && entry.topics[0] == FREEZE_STATUS_SIG) {
                address target = address(uint160(uint256(entry.topics[1])));
                address ctl = address(uint160(uint256(entry.topics[2])));
                (uint8 fromSt, uint8 toSt) = abi.decode(entry.data, (uint8, uint8));
                emit SecNativeFreezeLog("SEC-05", target, ctl, fromSt, toSt);
                statusSeen += 1;
            }
        }
        _assertEq(expiredSeen, 1, "must observe 1 TempFreezeExpired native log");
        _assertEq(statusSeen, 1, "must observe 1 FreezeStatusChanged release native log");
    }
}
