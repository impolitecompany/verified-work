// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {MarketHarness} from "../harness/MarketHarness.sol";

/**
 * @dev Echidna port of the invariant suite. It reuses the differential handler of the Foundry suite
 *      (test/harness/MarketHarness.sol): Echidna calls the public handler functions with random arguments
 *      and checks the `echidna_*` properties after every call. Time moves both through the handler's own
 *      `warp` and through Echidna's block delays (see echidna.yaml).
 *
 *      Run: `make echidna` (property mode, config test/echidna/echidna.yaml).
 */
contract EchidnaMarket is MarketHarness {
    /// @dev Every call agreed with the reference model; see MarketInvariantTest.invariant_NoModelViolation.
    function echidna_no_model_violation() public view returns (bool) {
        return violations == 0;
    }

    function echidna_jobs_consistent() public view returns (bool) {
        return bytes(checkAllJobs()).length == 0;
    }

    function echidna_evaluator_and_seat_hold_nothing() public view returns (bool) {
        return checkZeroBalances();
    }

    function echidna_supply_conserved() public view returns (bool) {
        return checkSupply();
    }

    function echidna_escrow_solvent() public view returns (bool) {
        return checkEscrowSolvent();
    }

    function echidna_treasury_holds_exactly_the_fees() public view returns (bool) {
        return checkTreasuryTotal();
    }

    function echidna_no_funds_locked_forever() public returns (bool) {
        return checkLiveness();
    }
}

/**
 * @dev Reachability canaries. These properties are EXPECTED TO FAIL: each one fails as soon as Echidna
 *      reaches the named situation, which proves the campaign above is not vacuous. Run with
 *      `make echidna-reach`.
 */
contract EchidnaReach is MarketHarness {
    function echidna_canary_never_passed() public view returns (bool) {
        return reachedPassed == 0;
    }

    function echidna_canary_never_resolved() public view returns (bool) {
        return reachedResolved == 0;
    }

    function echidna_canary_never_refunded() public view returns (bool) {
        return reachedRefunded == 0;
    }

    function echidna_canary_never_expiry_refund() public view returns (bool) {
        return reachedRefundedByExpiry == 0;
    }

    function echidna_canary_never_five_payments() public view returns (bool) {
        return paidPayments < 5;
    }
}
