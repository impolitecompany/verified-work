// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";
import {AgreementEvaluator} from "../src/AgreementEvaluator.sol";
import {Deploy} from "../script/Deploy.s.sol";
import {Upgrade} from "../script/Upgrade.s.sol";

/// @dev Runs script/Upgrade.s.sol's logic in the test EVM (no broadcast) on a stack deployed by
///      script/Deploy.s.sol's logic, with a job in flight across the upgrade.
contract UpgradeScriptTest is Test {
    address deployer = makeAddr("deployer");
    address caller = makeAddr("caller");
    address[3] prov = [makeAddr("a"), makeAddr("b"), makeAddr("t")];
    bytes32 constant TASK = keccak256("task");
    bytes32 constant H = keccak256("answer");

    Deploy.Deployment d;
    AgreementEvaluator ae;
    ERC8183 escrow;
    MockUSDC usdc;
    Upgrade script;

    function setUp() public {
        d = new Deploy().simulate(deployer);
        ae = AgreementEvaluator(d.evaluator);
        escrow = ERC8183(d.escrow);
        usdc = MockUSDC(d.token);
        script = new Upgrade();
        for (uint256 i = 0; i < 3; i++) {
            vm.prank(prov[i]);
            ae.setPrice(TASK, 1_000_000);
        }
    }

    function _openFundCommit() internal returns (uint256 jobId) {
        uint48 cd = uint48(block.timestamp + 100);
        uint48 rd = uint48(block.timestamp + 200);
        usdc.mint(caller, 4_000_000);
        vm.startPrank(caller);
        jobId = escrow.createJob(d.seat, d.evaluator, rd + 7200, "job", d.evaluator, 0);
        ae.openJob(
            jobId,
            AgreementEvaluator.OpenParams(
                prov[0], prov[1], prov[2], TASK, bytes32(0), 4_000_000, 1_000_000, 1_000_000, 1_000_000, cd, rd
            )
        );
        usdc.approve(d.escrow, 4_000_000);
        escrow.fund(jobId, d.token, 4_000_000, "");
        vm.stopPrank();
        for (uint256 i = 0; i < 2; i++) {
            bytes32 c = ae.commitmentOf(jobId, prov[i], H, bytes32(i + 1));
            vm.prank(prov[i]);
            ae.commit(jobId, c);
        }
    }

    function _revealFinalizeAndCheck(uint256 jobId) internal {
        for (uint256 i = 0; i < 2; i++) {
            vm.prank(prov[i]);
            ae.reveal(jobId, H, bytes32(i + 1));
        }
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(prov[0]), 990_000);
        assertEq(usdc.balanceOf(prov[1]), 990_000);
        assertEq(usdc.balanceOf(deployer), 40_000);
        assertEq(usdc.balanceOf(caller), 4_000_000 - 2 * 1_010_000);
        assertEq(usdc.balanceOf(d.escrow), 0);
    }

    function test_UpgradeScript_UpgradesWithAJobInFlight() public {
        uint256 jobId = _openFundCommit();
        vm.prank(deployer);
        ae.setFeeBps(1000); // the job keeps its 200 bps snapshot across the upgrade

        Upgrade.Result memory r = script.simulate(d.evaluator, deployer);

        assertEq(r.evaluator, d.evaluator);
        assertEq(r.owner, deployer);
        assertEq(r.previousImplementation, d.evaluatorImplementation);
        assertTrue(r.newImplementation != d.evaluatorImplementation);
        assertTrue(r.newImplementation.code.length != 0);
        assertEq(AgreementEvaluator(r.newImplementation).owner(), address(0), "new implementation left uninitialised");
        assertEq(ae.owner(), deployer);
        assertEq(address(ae.seat()), d.seat);
        assertEq(ae.feeBps(), 1000);
        _revealFinalizeAndCheck(jobId);
    }

    function test_UpgradeScript_ReadsTheProxyFromTheDeploymentFile() public {
        string memory path = "cache/upgrade-script-test.json";
        vm.writeJson(vm.serializeAddress("t", "evaluator", d.evaluator), path);
        assertEq(script.evaluatorFrom(path), d.evaluator);
        assertEq(script.deploymentPath(), "deployments/31337.json");
        vm.chainId(5042002);
        assertEq(script.deploymentPath(), "deployments/5042002.json");
    }

    function test_UpgradeScript_RefusesANonOwner() public {
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NotOwner.selector, caller, deployer));
        script.simulate(d.evaluator, caller);
    }

    function test_UpgradeScript_RefusesAnAddressThatIsNotAProxy() public {
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NotAProxy.selector, d.token));
        script.simulate(d.token, deployer);
    }

    function test_UpgradeScript_RefusesAnAddressWithoutCode() public {
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NotAProxy.selector, address(0xdead)));
        script.simulate(address(0xdead), deployer);
    }

    function test_UpgradeScript_RefusesUnlistedChains() public {
        vm.chainId(1);
        vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, 1));
        script.simulate(d.evaluator, deployer);
        vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, 1));
        script.run();
        vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, 1));
        script.dryRun();
    }
}
