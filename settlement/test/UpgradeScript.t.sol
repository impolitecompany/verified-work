// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {stdJson} from "forge-std/StdJson.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {Upgrade} from "../script/Upgrade.s.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {WorkSettlementV1} from "./fixtures/WorkSettlementV1.sol";
import {MockTIP20} from "./mocks/MockTIP20.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev The upgrade of the deployed version (test/fixtures/WorkSettlementV1.sol, whose runtime code equals
 *      the testnet implementation) to the current one, through script/Upgrade.s.sol. The fixture `ws`
 *      of SettlementTest is replaced by a proxy that starts on V1.
 */
contract UpgradeScriptTest is SettlementTest {
    using stdJson for string;

    bytes32 internal constant IMPL_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    // keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.WorkSettlement")) - 1)) & ~0xff
    uint256 internal constant STORAGE_BASE = 0x8e0b2be745d3d755b86f928c47e651356f2b7a54d0c9f17d1e4c1d7bd349e000;

    Upgrade internal script = new Upgrade();
    address internal v1;

    function setUp() public override {
        super.setUp();
        v1 = address(new WorkSettlementV1());
        ws = WorkSettlement(
            address(
                new ERC1967Proxy(
                    v1, abi.encodeCall(WorkSettlementV1.initialize, (owner, treasury, FEE_BPS, TRUSTED_WINDOW))
                )
            )
        );
        vm.startPrank(owner);
        ws.setTokenAllowed(address(token), true);
        ws.setTrustedProvider(tp, true);
        vm.stopPrank();
        token.mint(caller, FUNDING);
        vm.startPrank(caller);
        token.approve(address(ws), FUNDING);
        ws.deposit(address(token), FUNDING);
        vm.stopPrank();
    }

    function test_UpgradeScript_FromDeployedVersion_PreservesStateAndAddsEvidence() public {
        // State made by the deployed version: two settled jobs, a lock, and a posted reveal (old format).
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(300), ANSWER, OTHER, ANSWER));
        vm.prank(caller);
        ws.lock(address(token), expiry);
        WorkSettlement.JobAuthorization memory open = _auth(7);
        bytes32 openKey = _jobKey(open);
        {
            bytes32 cA = _commitment(openKey, pa, ANSWER, _saltA(openKey));
            bytes memory revealSig = _sig(bPk, _revealDigest(openKey, pb, PRICE_B, OTHER, _saltB(openKey), cA));
            bytes memory commitSigA = _sig(aPk, _commitDigest(openKey, pa, PRICE_A, cA));
            vm.prank(pb);
            WorkSettlementV1(address(ws))
                .postReveal(_v1(open), PRICE_B, OTHER, _saltB(openKey), PRICE_A, cA, revealSig, commitSigA);
            assertEq(WorkSettlementV1(address(ws)).evidenceOf(openKey), 2);
        }
        uint256[5] memory credits = [_credit(caller), _credit(pa), _credit(pb), _credit(tp), _credit(treasury)];
        bytes32 separator = ws.domainSeparator();

        Upgrade.Result memory r = script.simulate(address(ws), v1, owner);
        assertEq(r.previousImplementation, v1);
        assertEq(address(uint160(uint256(vm.load(address(ws), IMPL_SLOT)))), r.implementation);
        assertTrue(r.implementation != v1);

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
        _expectReject(_build(_auth(0), ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);

        // The old-format evidence of the open job is still in its slot and is no longer read:
        // the new evidence of that job is empty.
        bytes32 oldSlot = keccak256(abi.encode(openKey, STORAGE_BASE + 5));
        assertEq(uint256(vm.load(address(ws), oldSlot)), 2);
        (bytes32 postedA, bytes32 postedB, bytes32 postedT) = ws.postedEvidence(openKey);
        assertEq(postedA | postedB | postedT, bytes32(0));

        // Signatures made before the upgrade settle after it, and the new evidence path works.
        WorkSettlement.Settlement memory s = _build(open, ANSWER, OTHER, ANSWER);
        ws.postTrustedAnswer(
            open,
            PRICE_T,
            _commitment(openKey, pa, ANSWER, _saltA(openKey)),
            _commitment(openKey, pb, OTHER, _saltB(openKey)),
            ANSWER,
            s.trustedSig
        );
        _afterTrustedWindow();
        _expectReject(_build(open, ANSWER, OTHER, 0), WorkSettlement.Reason.TrustedAnswerPosted);
        ws.settle(s);
        ws.clearEvidence(open);
        assertEq(uint256(vm.load(address(ws), oldSlot)), 0);
        vm.prank(pa);
        ws.withdraw(address(token), 1, pa);
    }

    function test_UpgradeScript_Refusals() public {
        // Not the owner.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NotOwner.selector, stranger, owner));
        script.simulate(address(ws), v1, stranger);
        // The file names another implementation than the proxy uses.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.StaleDeploymentFile.selector, address(0xDEAD), v1));
        script.simulate(address(ws), address(0xDEAD), owner);
        // No contract at the recorded address.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NoCodeAtProxy.selector, address(0xBEEF)));
        script.simulate(address(0xBEEF), v1, owner);
        // Other chains, mainnet included.
        uint256[3] memory ids = [uint256(1), 4217, 8453];
        for (uint256 i; i < ids.length; ++i) {
            vm.chainId(ids[i]);
            vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, ids[i]));
            script.simulate(address(ws), v1, owner);
            vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, ids[i]));
            script.run();
        }
        assertEq(address(uint160(uint256(vm.load(address(ws), IMPL_SLOT)))), v1);
    }

    function test_UpgradeScript_RewritesTheDeploymentFile() public {
        string memory path = "deployments/upgrade-script-test.json";
        string memory before = vm.readFile("test/fixtures/deployment.json");
        Upgrade.Result memory r = Upgrade.Result({
            settlement: before.readAddress(".settlement"),
            previousImplementation: before.readAddress(".implementation"),
            implementation: address(0x1234)
        });
        script.write(path, before, r);
        string memory written = vm.readFile(path);
        vm.removeFile(path);
        assertEq(written.readAddress(".implementation"), address(0x1234));
        assertEq(written.readAddress(".previousImplementation"), before.readAddress(".implementation"));
        assertEq(written.readAddress(".settlement"), before.readAddress(".settlement"));
        assertEq(written.readUint(".chainId"), 42431);
        assertEq(written.readBool(".broadcast"), true);
        assertEq(written.readAddress(".owner"), before.readAddress(".owner"));
        assertEq(written.readAddress(".deployer"), before.readAddress(".deployer"));
        assertEq(written.readAddress(".treasury"), before.readAddress(".treasury"));
        assertEq(written.readUint(".feeBps"), 200);
        assertEq(written.readUint(".trustedWindow"), 3600);
        assertEq(written.readAddressArray(".tokens").length, 2);
        assertEq(written.readAddressArray(".tokens")[1], before.readAddressArray(".tokens")[1]);
        assertEq(script.deploymentPath(42431), "deployments/42431.json");
    }

    function _v1(WorkSettlement.JobAuthorization memory a)
        internal
        pure
        returns (WorkSettlementV1.JobAuthorization memory b)
    {
        // Same fields in the same order; converted through the ABI encoding.
        b = abi.decode(abi.encode(a), (WorkSettlementV1.JobAuthorization));
    }
}
