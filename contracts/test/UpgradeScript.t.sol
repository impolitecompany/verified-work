// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {stdError} from "forge-std/StdError.sol";
import {stdJson} from "forge-std/StdJson.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {Upgrade} from "../script/Upgrade.s.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {WorkSettlementV3} from "./fixtures/WorkSettlementV3.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev The upgrade of the deployed version (test/fixtures/WorkSettlementV3.sol, whose runtime code equals
 *      the testnet implementation 0xEC05...5b7f) to the current one, through script/Upgrade.s.sol. The
 *      fixture `ws` of SettlementTest is replaced by a proxy that starts on the deployed version, and
 *      state is made there with messages of that version (its JobAuthorization type, domain version 2).
 */
contract UpgradeScriptTest is SettlementTest {
    using stdJson for string;

    bytes32 internal constant IMPL_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    uint256 internal constant STRAY = 0;

    Upgrade internal script = new Upgrade();
    address internal deployed;
    WorkSettlementV3 internal old;
    address[] internal tokens;

    function setUp() public override {
        super.setUp();
        deployed = address(new WorkSettlementV3());
        old = WorkSettlementV3(
            address(
                new ERC1967Proxy(
                    deployed, abi.encodeCall(WorkSettlementV3.initialize, (owner, treasury, FEE_BPS, TRUSTED_WINDOW))
                )
            )
        );
        ws = WorkSettlement(address(old));
        vm.startPrank(owner);
        old.setTokenAllowed(address(token), true);
        old.setTrustedProvider(tp, true);
        old.setMidProvider(mp, true);
        vm.stopPrank();
        token.mint(caller, FUNDING);
        vm.startPrank(caller);
        token.approve(address(old), FUNDING);
        old.deposit(address(token), FUNDING);
        vm.stopPrank();
        tokens.push(address(token));
    }

    // ------------------------------------------------------------------------------------------
    // Messages of the deployed version
    // ------------------------------------------------------------------------------------------

    function _oldDigest(bytes32 structHash) internal view returns (bytes32) {
        bytes32 domain = keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("WorkSettlement"),
                keccak256("2"),
                block.chainid,
                address(old)
            )
        );
        return keccak256(abi.encodePacked("\x19\x01", domain, structHash));
    }

    function _oldAuth(uint256 nonce, bool withMid) internal view returns (WorkSettlementV3.JobAuthorization memory) {
        return WorkSettlementV3.JobAuthorization({
            caller: caller,
            nonce: nonce,
            token: address(token),
            providerA: pa,
            providerB: pb,
            midProvider: withMid ? mp : address(0),
            trustedProvider: tp,
            taskClass: bytes32("arith"),
            specHash: keccak256(abi.encode("spec", nonce)),
            maxPriceA: PRICE_A,
            maxPriceB: PRICE_B,
            maxPriceMid: withMid ? PRICE_M : 0,
            maxPriceTrusted: PRICE_T,
            maxFeeBps: FEE_BPS,
            budget: BUDGET_MID,
            revealDeadline: revealDeadline,
            expiry: expiry
        });
    }

    /// @dev A settlement of the deployed version: both reveal; a mid answer if `hM` is not zero.
    function _oldBuild(WorkSettlementV3.JobAuthorization memory a, bytes32 hA, bytes32 hB, bytes32 hM)
        internal
        view
        returns (WorkSettlementV3.Settlement memory s)
    {
        bytes32 jobKey = keccak256(abi.encode(old.JOB_AUTHORIZATION_TYPEHASH(), a));
        bytes32 cA = _commitment(jobKey, pa, hA, _saltA(jobKey));
        bytes32 cB = _commitment(jobKey, pb, hB, _saltB(jobKey));
        s.auth = a;
        s.priceA = PRICE_A;
        s.answerHashA = hA;
        s.saltA = _saltA(jobKey);
        s.priceB = PRICE_B;
        s.answerHashB = hB;
        s.saltB = _saltB(jobKey);
        s.callerSig = _sig(callerPk, _oldDigest(jobKey));
        s.sigA = _sig(
            aPk, _oldDigest(keccak256(abi.encode(old.PROVIDER_REVEAL_TYPEHASH(), jobKey, pa, PRICE_A, hA, s.saltA, cB)))
        );
        s.sigB = _sig(
            bPk, _oldDigest(keccak256(abi.encode(old.PROVIDER_REVEAL_TYPEHASH(), jobKey, pb, PRICE_B, hB, s.saltB, cA)))
        );
        if (hM != bytes32(0)) {
            s.priceMid = PRICE_M;
            s.midHash = hM;
            s.midSig =
                _sig(mPk, _oldDigest(keccak256(abi.encode(old.MID_ANSWER_TYPEHASH(), jobKey, PRICE_M, cA, cB, hM))));
        }
    }

    /// @dev State made by the deployed version: an agreed and a mid-decided job, a lock, a withdrawal.
    function _makeOldState() internal returns (WorkSettlementV3.Settlement memory openJob) {
        old.settle(_oldBuild(_oldAuth(0, false), ANSWER, ANSWER, 0));
        old.settle(_oldBuild(_oldAuth(300, true), ANSWER, OTHER, ANSWER));
        vm.prank(caller);
        old.lock(address(token), expiry);
        vm.prank(pb);
        old.withdraw(address(token), 22, pb);
        // A job that is open at the upgrade: fully signed under the deployed version, not yet settled.
        openJob = _oldBuild(_oldAuth(7, false), ANSWER, ANSWER, 0);
    }

    function _sum() internal view returns (uint256) {
        return _credit(caller) + _credit(pa) + _credit(pb) + _credit(mp) + _credit(tp) + _credit(treasury);
    }

    // ------------------------------------------------------------------------------------------

    function test_UpgradeScript_FromDeployedVersion_CreditsNoncesLocksAndConfigSurvive() public {
        WorkSettlementV3.Settlement memory openJob = _makeOldState();
        uint256[6] memory credits =
            [_credit(caller), _credit(pa), _credit(pb), _credit(mp), _credit(tp), _credit(treasury)];
        assertEq(credits[1], 2 * NET_A);
        assertEq(credits[2], NET_B - 22);
        assertEq(credits[3], NET_M);
        bytes32 oldSeparator = old.domainSeparator();

        Upgrade.Result memory r = script.simulate(address(ws), deployed, owner, tokens);
        assertEq(r.previousImplementation, deployed);
        assertEq(address(uint160(uint256(vm.load(address(ws), IMPL_SLOT)))), r.implementation);
        assertTrue(r.implementation != deployed);

        // Credits, used nonces, the lock, configuration and allowlists are what they were.
        assertEq(_credit(caller), credits[0]);
        assertEq(_credit(pa), credits[1]);
        assertEq(_credit(pb), credits[2]);
        assertEq(_credit(mp), credits[3]);
        assertEq(_credit(tp), credits[4]);
        assertEq(_credit(treasury), credits[5]);
        assertEq(_sum(), FUNDING - 22);
        assertEq(token.balanceOf(address(ws)), FUNDING - 22);
        assertEq(ws.nonceBitmap(caller, 0), 1);
        assertEq(ws.nonceBitmap(caller, 1), 1 << 44);
        assertTrue(ws.isNonceUsed(caller, 0));
        assertTrue(ws.isNonceUsed(caller, 300));
        assertFalse(ws.isNonceUsed(caller, 7));
        assertEq(ws.lockedUntil(address(token), caller), expiry);
        assertEq(ws.treasury(), treasury);
        assertEq(ws.feeBps(), FEE_BPS);
        assertEq(ws.trustedWindow(), TRUSTED_WINDOW);
        assertEq(ws.owner(), owner);
        assertFalse(ws.paused());
        assertTrue(ws.isTokenAllowed(address(token)));
        assertTrue(ws.isTrustedProvider(tp));
        assertTrue(ws.isMidProvider(mp));
        // New in this version: no flat fee and no caps until the owner sets them; the total of credits
        // was taken from the balance by the upgrade call; the domain version is 3.
        assertEq(ws.flatFee(), 0);
        assertEq(ws.maxCreditPerAccount(), 0);
        assertEq(ws.maxTotalPerToken(), 0);
        assertEq(ws.totalCredit(address(token)), FUNDING - 22);
        assertEq(ws.totalCredit(address(token)), _sum());
        assertTrue(ws.domainSeparator() != oldSeparator);
        assertEq(ws.domainSeparator(), _domain());

        // A nonce used before the upgrade stays used for jobs of the new type.
        _expectReject(_build(_auth(0), ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);
        _expectReject(_build(_auth(300), ANSWER, ANSWER, 0), WorkSettlement.Reason.NonceUsed);

        // The job that was open at the upgrade cannot be settled: its signatures are for the old type
        // and domain. (The same fields in the new struct, old signatures.)
        WorkSettlement.Settlement memory carried = _build(_auth(7), ANSWER, ANSWER, 0);
        carried.callerSig = openJob.callerSig;
        carried.sigA = openJob.sigA;
        carried.sigB = openJob.sigB;
        _expectReject(carried, WorkSettlement.Reason.BadCallerSignature);
        // The old entry point is gone too: the old Settlement encoding does not decode as the new one.
        (bool ok,) = address(ws).call(abi.encodeCall(WorkSettlementV3.settle, (openJob)));
        assertFalse(ok);
        assertFalse(ws.isNonceUsed(caller, 7));

        // Jobs signed for the new version settle against the surviving credit, with a flat fee once
        // the owner sets one; the total does not move.
        ws.settle(_build(_auth(7), ANSWER, ANSWER, 0));
        vm.prank(owner);
        ws.setFlatFee(2_500);
        WorkSettlement.JobAuthorization memory a = _authMid(8);
        a.budget = BUDGET_MID + 2_500;
        ws.settle(_buildMid(a, ANSWER, OTHER, ANSWER, 0));
        assertEq(_credit(pa), credits[1] + 2 * NET_A);
        assertEq(_credit(mp), credits[3] + NET_M);
        assertEq(_credit(caller), credits[0] - CHARGE_A - CHARGE_B - CHARGE_A - CHARGE_M - 2_500);
        assertEq(ws.totalCredit(address(token)), FUNDING - 22);
        assertEq(_sum(), FUNDING - 22);
        // The lock made before the upgrade still holds; a provider withdraws credit earned before it.
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.CreditIsLocked.selector, expiry));
        ws.withdraw(address(token), 1, caller);
        vm.prank(pa);
        ws.withdraw(address(token), credits[1], pa);
        assertEq(token.balanceOf(pa), credits[1]);
        assertEq(ws.totalCredit(address(token)), FUNDING - 22 - credits[1]);
        assertEq(ws.totalCredit(address(token)), token.balanceOf(address(ws)));
        // Caps set after the upgrade bind new inflows only.
        vm.prank(owner);
        ws.setCaps(1, 1);
        vm.prank(tp);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.InsufficientCredit.selector, 0, 1));
        ws.withdraw(address(token), 1, tp);
        vm.prank(mp);
        ws.withdraw(address(token), NET_M, mp);
        token.mint(pa, 5);
        vm.startPrank(pa);
        token.approve(address(ws), 5);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, 1, _credit(pa) + 5));
        ws.deposit(address(token), 5);
        vm.stopPrank();
    }

    /// @dev Why the upgrade call carries `initializeTotals`: without it the total of a token is zero
    ///      while credits exist, and a withdrawal cannot be subtracted from it. The owner's later call
    ///      repairs it. The script never upgrades this way.
    function test_Upgrade_WithoutInitializeTotals_WithdrawalsFailUntilItRuns() public {
        _makeOldState();
        WorkSettlement next = new WorkSettlement();
        vm.prank(owner);
        ws.upgradeToAndCall(address(next), "");
        assertEq(ws.totalCredit(address(token)), 0);
        vm.prank(pa);
        vm.expectRevert(stdError.arithmeticError);
        ws.withdraw(address(token), 1, pa);
        // Settlement is unaffected: it does not touch the total.
        ws.settle(_build(_auth(7), ANSWER, ANSWER, 0));

        vm.prank(stranger);
        vm.expectRevert();
        ws.initializeTotals(tokens);
        vm.prank(owner);
        ws.initializeTotals(tokens);
        assertEq(ws.totalCredit(address(token)), FUNDING - 22);
        vm.prank(pa);
        ws.withdraw(address(token), 3 * NET_A, pa);
        assertEq(ws.totalCredit(address(token)), _sum());
    }

    /// @dev Tokens that were sent to the contract directly belong to no credit. The migration cannot
    ///      tell them apart, so the total starts that much above the sum of credits: never below it.
    function test_UpgradeScript_StrayTokensMakeTheTotalAnUpperBound() public {
        _makeOldState();
        token.mint(address(ws), 999);
        script.simulate(address(ws), deployed, owner, tokens);
        assertEq(ws.totalCredit(address(token)), FUNDING - 22 + 999);
        assertEq(_sum(), FUNDING - 22);
        // Every credit can still be withdrawn.
        vm.warp(expiry);
        address[6] memory who = [caller, pa, pb, mp, tp, treasury];
        for (uint256 i; i < who.length; ++i) {
            uint256 credit = _credit(who[i]);
            if (credit == 0) continue;
            vm.prank(who[i]);
            ws.withdraw(address(token), credit, who[i]);
        }
        assertEq(ws.totalCredit(address(token)), 999);
        assertEq(token.balanceOf(address(ws)), 999);
    }

    function test_UpgradeScript_Refusals() public {
        // Not the owner.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NotOwner.selector, stranger, owner));
        script.simulate(address(ws), deployed, stranger, tokens);
        // The file names another implementation than the proxy uses.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.StaleDeploymentFile.selector, address(0xDEAD), deployed));
        script.simulate(address(ws), address(0xDEAD), owner, tokens);
        // No contract at the recorded address.
        vm.expectRevert(abi.encodeWithSelector(Upgrade.NoCodeAtProxy.selector, address(0xBEEF)));
        script.simulate(address(0xBEEF), deployed, owner, tokens);
        // Other chains, mainnet included.
        uint256[3] memory ids = [uint256(1), 4217, 8453];
        for (uint256 i; i < ids.length; ++i) {
            vm.chainId(ids[i]);
            vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, ids[i]));
            script.simulate(address(ws), deployed, owner, tokens);
            vm.expectRevert(abi.encodeWithSelector(Upgrade.ChainNotAllowed.selector, ids[i]));
            script.run();
        }
        assertEq(address(uint160(uint256(vm.load(address(ws), IMPL_SLOT)))), deployed);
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
}
