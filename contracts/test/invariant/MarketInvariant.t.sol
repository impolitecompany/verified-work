// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {MarketHarness} from "../harness/MarketHarness.sol";

/**
 * @dev Handler-based stateful invariant suite. The handler (test/harness/MarketHarness.sol) drives the real
 *      evaluator, seat, vendored escrow and MockUSDC with several concurrent jobs, six accounts that take
 *      every role, time warps onto and around every deadline, price / fee / treasury changes and
 *      adversarial calls, and compares each call with a reference model.
 *
 *      Default profile: 256 runs x depth 100. `FOUNDRY_PROFILE=deep` raises both (see foundry.toml).
 *      Set INVARIANT_STATS=1 to append per-run call statistics to cache/invariant-stats.csv
 *      (`make fuzz-stats` aggregates them).
 */
contract MarketInvariantTest is Test {
    MarketHarness internal h;

    function setUp() public {
        vm.warp(1_800_000_000);
        h = new MarketHarness();
        targetContract(address(h));

        bytes4[] memory s = new bytes4[](18);
        s[0] = MarketHarness.setPrice.selector;
        s[1] = MarketHarness.setFeeBps.selector;
        s[2] = MarketHarness.setTreasury.selector;
        s[3] = MarketHarness.openJob.selector;
        s[4] = MarketHarness.openJobBad.selector;
        s[5] = MarketHarness.fund.selector;
        s[6] = MarketHarness.commit.selector;
        s[7] = MarketHarness.commitBad.selector;
        s[8] = MarketHarness.reveal.selector;
        s[9] = MarketHarness.revealBad.selector;
        s[10] = MarketHarness.submitTrusted.selector;
        s[11] = MarketHarness.submitTrustedBad.selector;
        s[12] = MarketHarness.finalize.selector;
        s[13] = MarketHarness.claimRefund.selector;
        s[14] = MarketHarness.warp.selector;
        s[15] = MarketHarness.adversary.selector;
        s[16] = MarketHarness.donate.selector;
        s[17] = MarketHarness.advance.selector;
        // advance is listed several times so that jobs are progressed through their whole life often
        bytes4[] memory weighted = new bytes4[](25);
        for (uint256 i = 0; i < 18; i++) {
            weighted[i] = s[i];
        }
        for (uint256 i = 18; i < 24; i++) {
            weighted[i] = MarketHarness.advance.selector;
        }
        weighted[24] = MarketHarness.clientRejectOpen.selector;
        targetSelector(FuzzSelector({addr: address(h), selectors: weighted}));
    }

    /// @dev Every call agreed with the reference model: success / revert, every balance movement of every
    ///      settlement (caller charges + refund == budget, provider receipts + treasury fee == caller
    ///      charges, exact SPEC amounts), nobody paid without a reveal or trusted answer, no cheap provider
    ///      paid on a hash different from the final hash, nobody paid twice, outcome records as specified,
    ///      and no unauthorised call succeeded.
    function invariant_NoModelViolation() public view {
        assertEq(h.violations(), 0, h.firstViolation());
    }

    /// @dev Every job: stored state equals the model, only moved forward, never left a terminal state; the
    ///      fee, price, budget, party and deadline snapshots never changed; budget released at most once;
    ///      refund + receipts + fees == budget once released; the escrow's record agrees.
    function invariant_JobsConsistent() public view {
        assertEq(h.checkAllJobs(), "");
    }

    /// @dev AgreementEvaluator and ProviderSeat hold zero tokens outside a call (beyond unsolicited donations).
    function invariant_EvaluatorAndSeatHoldNothing() public view {
        assertTrue(h.checkZeroBalances(), "evaluator or seat holds tokens");
    }

    /// @dev Token supply is conserved and every token is with an actor, a treasury or the escrow.
    function invariant_SupplyConserved() public view {
        assertTrue(h.checkSupply(), "supply not conserved");
    }

    /// @dev The escrow balance equals the sum of the budgets of the funded, unsettled jobs.
    function invariant_EscrowSolvent() public view {
        assertTrue(h.checkEscrowSolvent(), "escrow balance != locked budgets");
    }

    /// @dev The treasuries together hold exactly the fees of the settled jobs.
    function invariant_TreasuryHoldsExactlyTheFees() public view {
        assertTrue(h.checkTreasuryTotal(), "treasury total != fees");
    }

    /// @dev No job keeps funds locked forever: after all deadlines plus expiry, permissionless calls by
    ///      strangers return every escrowed token.
    function invariant_NoFundsLockedForever() public {
        assertTrue(h.checkLiveness(), "some budget cannot be recovered by permissionless calls");
    }

    function afterInvariant() public {
        if (!vm.envOr("INVARIANT_STATS", false)) return;
        string memory line = "";
        for (uint256 i = 0; i < 18; i++) {
            line = string.concat(line, vm.toString(h.attempts(i)), ",", vm.toString(h.successes(i)), ",");
        }
        line = string.concat(
            line,
            vm.toString(h.jobCount()),
            ",",
            vm.toString(h.reachedPassed()),
            ",",
            vm.toString(h.reachedResolved()),
            ",",
            vm.toString(h.reachedRefunded()),
            ",",
            vm.toString(h.reachedRefundedByExpiry()),
            ",",
            vm.toString(h.paidPayments())
        );
        vm.writeLine("cache/invariant-stats.csv", line);
    }
}
