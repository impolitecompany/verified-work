// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ERC8183} from "erc8183/ERC8183.sol";
import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {SymbolicBase} from "./SymbolicBase.sol";

/**
 * @dev Halmos proof that one arbitrary call cannot move a job backwards or out of a terminal state.
 *
 *      Method: the job is first driven, with concrete calls on the real deployment, into one of twelve
 *      representative states (every stored State value, and every distinct sub-state of Open and Committed).
 *      Then ONE symbolic step is taken: a symbolic function (any state-changing function of the evaluator,
 *      plus `fund` and `claimRefund` on the escrow, which reach the evaluator through the hook), from a
 *      symbolic caller (any address, including every party of the job), with symbolic arguments, at a
 *      symbolic later timestamp. The step may succeed or revert.
 *
 *      Proved for each start state: the stored state after the step is forward-reachable from the state
 *      before it; a terminal state (Passed, Resolved, Refunded) is unchanged and no token of the escrow or
 *      the evaluator moves; the fee, price and budget snapshots are unchanged.
 *
 *      Bounds: this is a one-step proof from concrete representative states with fixed prices, not an
 *      induction over arbitrary storage. Sequences of steps are covered by the stateful fuzzers.
 */
contract StateMachineSymbolic is SymbolicBase {
    uint256 constant BUDGET = 10_000_000;
    bytes32 constant HASH_X = keccak256("Hello World");
    bytes32 constant HASH_Y = keccak256("Goodbye World");

    function setUp() public override {
        super.setUp();
        _setPrices(1_000_000, 1_500_000, 4_000_000);
    }

    /// @dev Concrete path into representative state `k`. Returns the job id.
    function _build(uint8 k) internal returns (uint256 jobId) {
        if (k == 0) {
            // Registered: opened, not funded
            usdc.mint(CALLER, BUDGET);
            vm.prank(CALLER);
            jobId = escrow.createJob(seat, address(ae), EXPIRED_AT, "job", address(ae), 0);
            vm.prank(CALLER);
            ae.openJob(jobId, _params(BUDGET));
            vm.prank(CALLER);
            usdc.approve(address(escrow), BUDGET);
            return jobId;
        }
        jobId = _open(BUDGET); // 1: Open, no commitment
        if (k == 1) return jobId;
        _commit(jobId, PROV_A, HASH_X, SALT_A); // 2: Open, A committed
        if (k == 2) return jobId;
        if (k == 3) {
            // Open, sole committer revealed after the commit deadline
            vm.warp(COMMIT_DEADLINE);
            _reveal(jobId, PROV_A, HASH_X, SALT_A);
            return jobId;
        }
        bool agree = k == 6 || k == 9;
        _commit(jobId, PROV_B, agree ? HASH_X : HASH_Y, SALT_B); // 4: Committed
        if (k == 4) return jobId;
        _reveal(jobId, PROV_A, HASH_X, SALT_A); // 5: Committed, A revealed
        if (k == 5) return jobId;
        _reveal(jobId, PROV_B, agree ? HASH_X : HASH_Y, SALT_B); // 6: Revealed, 7: Escalated
        if (k == 6 || k == 7) return jobId;
        if (k == 9) {
            ae.finalize(jobId); // Passed
            return jobId;
        }
        if (k == 11) {
            vm.warp(TRUSTED_DEADLINE);
            ae.finalize(jobId); // Refunded
            return jobId;
        }
        vm.prank(TRUSTED);
        ae.submitTrusted(jobId, HASH_X); // 8: Escalated with a trusted answer
        if (k == 8) return jobId;
        ae.finalize(jobId); // 10: Resolved
    }

    function _reachable(uint8 from, uint8 to) internal pure returns (bool) {
        if (from == to) return true;
        // None=0 Registered=1 Open=2 Committed=3 Revealed=4 Passed=5 Escalated=6 Resolved=7 Refunded=8
        if (from == 1) return to == 2;
        // one call: commit -> Committed; submitTrusted -> Escalated (time); finalize -> Refunded (time, no answer yet)
        if (from == 2) return to == 3 || to == 6 || to == 8;
        // one call: second matching reveal -> Revealed; differing reveal or time -> Escalated; finalize -> Refunded
        if (from == 3) return to == 4 || to == 6 || to == 8;
        if (from == 4) return to == 5 || to == 8;
        if (from == 6) return to == 7 || to == 8;
        return false;
    }

    function _step(uint8 k, uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) internal {
        uint256 jobId = _build(k);
        uint8 before = _stored(jobId);
        uint256 escrowBal = usdc.balanceOf(address(escrow));

        vm.assume(t >= block.timestamp && t < type(uint40).max);
        vm.warp(t);
        vm.assume(f < 9);
        address target = address(ae);
        bytes memory data;
        if (f == 0) {
            data = abi.encodeCall(ae.commit, (jobId, x));
        } else if (f == 1) {
            data = abi.encodeCall(ae.reveal, (jobId, x, y));
        } else if (f == 2) {
            data = abi.encodeCall(ae.submitTrusted, (jobId, x));
        } else if (f == 3) {
            data = abi.encodeCall(ae.finalize, (jobId));
        } else if (f == 4) {
            data = abi.encodeCall(ae.openJob, (jobId, _params(uint256(x))));
        } else if (f == 5) {
            data = abi.encodeCall(ae.afterAction, (jobId, bytes4(x), ""));
        } else if (f == 6) {
            data = abi.encodeCall(ae.setPrice, (TASK, uint256(x)));
        } else if (f == 7) {
            target = address(escrow);
            data = abi.encodeCall(escrow.fund, (jobId, address(usdc), BUDGET, ""));
        } else {
            target = address(escrow);
            data = abi.encodeCall(escrow.claimRefund, (jobId));
        }
        // ASSUMPTION: the caller is not the escrow itself. Without it Halmos finds a counterexample: the
        // escrow calling afterAction(jobId, fund.selector, "") moves a job from ANY state to Open (finding
        // I-01, test_Finding_AfterActionFundReopensAFinishedJob). The vendored escrow never makes that call
        // outside fund(); the escrow's own behaviour is exercised by ops 7 and 8.
        vm.assume(caller != address(escrow));
        vm.prank(caller);
        (bool ok,) = target.call(data);
        ok; // the step may succeed or revert

        AgreementEvaluator.JobData memory j = ae.getJob(jobId);
        uint8 after_ = uint8(j.state);
        assert(_reachable(before, after_));
        assert(j.feeBps == 250 && j.budget == BUDGET);
        assert(j.price[0] == 1_000_000 && j.price[1] == 1_500_000 && j.trustedPrice == 4_000_000);
        assert(usdc.balanceOf(address(ae)) == 0);
        if (before == 5 || before == 7 || before == 8) {
            assert(after_ == before);
            assert(usdc.balanceOf(address(escrow)) == escrowBal);
        }
    }

    function check_step_from_Registered(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(0, f, caller, x, y, t);
    }

    function check_step_from_Open(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(1, f, caller, x, y, t);
    }

    function check_step_from_OpenOneCommit(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(2, f, caller, x, y, t);
    }

    function check_step_from_OpenSoleReveal(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(3, f, caller, x, y, t);
    }

    function check_step_from_Committed(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(4, f, caller, x, y, t);
    }

    function check_step_from_CommittedOneReveal(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(5, f, caller, x, y, t);
    }

    function check_step_from_Revealed(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(6, f, caller, x, y, t);
    }

    function check_step_from_Escalated(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(7, f, caller, x, y, t);
    }

    function check_step_from_EscalatedAnswered(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(8, f, caller, x, y, t);
    }

    function check_step_from_Passed(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(9, f, caller, x, y, t);
    }

    function check_step_from_Resolved(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(10, f, caller, x, y, t);
    }

    function check_step_from_Refunded(uint8 f, address caller, bytes32 x, bytes32 y, uint256 t) public {
        _step(11, f, caller, x, y, t);
    }
}
