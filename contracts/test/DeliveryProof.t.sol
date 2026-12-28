// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {DeliveryEscrow as Escrow} from "../src/DeliveryEscrow.sol";
import {MockTIP20} from "./mocks/MockTIP20.sol";

// Abstract contract-wallet approval. No assumptions about signature construction.
contract DeliverySigner {
    bool public reject;

    function refuse() external {
        reject = true;
    }

    function isValidSignature(bytes32, bytes calldata) external view returns (bytes4) {
        return reject ? bytes4(0xffffffff) : bytes4(0x1626ba7e);
    }

    function take(Escrow e) external {
        e.withdraw();
    }
}

contract DeliveryProof {
    DeliverySigner seller;
    DeliverySigner verifier;
    MockTIP20 token;
    Escrow e;
    bytes32 constant RUN = bytes32("r");
    bytes32 constant JOB = bytes32("j");
    bytes32 constant OUT = bytes32("o");

    function setUp() public {
        seller = new DeliverySigner();
        verifier = new DeliverySigner();
        token = new MockTIP20();
        e = new Escrow(IERC20(address(token)), address(this), address(verifier), address(new DeliverySigner()));
        token.mint(address(this), type(uint128).max);
        token.approve(address(e), type(uint256).max);
    }

    function _bid(bytes32 job, uint128 amount) internal view returns (Escrow.Bid memory) {
        return Escrow.Bid(job, RUN, bytes32("t"), address(seller), amount, type(uint64).max - 1, type(uint64).max);
    }

    function _try(bytes memory data) private returns (bool ok) {
        (ok,) = address(e).call(data);
    }

    function check_reserve(uint128 limit, uint128 price) public {
        if (limit == 0) return;
        e.fund(RUN, limit);
        bool ok = _try(abi.encodeCall(e.reserve, (_bid(JOB, price), hex"01")));
        assert(ok == (price > 0 && price <= limit));
        (uint128 cap, uint128 spent, bytes32 active, bool closed) = e.runs(RUN);
        assert(cap == limit && spent == 0 && !closed && active == (ok ? JOB : bytes32(0)));
        assert(token.balanceOf(address(e)) == limit);
    }

    function check_conservation(uint128 limit, uint128 first, uint128 second) public {
        if (limit == 0 || first == 0 || first > limit) return;
        e.fund(RUN, limit);
        assert(_try(abi.encodeCall(e.reserve, (_bid(JOB, first), hex"01"))));
        assert(!_try(abi.encodeCall(e.close, (RUN))));
        assert(_try(abi.encodeCall(e.deliver, (RUN, JOB, OUT, hex"01", hex"01"))));
        assert(!_try(abi.encodeCall(e.award, (RUN, JOB, hex"01"))));
        assert(!_try(abi.encodeCall(e.reserve, (_bid(JOB, first), hex"01"))));
        bytes32 next = bytes32("k");
        bool ok = _try(abi.encodeCall(e.reserve, (_bid(next, second), hex"01")));
        assert(ok == (second > 0 && second <= limit - first));
        if (ok) assert(_try(abi.encodeCall(e.deliver, (RUN, next, OUT, hex"01", hex"01"))));
        (, uint128 spent, bytes32 active,) = e.runs(RUN);
        assert(active == 0 && spent <= limit && spent == first + (ok ? second : 0));
        assert(e.earned(address(seller)) == spent);
        assert(_try(abi.encodeCall(e.close, (RUN))));
        assert(token.balanceOf(address(e)) == spent);
        seller.take(e);
        assert(token.balanceOf(address(seller)) == spent && token.balanceOf(address(e)) == 0);
        assert(token.balanceOf(address(this)) == type(uint128).max - spent);
    }

    function check_refusal(bool refuseOffer) public {
        e.fund(RUN, 100);
        if (refuseOffer) seller.refuse();
        else verifier.refuse();
        assert(_try(abi.encodeCall(e.reserve, (_bid(JOB, 100), hex"01"))) != refuseOffer);
        assert(!_try(abi.encodeCall(e.deliver, (RUN, JOB, OUT, hex"01", hex"01"))));
        assert(e.earned(address(seller)) == 0 && token.balanceOf(address(e)) == 100);
    }
}
