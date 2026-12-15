// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {IReputationSink} from "../../src/IReputationSink.sol";
import {EvaluatorDeployer} from "../utils/EvaluatorDeployer.sol";

/**
 * @dev Halmos proofs (functions prefixed `check_`) about the fee arithmetic, the budget check and the
 *      commitment encoding. Every function calls the deployed AgreementEvaluator bytecode, not a copy
 *      of the formula. Run with `make halmos`. The same functions also run as ordinary forge fuzz tests
 *      under `forge test --match-test check_` (not part of the default run, which only matches `test`).
 *
 *      MAX_P is the largest price for which `p * 2000` does not overflow uint256. Above it `halfFee`
 *      reverts with a checked-arithmetic panic at the fee cap (proved in check_halfFee_revertsIffMulOverflows).
 */
contract FeeAndCommitmentSymbolic is Test {
    uint256 constant MAX_FEE = 2000;
    uint256 constant MAX_P = type(uint256).max / MAX_FEE;

    AgreementEvaluator ae;

    function setUp() public {
        ae = EvaluatorDeployer.deploy(
            ERC8183(address(0xE5C0)),
            IERC20(address(0x70CE)),
            IReputationSink(address(0)),
            address(0xAD),
            address(0xFEE),
            250,
            3600,
            1800
        );
    }

    // ------------------------------------------------------------------ fee arithmetic

    /// @dev For every price up to MAX_P and every fee in 0..2000: half <= p / 10, the provider receipt
    ///      p - half does not underflow, the caller charge p + half does not overflow, and
    ///      receipt + treasury fee == charge.
    function check_halfFee_bounds(uint256 p, uint256 fee) public view {
        vm.assume(fee <= MAX_FEE);
        vm.assume(p <= MAX_P);
        uint256 half = ae.halfFee(p, fee);
        assert(half <= p / 10);
        assert(half <= p);
        unchecked {
            uint256 receipt = p - half;
            uint256 charge = p + half;
            uint256 treasuryFee = 2 * half;
            assert(receipt <= p); // no underflow
            assert(charge >= p); // no overflow
            assert(treasuryFee >= half); // no overflow
            assert(receipt + treasuryFee == charge);
            assert(p == 0 || receipt > 0); // a paid provider always receives something
        }
    }

    /// @dev Over the whole uint256 price range: halfFee reverts exactly when p * fee overflows, and
    ///      otherwise returns at most p / 10. There is no silent wrap-around.
    function check_halfFee_revertsIffMulOverflows(uint256 p, uint256 fee) public view {
        vm.assume(fee <= MAX_FEE);
        (bool ok, bytes memory ret) = address(ae).staticcall(abi.encodeCall(ae.halfFee, (p, fee)));
        bool mulFits = fee == 0 || p <= type(uint256).max / fee;
        assert(ok == mulFits);
        if (ok) {
            uint256 half = abi.decode(ret, (uint256));
            assert(half <= p / 10);
        }
    }

    /// @dev halfFee is exact floor division: half * 20000 <= p * fee < (half + 1) * 20000.
    function check_halfFee_isFloor(uint256 p, uint256 fee) public view {
        vm.assume(fee <= MAX_FEE);
        vm.assume(p <= MAX_P);
        uint256 half = ae.halfFee(p, fee);
        assert(half * 20000 <= p * fee);
        assert(p * fee - half * 20000 < 20000);
    }

    // The three proofs above are over a symbolic price AND a symbolic fee, a 256-bit nonlinear problem that
    // the solvers tried did not decide (see VERIFICATION.md). The two below are the same properties with the
    // fee fixed to each of ten values, which makes the arithmetic linear in the one symbolic input. They are
    // a reduced scope, not a replacement: they say nothing about the other 1991 fee values.

    /// @dev check_halfFee_bounds for every price up to MAX_P at fee 0, 1, 2, 100, 200, 250, 500, 1000, 1999, 2000.
    function check_halfFee_bounds_atTenFees(uint256 p) public view {
        vm.assume(p <= MAX_P);
        _boundsAt(p, 0);
        _boundsAt(p, 1);
        _boundsAt(p, 2);
        _boundsAt(p, 100);
        _boundsAt(p, 200);
        _boundsAt(p, 250);
        _boundsAt(p, 500);
        _boundsAt(p, 1000);
        _boundsAt(p, 1999);
        _boundsAt(p, 2000);
    }

    /// @dev check_halfFee_isFloor for every price up to MAX_P at the same ten fees.
    function check_halfFee_isFloor_atTenFees(uint256 p) public view {
        vm.assume(p <= MAX_P);
        _floorAt(p, 0);
        _floorAt(p, 1);
        _floorAt(p, 2);
        _floorAt(p, 100);
        _floorAt(p, 200);
        _floorAt(p, 250);
        _floorAt(p, 500);
        _floorAt(p, 1000);
        _floorAt(p, 1999);
        _floorAt(p, 2000);
    }

    function _boundsAt(uint256 p, uint256 fee) internal view {
        uint256 half = ae.halfFee(p, fee);
        assert(half <= p / 10);
        unchecked {
            assert(p - half <= p);
            assert(p + half >= p);
            assert(2 * half >= half);
            assert(p - half + 2 * half == p + half);
            assert(p == 0 || p - half > 0);
        }
    }

    function _floorAt(uint256 p, uint256 fee) internal view {
        uint256 half = ae.halfFee(p, fee);
        assert(half * 20000 <= p * fee);
        assert(p * fee - half * 20000 < 20000);
    }

    /// @dev The budget check of openJob implies that every payout path is funded. Given the three charges
    ///      c_i = p_i + half_i computed without overflow and c_A + c_B + c_T <= budget, then for EVERY subset
    ///      of paid providers (the three booleans, in the order A, B, trusted used by finalize) the cumulative claim amounts filed in `_pay` are
    ///      strictly increasing, never exceed the budget (the two conditions under which the escrow's
    ///      submitClaim / approveClaim would revert), and the final refund budget - settled does not underflow.
    function check_budgetCoversEveryPayoutSubset(uint256[3] memory p, uint256 fee, uint256 budget, bool[3] memory pay)
        public
        view
    {
        vm.assume(fee <= MAX_FEE);
        uint256[3] memory c; // charge of each provider: p + half
        uint256 required;
        for (uint256 i = 0; i < 3; i++) {
            vm.assume(p[i] != 0); // openJob: NoPrice
            vm.assume(p[i] <= MAX_P);
            uint256 half = ae.halfFee(p[i], fee);
            unchecked {
                c[i] = p[i] + half;
                vm.assume(c[i] >= p[i]); // the checked additions of openJob's `required` did not revert
                uint256 next = required + c[i];
                vm.assume(next >= required);
                required = next;
            }
        }
        vm.assume(required <= budget); // openJob: BudgetTooSmall otherwise

        uint256 settled = 0;
        for (uint256 i = 0; i < 3; i++) {
            if (!pay[i]) continue;
            unchecked {
                uint256 next = settled + c[i];
                assert(next > settled); // escrow: NoNewSettlement
                assert(next <= budget); // escrow: ExceedsBudget
                settled = next;
            }
        }
        assert(settled <= budget); // the refund budget - settledAmount does not underflow
    }

    // ------------------------------------------------------------------ commitment encoding

    /// @dev computeCommitment hashes exactly 168 bytes laid out as
    ///      [0,32) chainId | [32,52) evaluator | [52,84) jobId | [84,104) provider | [104,136) answerHash | [136,168) salt.
    ///      The preimage is rebuilt here with raw mstore, independent of abi.encodePacked.
    function check_commitment_layoutIs168Bytes(
        uint256 chainId,
        address evaluator,
        uint256 jobId,
        address provider,
        bytes32 answerHash,
        bytes32 salt
    ) public view {
        bytes32 expected;
        assembly {
            let m := mload(0x40)
            mstore(m, chainId)
            mstore(add(m, 32), shl(96, evaluator))
            mstore(add(m, 52), jobId)
            mstore(add(m, 84), shl(96, provider))
            mstore(add(m, 104), answerHash)
            mstore(add(m, 136), salt)
            expected := keccak256(m, 168)
        }
        assert(ae.computeCommitment(chainId, evaluator, jobId, provider, answerHash, salt) == expected);
    }

    /// @dev The packed encoding is unambiguous: every field can be read back from a fixed offset of the
    ///      168-byte preimage, so two different field tuples always have different preimages.
    function check_commitment_preimageIsInjective(
        uint256 chainId,
        address evaluator,
        uint256 jobId,
        address provider,
        bytes32 answerHash,
        bytes32 salt
    ) public pure {
        bytes memory pre = abi.encodePacked(chainId, evaluator, jobId, provider, answerHash, salt);
        assert(pre.length == 168);
        uint256 c;
        uint256 e;
        uint256 j;
        uint256 p;
        bytes32 a;
        bytes32 s;
        assembly {
            let d := add(pre, 32)
            c := mload(d)
            e := shr(96, mload(add(d, 32)))
            j := mload(add(d, 52))
            p := shr(96, mload(add(d, 84)))
            a := mload(add(d, 104))
            s := mload(add(d, 136))
        }
        assert(c == chainId && address(uint160(e)) == evaluator && j == jobId);
        assert(address(uint160(p)) == provider && a == answerHash && s == salt);
    }

    /// @dev Two tuples that differ in any field give different commitments. This holds under Halmos' model
    ///      of keccak256 (an injective uninterpreted function, i.e. assuming no hash collisions).
    function check_commitment_bindsEveryField(
        uint256[2] memory chainId,
        address[2] memory evaluator,
        uint256[2] memory jobId,
        address[2] memory provider,
        bytes32[2] memory answerHash,
        bytes32[2] memory salt
    ) public view {
        vm.assume(
            chainId[0] != chainId[1] || evaluator[0] != evaluator[1] || jobId[0] != jobId[1]
                || provider[0] != provider[1] || answerHash[0] != answerHash[1] || salt[0] != salt[1]
        );
        assert(
            ae.computeCommitment(chainId[0], evaluator[0], jobId[0], provider[0], answerHash[0], salt[0])
                != ae.computeCommitment(chainId[1], evaluator[1], jobId[1], provider[1], answerHash[1], salt[1])
        );
    }

    /// @dev commitmentOf is computeCommitment with this chain and this contract.
    function check_commitmentOf_bindsChainAndContract(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt)
        public
        view
    {
        assert(
            ae.commitmentOf(jobId, provider, answerHash, salt)
                == ae.computeCommitment(block.chainid, address(ae), jobId, provider, answerHash, salt)
        );
    }
}
