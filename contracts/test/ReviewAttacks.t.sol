// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {WorkSettlement} from "../src/WorkSettlement.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev The two review findings on evidence, as tests. Each attack was first written against the
 *      contract as deployed on testnet (commit 951c368), where it succeeded:
 *        - an Unresolved settlement at the end of the trusted window although the trusted provider had
 *          answered in time (settled; nobody paid);
 *        - a trusted answer accepted six hours after its window (settled as Escalated);
 *        - a posted reveal that does not open the poster's signed commitment blocking the settlement
 *          of the genuine run (rejected with EvidenceContradicts).
 */
contract ReviewAttacksTest is SettlementTest {
    function _commitments(bytes32 jobKey, bytes32 hA, bytes32 hB) internal view returns (bytes32 cA, bytes32 cB) {
        cA = _commitment(jobKey, pa, hA == bytes32(0) ? HIDDEN : hA, _saltA(jobKey));
        cB = _commitment(jobKey, pb, hB == bytes32(0) ? HIDDEN : hB, _saltB(jobKey));
    }

    function _post(WorkSettlement.Settlement memory s, bytes32 hA, bytes32 hB) internal {
        (bytes32 cA, bytes32 cB) = _commitments(_jobKey(s.auth), hA, hB);
        ws.postTrustedAnswer(s.auth, s.priceTrusted, cA, cB, s.trustedHash, s.trustedSig);
    }

    // ------------------------------------------------------------------------------------------
    // Finding 1: payment denial by leaving the trusted answer out
    // ------------------------------------------------------------------------------------------

    function test_Finding1_PostedTrustedAnswerBlocksUnresolved() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        WorkSettlement.Settlement memory honest = _build(a, ANSWER, OTHER, ANSWER);
        // One second before the window ends anyone holding the signed answer puts it on record.
        vm.warp(revealDeadline + TRUSTED_WINDOW - 1);
        vm.expectEmit(true, true, true, true, address(ws));
        (bytes32 cA, bytes32 cB) = _commitments(_jobKey(a), ANSWER, OTHER);
        emit WorkSettlement.TrustedAnswerPosted(_jobKey(a), tp, PRICE_T, cA, cB, ANSWER, honest.trustedSig);
        vm.prank(stranger);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, honest.trustedSig);
        // The settler leaves the answer out at the first second Unresolved is possible, and later.
        _afterTrustedWindow();
        _expectReject(_build(a, ANSWER, OTHER, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        vm.warp(expiry - 1);
        _expectReject(_build(a, ANSWER, OTHER, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        // The posted answer still settles, up to expiry: everybody who earned it is paid.
        ws.settle(honest);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), 0);
        assertEq(_credit(tp), NET_T);
    }

    function test_Finding1_UnresolvedCannotDodgeThePostedAnswerWithOtherCommitments() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        WorkSettlement.Settlement memory honest = _build(a, ANSWER, OTHER, ANSWER);
        _post(honest, ANSWER, OTHER);
        _afterTrustedWindow();
        // Both providers also signed commits to something else (or the settler holds their commits and
        // hides the reveals): another pair of commitments than the trusted provider answered over.
        _expectReject(_build(a, 0, 0, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        _expectReject(_build(a, ANSWER, 0, 0), WorkSettlement.Reason.TrustedAnswerPosted);
    }

    function test_Finding1_TrustedAnswerAfterWindowRejectedUnlessPosted() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, OTHER, ANSWER);
        // Up to the last second of the window an answer needs no posting.
        vm.warp(revealDeadline + TRUSTED_WINDOW - 1);
        uint256 snapshot = vm.snapshotState();
        ws.settle(s);
        assertEq(_credit(tp), NET_T);
        vm.revertToState(snapshot);
        // From the end of the window on it is late ...
        _afterTrustedWindow();
        _expectReject(s, WorkSettlement.Reason.TrustedAnswerLate);
        vm.warp(revealDeadline + TRUSTED_WINDOW + 6 hours);
        _expectReject(s, WorkSettlement.Reason.TrustedAnswerLate);
        // ... it cannot be posted any more ...
        vm.expectRevert(WorkSettlement.TrustedWindowPassed.selector);
        ws.postTrustedAnswer(
            s.auth,
            PRICE_T,
            _commitment(_jobKey(s.auth), pa, ANSWER, _saltA(_jobKey(s.auth))),
            _commitment(_jobKey(s.auth), pb, OTHER, _saltB(_jobKey(s.auth))),
            ANSWER,
            s.trustedSig
        );
        // ... and the job is unresolved.
        ws.settle(_build(s.auth, ANSWER, OTHER, 0));
        assertEq(_credit(caller), FUNDING);
    }

    function test_Finding1_OnlyThePostedAnswerCountsAfterTheWindow() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        WorkSettlement.Settlement memory posted = _build(a, ANSWER, OTHER, ANSWER);
        _post(posted, ANSWER, OTHER);
        // A second answer by the same trusted key, never posted.
        WorkSettlement.Settlement memory other = _build(a, ANSWER, OTHER, OTHER);
        // It is rejected before the window ends and after it: the answer on record is the answer.
        _expectReject(other, WorkSettlement.Reason.TrustedAnswerPosted);
        _afterTrustedWindow();
        _expectReject(other, WorkSettlement.Reason.TrustedAnswerPosted);
        ws.settle(posted);
        assertEq(_credit(pa), NET_A);
    }

    function test_Finding1_AgreedSettlementUnaffectedByWindowAndPostedAnswer() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        _post(_build(a, ANSWER, OTHER, ANSWER), ANSWER, OTHER);
        vm.warp(expiry - 1);
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), NET_B);
    }

    function test_Finding1_PostTrustedAnswerGuards() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(jobKey, ANSWER, OTHER);
        bytes memory sig = _sig(tPk, _trustedDigest(jobKey, PRICE_T, cA, cB, ANSWER));
        // Not the trusted provider's signature.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(
            a, PRICE_T, cA, cB, ANSWER, _sig(strangerPk, _trustedDigest(jobKey, PRICE_T, cA, cB, ANSWER))
        );
        // Any signed field changed.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T - 1, cA, cB, ANSWER, sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T, cB, cA, ANSWER, sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, OTHER, sig);
        // Zero answer, price above the caller's maximum.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, bytes32(0), sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(
            a, PRICE_T + 1, cA, cB, ANSWER, _sig(tPk, _trustedDigest(jobKey, PRICE_T + 1, cA, cB, ANSWER))
        );
        // A trusted provider that is not allowlisted.
        vm.prank(owner);
        ws.setTrustedProvider(tp, false);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, sig);
        vm.prank(owner);
        ws.setTrustedProvider(tp, true);
        // A settled job.
        uint256 snapshot = vm.snapshotState();
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.SettlementRejected.selector, jobKey, WorkSettlement.Reason.NonceUsed)
        );
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, sig);
        vm.revertToState(snapshot);
        // Works, also while settlements are paused, and can be cleared once the job is settled.
        vm.prank(owner);
        ws.setPaused(true);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, sig);
        (,,, bytes32 postedT) = ws.postedEvidence(jobKey);
        assertTrue(postedT != bytes32(0));
        vm.prank(owner);
        ws.setPaused(false);
        ws.settle(_build(a, ANSWER, OTHER, ANSWER));
        ws.clearEvidence(a);
        (,,, postedT) = ws.postedEvidence(jobKey);
        assertEq(postedT, bytes32(0));
    }

    function test_Finding1_ExpiryBoundsEverything() public {
        // A job whose expiry falls inside the trusted window: nothing can be posted or settled after it.
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.expiry = revealDeadline + TRUSTED_WINDOW / 2;
        WorkSettlement.Settlement memory s = _build(a, ANSWER, OTHER, ANSWER);
        (bytes32 cA, bytes32 cB) = _commitments(_jobKey(a), ANSWER, OTHER);
        vm.warp(a.expiry);
        vm.expectRevert(WorkSettlement.TrustedWindowPassed.selector);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, s.trustedSig);
        _expectReject(s, WorkSettlement.Reason.Expired);
    }

    // ------------------------------------------------------------------------------------------
    // Finding 2: posted reveal not bound to the poster's own commitment
    // ------------------------------------------------------------------------------------------

    function test_Finding2_RevealOfAnotherCommitmentNeedsItsOwnCommitSignature() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(jobKey, ANSWER, 0);
        // B signed a commit to HIDDEN. It tries to post a reveal of OTHER with that commit signature.
        bytes memory genuineCommitSigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cB));
        bytes memory revealSig = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, OTHER, _saltB(jobKey), cA));
        bytes memory commitSigA = _sig(aPk, _commitDigest(jobKey, pa, PRICE_A, cA));
        vm.prank(pb);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postReveal(a, PRICE_B, OTHER, _saltB(jobKey), PRICE_A, cA, revealSig, genuineCommitSigB, commitSigA);
    }

    function test_Finding2_PostedRevealOfAnotherCommitmentDoesNotBlockSettlement() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        // The genuine run: A reveals ANSWER, B committed (to HIDDEN) and never reveals, trusted says ANSWER.
        WorkSettlement.Settlement memory s = _build(a, ANSWER, 0, ANSWER);
        // B signs a second commit, to OTHER, and posts the reveal of that one.
        (bytes32 cA,) = _commitments(jobKey, ANSWER, 0);
        bytes32 cOther = _commitment(jobKey, pb, OTHER, _saltB(jobKey));
        bytes memory revealSig = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, OTHER, _saltB(jobKey), cA));
        bytes memory secondCommitSigB = _sig(bPk, _commitDigest(jobKey, pb, PRICE_B, cOther));
        bytes memory commitSigA = _sig(aPk, _commitDigest(jobKey, pa, PRICE_A, cA));
        vm.prank(pb);
        ws.postReveal(a, PRICE_B, OTHER, _saltB(jobKey), PRICE_A, cA, revealSig, secondCommitSigB, commitSigA);
        (, bytes32 postedB,,) = ws.postedEvidence(jobKey);
        assertEq(postedB, cOther);
        _afterRevealDeadline();
        // The evidence is about another commitment than the one this settlement uses for B: ignored.
        ws.settle(s);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), 0);
        assertEq(_credit(tp), NET_T);
    }

    function test_Finding2_PostedRevealCannotMarkAnotherAnswerAsRevealed() public {
        // Posting never makes a provider count as revealed: settlement takes reveals from its own
        // calldata only, and a reveal of the second commitment contradicts what A and the trusted
        // provider signed.
        WorkSettlement.JobAuthorization memory a = _auth(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(jobKey, ANSWER, 0);
        WorkSettlement.Settlement memory s = _build(a, ANSWER, 0, ANSWER);
        s.answerHashB = OTHER;
        s.saltB = _saltB(jobKey);
        s.commitmentB = 0;
        s.sigB = _sig(bPk, _revealDigest(jobKey, pb, PRICE_B, OTHER, s.saltB, cA));
        _afterRevealDeadline();
        // A's reveal names cB (B's first commitment), not the commitment this reveal opens.
        _expectReject(s, WorkSettlement.Reason.BadSignatureA);
        assertTrue(cB != _commitment(jobKey, pb, OTHER, s.saltB));
    }
}
