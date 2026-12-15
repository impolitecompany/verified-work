// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";
import {AgreementEvaluator, ProviderSeat} from "../src/AgreementEvaluator.sol";
import {Deploy} from "../script/Deploy.s.sol";

/// @dev Runs the deployment logic of script/Deploy.s.sol in the test EVM (no broadcast, no file) and then a
///      whole job on the deployed stack.
contract DeployScriptTest is Test {
    address deployer = makeAddr("deployer");

    function test_Deploy_ConfiguresAWorkingStack() public {
        Deploy script = new Deploy();
        Deploy.Deployment memory d = script.simulate(deployer);
        AgreementEvaluator ae = AgreementEvaluator(d.evaluator);
        ERC8183 escrow = ERC8183(d.escrow);
        MockUSDC usdc = MockUSDC(d.token);

        assertEq(ae.owner(), deployer);
        assertEq(ae.treasury(), deployer);
        assertEq(ae.feeBps(), 200);
        assertEq(ae.trustedWindow(), 3600);
        assertEq(ae.settleWindow(), 3600);
        assertEq(address(ae.escrow()), d.escrow);
        assertEq(address(ae.token()), d.token);
        assertEq(address(ae.reputationSink()), address(0));
        assertEq(address(ae.seat()), d.seat);
        assertEq(ProviderSeat(d.seat).controller(), d.evaluator);
        assertEq(usdc.decimals(), 6);
        assertTrue(escrow.whitelistedHooks(d.evaluator));
        assertTrue(escrow.allowedPaymentTokens(d.token));
        assertEq(escrow.platformFeeBP() + escrow.evaluatorFeeBP(), 0);
        assertTrue(escrow.hasRole(escrow.ADMIN_ROLE(), deployer));
        assertTrue(escrow.hasRole(escrow.DEFAULT_ADMIN_ROLE(), deployer));
        assertEq(AgreementEvaluator(d.evaluatorImplementation).owner(), address(0), "implementation left uninitialised");

        // one agreed job end to end
        address caller = makeAddr("caller");
        address[3] memory prov = [makeAddr("a"), makeAddr("b"), makeAddr("t")];
        bytes32 task = keccak256("task");
        for (uint256 i = 0; i < 3; i++) {
            vm.prank(prov[i]);
            ae.setPrice(task, 1_000_000);
        }
        uint48 cd = uint48(block.timestamp + 100);
        uint48 rd = uint48(block.timestamp + 200);
        usdc.mint(caller, 4_000_000);
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(d.seat, d.evaluator, rd + 7200, "job", d.evaluator, 0);
        ae.openJob(
            jobId,
            AgreementEvaluator.OpenParams(
                prov[0], prov[1], prov[2], task, bytes32(0), 4_000_000, 1_000_000, 1_000_000, 1_000_000, cd, rd
            )
        );
        usdc.approve(d.escrow, 4_000_000);
        escrow.fund(jobId, d.token, 4_000_000, "");
        vm.stopPrank();
        bytes32 h = keccak256("answer");
        for (uint256 i = 0; i < 2; i++) {
            bytes32 c = ae.commitmentOf(jobId, prov[i], h, bytes32(i + 1));
            vm.prank(prov[i]);
            ae.commit(jobId, c);
        }
        for (uint256 i = 0; i < 2; i++) {
            vm.prank(prov[i]);
            ae.reveal(jobId, h, bytes32(i + 1));
        }
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(prov[0]), 990_000); // 1.00 - 1% (half of 200 bps)
        assertEq(usdc.balanceOf(deployer), 40_000); // treasury: 2 * 10_000 per payment
        assertEq(usdc.balanceOf(caller), 4_000_000 - 2 * 1_010_000);
    }

    function test_Deploy_RefusesUnlistedChains() public {
        Deploy script = new Deploy();
        vm.chainId(1);
        vm.expectRevert(abi.encodeWithSelector(Deploy.ChainNotAllowed.selector, 1));
        script.simulate(deployer);
        vm.expectRevert(abi.encodeWithSelector(Deploy.ChainNotAllowed.selector, 1));
        script.run();
    }
}
