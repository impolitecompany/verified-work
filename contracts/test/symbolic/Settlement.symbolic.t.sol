// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {SymbolicBase} from "./SymbolicBase.sol";

/**
 * @dev Halmos proof of single-job settlement conservation against the real escrow (see SymbolicBase).
 *
 *      Symbolic: the three prices (1 .. MAX_PRICE), the fee (0 .. 2000 bps), the budget slack (0 .. MAX_SLACK),
 *      the three answer hashes (any non-zero bytes32, so every equality pattern between them), what each
 *      cheap provider does (nothing / commit only / commit and reveal) and whether the trusted provider
 *      answers. Concrete: addresses, deadlines, the job id (first job on a fresh deployment), and the
 *      order of the calls within each outcome.
 *
 *      For every such input the proof shows that `finalize` does NOT revert (so the budget check at open is
 *      enough to fund every payout path), and that afterwards:
 *        - each provider received exactly p - half if the SPEC pays it and 0 otherwise,
 *        - the treasury received exactly the sum of 2 * half over the paid providers,
 *        - caller charges + refund == budget and provider receipts + treasury fee == caller charges,
 *        - the escrow, the evaluator and the seat hold nothing,
 *        - the stored state is Passed, Resolved or Refunded as the SPEC says.
 */
contract SettlementSymbolic is SymbolicBase {
    uint256 constant MAX_PRICE = type(uint96).max; // 7.9e28 units = 7.9e22 USDC per provider
    uint256 constant MAX_SLACK = type(uint96).max;

    struct In {
        uint256[3] p;
        uint256 fee;
        uint256 slack;
        bytes32 hA;
        bytes32 hB;
        bytes32 hT;
        uint8 modeA; // 0 nothing, 1 commit only, 2 commit and reveal
        uint8 modeB;
        bool trustedAnswers;
    }

    function check_settlement_conservation_allOutcomes(
        uint256[3] memory p,
        uint256 fee,
        uint256 slack,
        bytes32[3] memory h,
        uint8 modeA,
        uint8 modeB,
        bool trustedAnswers
    ) public {
        vm.assume(modeA < 3 && modeB < 3);
        _run(In(p, fee, slack, h[0], h[1], h[2], modeA, modeB, trustedAnswers));
    }

    struct Expect {
        uint256[3] half;
        uint256 budget;
        bool pass;
        bool resolved;
        bool[3] paid;
    }

    function _run(In memory x) internal {
        vm.assume(x.fee <= 2000 && x.slack <= MAX_SLACK);
        vm.assume(x.hA != bytes32(0) && x.hB != bytes32(0) && x.hT != bytes32(0));
        Expect memory e;
        uint256 required;
        for (uint256 i = 0; i < 3; i++) {
            vm.assume(x.p[i] >= 1 && x.p[i] <= MAX_PRICE);
            e.half[i] = (x.p[i] * x.fee) / 20000;
            required += x.p[i] + e.half[i];
        }
        e.budget = required + x.slack;

        vm.prank(OWNER);
        ae.setFeeBps(uint16(x.fee));
        _setPrices(x.p[0], x.p[1], x.p[2]);
        uint256 jobId = _open(e.budget);
        _play(jobId, x, e);

        // finalize must not revert, whoever calls it
        (bool ok,) = address(ae).call(abi.encodeCall(ae.finalize, (jobId)));
        assert(ok);
        _assertSettled(jobId, x, e);

        // settled exactly once
        (ok,) = address(ae).call(abi.encodeCall(ae.finalize, (jobId)));
        assert(!ok);
    }

    function _play(uint256 jobId, In memory x, Expect memory e) internal {
        // commits and reveals
        if (x.modeA >= 1) _commit(jobId, PROV_A, x.hA, SALT_A);
        if (x.modeB >= 1) _commit(jobId, PROV_B, x.hB, SALT_B);
        if (!(x.modeA >= 1 && x.modeB >= 1)) vm.warp(COMMIT_DEADLINE); // reveals open at the deadline
        if (x.modeA == 2) _reveal(jobId, PROV_A, x.hA, SALT_A);
        if (x.modeB == 2) _reveal(jobId, PROV_B, x.hB, SALT_B);

        // the SPEC outcome, computed from the inputs only
        bool revA = x.modeA == 2;
        bool revB = x.modeB == 2;
        e.pass = revA && revB && x.hA == x.hB;
        e.resolved = !e.pass && x.trustedAnswers;
        e.paid[0] = e.pass || (e.resolved && revA && x.hA == x.hT);
        e.paid[1] = e.pass || (e.resolved && revB && x.hB == x.hT);
        e.paid[2] = e.resolved;

        if (!e.pass) {
            if (!(revA && revB)) vm.warp(REVEAL_DEADLINE); // a reveal is missing: escalates by time
            if (x.trustedAnswers) {
                vm.prank(TRUSTED);
                ae.submitTrusted(jobId, x.hT);
            } else {
                vm.warp(TRUSTED_DEADLINE);
            }
        }
    }

    function _assertSettled(uint256 jobId, In memory x, Expect memory e) internal view {
        uint256 charges;
        uint256 fees;
        uint256 receipts;
        address[3] memory who = [PROV_A, PROV_B, TRUSTED];
        for (uint256 i = 0; i < 3; i++) {
            uint256 got = usdc.balanceOf(who[i]);
            assert(got == (e.paid[i] ? x.p[i] - e.half[i] : 0));
            if (e.paid[i]) {
                charges += x.p[i] + e.half[i];
                fees += 2 * e.half[i];
                receipts += got;
            }
        }
        assert(usdc.balanceOf(TREASURY) == fees);
        assert(usdc.balanceOf(CALLER) + charges == e.budget);
        assert(receipts + fees == charges);
        assert(usdc.balanceOf(address(escrow)) == 0);
        assert(usdc.balanceOf(address(ae)) == 0);
        assert(usdc.balanceOf(seat) == 0);
        AgreementEvaluator.State want = e.pass
            ? AgreementEvaluator.State.Passed
            : (e.resolved ? AgreementEvaluator.State.Resolved : AgreementEvaluator.State.Refunded);
        assert(ae.getJob(jobId).state == want);
    }

    /// @dev A zero answer hash can never be revealed or submitted, whatever the salt, price or timing inside the window.
    function check_zeroHash_neverAccepted(bytes32 salt, bytes32 hB, uint256 t) public {
        vm.assume(hB != bytes32(0));
        _setPrices(1_000_000, 1_500_000, 4_000_000);
        uint256 jobId = _open(10_000_000);
        _commit(jobId, PROV_A, bytes32(0), salt);
        _commit(jobId, PROV_B, hB, SALT_B);
        _reveal(jobId, PROV_B, hB, SALT_B);
        vm.assume(t >= T0 && t < TRUSTED_DEADLINE);
        vm.warp(t);
        vm.prank(PROV_A);
        (bool ok,) = address(ae).call(abi.encodeCall(ae.reveal, (jobId, bytes32(0), salt)));
        assert(!ok);
        vm.prank(TRUSTED);
        (ok,) = address(ae).call(abi.encodeCall(ae.submitTrusted, (jobId, bytes32(0))));
        assert(!ok);
    }
}
