// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Vm} from "forge-std/Test.sol";
import {OwnableUpgradeable} from "@openzeppelin/contracts-upgradeable/access/OwnableUpgradeable.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {ITIP20ChannelReserve} from "../src/interfaces/ITIP20ChannelReserve.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/// @dev EIP-1271 wallet that accepts a 65-byte signature of its owner key, or misbehaves on request.
contract Wallet1271 {
    address public immutable owner;
    uint256 public mode; // 0 honest, 1 revert, 2 burn all gas, 3 return garbage

    constructor(address owner_) {
        owner = owner_;
    }

    function setMode(uint256 mode_) external {
        mode = mode_;
    }

    function isValidSignature(bytes32 digest, bytes calldata signature) external view returns (bytes4) {
        if (mode == 1) revert("no");
        if (mode == 2) {
            while (true) {}
        }
        if (mode == 3) return 0xdeadbeef;
        if (signature.length != 65) return 0xffffffff;
        address recovered = ecrecover(digest, uint8(signature[64]), bytes32(signature[0:32]), bytes32(signature[32:64]));
        return recovered == owner ? bytes4(0x1626ba7e) : bytes4(0xffffffff);
    }
}

contract WorkSettlementTest is SettlementTest {
    using stdStorageHelpers for *;

    // ------------------------------------------------------------------------------------------
    // Outcome paths, exact balances
    // ------------------------------------------------------------------------------------------

    function test_Agreed_PaysBothProviders() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobSettled(
            _jobKey(s.auth),
            caller,
            address(token),
            pa,
            pb,
            address(0),
            tp,
            s.auth.taskClass,
            s.auth.specHash,
            ANSWER,
            _result(WorkSettlement.Outcome.Agreed, 15, NET_A, NET_B, 0, 200 + 246),
            0,
            0
        );
        vm.prank(stranger); // permissionless
        ws.settle(s);
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_B);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), NET_B);
        assertEq(_credit(tp), 0);
        assertEq(_credit(treasury), 200 + 246);
        assertEq(token.balanceOf(address(ws)), FUNDING);
        assertTrue(ws.isNonceUsed(caller, 0));
    }

    function test_Agreed_BeforeRevealDeadline_NeedsNoWaiting() public {
        assertLt(block.timestamp, revealDeadline);
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(_credit(pa), NET_A);
    }

    function test_Escalated_TrustedMatchesA() public {
        _assertEscalated(ANSWER, OTHER, ANSWER, true, false, 3 | 4);
    }

    function test_Escalated_TrustedMatchesB() public {
        _assertEscalated(OTHER, ANSWER, ANSWER, false, true, 3 | 8);
    }

    function test_Escalated_TrustedMatchesNeither() public {
        _assertEscalated(OTHER, THIRD, ANSWER, false, false, 3);
    }

    function test_Escalated_BMissing_AMatches() public {
        _afterRevealDeadline();
        _assertEscalated(ANSWER, 0, ANSWER, true, false, 1 | 4);
    }

    function test_Escalated_AMissing_BDoesNotMatch() public {
        _afterRevealDeadline();
        _assertEscalated(0, OTHER, ANSWER, false, false, 2);
    }

    function test_Escalated_BothMissing_OnlyTrustedPaid() public {
        _afterRevealDeadline();
        _assertEscalated(0, 0, ANSWER, false, false, 0);
    }

    function _result(WorkSettlement.Outcome outcome, uint8 flags, uint256 a, uint256 b, uint256 t, uint256 fee)
        internal
        pure
        returns (uint256)
    {
        return uint256(outcome) | (uint256(flags) << 8) | (a << 16) | (b << 76) | (t << 136) | (fee << 196);
    }

    function test_Event_ResultWordRoundTripsAtTheLargestAmounts() public {
        uint256 max = ws.MAX_PRICE();
        uint256 result = _result(WorkSettlement.Outcome.Escalated, 15, max, max - 1, max - 2, 3 * (max / 10));
        (WorkSettlement.Outcome outcome, uint8 flags, uint256 a, uint256 b, uint256 t, uint256 fee) =
            ws.decodeResult(result);
        assertEq(uint8(outcome), 1);
        assertEq(flags, 15);
        assertEq(a, max);
        assertEq(b, max - 1);
        assertEq(t, max - 2);
        assertEq(fee, 3 * (max / 10));
        assertLt(3 * (max / 10) + 3, 1 << 60);
    }

    function _assertEscalated(bytes32 hA, bytes32 hB, bytes32 hT, bool payA, bool payB, uint8 flags) internal {
        WorkSettlement.Settlement memory s = _build(_auth(7), hA, hB, hT);
        uint256 fee = 2000 + (payA ? 200 : 0) + (payB ? 246 : 0);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobSettled(
            _jobKey(s.auth),
            caller,
            address(token),
            pa,
            pb,
            address(0),
            tp,
            s.auth.taskClass,
            s.auth.specHash,
            hT,
            _result(WorkSettlement.Outcome.Escalated, flags, payA ? NET_A : 0, payB ? NET_B : 0, NET_T, fee),
            0,
            0
        );
        ws.settle(s);
        assertEq(_credit(caller), FUNDING - CHARGE_T - (payA ? CHARGE_A : 0) - (payB ? CHARGE_B : 0));
        assertEq(_credit(pa), payA ? NET_A : 0);
        assertEq(_credit(pb), payB ? NET_B : 0);
        assertEq(_credit(tp), NET_T);
        assertEq(_credit(treasury), fee);
        assertEq(token.balanceOf(address(ws)), FUNDING);
    }

    function test_Unresolved_BothRevealedDiffer_NobodyPaidNothingCharged() public {
        WorkSettlement.Settlement memory s = _build(_auth(3), ANSWER, OTHER, 0);
        _afterTrustedWindow();
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobSettled(
            _jobKey(s.auth),
            caller,
            address(token),
            pa,
            pb,
            address(0),
            tp,
            s.auth.taskClass,
            s.auth.specHash,
            bytes32(0),
            _result(WorkSettlement.Outcome.Unresolved, 3, 0, 0, 0, 0),
            0,
            0
        );
        ws.settle(s);
        assertEq(_credit(caller), FUNDING);
        assertEq(_credit(pa) + _credit(pb) + _credit(tp) + _credit(treasury), 0);
        assertTrue(ws.isNonceUsed(caller, 3));
    }

    function test_Unresolved_OneMissing() public {
        _afterTrustedWindow();
        vm.recordLogs();
        ws.settle(_build(_auth(3), ANSWER, 0, 0));
        Vm.Log[] memory logs = vm.getRecordedLogs();
        (,,,,,,,, uint256 result,,) = abi.decode(
            logs[0].data,
            (address, address, address, address, address, bytes32, bytes32, bytes32, uint256, uint256, uint256)
        );
        (WorkSettlement.Outcome outcome, uint8 flags, uint256 paidA, uint256 paidB, uint256 paidT, uint256 fee) =
            ws.decodeResult(result);
        assertEq(paidA + paidB + paidT + fee, 0);
        assertEq(uint8(outcome), uint8(WorkSettlement.Outcome.Unresolved));
        assertEq(flags, 1); // A revealed (no record), B did not (failed record)
        assertEq(_credit(caller), FUNDING);
    }

    // ------------------------------------------------------------------------------------------
    // Deadlines
    // ------------------------------------------------------------------------------------------

    function test_Deadline_MissingRevealOnlyFromRevealDeadline() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, 0, ANSWER);
        vm.warp(revealDeadline - 1);
        _expectReject(s, WorkSettlement.Reason.RevealDeadlineNotReached);
        vm.warp(revealDeadline);
        ws.settle(s);
    }

    function test_Deadline_BothMissingOnlyFromRevealDeadline() public {
        vm.warp(revealDeadline - 1);
        _expectReject(_build(_auth(0), 0, 0, ANSWER), WorkSettlement.Reason.RevealDeadlineNotReached);
    }

    function test_Deadline_EscalationWithBothRevealsNeedsNoWaiting() public {
        ws.settle(_build(_auth(0), ANSWER, OTHER, ANSWER));
        assertEq(_credit(tp), NET_T);
    }

    function test_Deadline_MissingTrustedOnlyFromEndOfTrustedWindow() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, 0);
        _expectReject(s, WorkSettlement.Reason.TrustedWindowNotOver);
        vm.warp(revealDeadline + TRUSTED_WINDOW - 1);
        _expectReject(s, WorkSettlement.Reason.TrustedWindowNotOver);
        vm.warp(revealDeadline + TRUSTED_WINDOW);
        ws.settle(s);
    }

    function test_Deadline_HugeRevealDeadlineDoesNotOverflow() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.revealDeadline = type(uint256).max;
        a.expiry = type(uint256).max;
        _expectReject(_build(a, ANSWER, OTHER, 0), WorkSettlement.Reason.TrustedWindowNotOver);
    }

    function test_Deadline_NeverAtOrAfterExpiry() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        vm.warp(expiry);
        _expectReject(s, WorkSettlement.Reason.Expired);
        vm.warp(expiry - 1);
        ws.settle(s);
    }

    function test_UnneededTrustedAnswerRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        bytes32 jobKey = _jobKey(s.auth);
        s.priceTrusted = PRICE_T;
        s.trustedHash = ANSWER;
        s.trustedSig = _sig(
            tPk,
            _trustedDigest(
                jobKey,
                PRICE_T,
                _commitment(jobKey, pa, ANSWER, s.saltA),
                _commitment(jobKey, pb, ANSWER, s.saltB),
                ANSWER
            )
        );
        _expectReject(s, WorkSettlement.Reason.UnneededTrustedAnswer);
    }

    // ------------------------------------------------------------------------------------------
    // Fee identities
    // ------------------------------------------------------------------------------------------

    function testFuzz_FeeIdentities(uint96 priceA, uint96 priceB, uint96 priceT, uint16 fee, bool escalate) public {
        fee = uint16(bound(fee, 0, 2000));
        priceA = uint96(bound(priceA, 0, 1e12));
        priceB = uint96(bound(priceB, 0, 1e12));
        priceT = uint96(bound(priceT, 0, 1e12));
        vm.prank(owner);
        ws.setFeeBps(fee);
        _fund(callerPk, 4e12);
        uint256 funded = _credit(caller);

        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxPriceA = priceA;
        a.maxPriceB = priceB;
        a.maxPriceTrusted = priceT;
        a.maxFeeBps = fee;
        a.budget = type(uint256).max;
        WorkSettlement.Settlement memory s =
            _custom(a, priceA, priceB, priceT, ANSWER, escalate ? OTHER : ANSWER, escalate);
        ws.settle(s);

        uint256 halfA = uint256(priceA) * fee / 20000;
        uint256 halfB = uint256(priceB) * fee / 20000;
        uint256 halfT = uint256(priceT) * fee / 20000;
        if (escalate) {
            assertEq(_credit(pa), priceA - halfA, "A receives p - half");
            assertEq(_credit(pb), 0);
            assertEq(_credit(tp), priceT - halfT, "trusted receives p - half");
            assertEq(_credit(treasury), 2 * halfA + 2 * halfT, "treasury gets 2 * half per payment");
            assertEq(funded - _credit(caller), uint256(priceA) + halfA + priceT + halfT, "caller charged p + half");
        } else {
            assertEq(_credit(pa), priceA - halfA);
            assertEq(_credit(pb), priceB - halfB);
            assertEq(_credit(treasury), 2 * halfA + 2 * halfB);
            assertEq(funded - _credit(caller), uint256(priceA) + halfA + priceB + halfB);
        }
        assertEq(
            _credit(caller) + _credit(pa) + _credit(pb) + _credit(tp) + _credit(treasury),
            token.balanceOf(address(ws)),
            "conservation"
        );
    }

    /// @dev Like `_build` with explicit prices; trusted answers ANSWER when `withTrusted`.
    function _custom(
        WorkSettlement.JobAuthorization memory a,
        uint256 priceA,
        uint256 priceB,
        uint256 priceT,
        bytes32 hA,
        bytes32 hB,
        bool withTrusted
    ) internal view returns (WorkSettlement.Settlement memory s) {
        bytes32 jobKey = _jobKey(a);
        s.auth = a;
        s.priceA = priceA;
        s.priceB = priceB;
        s.answerHashA = hA;
        s.answerHashB = hB;
        s.saltA = _saltA(jobKey);
        s.saltB = _saltB(jobKey);
        bytes32 cA = _commitment(jobKey, a.providerA, hA, s.saltA);
        bytes32 cB = _commitment(jobKey, a.providerB, hB, s.saltB);
        s.callerSig = _sig(callerPk, _digest(jobKey));
        s.sigA = _sig(aPk, _revealDigest(jobKey, a.providerA, priceA, hA, s.saltA, cB));
        s.sigB = _sig(bPk, _revealDigest(jobKey, a.providerB, priceB, hB, s.saltB, cA));
        if (withTrusted) {
            s.priceTrusted = priceT;
            s.trustedHash = ANSWER;
            s.trustedSig = _sig(tPk, _trustedDigest(jobKey, priceT, cA, cB, ANSWER));
        }
    }

    // ------------------------------------------------------------------------------------------
    // Replay
    // ------------------------------------------------------------------------------------------

    function test_Replay_SameJobRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(5), ANSWER, ANSWER, 0);
        ws.settle(s);
        _expectReject(s, WorkSettlement.Reason.NonceUsed);
    }

    function test_Replay_SameNonceDifferentJobRejected() public {
        ws.settle(_build(_auth(5), ANSWER, ANSWER, 0));
        WorkSettlement.JobAuthorization memory a = _auth(5);
        a.specHash = keccak256("another job");
        _expectReject(_build(a, ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);
    }

    function test_Replay_UnresolvedJobAlsoConsumesNonce() public {
        _afterTrustedWindow();
        WorkSettlement.Settlement memory s = _build(_auth(5), ANSWER, OTHER, 0);
        ws.settle(s);
        _expectReject(s, WorkSettlement.Reason.NonceUsed);
        _expectReject(_build(_auth(5), ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);
        _expectReject(_build(_auth(5), ANSWER, OTHER, ANSWER), WorkSettlement.Reason.NonceUsed);
    }

    function test_Replay_BitmapWords() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(255), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(256), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(type(uint256).max), ANSWER, ANSWER, 0));
        assertEq(ws.nonceBitmap(caller, 0), 1 | (1 << 255));
        assertEq(ws.nonceBitmap(caller, 1), 1);
        assertEq(ws.nonceBitmap(caller, type(uint256).max >> 8), 1 << 255);
        assertFalse(ws.isNonceUsed(caller, 1));
        assertFalse(ws.isNonceUsed(pa, 0));
    }

    function test_Replay_SignaturesDoNotCarryToAnotherDeployment() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        vm.chainId(block.chainid + 1);
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
    }

    // ------------------------------------------------------------------------------------------
    // Wrong signer and tampered fields, per message
    // ------------------------------------------------------------------------------------------

    function test_Auth_WrongSigner() public {
        _expectReject(
            _buildWith(_auth(0), ANSWER, ANSWER, 0, strangerPk, aPk, bPk, tPk), WorkSettlement.Reason.BadCallerSignature
        );
    }

    function test_Auth_EveryTamperedFieldRejected() public {
        for (uint256 field; field < 18; ++field) {
            WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
            if (field == 0) s.auth.caller = stranger;
            if (field == 1) s.auth.nonce = 1;
            if (field == 2) s.auth.token = address(0xdead);
            if (field == 3) s.auth.providerA = stranger;
            if (field == 4) s.auth.providerB = stranger;
            if (field == 5) s.auth.trustedProvider = stranger;
            if (field == 6) s.auth.taskClass = bytes32("other");
            if (field == 7) s.auth.specHash = bytes32("other");
            if (field == 8) s.auth.maxPriceA += 1;
            if (field == 9) s.auth.maxPriceB += 1;
            if (field == 10) s.auth.maxPriceTrusted += 1;
            if (field == 11) s.auth.maxFeeBps += 1;
            if (field == 12) s.auth.budget += 1;
            if (field == 13) s.auth.revealDeadline += 1;
            if (field == 14) s.auth.expiry += 1;
            if (field == 15) s.auth.midProvider = stranger;
            if (field == 16) s.auth.maxPriceMid += 1;
            if (field == 17) s.auth.maxFlatFee += 1;
            _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
        }
        assertEq(_credit(caller), FUNDING);
    }

    function test_Reveal_WrongSigner() public {
        _expectReject(
            _buildWith(_auth(0), ANSWER, ANSWER, 0, callerPk, strangerPk, bPk, tPk), WorkSettlement.Reason.BadSignatureA
        );
        _expectReject(
            _buildWith(_auth(0), ANSWER, ANSWER, 0, callerPk, aPk, strangerPk, tPk), WorkSettlement.Reason.BadSignatureB
        );
        // A's signature in B's place and the reverse
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        (s.sigA, s.sigB) = (s.sigB, s.sigA);
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    function test_Reveal_TamperedFields() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        s.priceA -= 1;
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);

        s = _build(_auth(0), ANSWER, ANSWER, 0);
        s.priceB -= 1;
        _expectReject(s, WorkSettlement.Reason.BadSignatureB);

        // A different answer: escalation with a hash A never signed.
        s = _build(_auth(0), ANSWER, THIRD, OTHER);
        s.answerHashA = OTHER;
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);

        s = _build(_auth(0), ANSWER, ANSWER, 0);
        s.saltA = bytes32("other salt");
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);

        // B's opening changed: A's reveal no longer names B's commitment, so A's check fails first.
        s = _build(_auth(0), ANSWER, ANSWER, 0);
        s.saltB = bytes32("other salt");
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    function test_Reveal_FromAnotherJobRejected() public {
        WorkSettlement.Settlement memory s0 = _build(_auth(0), ANSWER, ANSWER, 0);
        WorkSettlement.Settlement memory s1 = _build(_auth(1), ANSWER, ANSWER, 0);
        s1.sigA = s0.sigA;
        s1.saltA = s0.saltA;
        _expectReject(s1, WorkSettlement.Reason.BadSignatureA);
    }

    function test_Commit_WrongSignerAndTamperedFields() public {
        _afterRevealDeadline();
        _expectReject(
            _buildWith(_auth(0), ANSWER, 0, ANSWER, callerPk, aPk, strangerPk, tPk), WorkSettlement.Reason.BadSignatureB
        );
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, 0, ANSWER);
        s.priceB += 1;
        _expectReject(s, WorkSettlement.Reason.BadSignatureB);
        // Another commitment for B: A's reveal names the original one.
        s = _build(_auth(0), ANSWER, 0, ANSWER);
        s.commitmentB = bytes32("another");
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
        // Both missing, B's commitment replaced: B's own signature fails.
        s = _build(_auth(0), 0, 0, ANSWER);
        s.commitmentB = bytes32("another");
        _expectReject(s, WorkSettlement.Reason.BadSignatureB);
        s = _build(_auth(0), 0, 0, ANSWER);
        s.commitmentA = bytes32(0);
        _expectReject(s, WorkSettlement.Reason.ZeroCommitment);
    }

    function test_Commit_ARevealSignatureIsNotACommitSignature() public {
        _afterRevealDeadline();
        WorkSettlement.Settlement memory revealed = _build(_auth(0), ANSWER, ANSWER, 0);
        WorkSettlement.Settlement memory s = _build(_auth(0), 0, 0, ANSWER);
        s.sigA = revealed.sigA;
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    function test_Trusted_WrongSignerAndTamperedFields() public {
        _expectReject(
            _buildWith(_auth(0), ANSWER, OTHER, ANSWER, callerPk, aPk, bPk, strangerPk),
            WorkSettlement.Reason.BadTrustedSignature
        );
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        s.priceTrusted -= 1;
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
        s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        s.trustedHash = OTHER;
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
        // A trusted answer of another job
        WorkSettlement.Settlement memory other = _build(_auth(1), ANSWER, OTHER, ANSWER);
        s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        s.trustedSig = other.trustedSig;
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
    }

    // ------------------------------------------------------------------------------------------
    // Commit-reveal ordering: counterparty binding and the trusted answer's commitment binding
    // ------------------------------------------------------------------------------------------

    /// @dev B commits again after seeing A's answer (new salt, A's answer) and signs a matching reveal.
    ///      A's reveal names B's ORIGINAL commitment, so the swapped one cannot be used.
    function test_Binding_SwappedCommitmentRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        bytes32 jobKey = _jobKey(s.auth);
        bytes32 cA = _commitment(jobKey, pa, ANSWER, s.saltA);
        // B's second commitment and reveal, made with knowledge of ANSWER:
        s.answerHashB = ANSWER;
        s.saltB = bytes32("fresh salt");
        s.sigB = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, ANSWER, s.saltB, cA));
        s.priceTrusted = 0;
        s.trustedHash = 0;
        s.trustedSig = "";
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    /// @dev Same swap when the other side is only a commit: both missing-reveal variants.
    function test_Binding_SwappedCommitment_OneSided() public {
        _afterRevealDeadline();
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, 0, ANSWER);
        bytes32 jobKey = _jobKey(s.auth);
        bytes32 fresh = _commitment(jobKey, pb, ANSWER, bytes32("fresh salt"));
        s.commitmentB = fresh;
        s.sigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, fresh));
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    /// @dev A's reveal signed over a commitment that is not B's.
    function test_Binding_RevealNamingAnotherCommitmentRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        bytes32 jobKey = _jobKey(s.auth);
        s.sigA = _sig(aPk, _revealDigest(jobKey, pa, PRICE_A, ANSWER, s.saltA, bytes32("not B's commitment")));
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    /// @dev A's commitment cannot be reused by B: the provider address is inside the commitment.
    function test_Binding_CopiedCommitmentCannotBeOpenedByTheCopier() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        bytes32 jobKey = _jobKey(s.auth);
        // B "reveals" with A's salt, hoping its commitment equals A's.
        s.saltB = s.saltA;
        bytes32 cA = _commitment(jobKey, pa, ANSWER, s.saltA);
        assertTrue(_commitment(jobKey, pb, ANSWER, s.saltA) != cA);
        s.sigB = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, ANSWER, s.saltB, cA));
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
    }

    /**
     * @dev A reveal signed AFTER the trusted answer. A and B committed, the trusted provider answered
     *      over those commitments. A (colluding with the submitter) then signs a brand-new reveal that
     *      copies the trusted answer, B's reveal is withheld. The trusted answer names A's original
     *      commitment, the new opening has another one: rejected.
     */
    function test_Binding_RevealSignedAfterTrustedAnswerRejected() public {
        _afterRevealDeadline();
        // Honest run: A committed to OTHER, B did not reveal, trusted says ANSWER.
        WorkSettlement.Settlement memory s = _build(_auth(0), OTHER, 0, ANSWER);
        bytes32 jobKey = _jobKey(s.auth);
        // A's late reveal of the trusted answer, correctly naming B's commitment:
        s.answerHashA = ANSWER;
        s.saltA = bytes32("late salt");
        s.sigA = _sig(aPk, _revealDigest(jobKey, pa, PRICE_A, ANSWER, s.saltA, s.commitmentB));
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
        // Same with both reveals present: B's reveal names A's original commitment too.
        s = _build(_auth(0), OTHER, THIRD, ANSWER);
        s.answerHashA = ANSWER;
        s.saltA = bytes32("late salt");
        s.sigA = _sig(aPk, _revealDigest(jobKey, pa, PRICE_A, ANSWER, s.saltA, _commitment(jobKey, pb, THIRD, s.saltB)));
        _expectReject(s, WorkSettlement.Reason.BadSignatureB);
        assertEq(_credit(pa), 0);
    }

    /**
     * @dev A one-sided reveal with no prior commit. A never committed; B committed and did not reveal;
     *      the trusted provider (wrongly) answered having seen only B's commitment, signing a zero or a
     *      placeholder for A. A then reveals the trusted answer. No settlement pays A.
     */
    function test_Binding_OneSidedRevealWithNoPriorCommitRejected() public {
        _afterRevealDeadline();
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        bytes32 cB = _commitment(jobKey, pb, HIDDEN, _saltB(jobKey));
        for (uint256 i; i < 2; ++i) {
            bytes32 placeholder = i == 0 ? bytes32(0) : bytes32("no commitment from A");
            WorkSettlement.Settlement memory s;
            s.auth = a;
            s.callerSig = _sig(callerPk, _digest(jobKey));
            s.priceA = PRICE_A;
            s.answerHashA = ANSWER;
            s.saltA = bytes32("late salt");
            s.sigA = _sig(aPk, _revealDigest(jobKey, pa, PRICE_A, ANSWER, s.saltA, cB));
            s.priceB = PRICE_B;
            s.commitmentB = cB;
            s.sigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cB));
            s.priceTrusted = PRICE_T;
            s.trustedHash = ANSWER;
            s.trustedSig = _sig(tPk, _trustedDigest(jobKey, PRICE_T, placeholder, cB, ANSWER));
            _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
        }
        assertEq(_credit(pa), 0);
    }

    /// @dev The trusted answer must name exactly the two commitments used: a swapped pair is rejected.
    function test_Binding_TrustedAnswerOverOtherCommitmentsRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        bytes32 jobKey = _jobKey(s.auth);
        bytes32 cA = _commitment(jobKey, pa, ANSWER, s.saltA);
        bytes32 cB = _commitment(jobKey, pb, OTHER, s.saltB);
        s.trustedSig = _sig(tPk, _trustedDigest(jobKey, PRICE_T, cB, cA, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
    }

    // ------------------------------------------------------------------------------------------
    // Caps
    // ------------------------------------------------------------------------------------------

    function test_Caps_PriceAboveCallersMaximum() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxPriceA = PRICE_A - 1;
        _expectReject(_build(a, ANSWER, ANSWER, 0), WorkSettlement.Reason.PriceAboveMax);
        a = _auth(0);
        a.maxPriceB = PRICE_B - 1;
        _expectReject(_build(a, ANSWER, ANSWER, 0), WorkSettlement.Reason.PriceAboveMax);
        a = _auth(0);
        a.maxPriceTrusted = PRICE_T - 1;
        _expectReject(_build(a, ANSWER, OTHER, ANSWER), WorkSettlement.Reason.PriceAboveMax);
    }

    function test_Caps_PriceAboveAbsoluteMaximum() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxPriceA = type(uint256).max;
        a.budget = type(uint256).max;
        WorkSettlement.Settlement memory s =
            _custom(a, uint256(type(uint56).max) + 1, PRICE_B, 0, ANSWER, ANSWER, false);
        _expectReject(s, WorkSettlement.Reason.PriceAboveMax);
    }

    function test_Caps_FeeAboveCallersMaximum() public {
        vm.prank(owner);
        ws.setFeeBps(FEE_BPS + 1);
        _expectReject(_build(_auth(0), ANSWER, ANSWER, 0), WorkSettlement.Reason.FeeAboveMax);
        vm.prank(owner);
        ws.setFeeBps(FEE_BPS - 1);
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
    }

    function test_Caps_ChargesAboveBudget() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.budget = CHARGE_A + CHARGE_B - 1;
        _expectReject(_build(a, ANSWER, ANSWER, 0), WorkSettlement.Reason.OverBudget);
        a.budget = CHARGE_A + CHARGE_B;
        ws.settle(_build(a, ANSWER, ANSWER, 0));
    }

    function test_Caps_ChargesAboveCredit() public {
        vm.prank(caller);
        ws.withdraw(address(token), FUNDING - (CHARGE_A + CHARGE_B) + 1, caller);
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        _expectReject(s, WorkSettlement.Reason.InsufficientCredit);
        token.mint(caller, 1);
        vm.startPrank(caller);
        token.approve(address(ws), 1);
        ws.deposit(address(token), 1);
        vm.stopPrank();
        ws.settle(s);
        assertEq(_credit(caller), 0);
    }

    function test_Caps_UnusedBudgetStaysWithCaller() public {
        // Escalated job where only the trusted provider is paid: the rest of the budget is untouched.
        ws.settle(_build(_auth(0), OTHER, THIRD, ANSWER));
        assertEq(_credit(caller), FUNDING - CHARGE_T);
    }

    // ------------------------------------------------------------------------------------------
    // Trusted allowlist, distinct parties
    // ------------------------------------------------------------------------------------------

    function test_TrustedAllowlist_UnlistedTrustedCannotDecide() public {
        vm.prank(owner);
        ws.setTrustedProvider(tp, false);
        _expectReject(_build(_auth(0), ANSWER, OTHER, ANSWER), WorkSettlement.Reason.TrustedProviderNotAllowed);
        // The known finding: the caller names its own sybil as trusted provider.
        WorkSettlement.JobAuthorization memory a = _auth(1);
        a.trustedProvider = stranger;
        _expectReject(
            _buildWith(a, ANSWER, OTHER, OTHER, callerPk, aPk, bPk, strangerPk),
            WorkSettlement.Reason.TrustedProviderNotAllowed
        );
    }

    function test_TrustedAllowlist_AgreementDoesNotNeedTheTrustedProvider() public {
        vm.prank(owner);
        ws.setTrustedProvider(tp, false);
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(_credit(pa), NET_A);
    }

    function test_DistinctParties() public {
        address[4] memory who = [caller, pa, pb, tp];
        for (uint256 i; i < 4; ++i) {
            for (uint256 j; j < 4; ++j) {
                if (i == j) continue;
                WorkSettlement.JobAuthorization memory a = _auth(0);
                // overwrite role i with the account of role j
                if (i == 0) a.caller = who[j];
                if (i == 1) a.providerA = who[j];
                if (i == 2) a.providerB = who[j];
                if (i == 3) a.trustedProvider = who[j];
                WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
                _expectReject(s, WorkSettlement.Reason.PartiesNotDistinct);
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Pause and owner functions
    // ------------------------------------------------------------------------------------------

    function test_Pause_StopsNewSettlementsAndFundingOnly() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(callerPk, 1000, address(0));
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        vm.prank(owner);
        ws.setPaused(true);

        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](1);
        jobs[0] = _build(_auth(1), ANSWER, ANSWER, 0);
        vm.expectRevert(WorkSettlement.SettlementsPaused.selector);
        ws.settle(jobs[0]);
        vm.expectRevert(WorkSettlement.SettlementsPaused.selector);
        ws.settleBatch(jobs, false);
        vm.expectRevert(WorkSettlement.SettlementsPaused.selector);
        ws.pullAndSettleBatch(new WorkSettlement.PullRequest[](0), jobs, false);
        bytes memory voucher = _voucher(callerPk, d, 1000);
        vm.expectRevert(WorkSettlement.SettlementsPaused.selector);
        ws.pull(d, 1000, voucher);
        vm.expectRevert(WorkSettlement.SettlementsPaused.selector);
        vm.prank(caller);
        ws.deposit(address(token), 1);

        // Money out is never paused.
        vm.prank(pa);
        ws.withdraw(address(token), NET_A, pa);
        assertEq(token.balanceOf(pa), NET_A);
        vm.prank(treasury);
        ws.withdraw(address(token), 446, treasury);
        vm.prank(caller);
        ws.closeChannel(d, 0, 0, "");
        assertEq(token.balanceOf(caller), 1000);

        vm.prank(owner);
        ws.setPaused(false);
        ws.settle(jobs[0]);
    }

    function test_Owner_OnlyOwnerSetters() public {
        bytes memory err = abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger);
        vm.startPrank(stranger);
        vm.expectRevert(err);
        ws.setPaused(true);
        vm.expectRevert(err);
        ws.setFeeBps(1);
        vm.expectRevert(err);
        ws.setTreasury(stranger);
        vm.expectRevert(err);
        ws.setTokenAllowed(address(1), true);
        vm.expectRevert(err);
        ws.setTrustedProvider(stranger, true);
        vm.expectRevert(err);
        ws.upgradeToAndCall(address(impl), "");
        vm.stopPrank();
    }

    function test_Owner_SetterBoundsAndEffects() public {
        vm.startPrank(owner);
        vm.expectRevert(WorkSettlement.FeeTooHigh.selector);
        ws.setFeeBps(2001);
        ws.setFeeBps(2000);
        assertEq(ws.feeBps(), 2000);
        vm.expectRevert(WorkSettlement.ZeroAddress.selector);
        ws.setTreasury(address(0));
        ws.setTreasury(stranger);
        assertEq(ws.treasury(), stranger);
        assertEq(ws.trustedWindow(), TRUSTED_WINDOW);
        assertFalse(ws.paused());
        vm.stopPrank();
        // Ownable2Step
        vm.prank(owner);
        ws.transferOwnership(stranger);
        assertEq(ws.owner(), owner);
        vm.prank(stranger);
        ws.acceptOwnership();
        assertEq(ws.owner(), stranger);
    }

    function test_Initialize_BoundsAndOnce() public {
        vm.expectRevert();
        ws.initialize(owner, treasury, 0, TRUSTED_WINDOW);
        vm.expectRevert();
        impl.initialize(owner, treasury, 0, TRUSTED_WINDOW);
        assertEq(ws.MIN_TRUSTED_WINDOW(), 300);
        bytes memory low = abi.encodeCall(WorkSettlement.initialize, (owner, treasury, 0, 299));
        vm.expectRevert(WorkSettlement.TrustedWindowOutOfRange.selector);
        new ProxyShim(address(impl), low);
        bytes memory high = abi.encodeCall(WorkSettlement.initialize, (owner, treasury, 0, 7 days + 1));
        vm.expectRevert(WorkSettlement.TrustedWindowOutOfRange.selector);
        new ProxyShim(address(impl), high);
        bytes memory fee = abi.encodeCall(WorkSettlement.initialize, (owner, treasury, 2001, 3600));
        vm.expectRevert(WorkSettlement.FeeTooHigh.selector);
        new ProxyShim(address(impl), fee);
        bytes memory zero = abi.encodeCall(WorkSettlement.initialize, (owner, address(0), 0, 3600));
        vm.expectRevert(WorkSettlement.ZeroAddress.selector);
        new ProxyShim(address(impl), zero);
    }

    // ------------------------------------------------------------------------------------------
    // Signature forms
    // ------------------------------------------------------------------------------------------

    function test_Signature_CompactEip2098Accepted() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        bytes32 jobKey = _jobKey(s.auth);
        bytes32 cA = _commitment(jobKey, pa, ANSWER, s.saltA);
        bytes32 cB = _commitment(jobKey, pb, OTHER, s.saltB);
        s.callerSig = _sigCompact(callerPk, _digest(jobKey));
        s.sigA = _sigCompact(aPk, _revealDigest(jobKey, pa, PRICE_A, ANSWER, s.saltA, cB));
        s.sigB = _sigCompact(bPk, _revealDigest(jobKey, pb, PRICE_B, OTHER, s.saltB, cA));
        s.trustedSig = _sigCompact(tPk, _trustedDigest(jobKey, PRICE_T, cA, cB, ANSWER));
        assertEq(s.callerSig.length, 64);
        ws.settle(s);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(tp), NET_T);
    }

    function test_Signature_HighSAndBadLengthRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        (uint8 v, bytes32 r, bytes32 sv) = vm.sign(callerPk, _digest(_jobKey(s.auth)));
        uint256 n = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141;
        s.callerSig = abi.encodePacked(r, bytes32(n - uint256(sv)), v == 27 ? uint8(28) : uint8(27));
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
        s.callerSig = abi.encodePacked(r, sv, v, uint8(0));
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
        s.callerSig = "";
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
        s.callerSig = abi.encodePacked(r, sv, uint8(v - 27)); // v must be 27 or 28
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
    }

    function test_Signature_Eip1271Caller() public {
        Wallet1271 wallet = new Wallet1271(caller);
        _fundWallet(address(wallet), 1_000_000);
        WorkSettlement.JobAuthorization memory a = _authFor(address(wallet), 0);
        // The fixture signs with the caller key; ecrecover yields `caller`, not the wallet: EIP-1271 decides.
        WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
        ws.settle(s);
        assertEq(_credit(address(wallet)), 1_000_000 - CHARGE_A - CHARGE_B);

        // The wallet rejects a signature of somebody else.
        _expectReject(
            _buildWith(_authFor(address(wallet), 1), ANSWER, ANSWER, 0, strangerPk, aPk, bPk, tPk),
            WorkSettlement.Reason.BadCallerSignature
        );
    }

    function test_Signature_Eip1271Provider() public {
        Wallet1271 wallet = new Wallet1271(pa);
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.providerA = address(wallet);
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        assertEq(_credit(address(wallet)), NET_A);
    }

    function test_Signature_MisbehavingEip1271IsInvalidNotARevert() public {
        Wallet1271 wallet = new Wallet1271(caller);
        _fundWallet(address(wallet), 1_000_000);
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _build(_authFor(address(wallet), 0), ANSWER, ANSWER, 0);
        jobs[1] = _build(_auth(0), ANSWER, ANSWER, 0);
        for (uint256 mode = 1; mode <= 3; ++mode) {
            wallet.setMode(mode);
            uint256 snap = vm.snapshotState();
            vm.expectEmit(true, true, true, true, address(ws));
            emit WorkSettlement.JobRejected(_jobKey(jobs[0].auth), WorkSettlement.Reason.BadCallerSignature);
            ws.settleBatch{gas: 3_000_000}(jobs, false);
            assertEq(_credit(pa), NET_A, "the good job still settles");
            vm.revertToState(snap);
        }
    }

    function _fundWallet(address wallet, uint256 amount) internal {
        token.mint(address(this), amount);
        token.approve(address(ws), amount);
        ws.deposit(address(token), amount);
        ws.withdraw(address(token), amount, address(this));
        // deposit credits the sender, so fund the wallet by depositing from it
        token.transfer(wallet, amount);
        vm.startPrank(wallet);
        token.approve(address(ws), amount);
        ws.deposit(address(token), amount);
        vm.stopPrank();
    }

    // ------------------------------------------------------------------------------------------
    // Batches
    // ------------------------------------------------------------------------------------------

    function test_Batch_NonStrictSkipsTheBadJob() public {
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](3);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = _buildWith(_auth(1), ANSWER, ANSWER, 0, callerPk, strangerPk, bPk, tPk);
        jobs[2] = _build(_auth(2), ANSWER, OTHER, ANSWER);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobRejected(_jobKey(jobs[1].auth), WorkSettlement.Reason.BadSignatureA);
        ws.settleBatch(jobs, false);
        assertTrue(ws.isNonceUsed(caller, 0));
        assertFalse(ws.isNonceUsed(caller, 1));
        assertTrue(ws.isNonceUsed(caller, 2));
        assertEq(_credit(pa), 2 * NET_A);
        assertEq(_credit(pb), NET_B);
        assertEq(_credit(tp), NET_T);
        assertEq(_credit(caller), FUNDING - 2 * CHARGE_A - CHARGE_B - CHARGE_T);
    }

    function test_Batch_StrictRevertsOnTheBadJob() public {
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = _buildWith(_auth(1), ANSWER, ANSWER, 0, callerPk, strangerPk, bPk, tPk);
        vm.expectRevert(
            abi.encodeWithSelector(
                WorkSettlement.SettlementRejected.selector, _jobKey(jobs[1].auth), WorkSettlement.Reason.BadSignatureA
            )
        );
        ws.settleBatch(jobs, true);
        assertFalse(ws.isNonceUsed(caller, 0));
    }

    function test_Batch_DuplicateJobInOneBatchSettlesOnce() public {
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = jobs[0];
        ws.settleBatch(jobs, false);
        assertEq(_credit(pa), NET_A);
    }

    function test_Batch_CreditRunsOutMidBatch() public {
        vm.prank(caller);
        ws.withdraw(address(token), FUNDING - (CHARGE_A + CHARGE_B), caller);
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = _build(_auth(1), ANSWER, ANSWER, 0);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobRejected(_jobKey(jobs[1].auth), WorkSettlement.Reason.InsufficientCredit);
        ws.settleBatch(jobs, false);
        assertEq(_credit(caller), 0);
        assertEq(_credit(pa), NET_A);
    }

    function test_Batch_PullAndSettleInOneTransaction() public {
        uint256 newPk = 0xBEEF;
        address newCaller = vm.addr(newPk);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(newPk, 500_000, address(0));
        WorkSettlement.PullRequest[] memory pulls = new WorkSettlement.PullRequest[](1);
        pulls[0] = WorkSettlement.PullRequest(d, 300_000, _voucher(newPk, d, 300_000));
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _buildWith(_authFor(newCaller, 0), ANSWER, ANSWER, 0, newPk, aPk, bPk, tPk);
        jobs[1] = _buildWith(_authFor(newCaller, 1), ANSWER, OTHER, ANSWER, newPk, aPk, bPk, tPk);
        ws.pullAndSettleBatch(pulls, jobs, true);
        assertEq(_credit(newCaller), 300_000 - 2 * CHARGE_A - CHARGE_B - CHARGE_T);
        assertEq(_credit(pa), 2 * NET_A);

        // The same voucher again: strict reverts with the reserve's error, non-strict skips it.
        vm.expectRevert(ITIP20ChannelReserve.AmountNotIncreasing.selector);
        ws.pullAndSettleBatch(pulls, new WorkSettlement.Settlement[](0), true);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.PullRejected(newCaller, address(token), 300_000);
        ws.pullAndSettleBatch(pulls, new WorkSettlement.Settlement[](0), false);
        assertEq(_credit(newCaller), 300_000 - 2 * CHARGE_A - CHARGE_B - CHARGE_T);
    }

    // ------------------------------------------------------------------------------------------
    // Pull
    // ------------------------------------------------------------------------------------------

    function test_Pull_CreditsThePayerWithWhatArrived() public {
        uint256 pk = 0xBEEF;
        address payer = vm.addr(pk);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(pk, 1000, address(0));
        bytes memory v400 = _voucher(pk, d, 400);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.Pulled(payer, address(token), 400, 400);
        vm.prank(stranger); // permissionless: the voucher is the authorization
        assertEq(ws.pull(d, 400, v400), 400);
        assertEq(_credit(payer), 400);
        assertEq(_credit(stranger), 0);
        // Vouchers are cumulative: 700 moves another 300.
        assertEq(ws.pull(d, 700, _voucher(pk, d, 700)), 300);
        assertEq(_credit(payer), 700);
        assertEq(token.balanceOf(address(ws)), FUNDING + 700);
        // An old or equal voucher moves nothing and reverts in the reserve.
        vm.expectRevert(ITIP20ChannelReserve.AmountNotIncreasing.selector);
        ws.pull(d, 400, v400);
        bytes memory tooMuch = _voucher(pk, d, 1001);
        vm.expectRevert(ITIP20ChannelReserve.AmountExceedsDeposit.selector);
        ws.pull(d, 1001, tooMuch);
        bytes memory forged = _voucher(strangerPk, d, 800);
        vm.expectRevert(ITIP20ChannelReserve.InvalidSignature.selector);
        ws.pull(d, 800, forged);
    }

    function test_Pull_RefusesForeignOperatorAndUnlistedChannels() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(callerPk, 1000, stranger);
        bytes memory v = _voucher(callerPk, d, 1000);
        vm.expectRevert(WorkSettlement.OperatorNotSupported.selector);
        ws.pull(d, 1000, v);

        d = _open(callerPk, 1000, address(0));
        v = _voucher(callerPk, d, 1000);
        d.payee = stranger;
        vm.expectRevert(WorkSettlement.NotPayee.selector);
        ws.pull(d, 1000, v);
        d.payee = address(ws);

        vm.prank(owner);
        ws.setTokenAllowed(address(token), false);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.TokenNotAllowed.selector, address(token)));
        ws.pull(d, 1000, v);
        // Existing credit of a delisted token still settles and withdraws.
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        vm.prank(pa);
        ws.withdraw(address(token), NET_A, pa);
    }

    function test_Pull_CreditsOnlyWhatActuallyArrives() public {
        // A receive policy that diverts the payout elsewhere: nothing arrives, nothing is credited.
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(0xBEEF, 1000, address(0));
        token.setDivert(address(ws), address(0xD1));
        assertEq(ws.pull(d, 1000, _voucher(0xBEEF, d, 1000)), 0);
        assertEq(_credit(vm.addr(0xBEEF)), 0);
        assertEq(token.balanceOf(address(ws)), FUNDING);
    }

    function test_Pull_OnlyThePayeeMayRedeemOnTheReserve() public {
        // The reserve itself refuses a direct settle by anybody but the payee: vouchers can only be
        // redeemed through `pull`, which credits the payer.
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(callerPk, 1000, address(0));
        bytes memory v = _voucher(callerPk, d, 1000);
        vm.expectRevert(ITIP20ChannelReserve.NotPayeeOrOperator.selector);
        vm.prank(stranger);
        reserve.settle(d, 1000, v);
    }

    // ------------------------------------------------------------------------------------------
    // Close channel
    // ------------------------------------------------------------------------------------------

    function test_CloseChannel_PayerGetsTheRemainderAtOnce() public {
        uint256 pk = 0xBEEF;
        address payer = vm.addr(pk);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(pk, 1000, address(0));
        ws.pull(d, 400, _voucher(pk, d, 400));
        vm.expectRevert(WorkSettlement.NotPayer.selector);
        ws.closeChannel(d, 400, 400, "");
        vm.prank(payer);
        assertEq(ws.closeChannel(d, 400, 400, ""), 0);
        assertEq(token.balanceOf(payer), 600);
        assertEq(_credit(payer), 400);
        vm.expectRevert(ITIP20ChannelReserve.ChannelNotFound.selector);
        vm.prank(payer);
        ws.closeChannel(d, 400, 400, "");
    }

    function test_CloseChannel_CanCaptureALastVoucher() public {
        uint256 pk = 0xBEEF;
        address payer = vm.addr(pk);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(pk, 1000, address(0));
        ws.pull(d, 400, _voucher(pk, d, 400));
        bytes memory v = _voucher(pk, d, 900);
        vm.prank(payer);
        assertEq(ws.closeChannel(d, 900, 650, v), 250);
        assertEq(_credit(payer), 650);
        assertEq(token.balanceOf(payer), 350);
    }

    function test_CloseChannel_UnilateralCloseOnTheReserveStillWorks() public {
        uint256 pk = 0xBEEF;
        address payer = vm.addr(pk);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(pk, 1000, address(0));
        bytes memory v = _voucher(pk, d, 400);
        vm.startPrank(payer);
        reserve.requestClose(d);
        vm.expectRevert(ITIP20ChannelReserve.CloseNotReady.selector);
        reserve.withdraw(d);
        vm.stopPrank();
        // Inside the 900 s grace period the voucher is still redeemable.
        vm.warp(block.timestamp + 899);
        ws.pull(d, 400, v);
        vm.warp(block.timestamp + 1);
        vm.prank(payer);
        reserve.withdraw(d);
        assertEq(token.balanceOf(payer), 600);
        assertEq(_credit(payer), 400);
    }

    // ------------------------------------------------------------------------------------------
    // Deposit, withdraw, lock
    // ------------------------------------------------------------------------------------------

    function test_Deposit_CreditsSender() public {
        token.mint(stranger, 500);
        vm.startPrank(stranger);
        token.approve(address(ws), 500);
        assertEq(ws.deposit(address(token), 500), 500);
        vm.stopPrank();
        assertEq(_credit(stranger), 500);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.TokenNotAllowed.selector, address(0xdead)));
        ws.deposit(address(0xdead), 1);
    }

    function test_Withdraw_OwnCreditOnly() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        vm.startPrank(pa);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.InsufficientCredit.selector, NET_A, NET_A + 1));
        ws.withdraw(address(token), NET_A + 1, pa);
        vm.expectRevert(WorkSettlement.ZeroAddress.selector);
        ws.withdraw(address(token), 1, address(0));
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.Withdrawn(pa, address(token), stranger, 900);
        ws.withdraw(address(token), 900, stranger);
        vm.stopPrank();
        assertEq(token.balanceOf(stranger), 900);
        assertEq(_credit(pa), NET_A - 900);
        assertEq(_credit(pb), NET_B);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.InsufficientCredit.selector, 0, 1));
        vm.prank(stranger);
        ws.withdraw(address(token), 1, stranger);
    }

    function test_Withdraw_ReceivePolicyDiversionStillDebits() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        token.setDivert(pa, address(0xD1));
        vm.prank(pa);
        ws.withdraw(address(token), NET_A, pa);
        assertEq(token.balanceOf(pa), 0);
        assertEq(token.balanceOf(address(0xD1)), NET_A);
        assertEq(_credit(pa), 0);
    }

    function test_Withdraw_BlacklistOrTokenPauseRevertsAndKeepsCredit() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        token.setBlacklisted(pa, true);
        vm.prank(pa);
        vm.expectRevert();
        ws.withdraw(address(token), NET_A, pa);
        assertEq(_credit(pa), NET_A);
        // A blacklisted provider can still send its credit elsewhere.
        vm.prank(pa);
        ws.withdraw(address(token), NET_A, stranger);
        token.setPaused(true);
        vm.prank(pb);
        vm.expectRevert();
        ws.withdraw(address(token), NET_B, pb);
        assertEq(_credit(pb), NET_B);
    }

    function test_Lock_CallerCannotWithdrawUnderAJob() public {
        vm.startPrank(caller);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.CreditLocked(caller, address(token), expiry);
        ws.lock(address(token), expiry);
        assertEq(ws.lockedUntil(address(token), caller), expiry);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.CreditIsLocked.selector, expiry));
        ws.withdraw(address(token), 1, caller);
        // Only extending, at most MAX_LOCK ahead.
        vm.expectRevert(WorkSettlement.LockOutOfRange.selector);
        ws.lock(address(token), expiry);
        vm.expectRevert(WorkSettlement.LockOutOfRange.selector);
        ws.lock(address(token), expiry - 1);
        vm.expectRevert(WorkSettlement.LockOutOfRange.selector);
        ws.lock(address(token), block.timestamp + 30 days + 1);
        vm.stopPrank();

        // Jobs settle against locked credit, and the lock leaves the balance intact.
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_B);
        assertEq(ws.lockedUntil(address(token), caller), expiry);
        // Funding a locked account keeps the lock.
        _fund(callerPk, 5);
        assertEq(ws.lockedUntil(address(token), caller), expiry);

        vm.warp(expiry);
        vm.prank(caller);
        ws.withdraw(address(token), 1, caller);
    }

    function test_Lock_IsPerAccountAndPerToken() public {
        vm.prank(caller);
        ws.lock(address(token), expiry);
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        vm.prank(pa);
        ws.withdraw(address(token), NET_A, pa);
        assertEq(ws.lockedUntil(address(0xdead), caller), 0);
    }

    // ------------------------------------------------------------------------------------------
    // Reentrancy through a hostile token
    // ------------------------------------------------------------------------------------------

    function test_Reentrancy_HostileTokenCannotReenter() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        WorkSettlement.Settlement memory next = _build(_auth(1), ANSWER, ANSWER, 0);
        bytes[5] memory attempts = [
            abi.encodeCall(WorkSettlement.withdraw, (address(token), 1, address(token))),
            abi.encodeCall(WorkSettlement.settle, (next)),
            abi.encodeCall(WorkSettlement.deposit, (address(token), 0)),
            abi.encodeCall(WorkSettlement.settleBatch, (new WorkSettlement.Settlement[](0), false)),
            abi.encodeCall(
                WorkSettlement.pullAndSettleBatch,
                (new WorkSettlement.PullRequest[](0), new WorkSettlement.Settlement[](0), false)
            )
        ];
        for (uint256 i; i < attempts.length; ++i) {
            token.setHook(address(ws), attempts[i]);
            vm.prank(pa);
            ws.withdraw(address(token), 10, pa);
            assertFalse(token.hookResult(), "re-entered");
            assertEq(bytes4(token.hookReturn()), bytes4(keccak256("ReentrancyGuardReentrantCall()")));
        }
        assertEq(_credit(pa), NET_A - 50);
        assertFalse(ws.isNonceUsed(caller, 1));
        assertEq(token.balanceOf(address(ws)), FUNDING - 50);
    }

    // ------------------------------------------------------------------------------------------
    // postReveal evidence
    // ------------------------------------------------------------------------------------------

    function _postRevealB(WorkSettlement.JobAuthorization memory a, bytes32 hB) internal returns (bytes32 jobKey) {
        jobKey = _jobKey(a);
        bytes32 cA = _commitment(jobKey, pa, ANSWER, _saltA(jobKey));
        bytes32 cB = _commitment(jobKey, pb, hB, _saltB(jobKey));
        bytes memory revealSig = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, hB, _saltB(jobKey), cA));
        bytes memory commitSigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cB));
        bytes memory commitSigA = _sig(aPk, _commitDigest(jobKey, pa, PRICE_A, cA));
        vm.prank(pb);
        ws.postReveal(a, PRICE_B, hB, _saltB(jobKey), PRICE_A, cA, revealSig, commitSigB, commitSigA);
    }

    function _postTrusted(WorkSettlement.Settlement memory s, bytes32 hA, bytes32 hB) internal {
        bytes32 jobKey = _jobKey(s.auth);
        ws.postTrustedAnswer(
            s.auth,
            s.priceTrusted,
            _commitment(jobKey, pa, hA == bytes32(0) ? HIDDEN : hA, _saltA(jobKey)),
            _commitment(jobKey, pb, hB == bytes32(0) ? HIDDEN : hB, _saltB(jobKey)),
            s.trustedHash,
            s.trustedSig
        );
    }

    function test_Evidence_PostedRevealCannotBeClaimedMissing() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _postRevealB(a, ANSWER);
        bytes32 cB = _commitment(jobKey, pb, ANSWER, _saltB(jobKey));
        (bytes32 postedA, bytes32 postedB,, bytes32 postedT) = ws.postedEvidence(jobKey);
        assertEq(postedA, bytes32(0));
        assertEq(postedB, cB);
        assertEq(postedT, bytes32(0));
        _afterRevealDeadline();
        // The submitter pretends B never revealed. (A committed to ANSWER, as in the posted reveal.)
        WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
        s.answerHashB = 0;
        s.saltB = 0;
        s.commitmentB = cB;
        s.sigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cB));
        s.priceTrusted = PRICE_T;
        s.trustedHash = OTHER;
        s.trustedSig = _sig(tPk, _trustedDigest(jobKey, PRICE_T, _commitment(jobKey, pa, ANSWER, s.saltA), cB, OTHER));
        _expectReject(s, WorkSettlement.Reason.EvidenceContradicts);
        // The same pretence without a trusted answer, as soon as Unresolved is possible.
        _afterTrustedWindow();
        s.priceTrusted = 0;
        s.trustedHash = 0;
        s.trustedSig = "";
        _expectReject(s, WorkSettlement.Reason.EvidenceContradicts);
        // With B's reveal the job settles as the agreement it is.
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        assertEq(_credit(pb), NET_B);
        // The slots can be freed afterwards by anyone.
        ws.clearEvidence(a);
        (, postedB,,) = ws.postedEvidence(jobKey);
        assertEq(postedB, bytes32(0));
    }

    function test_Evidence_PostedRevealUsedInSettlement() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _postRevealB(a, OTHER);
        _afterRevealDeadline();
        // A did not reveal (and committed to ANSWER, the commitment B's posted reveal names).
        WorkSettlement.Settlement memory s;
        s.auth = a;
        s.callerSig = _sig(callerPk, _digest(jobKey));
        bytes32 cA = _commitment(jobKey, pa, ANSWER, _saltA(jobKey));
        bytes32 cB = _commitment(jobKey, pb, OTHER, _saltB(jobKey));
        s.priceA = PRICE_A;
        s.commitmentA = cA;
        s.sigA = _sig(aPk, _commitDigest(jobKey, pa, PRICE_A, cA));
        s.priceB = PRICE_B;
        s.answerHashB = OTHER;
        s.saltB = _saltB(jobKey);
        s.sigB = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, OTHER, s.saltB, cA));
        s.priceTrusted = PRICE_T;
        s.trustedHash = OTHER;
        s.trustedSig = _sig(tPk, _trustedDigest(jobKey, PRICE_T, cA, cB, OTHER));
        ws.settle(s);
        assertEq(_credit(pb), NET_B);
    }

    function test_Evidence_Guards() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        bytes32 cA = _commitment(jobKey, pa, ANSWER, _saltA(jobKey));
        bytes32 cB = _commitment(jobKey, pb, ANSWER, _saltB(jobKey));
        bytes memory revealSig = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, ANSWER, _saltB(jobKey), cA));
        bytes memory commitSigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cB));
        bytes memory commitSigA = _sig(aPk, _commitDigest(jobKey, pa, PRICE_A, cA));
        vm.expectRevert(WorkSettlement.NotAProvider.selector);
        ws.postReveal(a, PRICE_B, ANSWER, _saltB(jobKey), PRICE_A, cA, revealSig, commitSigB, commitSigA);
        vm.startPrank(pb);
        // A reveal bound to a commitment the counterparty never signed cannot be posted.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(
            a, PRICE_B, ANSWER, _saltB(jobKey), PRICE_A, bytes32("made up"), revealSig, commitSigB, commitSigA
        );
        // Neither can a reveal of another answer or salt than the signed commitment opens ...
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(a, PRICE_B, OTHER, _saltB(jobKey), PRICE_A, cA, revealSig, commitSigB, commitSigA);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(a, PRICE_B, ANSWER, bytes32("other salt"), PRICE_A, cA, revealSig, commitSigB, commitSigA);
        // ... or one without the provider's own commit signature (the counterparty's does not do).
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(a, PRICE_B, ANSWER, _saltB(jobKey), PRICE_A, cA, revealSig, commitSigA, commitSigA);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(a, PRICE_B, bytes32(0), _saltB(jobKey), PRICE_A, cA, revealSig, commitSigB, commitSigA);
        vm.warp(revealDeadline);
        vm.expectRevert(WorkSettlement.RevealDeadlinePassed.selector);
        ws.postReveal(a, PRICE_B, ANSWER, _saltB(jobKey), PRICE_A, cA, revealSig, commitSigB, commitSigA);
        vm.stopPrank();
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.clearEvidence(a);
    }

    // ------------------------------------------------------------------------------------------
    // Encoding pins
    // ------------------------------------------------------------------------------------------

    function test_Encoding_ContractHashesEqualIndependentOnes() public view {
        WorkSettlement.JobAuthorization memory a = _auth(42);
        bytes32 jobKey = _jobKey(a);
        assertEq(ws.domainSeparator(), _domain());
        assertEq(ws.hashJobAuthorization(a), jobKey);
        assertEq(ws.authorizationDigest(a), _digest(jobKey));
        assertEq(ws.commitmentOf(jobKey, pa, ANSWER, bytes32("s")), _commitment(jobKey, pa, ANSWER, bytes32("s")));
        assertEq(ws.commitDigest(jobKey, pa, 7, bytes32("c")), _commitDigest(jobKey, pa, 7, bytes32("c")));
        assertEq(
            ws.revealDigest(jobKey, pa, 7, ANSWER, bytes32("s"), bytes32("c")),
            _revealDigest(jobKey, pa, 7, ANSWER, bytes32("s"), bytes32("c"))
        );
        assertEq(
            ws.trustedDigest(jobKey, 7, bytes32("a"), bytes32("b"), ANSWER),
            _trustedDigest(jobKey, 7, bytes32("a"), bytes32("b"), ANSWER)
        );
    }

    function test_Encoding_StorageNamespace() public pure {
        bytes32 expected = keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.WorkSettlement")) - 1))
            & ~bytes32(uint256(0xff));
        assertEq(expected, 0x8e0b2be745d3d755b86f928c47e651356f2b7a54d0c9f17d1e4c1d7bd349e000);
    }

    function test_Encoding_ConfigAndAccountAreOneSlotEach() public {
        bytes32 base = 0x8e0b2be745d3d755b86f928c47e651356f2b7a54d0c9f17d1e4c1d7bd349e000;
        vm.startPrank(owner);
        ws.setPaused(true);
        ws.setFlatFee(9_999);
        ws.setCaps(7, 11);
        vm.stopPrank();
        uint256 cfg = uint256(vm.load(address(ws), base));
        assertEq(address(uint160(cfg)), treasury);
        assertEq(uint16(cfg >> 160), FEE_BPS);
        assertEq(uint32(cfg >> 176), TRUSTED_WINDOW);
        assertEq(uint8(cfg >> 208), 1);
        assertEq(uint16(cfg >> 216), 9_999);
        assertEq(cfg >> 232, 0);
        // Appended: the total of credits per token (slot 8) and the caps (slot 9, two uint128).
        assertEq(uint256(vm.load(address(ws), keccak256(abi.encode(address(token), uint256(base) + 8)))), FUNDING);
        assertEq(uint256(vm.load(address(ws), bytes32(uint256(base) + 9))), 7 | (uint256(11) << 128));
        vm.prank(caller);
        ws.lock(address(token), expiry);
        bytes32 slot = keccak256(abi.encode(caller, keccak256(abi.encode(address(token), uint256(base) + 1))));
        uint256 acct = uint256(vm.load(address(ws), slot));
        assertEq(uint208(acct), FUNDING);
        assertEq(acct >> 208, expiry);
    }
}

import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";

contract ProxyShim is ERC1967Proxy {
    constructor(address impl, bytes memory data) ERC1967Proxy(impl, data) {}
}

library stdStorageHelpers {}
