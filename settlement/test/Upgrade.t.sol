// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {OwnableUpgradeable} from "@openzeppelin/contracts-upgradeable/access/OwnableUpgradeable.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

contract WorkSettlementV2 is WorkSettlement {
    function version() external pure returns (uint256) {
        return 2;
    }
}

contract UpgradeTest is SettlementTest {
    bytes32 internal constant IMPL_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;

    function test_Upgrade_PreservesCreditsBitmapsLocksAndConfig() public {
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(300), ANSWER, OTHER, ANSWER));
        vm.prank(caller);
        ws.lock(address(token), expiry);
        uint256[5] memory credits = [_credit(caller), _credit(pa), _credit(pb), _credit(tp), _credit(treasury)];
        bytes32 separator = ws.domainSeparator();

        WorkSettlementV2 v2 = new WorkSettlementV2();
        vm.prank(owner);
        ws.upgradeToAndCall(address(v2), "");
        assertEq(address(uint160(uint256(vm.load(address(ws), IMPL_SLOT)))), address(v2));
        assertEq(WorkSettlementV2(address(ws)).version(), 2);

        assertEq(_credit(caller), credits[0]);
        assertEq(_credit(pa), credits[1]);
        assertEq(_credit(pb), credits[2]);
        assertEq(_credit(tp), credits[3]);
        assertEq(_credit(treasury), credits[4]);
        assertEq(ws.nonceBitmap(caller, 0), 1);
        assertEq(ws.nonceBitmap(caller, 1), 1 << 44);
        assertEq(ws.lockedUntil(address(token), caller), expiry);
        assertEq(ws.treasury(), treasury);
        assertEq(ws.feeBps(), FEE_BPS);
        assertEq(ws.trustedWindow(), TRUSTED_WINDOW);
        assertEq(ws.owner(), owner);
        assertTrue(ws.isTokenAllowed(address(token)));
        assertTrue(ws.isTrustedProvider(tp));
        assertEq(ws.domainSeparator(), separator);

        // Replay protection and signatures made before the upgrade still hold after it.
        _expectReject(_build(_auth(0), ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);
        ws.settle(_build(_auth(1), ANSWER, ANSWER, 0));
        vm.prank(pa);
        ws.withdraw(address(token), credits[1], pa);
        assertEq(token.balanceOf(pa), credits[1]);
    }

    function test_Upgrade_OnlyOwnerAndNotReinitializable() public {
        WorkSettlementV2 v2 = new WorkSettlementV2();
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        vm.prank(stranger);
        ws.upgradeToAndCall(address(v2), "");
        vm.prank(owner);
        vm.expectRevert();
        ws.upgradeToAndCall(address(v2), abi.encodeCall(WorkSettlement.initialize, (stranger, stranger, 0, 3600)));
        // The implementation cannot be used directly.
        vm.expectRevert();
        impl.upgradeToAndCall(address(v2), "");
    }
}
