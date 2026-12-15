// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {FeeAndCommitmentSymbolic} from "./symbolic/FeeAndCommitment.symbolic.t.sol";

/// @dev The three fee properties that Halmos could not decide over a symbolic price and a symbolic fee
///      (test/symbolic/FeeAndCommitment.symbolic.t.sol), run as stateless fuzz tests so that they are at
///      least sampled over the whole input range on every `forge test`.
contract FeeFuzzTest is FeeAndCommitmentSymbolic {
    function testFuzz_halfFee_bounds(uint256 p, uint256 fee) public view {
        check_halfFee_bounds(bound(p, 0, type(uint256).max / 2000), bound(fee, 0, 2000));
    }

    function testFuzz_halfFee_isFloor(uint256 p, uint256 fee) public view {
        check_halfFee_isFloor(bound(p, 0, type(uint256).max / 2000), bound(fee, 0, 2000));
    }

    function testFuzz_halfFee_revertsIffMulOverflows(uint256 p, uint256 fee) public view {
        check_halfFee_revertsIffMulOverflows(p, bound(fee, 0, 2000));
    }

    /// @dev Prices near the overflow boundary, which uniform sampling would rarely hit.
    function testFuzz_halfFee_revertsIffMulOverflows_nearBoundary(uint256 delta, uint256 fee, bool above) public view {
        fee = bound(fee, 1, 2000);
        uint256 edge = type(uint256).max / fee;
        delta = bound(delta, 0, 1000);
        uint256 p = above ? (delta > type(uint256).max - edge ? type(uint256).max : edge + delta) : edge - delta;
        check_halfFee_revertsIffMulOverflows(p, fee);
    }
}
