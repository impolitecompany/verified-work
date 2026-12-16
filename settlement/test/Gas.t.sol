// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {console2} from "forge-std/console2.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {ITIP20ChannelReserve} from "../src/interfaces/ITIP20ChannelReserve.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev Local gas report. Run with `forge test --match-contract GasTest --isolate -vv`: with --isolate
 *      every external call is its own transaction, so the numbers include the 21,000 intrinsic gas,
 *      calldata and cold accesses. These are Ethereum (Cancun) prices with the mock token and mock
 *      reserve; Tempo prices new storage slots very differently, see tools/tempo_sim.py for those.
 */
contract GasTest is SettlementTest {
    uint256 internal nonce = 1;

    function _next(bytes32 hA, bytes32 hB, bytes32 hT) internal returns (WorkSettlement.Settlement memory) {
        return _build(_auth(nonce++), hA, hB, hT);
    }

    function _batch(uint256 n, bytes32 hB, bytes32 hT) internal returns (WorkSettlement.Settlement[] memory jobs) {
        jobs = new WorkSettlement.Settlement[](n);
        for (uint256 i; i < n; ++i) {
            jobs[i] = _next(ANSWER, hB, hT);
        }
    }

    function _report(string memory label) internal returns (uint256 gasUsed) {
        gasUsed = vm.lastCallGas().gasTotalUsed;
        console2.log(string.concat(vm.toString(gasUsed), "  ", label));
    }

    function test_GasReport() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(callerPk, 1_000_000, address(0));
        bytes memory v1 = _voucher(callerPk, d, 400_000);
        bytes memory v2 = _voucher(callerPk, d, 500_000);
        ws.pull(d, 400_000, v1);
        _report("pull (credit slot exists)");

        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        ws.settle(s);
        _report("settle, agreed, first job of fresh parties");
        s = _next(ANSWER, ANSWER, 0);
        ws.settle(s);
        uint256 steady = _report("settle, agreed, steady state");
        s = _next(ANSWER, OTHER, ANSWER);
        ws.settle(s);
        _report("settle, escalated, first for the trusted provider");
        s = _next(ANSWER, OTHER, ANSWER);
        ws.settle(s);
        uint256 escalated = _report("settle, escalated, steady state");

        WorkSettlement.Settlement[] memory jobs = _batch(1, ANSWER, 0);
        ws.settleBatch(jobs, true);
        _report("settleBatch, 1 agreed job");
        jobs = _batch(10, ANSWER, 0);
        ws.settleBatch(jobs, true);
        uint256 b10 = _report("settleBatch, 10 agreed jobs");
        jobs = _batch(50, ANSWER, 0);
        ws.settleBatch(jobs, true);
        uint256 b50 = _report("settleBatch, 50 agreed jobs");
        console2.log(string.concat(vm.toString((b50 - b10) / 40), "  batch marginal per agreed job"));
        jobs = _batch(10, OTHER, ANSWER);
        ws.settleBatch(jobs, true);
        _report("settleBatch, 10 escalated jobs");

        WorkSettlement.PullRequest[] memory pulls = new WorkSettlement.PullRequest[](1);
        pulls[0] = WorkSettlement.PullRequest(d, 500_000, v2);
        jobs = _batch(10, ANSWER, 0);
        ws.pullAndSettleBatch(pulls, jobs, true);
        _report("pullAndSettleBatch, 1 voucher + 10 agreed jobs");

        vm.prank(pa);
        ws.withdraw(address(token), 1000, pa);
        _report("withdraw (recipient holds no tokens yet)");
        vm.prank(pa);
        ws.withdraw(address(token), 1000, pa);
        _report("withdraw (recipient holds tokens)");
        vm.prank(caller);
        ws.closeChannel(d, 500_000, 500_000, "");
        _report("closeChannel");
        vm.prank(caller);
        ws.lock(address(token), block.timestamp + 1 days);
        _report("lock");

        // The middle rung.
        ws.settle(_buildMid(_authMid(nonce++), ANSWER, ANSWER, 0, 0));
        _report("settle, agreed, steady state, job that names a mid provider");
        ws.settle(_buildMid(_authMid(nonce++), ANSWER, OTHER, ANSWER, 0));
        _report("settle, mid-decided, first for the mid provider");
        ws.settle(_buildMid(_authMid(nonce++), ANSWER, OTHER, ANSWER, 0));
        _report("settle, mid-decided, steady state");
        ws.settle(_buildMid(_authMid(nonce++), ANSWER, OTHER, THIRD, ANSWER));
        _report("settle, full escalation (mid matches neither, trusted matches A), steady state");
        ws.settle(_buildMid(_authMid(nonce++), ANSWER, OTHER, ANSWER, ANSWER));
        _report("settle, full escalation, mid, trusted and A equal (three payees), steady state");

        // The flat fee and the caps. Settlement reads the flat fee from the configuration slot it loads
        // anyway and never touches the caps or the total of credits.
        vm.prank(owner);
        ws.setFlatFee(2_500);
        WorkSettlement.JobAuthorization memory a = _auth(nonce++);
        a.budget = BUDGET + 2_500;
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        _report("settle, agreed, steady state, flat fee 2500");
        vm.startPrank(owner);
        ws.setFlatFee(0);
        ws.setCaps(1, 1);
        vm.stopPrank();
        s = _next(ANSWER, ANSWER, 0);
        ws.settle(s);
        _report("settle, agreed, steady state, caps set below the credits");
        vm.prank(pa);
        ws.withdraw(address(token), 1000, pa);
        _report("withdraw, caps set below the credits");
        vm.prank(owner);
        ws.setCaps(1e12, 1e12);
        token.mint(caller, 1000);
        vm.startPrank(caller);
        token.approve(address(ws), 1000);
        ws.deposit(address(token), 1000);
        _report("deposit, both caps set and not binding");
        vm.stopPrank();

        // Targets of the brief, checked on Ethereum prices here and on Tempo's node by tools/tempo_sim.py.
        assertLt(steady, 150_000);
        assertLt(escalated, 150_000);
        assertLt((b50 - b10) / 40, 100_000);
    }
}
