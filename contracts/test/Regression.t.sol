// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Vm} from "forge-std/Vm.sol";
import {AgreementEvaluator} from "../src/AgreementEvaluator.sol";
import {Fixture} from "./AgreementEvaluator.t.sol";

/// @dev Regression tests for the two defects fixed during verification (VERIFICATION.md, F-01 and F-02).
contract RegressionTest is Fixture {
    bytes32 constant ZERO = bytes32(0);
    bytes32 constant OUTCOME_TOPIC = keccak256("Outcome(uint256,address,bytes32,bool,bool)");

    // ------------------------------------------------------------ F-01: zero answer hash

    /// @dev Before the fix two providers revealing bytes32(0) reached Revealed and were both paid.
    function test_Regression_ZeroHashRevealRejected() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, ZERO, ZERO);

        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.EmptyAnswerHash.selector);
        ae.reveal(jobId, ZERO, SALT_A);
        vm.prank(provB);
        vm.expectRevert(AgreementEvaluator.EmptyAnswerHash.selector);
        ae.reveal(jobId, ZERO, SALT_B);

        // Nothing was revealed, so the job is not an agreement and cannot be finalized as one.
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Committed));
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.finalize(jobId);

        // It escalates by time like any job with missing reveals; with a silent trusted provider nobody is paid.
        vm.warp(revealDeadline + TRUSTED_WINDOW);
        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(usdc.balanceOf(provA), 0);
        assertEq(usdc.balanceOf(provB), 0);
        assertEq(usdc.balanceOf(caller), BUDGET);
        _assertConserved(BUDGET);
        // Both failed to reveal: failed records for both, and for the trusted provider.
        assertEq(sink.count(), 3);
        _assertRecord(0, jobId, provA, false, false);
        _assertRecord(1, jobId, provB, false, false);
        _assertRecord(2, jobId, trusted, false, false);
    }

    function test_Regression_ZeroHashTrustedAnswerRejected() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);

        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.EmptyAnswerHash.selector);
        ae.submitTrusted(jobId, ZERO);
        assertFalse(ae.getJob(jobId).trustedAnswered);

        // The rejected call consumed nothing: the trusted provider can still answer properly.
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(trusted), _net(PRICE_T));
        _assertConserved(BUDGET);
    }

    /// @dev A zero trusted hash can no longer "match" a provider that never revealed (its stored hash is zero).
    function test_Regression_ZeroHashCannotMatchAnUnrevealedProvider() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        vm.warp(revealDeadline);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.EmptyAnswerHash.selector);
        ae.submitTrusted(jobId, ZERO);
    }

    function testFuzz_Regression_OnlyZeroIsRejected(bytes32 answerHash, bytes32 salt) public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, answerHash, salt);
        _commit(jobId, provB, HASH_X, SALT_B);
        vm.prank(provA);
        if (answerHash == ZERO) vm.expectRevert(AgreementEvaluator.EmptyAnswerHash.selector);
        ae.reveal(jobId, answerHash, salt);
        assertEq(ae.getJob(jobId).revealed[0], answerHash != ZERO);
    }

    // ------------------------------------------------------------ F-02: outcome on a refunded job

    function _outcomes(Vm.Log[] memory logs) internal view returns (address[] memory who, uint256 n) {
        who = new address[](logs.length);
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].emitter == address(ae) && logs[i].topics[0] == OUTCOME_TOPIC) {
                (bool paid, bool matched) = abi.decode(logs[i].data, (bool, bool));
                assertFalse(paid);
                assertFalse(matched);
                who[n++] = address(uint160(uint256(logs[i].topics[2])));
            }
        }
    }

    /// @dev Mismatch, trusted provider silent. Before the fix A and B each got Outcome(paid=false,
    ///      matchedFinal=false) although nobody could judge their answers.
    function test_Regression_RefundedJob_NoOutcomeForProvidersThatRevealed() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.warp(revealDeadline + TRUSTED_WINDOW);

        vm.recordLogs();
        ae.finalize(jobId);
        (address[] memory who, uint256 n) = _outcomes(vm.getRecordedLogs());

        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(n, 1, "only the trusted provider gets an Outcome event");
        assertEq(who[0], trusted);
        assertEq(sink.count(), 1, "only the trusted provider reaches the reputation sink");
        _assertRecord(0, jobId, trusted, false, false);
        assertEq(usdc.balanceOf(caller), BUDGET);
        _assertConserved(BUDGET);
    }

    /// @dev A revealed, B committed but did not reveal, trusted silent: B and the trusted provider fail, A is not judged.
    function test_Regression_RefundedJob_NonRevealerStillFails() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _reveal(jobId, provA, HASH_X, SALT_A);
        vm.warp(revealDeadline + TRUSTED_WINDOW);

        vm.recordLogs();
        ae.finalize(jobId);
        (address[] memory who, uint256 n) = _outcomes(vm.getRecordedLogs());

        assertEq(n, 2);
        assertEq(who[0], provB);
        assertEq(who[1], trusted);
        assertEq(sink.count(), 2);
        _assertRecord(0, jobId, provB, false, false);
        _assertRecord(1, jobId, trusted, false, false);
    }

    /// @dev Same when the silent provider never even committed, and when it is A instead of B.
    function test_Regression_RefundedJob_NonCommitterStillFails() public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provB, HASH_Y, SALT_B);
        vm.warp(commitDeadline);
        _reveal(jobId, provB, HASH_Y, SALT_B);
        vm.warp(revealDeadline + TRUSTED_WINDOW);
        ae.finalize(jobId);
        assertEq(sink.count(), 2);
        _assertRecord(0, jobId, provA, false, false);
        _assertRecord(1, jobId, trusted, false, false);
    }

    /// @dev The exemption is only for the "nobody could judge" case. When the trusted provider did answer
    ///      but the escrow expired before finalize, the answers were judged and the records say so.
    function test_Regression_ExpiredAfterTrustedAnswer_StillJudged() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        vm.warp(expiredAt);
        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(sink.count(), 3);
        _assertRecord(0, jobId, provA, false, true);
        _assertRecord(1, jobId, provB, false, false);
        _assertRecord(2, jobId, trusted, false, true);
        assertEq(usdc.balanceOf(caller), BUDGET);
    }
}
