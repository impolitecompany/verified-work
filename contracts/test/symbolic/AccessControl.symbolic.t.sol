// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {AgreementEvaluator, ProviderSeat} from "../../src/AgreementEvaluator.sol";
import {IReputationSink} from "../../src/IReputationSink.sol";
import {SymbolicBase} from "./SymbolicBase.sol";

/**
 * @dev Halmos proofs of access control on the real deployment (see SymbolicBase), with one funded job (id 1,
 *      state Open) and one escrow job that was created but never registered (id 2).
 *
 *      In every proof the caller is a symbolic address constrained only to be outside the authorised set,
 *      and the function arguments (including the job id where there is one) are symbolic. The proof is that
 *      the call reverts, which implies it changed no state and moved no tokens.
 *
 *      `finalize` has no access control by design; SettlementSymbolic proves its effect for a symbolic caller.
 *      `setPrice` is open to everyone but only writes the caller's own price (proved below).
 */
contract AccessControlSymbolic is SymbolicBase {
    uint256 constant BUDGET = 10_000_000;
    uint256 jobId;

    function setUp() public override {
        super.setUp();
        _setPrices(1_000_000, 1_500_000, 4_000_000);
        jobId = _open(BUDGET);
        vm.prank(CALLER);
        escrow.createJob(seat, address(ae), EXPIRED_AT, "unregistered", address(ae), 0);
    }

    function _reverts(address caller, address target, bytes memory data) internal {
        vm.prank(caller);
        (bool ok,) = target.call(data);
        assert(!ok);
    }

    // ---- owner-only

    function check_setTreasury_onlyOwner(address caller, address newTreasury) public {
        vm.assume(caller != OWNER);
        _reverts(caller, address(ae), abi.encodeCall(ae.setTreasury, (newTreasury)));
    }

    function check_setFeeBps_onlyOwner(address caller, uint16 fee) public {
        vm.assume(caller != OWNER);
        _reverts(caller, address(ae), abi.encodeCall(ae.setFeeBps, (fee)));
    }

    function check_upgrade_onlyOwner(address caller, address newImplementation) public {
        vm.assume(caller != OWNER);
        _reverts(caller, address(ae), abi.encodeCall(ae.upgradeToAndCall, (newImplementation, "")));
    }

    function check_transferOwnership_onlyOwner(address caller, address newOwner) public {
        vm.assume(caller != OWNER);
        _reverts(caller, address(ae), abi.encodeCall(ae.transferOwnership, (newOwner)));
    }

    function check_renounceOwnership_onlyOwner(address caller) public {
        vm.assume(caller != OWNER);
        _reverts(caller, address(ae), abi.encodeCall(ae.renounceOwnership, ()));
    }

    /// @dev Nobody is pending owner here, so nobody can accept. With a pending owner, only that address can
    ///      (unit test test_Upgrade_OwnershipIsTwoStep).
    function check_acceptOwnership_onlyPendingOwner(address caller) public {
        vm.assume(caller != address(0));
        _reverts(caller, address(ae), abi.encodeCall(ae.acceptOwnership, ()));
    }

    /// @dev The proxy is initialised: `initialize` reverts for every caller and every argument.
    function check_initialize_neverAgain(
        address caller,
        address escrow_,
        address token_,
        address sink_,
        address owner_,
        address treasury_,
        uint16 fee,
        uint256 tw,
        uint256 sw
    ) public {
        _reverts(
            caller,
            address(ae),
            abi.encodeCall(
                ae.initialize,
                (ERC8183(escrow_), IERC20(token_), IReputationSink(sink_), owner_, treasury_, fee, tw, sw)
            )
        );
    }

    // ---- provider-only, for any job id

    function check_commit_onlyCheapProviders(address caller, uint256 anyJob, bytes32 commitment) public {
        vm.assume(caller != PROV_A && caller != PROV_B);
        _reverts(caller, address(ae), abi.encodeCall(ae.commit, (anyJob, commitment)));
    }

    function check_reveal_onlyCheapProviders(
        address caller,
        uint256 anyJob,
        bytes32 answerHash,
        bytes32 salt,
        uint256 t
    ) public {
        vm.assume(caller != PROV_A && caller != PROV_B);
        vm.assume(t >= T0 && t < type(uint48).max);
        vm.warp(t);
        _reverts(caller, address(ae), abi.encodeCall(ae.reveal, (anyJob, answerHash, salt)));
    }

    function check_submitTrusted_onlyTrustedProvider(address caller, uint256 anyJob, bytes32 answerHash, uint256 t)
        public
    {
        vm.assume(caller != TRUSTED);
        vm.assume(t >= T0 && t < type(uint48).max);
        vm.warp(t);
        _reverts(caller, address(ae), abi.encodeCall(ae.submitTrusted, (anyJob, answerHash)));
    }

    /// @dev Only the escrow client of a job can register it, and only once: for a caller that is not the
    ///      client, openJob reverts for the open job, for the unregistered job and for every other id.
    function check_openJob_onlyEscrowClient(address caller, uint256 anyJob, uint256 budget) public {
        vm.assume(caller != CALLER);
        _reverts(caller, address(ae), abi.encodeCall(ae.openJob, (anyJob, _params(budget))));
    }

    /// @dev Even the client cannot register a job a second time.
    function check_openJob_onlyOnce(address caller, uint256 budget) public {
        _reverts(caller, address(ae), abi.encodeCall(ae.openJob, (jobId, _params(budget))));
    }

    // ---- escrow-only hook, controller-only seat

    function check_beforeAction_onlyEscrow(address caller, uint256 anyJob, bytes4 selector, bytes memory data) public {
        vm.assume(caller != address(escrow));
        _reverts(caller, address(ae), abi.encodeCall(ae.beforeAction, (anyJob, selector, data)));
    }

    function check_afterAction_onlyEscrow(address caller, uint256 anyJob, bytes4 selector, bytes memory data) public {
        vm.assume(caller != address(escrow));
        _reverts(caller, address(ae), abi.encodeCall(ae.afterAction, (anyJob, selector, data)));
    }

    function check_seatOpen_onlyController(address caller, uint256 anyJob, address token_, uint256 budget) public {
        vm.assume(caller != address(ae));
        _reverts(caller, seat, abi.encodeCall(ProviderSeat.open, (anyJob, token_, budget)));
    }

    function check_seatClaim_onlyController(address caller, uint256 anyJob, uint256 amount, bytes32 tag) public {
        vm.assume(caller != address(ae));
        _reverts(caller, seat, abi.encodeCall(ProviderSeat.claim, (anyJob, amount, tag)));
    }

    // ---- setPrice only writes the caller's own entry

    function check_setPrice_onlyOwnEntry(address caller, bytes32 task, uint256 price, address other, bytes32 otherTask)
        public
    {
        vm.assume(other != caller || otherTask != task);
        uint256 before = ae.priceOf(other, otherTask);
        vm.prank(caller);
        ae.setPrice(task, price);
        assert(ae.priceOf(other, otherTask) == before);
        assert(ae.priceOf(caller, task) == price);
        // and it does not touch the open job's snapshot
        assert(ae.getJob(jobId).price[0] == 1_000_000 && ae.getJob(jobId).trustedPrice == 4_000_000);
    }

    // ---- the client cannot move escrowed funds around the evaluator

    /// @dev With the hook attached, no caller other than the evaluator can settle, approve or reject a claim
    ///      on the funded job, for any amount and tag.
    function check_escrowClaimPaths_blocked(address caller, uint8 path, uint256 amount, bytes32 tag) public {
        vm.assume(caller != address(ae) && caller != seat);
        vm.assume(path < 4);
        bytes memory data = path == 0
            ? abi.encodeCall(escrow.settleClaim, (jobId, amount, tag, ""))
            : path == 1
                ? abi.encodeCall(escrow.approveClaim, (jobId, amount, tag, ""))
                : path == 2
                    ? abi.encodeCall(escrow.rejectClaim, (jobId, amount, tag, bytes32(0), ""))
                    : abi.encodeCall(escrow.submitClaim, (jobId, amount, tag, ""));
        _reverts(caller, address(escrow), data);
        assert(usdc.balanceOf(address(escrow)) == BUDGET);
    }
}
