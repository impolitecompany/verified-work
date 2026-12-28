// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;
import {Test} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {DeliveryEscrow as Escrow} from "../src/DeliveryEscrow.sol";
import {MockTIP20} from "./mocks/MockTIP20.sol";

contract DeliveryTest is Test {
    MockTIP20 token;
    Escrow e;
    bytes32 constant RUN = bytes32("run");
    bytes32 constant JOB = bytes32("job");
    bytes32 constant RESULT = bytes32("output");
    uint256 constant PROVIDER = 101;
    uint256 constant CHECKER = 102;
    uint256 constant REVIEWER = 103;
    address seller;
    Escrow.Bid b;

    function setUp() public {
        seller = vm.addr(PROVIDER);
        token = new MockTIP20();
        e = new Escrow(IERC20(address(token)), address(this), vm.addr(CHECKER), vm.addr(REVIEWER));
        token.mint(address(this), 100000);
        token.approve(address(e), 100000);
        e.fund(RUN, 10000);
        b = Escrow.Bid(
            JOB, RUN, bytes32("policy"), seller, 420, uint64(block.timestamp + 60), uint64(block.timestamp + 120)
        );
    }

    function sig(uint256 pk, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        return abi.encodePacked(r, s, v);
    }

    function reserve() internal {
        e.reserve(b, sig(PROVIDER, e.bidDigest(b)));
    }

    function proof() internal view returns (bytes memory) {
        return sig(PROVIDER, e.deliveryDigest(e.bidDigest(b), RESULT));
    }

    function ok(uint256 pk) internal view returns (bytes memory) {
        return sig(pk, e.approvalDigest(e.deliveryDigest(e.bidDigest(b), RESULT)));
    }

    function testFuzz_RunAccounting(uint128 first, uint128 second) public {
        first = uint128(bound(first, 1, 10000));
        second = uint128(bound(second, 1, 10000));
        b.price = first;
        reserve();
        e.deliver(RUN, JOB, RESULT, proof(), ok(CHECKER));
        b.job = bytes32("next");
        b.price = second;
        bytes memory offer = sig(PROVIDER, e.bidDigest(b));
        uint256 total = first;
        if (first + second > 10000) {
            vm.expectRevert(Escrow.Unbacked.selector);
            e.reserve(b, offer);
        } else {
            e.reserve(b, offer);
            e.deliver(RUN, b.job, RESULT, proof(), ok(CHECKER));
            total += second;
        }
        (, uint128 spent, bytes32 active,) = e.runs(RUN);
        assertEq(active, bytes32(0));
        assertEq(spent, total);
        assertEq(e.earned(seller), total);
        e.close(RUN);
        assertEq(token.balanceOf(address(this)), 100000 - total);
        vm.prank(seller);
        e.withdraw();
        assertEq(token.balanceOf(seller), total);
        assertEq(token.balanceOf(address(e)), 0);
        vm.expectRevert();
        e.fund(RUN, 1);
    }

    function test_OnlyOneWinnerAndOneCredit() public {
        bytes memory offer = sig(PROVIDER, e.bidDigest(b));
        vm.prank(seller);
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.reserve(b, offer);
        reserve();
        Escrow.Bid memory other = b;
        other.job = bytes32("alt");
        bytes memory alt = sig(PROVIDER, e.bidDigest(other));
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.reserve(other, alt);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.close(RUN);
        bytes memory p = proof();
        bytes memory a = ok(CHECKER);
        e.deliver(RUN, JOB, RESULT, p, a);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.deliver(RUN, JOB, RESULT, p, a);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.award(RUN, JOB, a);
        vm.expectRevert(Escrow.Invalid.selector);
        e.reserve(b, offer);
        assertEq(e.earned(seller), 420);
    }

    function test_ProofScope() public {
        bytes memory offer = sig(PROVIDER, e.bidDigest(b));
        b.price = 500;
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.reserve(b, offer);
        b.price = 420;
        reserve();
        bytes memory p = proof();
        bytes memory a = ok(CHECKER);
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.deliver(RUN, JOB, bytes32("wrong"), p, a);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.deliver(bytes32("other"), JOB, RESULT, p, a);
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.deliver(RUN, JOB, RESULT, p, p);
        e.deliver(RUN, JOB, RESULT, p, "");
        e.award(RUN, JOB, a);
        assertEq(e.earned(seller), 420);
    }

    function test_WithheldApproval() public {
        reserve();
        vm.warp(b.deliverBy);
        e.deliver(RUN, JOB, RESULT, proof(), "");
        bytes memory check = ok(CHECKER);
        bytes memory appeal = ok(REVIEWER);
        vm.warp(b.deliverBy + 1 days);
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.award(RUN, JOB, appeal);
        vm.warp(b.deliverBy + 1 days + 1);
        vm.expectRevert(Escrow.Unauthorized.selector);
        e.award(RUN, JOB, check);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.release(RUN, JOB);
        vm.warp(b.deliverBy + 3 days);
        e.award(RUN, JOB, appeal);
        assertEq(e.earned(seller), 420);
    }

    function test_ExpiredEvidence() public {
        reserve();
        e.deliver(RUN, JOB, RESULT, proof(), "");
        bytes memory appeal = ok(REVIEWER);
        vm.warp(b.deliverBy + 3 days + 1);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.award(RUN, JOB, appeal);
        e.release(RUN, JOB);
        e.close(RUN);
        assertEq(token.balanceOf(address(this)), 100000);
        assertEq(e.earned(seller), 0);
    }

    function test_NoDelivery() public {
        reserve();
        vm.warp(b.deliverBy);
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.release(RUN, JOB);
        vm.warp(b.deliverBy + 1);
        bytes memory p = proof();
        vm.expectRevert(Escrow.WrongPhase.selector);
        e.deliver(RUN, JOB, RESULT, p, "");
        e.release(RUN, JOB);
        e.close(RUN);
        assertEq(token.balanceOf(address(this)), 100000);
    }

    function test_WithdrawOnlyOnceAndOnlyToProvider() public {
        reserve();
        e.deliver(RUN, JOB, RESULT, proof(), ok(CHECKER));
        token.setDivert(seller, address(400));
        vm.expectRevert(Escrow.Unbacked.selector);
        vm.prank(seller);
        e.withdraw();
        assertEq(e.earned(seller), 420);
        token.setDivert(seller, address(0));
        token.setHook(address(e), abi.encodeCall(e.withdraw, ()));
        vm.prank(seller);
        e.withdraw();
        assertFalse(token.hookResult());
        assertEq(token.balanceOf(seller), 420);
        assertEq(e.earned(seller), 0);
    }
}
