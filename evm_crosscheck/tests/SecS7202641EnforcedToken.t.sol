// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test} from "forge-std/Test.sol";
import {Vm} from "forge-std/Vm.sol";
import {EnforcedToken} from "../src/EnforcedToken.sol";

/// @title Independent offline EVM cross-check for Paper 1 (v2.0.0)
/// @notice Exercises the unmodified EnforcedToken.sol contract (v2.0.0, solc 0.8.28, prague).
///         Measures ordinary outbound transfer capacity by exhaustively probing transfer(1..100)
///         on isolated vm.snapshotState() / vm.revertToState() states, validating balance deltas
///         and exact domain revert selectors (Restricted(from) or InsufficientSpendable).
///         Separates verbatim native ComplianceAction log fields from off-chain synthetic mapping
///         annotations. Does NOT model SEC-05 (Paper 2) or off-chain observation/coverage UNKNOWN
///         semantics (SEC-06C, SEC-07A/B, SEC-08A/B).
contract SecS7202641EnforcedTokenTest is Test {
    address internal constant AUTHORITY = address(0xA11CE);
    address internal constant CUSTODY = address(0xC057);
    address internal constant CUSTOMER = address(0xB0B);
    address internal constant RECIPIENT = address(0xCAFE);
    address internal constant ALT_RECIPIENT = address(0xD00D);
    address internal constant SPENDER = address(0x5EED);

    uint8 internal constant LEVEL_FROZEN = 1;
    uint8 internal constant LEVEL_BLOCKED = 2;

    uint256 internal constant INITIAL_BALANCE = 100;
    bytes32 internal constant EV_HASH = keccak256("SEC-S7-2026-41-SYNTHETIC");
    bytes32 internal constant COMPLIANCE_ACTION_SIG =
        keccak256("ComplianceAction(uint256,uint8,bytes32,bytes32,bytes32)");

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

    /// Verbatim native ComplianceAction event fields emitted by EnforcedToken.sol.
    event SecNativeComplianceLog(
        string caseId,
        uint256 seq,
        uint8 action,
        bytes32 paramsHash,
        bytes32 evidenceHash,
        bytes32 newHead
    );

    /// Explicit off-chain/test-layer mapping annotation (NOT a native contract log).
    event SecOffchainMappingAnnotation(
        string caseId,
        uint256 seq,
        uint256 eventId,
        int256 effectiveTick,
        int256 observedTick,
        string eventType,
        string restrictionId,
        address account,
        uint8 level,
        uint256 amount
    );

    function _deployFunded() internal returns (EnforcedToken token) {
        address[] memory custodians = new address[](1);
        custodians[0] = CUSTODY;
        token = new EnforcedToken(AUTHORITY, custodians);
        token.mint(CUSTOMER, INITIAL_BALANCE);
    }

    function _isAllowedTransferRevert(bytes memory reason, address expectedFrom) internal pure returns (bool) {
        if (reason.length < 4) return false;
        bytes4 sel;
        assembly {
            sel := mload(add(reason, 32))
        }
        if (sel == EnforcedToken.InsufficientSpendable.selector) {
            return reason.length == 4;
        }
        if (sel == EnforcedToken.Restricted.selector) {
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

    /// @dev Exhaustively probes every integer amount in [1, maxBalance] on isolated snapshots.
    ///      Fails loudly on unexpected revert reasons or non-monotonic outcomes.
    function _measureOrdinaryTransferCapacity(
        EnforcedToken token,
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
            uint256 snap = vm.snapshotState();
            vm.prank(from);
            try token.transfer(to, amt) returns (bool ok) {
                require(ok, "transfer returned false instead of reverting");
                require(!sawFailure, "non-monotonic transfer outcome: succeeded after earlier failure");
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
            vm.revertToState(snap);
            probesRun += 1;
        }
    }

    struct CaseMeasurement {
        uint256 balC;
        uint256 capC;
        uint256 pC;
        uint256 balV;
        uint256 capV;
        uint256 pV;
    }

    function test_SEC01A_and_SEC01B_IdenticalV_DivergentC() public {
        EnforcedToken tokA = _deployFunded();
        EnforcedToken tokB = _deployFunded();
        bytes32 h1 = keccak256("H1");
        bytes32 w1 = keccak256("W1");
        CaseMeasurement memory mA;
        CaseMeasurement memory mB;

        vm.prank(AUTHORITY);
        tokA.placeHold(h1, CUSTOMER, 30, EV_HASH);
        vm.prank(AUTHORITY);
        tokB.placeHold(h1, CUSTOMER, 30, EV_HASH);

        // t = -10: block W1 activates on History A only
        vm.prank(AUTHORITY);
        tokA.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);

        mA.balC = tokA.balanceOf(CUSTOMER);
        mB.balC = tokB.balanceOf(CUSTOMER);
        (mA.capC, mA.pC) = _measureOrdinaryTransferCapacity(tokA, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        (mB.capC, mB.pC) = _measureOrdinaryTransferCapacity(tokB, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(mA.balC, 100);
        assertEq(mB.balC, 100);
        assertEq(mA.capC, 0);
        assertEq(mB.capC, 70);

        // t = +10: block W1 activates on History B; t = +30: lifted on both
        vm.prank(AUTHORITY);
        tokB.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        uint24 verA = tokA.statusVersionOf(CUSTOMER);
        uint24 verB = tokB.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        tokA.liftRestriction(w1, verA, EV_HASH);
        vm.prank(AUTHORITY);
        tokB.liftRestriction(w1, verB, EV_HASH);

        mA.balV = tokA.balanceOf(CUSTOMER);
        mB.balV = tokB.balanceOf(CUSTOMER);
        (mA.capV, mA.pV) = _measureOrdinaryTransferCapacity(tokA, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        (mB.capV, mB.pV) = _measureOrdinaryTransferCapacity(tokB, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(mA.capV, 70);
        assertEq(mB.capV, 70);

        emit SecMeasuredCapacity("SEC-01A", mA.balC, mA.capC, mA.balV, mA.capV, mA.pC, mA.pV);
        emit SecMeasuredCapacity("SEC-01B", mB.balC, mB.capC, mB.balV, mB.capV, mB.pC, mB.pV);
    }

    function test_SEC02_OverlapHoldAndWalletBlock_NoDoubleCount() public {
        EnforcedToken token = _deployFunded();
        vm.prank(AUTHORITY);
        token.placeHold(keccak256("H1"), CUSTOMER, 30, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeRestriction(keccak256("W1"), CUSTOMER, LEVEL_FROZEN, EV_HASH);

        uint256 bal = token.balanceOf(CUSTOMER);
        assertLe(token.heldOf(CUSTOMER), bal);
        (uint256 cap, uint256 probes) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(cap, 0);

        emit SecMeasuredCapacity("SEC-02", bal, cap, bal, cap, probes, probes);
    }

    function test_SEC03_LiftOneRestrictionLeavesSecondActive() public {
        EnforcedToken token = _deployFunded();
        bytes32 w1 = keccak256("W1");
        bytes32 w2 = keccak256("W2");

        vm.prank(AUTHORITY);
        token.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeRestriction(w2, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        assertEq(token.freezeCount(CUSTOMER), 2);

        uint24 v1 = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.liftRestriction(w1, v1, EV_HASH);
        assertEq(token.freezeCount(CUSTOMER), 1);
        uint256 balC = token.balanceOf(CUSTOMER);
        (uint256 capC, uint256 pC) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(capC, 0);

        uint24 v2 = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.liftRestriction(w2, v2, EV_HASH);
        assertEq(token.freezeCount(CUSTOMER), 0);
        uint256 balV = token.balanceOf(CUSTOMER);
        (uint256 capV, uint256 pV) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(capV, 100);

        emit SecMeasuredCapacity("SEC-03", balC, capC, balV, capV, pC, pV);
    }

    function test_SEC04_HoldWithoutCustomerActivity() public {
        EnforcedToken token = _deployFunded();
        vm.prank(AUTHORITY);
        token.placeHold(keccak256("H1"), CUSTOMER, 25, EV_HASH);

        uint256 bal = token.balanceOf(CUSTOMER);
        (uint256 cap, uint256 probes) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(cap, 75);

        emit SecMeasuredCapacity("SEC-04", bal, cap, bal, cap, probes, probes);
    }

    function test_SEC06A_and_SEC06B_PreVsPostCloseOnChainState() public {
        EnforcedToken tokA = _deployFunded();
        EnforcedToken tokB = _deployFunded();
        CaseMeasurement memory mA;
        CaseMeasurement memory mB;

        vm.prank(AUTHORITY);
        tokA.placeRestriction(keccak256("W1"), CUSTOMER, LEVEL_FROZEN, EV_HASH);

        mA.balC = tokA.balanceOf(CUSTOMER);
        mB.balC = tokB.balanceOf(CUSTOMER);
        (mA.capC, mA.pC) = _measureOrdinaryTransferCapacity(tokA, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        (mB.capC, mB.pC) = _measureOrdinaryTransferCapacity(tokB, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(mA.capC, 0);
        assertEq(mB.capC, 100);

        vm.prank(AUTHORITY);
        tokB.placeRestriction(keccak256("W1"), CUSTOMER, LEVEL_FROZEN, EV_HASH);

        mA.balV = tokA.balanceOf(CUSTOMER);
        mB.balV = tokB.balanceOf(CUSTOMER);
        (mA.capV, mA.pV) = _measureOrdinaryTransferCapacity(tokA, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        (mB.capV, mB.pV) = _measureOrdinaryTransferCapacity(tokB, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(mA.capV, 0);
        assertEq(mB.capV, 0);

        emit SecMeasuredCapacity("SEC-06A", mA.balC, mA.capC, mA.balV, mA.capV, mA.pC, mA.pV);
        emit SecMeasuredCapacity("SEC-06B", mB.balC, mB.capC, mB.balV, mB.capV, mB.pC, mB.pV);
    }

    function test_CTRL00_UnrestrictedBaseline() public {
        EnforcedToken token = _deployFunded();
        uint256 bal = token.balanceOf(CUSTOMER);
        (uint256 cap, uint256 probes) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(cap, 100);

        emit SecMeasuredCapacity("CTRL-00", bal, cap, bal, cap, probes, probes);
    }

    function test_FailClosedContractInvariants() public {
        EnforcedToken token = _deployFunded();
        bytes32 h1 = keccak256("H1");
        bytes32 r1 = keccak256("R1");

        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.ZeroAmount.selector);
        token.placeHold(h1, CUSTOMER, 0, EV_HASH);

        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.HoldExceedsSpendable.selector);
        token.placeHold(h1, CUSTOMER, 101, EV_HASH);

        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.UnknownHold.selector);
        token.releaseHold(keccak256("NOPE"), EV_HASH);

        vm.prank(AUTHORITY);
        token.placeHold(h1, CUSTOMER, 20, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.HoldExists.selector);
        token.placeHold(h1, CUSTOMER, 10, EV_HASH);
        vm.prank(AUTHORITY);
        token.releaseHold(h1, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.UnknownHold.selector);
        token.releaseHold(h1, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.HoldExists.selector);
        token.placeHold(h1, CUSTOMER, 10, EV_HASH);

        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.UnknownRestriction.selector);
        token.liftRestriction(keccak256("NOPE_R"), 0, EV_HASH);

        vm.prank(AUTHORITY);
        token.placeRestriction(r1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.RestrictionExists.selector);
        token.placeRestriction(r1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        uint24 ver = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.liftRestriction(r1, ver, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.RestrictionExists.selector);
        token.placeRestriction(r1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
    }

    function test_EXT_RecipientRestrictionBlocksOutbound() public {
        EnforcedToken token = _deployFunded();
        vm.prank(AUTHORITY);
        token.placeRestriction(keccak256("RECIP_BLK"), RECIPIENT, LEVEL_BLOCKED, EV_HASH);

        vm.prank(CUSTOMER);
        vm.expectRevert(abi.encodeWithSelector(EnforcedToken.Restricted.selector, RECIPIENT));
        token.transfer(RECIPIENT, 1);

        (uint256 capAlt, uint256 probesAlt) =
            _measureOrdinaryTransferCapacity(token, CUSTOMER, ALT_RECIPIENT, INITIAL_BALANCE);
        assertEq(capAlt, 100);
        assertEq(probesAlt, 100);
    }

    function test_EXT_HeterogeneousLayers_SanctionsAndCaseFrozen() public {
        EnforcedToken token = _deployFunded();
        bytes32 h1 = keccak256("H1_HET");
        bytes32 w1 = keccak256("W1_HET");

        address[] memory list = new address[](1);
        list[0] = CUSTOMER;
        vm.prank(AUTHORITY);
        token.blockBatch(list, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeHold(h1, CUSTOMER, 30, EV_HASH);

        uint24 ver = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.StaleVersion.selector);
        token.liftRestriction(w1, ver - 1, EV_HASH);
        vm.prank(AUTHORITY);
        vm.expectRevert(EnforcedToken.StaleVersion.selector);
        token.unblockSanctions(CUSTOMER, ver - 1, EV_HASH);

        vm.prank(AUTHORITY);
        token.liftRestriction(w1, ver, EV_HASH);
        (uint256 capStillBlocked,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(capStillBlocked, 0);

        uint24 ver2 = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.unblockSanctions(CUSTOMER, ver2, EV_HASH);
        (uint256 capAfterDelist,) = _measureOrdinaryTransferCapacity(token, CUSTOMER, RECIPIENT, INITIAL_BALANCE);
        assertEq(capAfterDelist, 70);
    }

    function test_EXT_TransferFromParityAndBlockedSpender() public {
        EnforcedToken token = _deployFunded();
        vm.prank(CUSTOMER);
        assertTrue(token.approve(SPENDER, 100));

        vm.prank(AUTHORITY);
        token.placeHold(keccak256("H1_TF"), CUSTOMER, 30, EV_HASH);
        uint256 snap = vm.snapshotState();
        vm.prank(SPENDER);
        assertTrue(token.transferFrom(CUSTOMER, RECIPIENT, 70));
        assertEq(token.balanceOf(RECIPIENT), 70);
        vm.revertToState(snap);

        uint256 snap2 = vm.snapshotState();
        vm.prank(SPENDER);
        vm.expectRevert(EnforcedToken.InsufficientSpendable.selector);
        token.transferFrom(CUSTOMER, RECIPIENT, 71);
        vm.revertToState(snap2);

        bytes32 w1 = keccak256("W1_TF");
        vm.prank(AUTHORITY);
        token.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        vm.prank(SPENDER);
        vm.expectRevert(abi.encodeWithSelector(EnforcedToken.Restricted.selector, CUSTOMER));
        token.transferFrom(CUSTOMER, RECIPIENT, 1);

        uint24 ver = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.liftRestriction(w1, ver, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeRestriction(keccak256("SP_BLK"), SPENDER, LEVEL_BLOCKED, EV_HASH);
        vm.prank(SPENDER);
        vm.expectRevert(abi.encodeWithSelector(EnforcedToken.Restricted.selector, SPENDER));
        token.transferFrom(CUSTOMER, RECIPIENT, 1);
    }

    function test_EXT_ComplianceActionHashChainAndLogReplay() public {
        EnforcedToken token = _deployFunded();
        bytes32 h1 = keccak256("H1");
        bytes32 w1 = keccak256("W1");

        vm.recordLogs();
        vm.prank(AUTHORITY);
        token.placeHold(h1, CUSTOMER, 30, EV_HASH);
        vm.prank(AUTHORITY);
        token.placeRestriction(w1, CUSTOMER, LEVEL_FROZEN, EV_HASH);
        uint24 ver = token.statusVersionOf(CUSTOMER);
        vm.prank(AUTHORITY);
        token.liftRestriction(w1, ver, EV_HASH);

        Vm.Log[] memory rawLogs = vm.getRecordedLogs();
        bytes32 prevHead = bytes32(0);
        uint256 matched = 0;

        for (uint256 i = 0; i < rawLogs.length; i++) {
            if (rawLogs[i].topics.length == 3 && rawLogs[i].topics[0] == COMPLIANCE_ACTION_SIG) {
                uint256 seq = uint256(rawLogs[i].topics[1]);
                uint8 action = uint8(uint256(rawLogs[i].topics[2]));
                (bytes32 paramsHash, bytes32 evHash, bytes32 newHead) =
                    abi.decode(rawLogs[i].data, (bytes32, bytes32, bytes32));
                assertEq(seq, matched, "seq mismatch");
                bytes32 recomputed = keccak256(abi.encode(prevHead, seq, action, paramsHash, evHash));
                assertEq(newHead, recomputed, "hash chain mismatch");
                prevHead = newHead;

                // 1) Verbatim native log record
                emit SecNativeComplianceLog("SEC-01A", seq, action, paramsHash, evHash, newHead);
                // 2) Separate off-chain synthetic mapping annotation
                if (matched == 0) {
                    emit SecOffchainMappingAnnotation("SEC-01A", seq, 1, -80, -79, "hold_on", "H1", CUSTOMER, 0, 30);
                } else if (matched == 1) {
                    emit SecOffchainMappingAnnotation(
                        "SEC-01A", seq, 2, -10, -9, "block_out", "W1", CUSTOMER, LEVEL_FROZEN, 0
                    );
                } else {
                    emit SecOffchainMappingAnnotation("SEC-01A", seq, 3, 30, 31, "release", "W1", CUSTOMER, 0, 0);
                }
                matched += 1;
            }
        }
        assertEq(matched, 3, "must observe 3 ComplianceAction logs");
        assertEq(token.logHead(), prevHead, "contract logHead mismatch");
        assertEq(token.logCount(), 3, "contract logCount mismatch");
    }
}
