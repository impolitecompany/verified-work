// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {Deploy} from "../script/Deploy.s.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";

contract DeployScriptTest is Test {
    address internal constant OUSD = 0x20c0000000000000000000006a37DA5C996874BE;
    address internal constant USDCE = 0x20C0000000000000000000009e8d7eB59B783726;
    bytes32 internal constant IMPL_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;

    Deploy internal script = new Deploy();
    address internal deployer = makeAddr("deployer");

    function test_Deploy_LocalChain() public {
        Deploy.Deployment memory d = script.simulate(deployer);
        WorkSettlement ws = WorkSettlement(d.settlement);
        assertEq(ws.owner(), deployer);
        assertEq(ws.treasury(), deployer);
        assertEq(ws.feeBps(), 200);
        assertEq(ws.trustedWindow(), 3600);
        assertFalse(ws.paused());
        assertEq(d.tokens.length, 0);
        assertEq(address(uint160(uint256(vm.load(d.settlement, IMPL_SLOT)))), d.implementation);
        // The implementation itself is locked.
        vm.expectRevert();
        WorkSettlement(d.implementation).initialize(deployer, deployer, 0, 3600);
    }

    function test_Deploy_TempoTestnetAllowlistsBothTokens() public {
        vm.chainId(42431);
        vm.etch(OUSD, hex"ef");
        vm.etch(USDCE, hex"ef");
        Deploy.Deployment memory d = script.simulate(deployer);
        WorkSettlement ws = WorkSettlement(d.settlement);
        assertTrue(ws.isTokenAllowed(OUSD));
        assertTrue(ws.isTokenAllowed(USDCE));
        assertEq(d.tokens.length, 2);
    }

    function test_Deploy_RefusesATokenWithoutCode() public {
        vm.chainId(42431);
        vm.etch(OUSD, hex"ef");
        vm.expectRevert(abi.encodeWithSelector(Deploy.TokenHasNoCode.selector, USDCE));
        script.simulate(deployer);
    }

    function test_Deploy_RefusesOtherChains() public {
        uint256[4] memory ids = [uint256(1), 4217, 8453, 5042002];
        for (uint256 i; i < ids.length; ++i) {
            vm.chainId(ids[i]);
            vm.expectRevert(abi.encodeWithSelector(Deploy.ChainNotAllowed.selector, ids[i]));
            script.simulate(deployer);
            vm.expectRevert(abi.encodeWithSelector(Deploy.ChainNotAllowed.selector, ids[i]));
            script.run();
        }
    }
}
