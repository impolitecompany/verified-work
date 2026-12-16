// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {WorkSettlement} from "../src/WorkSettlement.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev The middle rung: outcomes with exact balances, the MidAnswer signature, and the time and evidence
 *      rules for the mid and the trusted answer together. Jobs here name the fixture's mid provider
 *      (`_authMid`); every other test file uses jobs without one.
 *
 *      Fixture answers: ANSWER, OTHER, THIRD. Prices A 10,000, B 12,345, mid 30,001, trusted 100,000;
 *      fee 200 bps, so half fees are 100, 123, 300 and 1,000.
 */
contract LadderTest is SettlementTest {
    uint256 internal constant FLAG_A_REVEALED = 1;
    uint256 internal constant FLAG_B_REVEALED = 2;
    uint256 internal constant FLAG_A_MATCHED = 4;
    uint256 internal constant FLAG_B_MATCHED = 8;
    uint256 internal constant FLAG_MID_ANSWERED = 16;
    uint256 internal constant FLAG_MID_MATCHED = 32;

    function _result(WorkSettlement.Outcome outcome, uint256 flags, uint256 a, uint256 b, uint256 t, uint256 fee)
        internal
        pure
        returns (uint256)
    {
        return uint256(outcome) | (flags << 8) | (a << 16) | (b << 76) | (t << 136) | (fee << 196);
    }

    function _expectSettled(
        WorkSettlement.Settlement memory s,
        bytes32 finalHash,
        WorkSettlement.Outcome outcome,
        uint256 flags,
        uint256[5] memory paid // A, B, mid, trusted, fee
    ) internal {
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobSettled(
            _jobKey(s.auth),
            caller,
            address(token),
            pa,
            pb,
            s.auth.midProvider,
            tp,
            s.auth.taskClass,
            s.auth.specHash,
            finalHash,
            _result(outcome, flags, paid[0], paid[1], paid[3], paid[4]),
            paid[2],
            0
        );
        ws.settle(s);
        assertEq(_credit(pa), paid[0], "A");
        assertEq(_credit(pb), paid[1], "B");
        assertEq(_credit(mp), paid[2], "mid");
        assertEq(_credit(tp), paid[3], "trusted");
        assertEq(_credit(treasury), paid[4], "treasury");
        assertEq(_credit(caller), FUNDING - paid[0] - paid[1] - paid[2] - paid[3] - paid[4], "caller");
        assertEq(token.balanceOf(address(ws)), FUNDING, "conservation");
        assertTrue(ws.isNonceUsed(caller, s.auth.nonce));
    }

    function _postMid(WorkSettlement.Settlement memory s, bytes32 hA, bytes32 hB) internal {
        (bytes32 cA, bytes32 cB) = _commitments(s.auth, hA, hB);
        ws.postMidAnswer(s.auth, s.priceMid, cA, cB, s.midHash, s.midSig);
    }

    function _postTrusted(WorkSettlement.Settlement memory s, bytes32 hA, bytes32 hB) internal {
        (bytes32 cA, bytes32 cB) = _commitments(s.auth, hA, hB);
        ws.postTrustedAnswer(s.auth, s.priceTrusted, cA, cB, s.trustedHash, s.trustedSig);
    }

    // ------------------------------------------------------------------------------------------
    // Outcomes, exact balances
    // ------------------------------------------------------------------------------------------

    function test_MidDecided_MatchesA_PaysMidAndA() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, ANSWER, 0),
            ANSWER,
            WorkSettlement.Outcome.MidDecided,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_A_MATCHED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [NET_A, 0, NET_M, 0, 200 + 600]
        );
    }

    function test_MidDecided_MatchesB_PaysMidAndB() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, OTHER, 0),
            OTHER,
            WorkSettlement.Outcome.MidDecided,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_B_MATCHED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [0, NET_B, NET_M, 0, 246 + 600]
        );
    }

    function test_MidDecided_NeedsNoWaitingWhenBothRevealed() public view {
        // setUp leaves the clock an hour before revealDeadline; the two tests above ran there.
        assertLt(block.timestamp, revealDeadline);
    }

    function test_MidDecided_OneRevealMissing_OnlyFromRevealDeadline() public {
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), ANSWER, 0, ANSWER, 0);
        vm.warp(revealDeadline - 1);
        _expectReject(s, WorkSettlement.Reason.RevealDeadlineNotReached);
        _afterRevealDeadline();
        _expectSettled(
            s,
            ANSWER,
            WorkSettlement.Outcome.MidDecided,
            FLAG_A_REVEALED | FLAG_A_MATCHED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [NET_A, 0, NET_M, 0, 200 + 600]
        );
    }

    function test_Escalated_MidMatchesNeither_TrustedSidesWithA() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, THIRD, ANSWER),
            ANSWER,
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_A_MATCHED | FLAG_MID_ANSWERED,
            [NET_A, 0, 0, NET_T, 200 + 2000]
        );
    }

    function test_Escalated_MidMatchesNeither_TrustedSidesWithMid() public {
        // Both low-cost answers were wrong and the mid provider was right: it is paid with the trusted one.
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, THIRD, THIRD),
            THIRD,
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [0, 0, NET_M, NET_T, 600 + 2000]
        );
    }

    function test_Escalated_MidMatchesNeither_TrustedMatchesNobody() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, THIRD, keccak256("fourth")),
            keccak256("fourth"),
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_MID_ANSWERED,
            [0, 0, 0, NET_T, 2000]
        );
    }

    function test_Escalated_TrustedCarriedWithAMatchingMid_TrustedDecides_AllThreePaidWhenTheyAgree() public {
        // The most a job can cost: trusted, mid and one low-cost provider. With B as the one: the budget.
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), ANSWER, OTHER, OTHER, OTHER);
        _expectSettled(
            s,
            OTHER,
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_B_MATCHED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [0, NET_B, NET_M, NET_T, 246 + 600 + 2000]
        );
        assertEq(FUNDING - _credit(caller), BUDGET_MID);
    }

    function test_Escalated_TrustedOverridesAMatchingMid() public {
        // Mid sided with A, the trusted provider with B: the higher rung decides, mid and A are unpaid.
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, ANSWER, OTHER),
            OTHER,
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_B_MATCHED | FLAG_MID_ANSWERED,
            [0, NET_B, 0, NET_T, 246 + 2000]
        );
    }

    function test_Escalated_NoMidAnswer_AsWithoutAMidProvider() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, 0, ANSWER),
            ANSWER,
            WorkSettlement.Outcome.Escalated,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_A_MATCHED,
            [NET_A, 0, 0, NET_T, 200 + 2000]
        );
    }

    function test_Agreed_OnAJobWithAMidProvider_PaysOnlyAAndB() public {
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, ANSWER, 0, 0),
            ANSWER,
            WorkSettlement.Outcome.Agreed,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_A_MATCHED | FLAG_B_MATCHED,
            [NET_A, NET_B, 0, 0, 200 + 246]
        );
    }

    function test_Agreed_RejectsAMidOrTrustedAnswer() public {
        _expectReject(_buildMid(_authMid(0), ANSWER, ANSWER, ANSWER, 0), WorkSettlement.Reason.UnneededMidAnswer);
        _expectReject(_buildMid(_authMid(0), ANSWER, ANSWER, 0, ANSWER), WorkSettlement.Reason.UnneededTrustedAnswer);
        _expectReject(_buildMid(_authMid(0), ANSWER, ANSWER, ANSWER, ANSWER), WorkSettlement.Reason.UnneededMidAnswer);
    }

    function test_Unresolved_WithANonMatchingMidAnswer_NobodyPaid() public {
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), ANSWER, OTHER, THIRD, 0);
        vm.warp(revealDeadline + TRUSTED_WINDOW - 1);
        _expectReject(s, WorkSettlement.Reason.TrustedWindowNotOver);
        _postMid(s, ANSWER, OTHER); // the mid answer must be on record to be carried after the window
        _afterTrustedWindow();
        _expectSettled(
            s,
            bytes32(0),
            WorkSettlement.Outcome.Unresolved,
            FLAG_A_REVEALED | FLAG_B_REVEALED | FLAG_MID_ANSWERED,
            [uint256(0), 0, 0, 0, 0]
        );
    }

    function test_Unresolved_NoAnswersAtAll() public {
        _afterTrustedWindow();
        _expectSettled(
            _buildMid(_authMid(0), ANSWER, OTHER, 0, 0),
            bytes32(0),
            WorkSettlement.Outcome.Unresolved,
            FLAG_A_REVEALED | FLAG_B_REVEALED,
            [uint256(0), 0, 0, 0, 0]
        );
    }

    function test_MidAnswerEqualToAnUnrevealedCommitmentDecidesNothing() public {
        // A committed to HIDDEN and did not reveal. The mid answer is HIDDEN: it equals what A committed
        // to, but only a revealed answer counts as a match.
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), 0, OTHER, HIDDEN, 0);
        _afterRevealDeadline();
        _expectReject(s, WorkSettlement.Reason.TrustedWindowNotOver);
        // The trusted provider decides instead; here it agrees with the mid provider.
        _expectSettled(
            _buildMid(_authMid(0), 0, OTHER, HIDDEN, HIDDEN),
            HIDDEN,
            WorkSettlement.Outcome.Escalated,
            FLAG_B_REVEALED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED,
            [0, 0, NET_M, NET_T, 600 + 2000]
        );
    }

    function test_Batch_MixesAllFourOutcomes() public {
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](4);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0); // no mid provider, agreed
        jobs[1] = _buildMid(_authMid(1), ANSWER, OTHER, ANSWER, 0); // mid-decided
        jobs[2] = _buildMid(_authMid(2), ANSWER, OTHER, THIRD, OTHER); // escalated past a non-matching mid
        jobs[3] = _build(_auth(3), ANSWER, OTHER, ANSWER); // no mid provider, escalated
        ws.settleBatch(jobs, true);
        assertEq(_credit(pa), 3 * NET_A);
        assertEq(_credit(pb), 2 * NET_B);
        assertEq(_credit(mp), NET_M);
        assertEq(_credit(tp), 2 * NET_T);
        assertEq(_credit(treasury), (200 + 246) + (200 + 600) + (246 + 2000) + (200 + 2000));
        assertEq(_credit(caller) + _credit(pa) + _credit(pb) + _credit(mp) + _credit(tp) + _credit(treasury), FUNDING);
    }

    function testFuzz_MidFeeIdentities(uint56 priceM, uint56 priceT, uint16 feeBps, uint8 shape) public {
        feeBps = uint16(bound(feeBps, 0, 2000));
        vm.prank(owner);
        ws.setFeeBps(feeBps);
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.maxPriceMid = priceM;
        a.maxPriceTrusted = priceT;
        a.maxFeeBps = 2000;
        a.budget = type(uint256).max;
        token.mint(caller, uint256(type(uint64).max));
        vm.startPrank(caller);
        token.approve(address(ws), type(uint256).max);
        ws.deposit(address(token), uint256(type(uint64).max));
        vm.stopPrank();
        uint256 funded = _credit(caller);
        // shape 0: mid decides for A. 1: trusted decides, mid agrees. 2: trusted decides, mid does not.
        shape = shape % 3;
        bytes32 hM = shape == 2 ? THIRD : ANSWER;
        bytes32 hT = shape == 0 ? bytes32(0) : ANSWER;
        bytes32 jobKey = _jobKey(a);
        WorkSettlement.Settlement memory s = _build(a, ANSWER, OTHER, 0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        s.priceMid = priceM;
        s.midHash = hM;
        s.midSig = _sig(mPk, _midDigest(jobKey, priceM, cA, cB, hM));
        if (hT != bytes32(0)) {
            s.priceTrusted = priceT;
            s.trustedHash = hT;
            s.trustedSig = _sig(tPk, _trustedDigest(jobKey, priceT, cA, cB, hT));
        }
        ws.settle(s);
        uint256 halfA = PRICE_A * feeBps / 20000;
        uint256 halfM = shape == 2 ? 0 : uint256(priceM) * feeBps / 20000;
        uint256 halfT = shape == 0 ? 0 : uint256(priceT) * feeBps / 20000;
        uint256 paidM = shape == 2 ? 0 : priceM - halfM;
        uint256 paidT = shape == 0 ? 0 : priceT - halfT;
        assertEq(_credit(pa), PRICE_A - halfA);
        assertEq(_credit(pb), 0);
        assertEq(_credit(mp), paidM);
        assertEq(_credit(tp), paidT);
        assertEq(_credit(treasury), 2 * (halfA + halfM + halfT));
        // Caller charged price + half for every payee; credits moved sum to zero.
        assertEq(
            funded - _credit(caller),
            (PRICE_A + halfA) + (shape == 2 ? 0 : priceM + halfM) + (shape == 0 ? 0 : priceT + halfT)
        );
        assertEq(_credit(caller) + _credit(pa) + _credit(mp) + _credit(tp) + _credit(treasury), funded);
    }

    // ------------------------------------------------------------------------------------------
    // Caps, parties, allowlist
    // ------------------------------------------------------------------------------------------

    function test_Mid_PriceAboveMaxRejected() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.maxPriceMid = PRICE_M - 1;
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.PriceAboveMax);
    }

    function test_Mid_BudgetCoversTheMidPayment() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.budget = CHARGE_A + CHARGE_M - 1;
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.OverBudget);
        a.budget = CHARGE_A + CHARGE_M;
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, 0));
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_M);
    }

    function test_Mid_InsufficientCreditRejected() public {
        vm.prank(caller);
        ws.withdraw(address(token), FUNDING - (CHARGE_A + CHARGE_M) + 1, caller);
        _expectReject(_buildMid(_authMid(0), ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.InsufficientCredit);
    }

    function test_Mid_MustDifferFromEveryOtherParty() public {
        address[4] memory others = [caller, pa, pb, tp];
        for (uint256 i; i < others.length; ++i) {
            WorkSettlement.JobAuthorization memory a = _authMid(i);
            a.midProvider = others[i];
            _expectReject(_buildMid(a, ANSWER, OTHER, 0, ANSWER), WorkSettlement.Reason.PartiesNotDistinct);
        }
    }

    function test_Mid_NotAllowlistedRejected() public {
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), ANSWER, OTHER, ANSWER, 0);
        vm.prank(owner);
        ws.setMidProvider(mp, false);
        assertFalse(ws.isMidProvider(mp));
        _expectReject(s, WorkSettlement.Reason.MidProviderNotAllowed);
        // Being allowlisted as a trusted provider does not make an address a mid provider ...
        vm.prank(owner);
        ws.setTrustedProvider(mp, true);
        _expectReject(s, WorkSettlement.Reason.MidProviderNotAllowed);
        // ... nor the other way round.
        WorkSettlement.JobAuthorization memory a = _authMid(1);
        a.trustedProvider = stranger;
        vm.prank(owner);
        ws.setMidProvider(stranger, true);
        _expectReject(
            _buildWith(a, ANSWER, OTHER, ANSWER, callerPk, aPk, bPk, strangerPk),
            WorkSettlement.Reason.TrustedProviderNotAllowed
        );
        vm.prank(owner);
        ws.setMidProvider(mp, true);
        ws.settle(s);
        assertEq(_credit(mp), NET_M);
    }

    function test_Mid_OnlyOwnerSetsTheAllowlist() public {
        vm.expectRevert();
        ws.setMidProvider(stranger, true);
        vm.prank(owner);
        vm.expectRevert(WorkSettlement.ZeroAddress.selector);
        ws.setMidProvider(address(0), true);
    }

    function test_Mid_AnswerOnAJobWithoutAMidProviderRejected() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        WorkSettlement.Settlement memory s = _build(a, ANSWER, OTHER, 0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        s.priceMid = 0;
        s.midHash = ANSWER;
        s.midSig = _sig(mPk, _midDigest(_jobKey(a), 0, cA, cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.NoMidProvider);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, 0, cA, cB, ANSWER, s.midSig);
    }

    // ------------------------------------------------------------------------------------------
    // The MidAnswer signature
    // ------------------------------------------------------------------------------------------

    function test_MidSignature_WrongSigner() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        uint256[5] memory keys = [strangerPk, callerPk, aPk, bPk, tPk];
        for (uint256 i; i < keys.length; ++i) {
            WorkSettlement.Settlement memory s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
            s.midSig = _sig(keys[i], _midDigest(_jobKey(a), PRICE_M, cA, cB, ANSWER));
            _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        }
    }

    function test_MidSignature_EveryTamperedFieldRejected() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        WorkSettlement.Settlement memory s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        // price: signed for another price than the one settled
        s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M - 1, cA, cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // answerHash: signed OTHER, settled as ANSWER
        s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M, cA, cB, OTHER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // commitments: swapped, and each one replaced
        s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M, cB, cA, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M, bytes32("x"), cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M, cA, bytes32("x"), ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // jobKey: an answer for another job of the same caller
        s.midSig = _sig(mPk, _midDigest(_jobKey(_authMid(1)), PRICE_M, cA, cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // the settled price differs from the signed one
        s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        s.priceMid = PRICE_M - 1;
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // garbage and empty
        s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        s.midSig = "";
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        s.midSig = new bytes(65);
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // and the untouched one settles
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, 0));
    }

    function test_MidSignature_CompactFormAccepted() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        WorkSettlement.Settlement memory s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        s.midSig = _sigCompact(mPk, _midDigest(_jobKey(a), PRICE_M, cA, cB, ANSWER));
        ws.settle(s);
        assertEq(_credit(mp), NET_M);
    }

    function test_MidAndTrustedAnswersAreNotInterchangeable() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        // 1. The two answers of a full escalation with their signatures swapped.
        WorkSettlement.Settlement memory s = _buildMid(a, ANSWER, OTHER, THIRD, ANSWER);
        (s.midSig, s.trustedSig) = (s.trustedSig, s.midSig);
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // 2. The whole answers swapped: the trusted provider's answer in the mid slot and the reverse.
        s = _buildMid(a, ANSWER, OTHER, THIRD, ANSWER);
        (s.priceMid, s.priceTrusted) = (s.priceTrusted, s.priceMid);
        (s.midHash, s.trustedHash) = (s.trustedHash, s.midHash);
        (s.midSig, s.trustedSig) = (s.trustedSig, s.midSig);
        _expectReject(s, WorkSettlement.Reason.PriceAboveMax);
        // 3. Same fields, same price, same signer, only the message type differs: a TrustedAnswer signed
        //    by the mid key is not a MidAnswer ...
        s = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        s.midSig = _sig(mPk, _trustedDigest(jobKey, PRICE_M, cA, cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadMidSignature);
        // ... and a MidAnswer signed by the trusted key is not a TrustedAnswer.
        s = _buildMid(a, ANSWER, OTHER, 0, ANSWER);
        s.trustedSig = _sig(tPk, _midDigest(jobKey, PRICE_T, cA, cB, ANSWER));
        _expectReject(s, WorkSettlement.Reason.BadTrustedSignature);
        // 4. The same in the posting functions.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cA, cB, ANSWER, _sig(mPk, _trustedDigest(jobKey, PRICE_M, cA, cB, ANSWER)));
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postTrustedAnswer(a, PRICE_T, cA, cB, ANSWER, _sig(tPk, _midDigest(jobKey, PRICE_T, cA, cB, ANSWER)));
        assertTrue(ws.MID_ANSWER_TYPEHASH() != ws.TRUSTED_ANSWER_TYPEHASH());
    }

    function test_MidAnswerDigestMatchesTheContract() public view {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        assertEq(ws.midDigest(_jobKey(a), PRICE_M, cA, cB, ANSWER), _midDigest(_jobKey(a), PRICE_M, cA, cB, ANSWER));
        assertEq(ws.hashJobAuthorization(a), _jobKey(a));
        assertEq(ws.domainSeparator(), _domain());
    }

    function test_SignaturesOfDomainVersion1AreRejected() public {
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        bytes32 oldDomain = keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("WorkSettlement"),
                keccak256("1"),
                block.chainid,
                address(ws)
            )
        );
        s.callerSig = _sig(callerPk, keccak256(abi.encodePacked("\x19\x01", oldDomain, _jobKey(s.auth))));
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
    }

    // ------------------------------------------------------------------------------------------
    // Time and evidence
    // ------------------------------------------------------------------------------------------

    function test_Time_MidAnswerAfterTheWindowOnlyIfPosted() public {
        WorkSettlement.Settlement memory s = _buildMid(_authMid(0), ANSWER, OTHER, ANSWER, 0);
        // Up to the last second of the window a mid answer needs no posting.
        vm.warp(revealDeadline + TRUSTED_WINDOW - 1);
        uint256 snapshot = vm.snapshotState();
        ws.settle(s);
        vm.revertToState(snapshot);
        // From the end of the window on it is late, and cannot be posted any more.
        _afterTrustedWindow();
        _expectReject(s, WorkSettlement.Reason.MidAnswerLate);
        (bytes32 cA, bytes32 cB) = _commitments(s.auth, ANSWER, OTHER);
        vm.expectRevert(WorkSettlement.TrustedWindowPassed.selector);
        ws.postMidAnswer(s.auth, PRICE_M, cA, cB, ANSWER, s.midSig);
        // Posted in time, it settles until expiry.
        vm.revertToState(snapshot);
        vm.prank(stranger);
        ws.postMidAnswer(s.auth, PRICE_M, cA, cB, ANSWER, s.midSig);
        vm.warp(expiry - 1);
        ws.settle(s);
        assertEq(_credit(mp), NET_M);
        assertEq(_credit(pa), NET_A);
    }

    function test_Omission_PostedMatchingMidAnswerCannotBeLeftOutToGoToTheTrustedProvider() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postMid(_buildMid(a, ANSWER, OTHER, ANSWER, 0), ANSWER, OTHER);
        // The settler leaves the mid answer out and presents a trusted answer that sides with B.
        _expectReject(_buildMid(a, ANSWER, OTHER, 0, OTHER), WorkSettlement.Reason.MidAnswerPosted);
        // It may add the trusted answer, which then decides; the mid provider is in the settlement and
        // is paid exactly when it agrees with the final answer.
        uint256 snapshot = vm.snapshotState();
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, ANSWER));
        assertEq(_credit(mp), NET_M);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(tp), NET_T);
        vm.revertToState(snapshot);
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, OTHER));
        assertEq(_credit(mp), 0);
        assertEq(_credit(pb), NET_B);
    }

    function test_Omission_UnpostedMidAnswerCanBeLeftOut() public {
        // Signatures carry no time: an answer that was not posted cannot be told from one that never
        // existed. The mid provider's protection is postMidAnswer (previous test).
        ws.settle(_buildMid(_authMid(0), ANSWER, OTHER, 0, ANSWER));
        assertEq(_credit(mp), 0);
    }

    function test_Omission_PostedMatchingMidAnswerBlocksUnresolved() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        WorkSettlement.Settlement memory decided = _buildMid(a, ANSWER, OTHER, ANSWER, 0);
        _postMid(decided, ANSWER, OTHER);
        _afterTrustedWindow();
        // Left out: rejected. Other commitments (the settler hides reveals): rejected too.
        _expectReject(_buildMid(a, ANSWER, OTHER, 0, 0), WorkSettlement.Reason.MidAnswerPosted);
        _expectReject(_buildMid(a, 0, 0, 0, 0), WorkSettlement.Reason.MidAnswerPosted);
        _expectReject(_buildMid(a, ANSWER, 0, 0, 0), WorkSettlement.Reason.MidAnswerPosted);
        // Carried, it decides: the job is not unresolved.
        ws.settle(decided);
        assertEq(_credit(mp), NET_M);
        assertEq(_credit(pa), NET_A);
    }

    function test_Omission_TrustedAnswerLeftOutAfterANonMatchingMidAnswer() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        WorkSettlement.Settlement memory full = _buildMid(a, ANSWER, OTHER, THIRD, ANSWER);
        // Before the window ends there is no Unresolved at all.
        _expectReject(_buildMid(a, ANSWER, OTHER, THIRD, 0), WorkSettlement.Reason.TrustedWindowNotOver);
        // The trusted provider (or anyone holding its answer) and the mid provider put theirs on record.
        _postTrusted(full, ANSWER, OTHER);
        _postMid(full, ANSWER, OTHER);
        _afterTrustedWindow();
        _expectReject(_buildMid(a, ANSWER, OTHER, THIRD, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        _expectReject(_buildMid(a, ANSWER, OTHER, 0, 0), WorkSettlement.Reason.MidAnswerPosted);
        ws.settle(full);
        assertEq(_credit(tp), NET_T);
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(mp), 0);
    }

    function test_Omission_PostedTrustedAnswerCannotBeLeftOutForAMidDecision() public {
        // The trusted provider answered (for B) and posted. A mid answer for A exists as well.
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postTrusted(_buildMid(a, ANSWER, OTHER, 0, OTHER), ANSWER, OTHER);
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, OTHER));
        assertEq(_credit(tp), NET_T);
        assertEq(_credit(pb), NET_B);
        assertEq(_credit(pa) + _credit(mp), 0);
    }

    function test_Evidence_AnotherAnswerThanTheOneOnRecordRejected() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postMid(_buildMid(a, ANSWER, OTHER, ANSWER, 0), ANSWER, OTHER);
        _postTrusted(_buildMid(a, ANSWER, OTHER, 0, ANSWER), ANSWER, OTHER);
        // A second mid answer (for B) by the same key, and a second trusted answer, both unposted.
        _expectReject(_buildMid(a, ANSWER, OTHER, OTHER, ANSWER), WorkSettlement.Reason.MidAnswerPosted);
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, OTHER), WorkSettlement.Reason.TrustedAnswerPosted);
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, ANSWER));
    }

    function test_Evidence_AgreedSettlementIgnoresAnswersOnRecord() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postMid(_buildMid(a, ANSWER, OTHER, ANSWER, 0), ANSWER, OTHER);
        _postTrusted(_buildMid(a, ANSWER, OTHER, 0, OTHER), ANSWER, OTHER);
        vm.warp(expiry - 1);
        ws.settle(_buildMid(a, ANSWER, ANSWER, 0, 0));
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), NET_B);
        assertEq(_credit(mp) + _credit(tp), 0);
    }

    function test_Evidence_LaterPostReplacesEarlierWhileTheWindowIsOpen() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postMid(_buildMid(a, ANSWER, OTHER, ANSWER, 0), ANSWER, OTHER);
        WorkSettlement.Settlement memory second = _buildMid(a, ANSWER, OTHER, OTHER, 0);
        _postMid(second, ANSWER, OTHER);
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.MidAnswerPosted);
        ws.settle(second);
        assertEq(_credit(pb), NET_B);
    }

    function test_Evidence_PostMidAnswerGuards() public {
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        bytes32 jobKey = _jobKey(a);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, OTHER);
        bytes memory sig = _sig(mPk, _midDigest(jobKey, PRICE_M, cA, cB, ANSWER));
        // Not the mid provider's signature.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cA, cB, ANSWER, _sig(tPk, _midDigest(jobKey, PRICE_M, cA, cB, ANSWER)));
        // Any signed field changed.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M - 1, cA, cB, ANSWER, sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cB, cA, ANSWER, sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cA, cB, OTHER, sig);
        // Zero answer, zero commitment, price above the caller's maximum.
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cA, cB, bytes32(0), sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, bytes32(0), cB, ANSWER, sig);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M + 1, cA, cB, ANSWER, _sig(mPk, _midDigest(jobKey, PRICE_M + 1, cA, cB, ANSWER)));
        // A mid provider that is not allowlisted.
        vm.prank(owner);
        ws.setMidProvider(mp, false);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.postMidAnswer(a, PRICE_M, cA, cB, ANSWER, sig);
        vm.prank(owner);
        ws.setMidProvider(mp, true);
        // A settled job, an expired job.
        uint256 snapshot = vm.snapshotState();
        ws.settle(_buildMid(a, ANSWER, ANSWER, 0, 0));
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.SettlementRejected.selector, jobKey, WorkSettlement.Reason.NonceUsed)
        );
        ws.postMidAnswer(a, PRICE_M, cA, cB, ANSWER, sig);
        vm.revertToState(snapshot);
        WorkSettlement.JobAuthorization memory short = _authMid(1);
        short.expiry = revealDeadline + TRUSTED_WINDOW / 2;
        vm.warp(short.expiry);
        (bytes32 sA, bytes32 sB) = _commitments(short, ANSWER, OTHER);
        bytes memory shortSig = _sig(mPk, _midDigest(_jobKey(short), PRICE_M, sA, sB, ANSWER));
        vm.expectRevert(WorkSettlement.TrustedWindowPassed.selector);
        ws.postMidAnswer(short, PRICE_M, sA, sB, ANSWER, shortSig);
        vm.revertToState(snapshot);
        // Works while settlements are paused, emits the answer, and can be cleared once the job is settled.
        vm.prank(owner);
        ws.setPaused(true);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.MidAnswerPosted(jobKey, mp, PRICE_M, cA, cB, ANSWER, sig);
        ws.postMidAnswer(a, PRICE_M, cA, cB, ANSWER, sig);
        (,, bytes32 postedMid, bytes32 postedTrusted) = ws.postedEvidence(jobKey);
        assertTrue(postedMid != bytes32(0));
        assertEq(postedTrusted, bytes32(0));
        vm.prank(owner);
        ws.setPaused(false);
        vm.expectRevert(WorkSettlement.InvalidEvidence.selector);
        ws.clearEvidence(a);
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, 0));
        ws.clearEvidence(a);
        (,, postedMid,) = ws.postedEvidence(jobKey);
        assertEq(postedMid, bytes32(0));
    }

    function test_Evidence_ADelistedMidProvidersPostedAnswerStillHasToBeCarried() public {
        // Documented limit: evidence is checked when it is posted. De-listing afterwards makes the
        // answer unusable (the settlement that carries it is rejected) but does not lift the record,
        // so the job settles only as Agreed, or not at all.
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        _postMid(_buildMid(a, ANSWER, OTHER, ANSWER, 0), ANSWER, OTHER);
        vm.prank(owner);
        ws.setMidProvider(mp, false);
        _expectReject(_buildMid(a, ANSWER, OTHER, ANSWER, 0), WorkSettlement.Reason.MidProviderNotAllowed);
        _expectReject(_buildMid(a, ANSWER, OTHER, 0, ANSWER), WorkSettlement.Reason.MidAnswerPosted);
        ws.settle(_buildMid(a, ANSWER, ANSWER, 0, 0));
    }

    function test_DecodeResult_MidFlagsAndOutcome() public view {
        uint256 result = _result(
            WorkSettlement.Outcome.MidDecided, FLAG_A_REVEALED | FLAG_MID_ANSWERED | FLAG_MID_MATCHED, 1, 2, 3, 4
        );
        (WorkSettlement.Outcome outcome, uint8 flags, uint256 a, uint256 b, uint256 t, uint256 fee) =
            ws.decodeResult(result);
        assertEq(uint8(outcome), 3);
        assertEq(flags, 49);
        assertEq(a + b * 10 + t * 100 + fee * 1000, 4321);
    }
}
