// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Vm} from "forge-std/Vm.sol";
import {Initializable} from "@openzeppelin/contracts-upgradeable/proxy/utils/Initializable.sol";
import {OwnableUpgradeable} from "@openzeppelin/contracts-upgradeable/access/OwnableUpgradeable.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {ITIP20ChannelReserve} from "../src/interfaces/ITIP20ChannelReserve.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/// @dev The flat per-job fee and the deposit caps. The fixture funds `caller` with FUNDING through a
///      channel; the flat fee and both caps start at zero (off).
contract FlatFeeAndCapsTest is SettlementTest {
    uint256 internal constant FLAT = 2_500;
    // fee of an agreed job at 200 bps: 2 * 100 for A and 2 * 123 for B
    uint256 internal constant PCT_AGREED = 446;

    struct Settled {
        WorkSettlement.Outcome outcome;
        uint256 flags;
        uint256 paidA;
        uint256 paidB;
        uint256 paidMid;
        uint256 paidTrusted;
        uint256 fee;
        uint256 flatFee;
    }

    function _setFlat(uint256 value) internal {
        vm.prank(owner);
        ws.setFlatFee(value);
    }

    function _setCaps(uint256 perAccount, uint256 total) internal {
        vm.prank(owner);
        ws.setCaps(perAccount, total);
    }

    /// @dev Settles and returns the fields of the JobSettled event.
    function _settle(WorkSettlement.Settlement memory s) internal returns (Settled memory e) {
        vm.recordLogs();
        ws.settle(s);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(logs.length, 1);
        assertEq(logs[0].topics[0], WorkSettlement.JobSettled.selector);
        uint256 result;
        (,,,,,,,, result, e.paidMid, e.flatFee) = abi.decode(
            logs[0].data,
            (address, address, address, address, address, bytes32, bytes32, bytes32, uint256, uint256, uint256)
        );
        (e.outcome, e.flags, e.paidA, e.paidB, e.paidTrusted, e.fee) = ws.decodeResult(result);
    }

    function _deposit(address who, uint256 amount) internal {
        token.mint(who, amount);
        vm.startPrank(who);
        token.approve(address(ws), amount);
        ws.deposit(address(token), amount);
        vm.stopPrank();
    }

    function _sumOfCredits() internal view returns (uint256) {
        return
            _credit(caller) + _credit(pa) + _credit(pb) + _credit(mp) + _credit(tp) + _credit(treasury)
                + _credit(stranger);
    }

    // ------------------------------------------------------------------------------------------
    // Flat fee: configuration
    // ------------------------------------------------------------------------------------------

    function test_FlatFee_DefaultsToZero_AndNothingChanges() public {
        assertEq(ws.flatFee(), 0);
        assertEq(ws.MAX_FLAT_FEE(), 10_000);
        Settled memory e = _settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(e.fee, PCT_AGREED);
        assertEq(e.flatFee, 0);
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_B);
        assertEq(_credit(treasury), PCT_AGREED);
    }

    function test_FlatFee_Setter() public {
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        ws.setFlatFee(FLAT);

        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.FlatFeeUpdated(0, FLAT);
        _setFlat(FLAT);
        assertEq(ws.flatFee(), FLAT);

        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.FlatFeeUpdated(FLAT, 10_000);
        _setFlat(10_000);
        assertEq(ws.flatFee(), 10_000);

        vm.prank(owner);
        vm.expectRevert(WorkSettlement.FlatFeeTooHigh.selector);
        ws.setFlatFee(10_001);
        // The other fields of the configuration slot are untouched.
        assertEq(ws.treasury(), treasury);
        assertEq(ws.feeBps(), FEE_BPS);
        assertEq(ws.trustedWindow(), TRUSTED_WINDOW);
        assertFalse(ws.paused());
        _setFlat(0);
        assertEq(ws.flatFee(), 0);
    }

    // ------------------------------------------------------------------------------------------
    // Flat fee: charged once per job that pays somebody
    // ------------------------------------------------------------------------------------------

    function test_FlatFee_Agreed_ExactBalances() public {
        _setFlat(FLAT);
        Settled memory e = _settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(uint256(e.outcome), uint256(WorkSettlement.Outcome.Agreed));
        assertEq(e.paidA, NET_A);
        assertEq(e.paidB, NET_B);
        assertEq(e.fee, PCT_AGREED + FLAT, "the fee in the result word is everything the treasury got");
        assertEq(e.flatFee, FLAT, "the flat part is its own field");
        assertEq(_credit(pa), NET_A);
        assertEq(_credit(pb), NET_B);
        assertEq(_credit(treasury), PCT_AGREED + FLAT);
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_B - FLAT);
        assertEq(_sumOfCredits(), FUNDING);
        assertEq(token.balanceOf(address(ws)), FUNDING);
    }

    function test_FlatFee_MidDecided_ExactBalances() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.budget = BUDGET_MID + FLAT;
        Settled memory e = _settle(_buildMid(a, ANSWER, OTHER, ANSWER, 0));
        assertEq(uint256(e.outcome), uint256(WorkSettlement.Outcome.MidDecided));
        assertEq(e.fee, 200 + 600 + FLAT);
        assertEq(e.flatFee, FLAT);
        assertEq(_credit(mp), NET_M);
        assertEq(_credit(treasury), 800 + FLAT);
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_M - FLAT);
    }

    function test_FlatFee_Escalated_OnePayee_ChargedOnce() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.budget = BUDGET + FLAT;
        // The trusted answer equals neither low-cost answer: the trusted provider is the only payee.
        Settled memory e = _settle(_build(a, ANSWER, OTHER, THIRD));
        assertEq(uint256(e.outcome), uint256(WorkSettlement.Outcome.Escalated));
        assertEq(e.paidA + e.paidB + e.paidMid, 0);
        assertEq(e.paidTrusted, NET_T);
        assertEq(e.fee, 2_000 + FLAT);
        assertEq(e.flatFee, FLAT);
        assertEq(_credit(treasury), 2_000 + FLAT);
        assertEq(_credit(caller), FUNDING - CHARGE_T - FLAT);
    }

    function test_FlatFee_Escalated_ThreePayees_ChargedOnce() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.budget = CHARGE_A + CHARGE_M + CHARGE_T + FLAT;
        Settled memory e = _settle(_buildMid(a, ANSWER, OTHER, ANSWER, ANSWER));
        assertEq(e.fee, 200 + 600 + 2_000 + FLAT);
        assertEq(e.flatFee, FLAT);
        assertEq(_credit(caller), FUNDING - CHARGE_A - CHARGE_M - CHARGE_T - FLAT);
        assertEq(_sumOfCredits(), FUNDING);
    }

    function test_FlatFee_Unresolved_ChargesNothing() public {
        _setFlat(FLAT);
        _afterTrustedWindow();
        Settled memory e = _settle(_build(_auth(0), ANSWER, OTHER, 0));
        assertEq(uint256(e.outcome), uint256(WorkSettlement.Outcome.Unresolved));
        assertEq(e.fee, 0);
        assertEq(e.flatFee, 0);
        assertEq(_credit(caller), FUNDING);
        assertEq(_credit(treasury), 0);
        assertTrue(ws.isNonceUsed(caller, 0));
    }

    function test_FlatFee_OncePerJobInABatch() public {
        _setFlat(FLAT);
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](3);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = _build(_auth(1), ANSWER, ANSWER, 0);
        WorkSettlement.JobAuthorization memory a = _auth(2);
        a.budget = BUDGET + FLAT;
        jobs[2] = _build(a, ANSWER, OTHER, ANSWER);
        ws.settleBatch(jobs, true);
        assertEq(_credit(treasury), 2 * PCT_AGREED + 200 + 2_000 + 3 * FLAT);
        assertEq(_credit(caller), FUNDING - 3 * CHARGE_A - 2 * CHARGE_B - CHARGE_T - 3 * FLAT);
        assertEq(_sumOfCredits(), FUNDING);
    }

    // ------------------------------------------------------------------------------------------
    // Flat fee: the caller's protections
    // ------------------------------------------------------------------------------------------

    function test_FlatFee_AboveTheCallersMaximum_Rejected() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxFlatFee = FLAT - 1;
        WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
        _expectReject(s, WorkSettlement.Reason.FlatFeeAboveMax);
        assertEq(uint256(WorkSettlement.Reason.FlatFeeAboveMax), 26);
        // In a non-strict batch it is skipped like any other invalid job.
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = s;
        jobs[1] = _build(_auth(1), ANSWER, ANSWER, 0);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.JobRejected(_jobKey(a), WorkSettlement.Reason.FlatFeeAboveMax);
        ws.settleBatch(jobs, false);
        assertFalse(ws.isNonceUsed(caller, 0));
        assertTrue(ws.isNonceUsed(caller, 1));
        // The owner lowers the fee to the caller's maximum: the same signed job settles.
        _setFlat(FLAT - 1);
        ws.settle(s);
        assertEq(_credit(caller), FUNDING - 2 * (CHARGE_A + CHARGE_B) - FLAT - (FLAT - 1));
    }

    function test_FlatFee_RaisedAfterSigning_CallerProtected() public {
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxFlatFee = 0;
        WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
        _setFlat(1);
        _expectReject(s, WorkSettlement.Reason.FlatFeeAboveMax);
        // Also when the job would settle as Unresolved and be charged nothing: the rule does not
        // depend on the outcome.
        WorkSettlement.JobAuthorization memory b = _auth(1);
        b.maxFlatFee = 0;
        WorkSettlement.Settlement memory u = _build(b, ANSWER, OTHER, 0);
        _afterTrustedWindow();
        _expectReject(u, WorkSettlement.Reason.FlatFeeAboveMax);
        _setFlat(0);
        ws.settle(s);
        ws.settle(u);
    }

    function test_FlatFee_MaxFlatFeeIsSigned() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.maxFlatFee = FLAT - 1;
        WorkSettlement.Settlement memory s = _build(a, ANSWER, ANSWER, 0);
        s.auth.maxFlatFee = FLAT; // not what the caller signed
        _expectReject(s, WorkSettlement.Reason.BadCallerSignature);
    }

    function test_FlatFee_CountsTowardBudget_ExactAndOneShort() public {
        _setFlat(FLAT);
        WorkSettlement.JobAuthorization memory a = _auth(0);
        a.budget = CHARGE_A + CHARGE_B + FLAT - 1;
        _expectReject(_build(a, ANSWER, ANSWER, 0), WorkSettlement.Reason.OverBudget);
        a.budget = CHARGE_A + CHARGE_B + FLAT;
        ws.settle(_build(a, ANSWER, ANSWER, 0));
        assertEq(_credit(caller), FUNDING - a.budget);

        // Escalated: the budget must cover the trusted provider, A and the flat fee.
        WorkSettlement.JobAuthorization memory b = _auth(1);
        b.budget = CHARGE_A + CHARGE_T + FLAT - 1;
        _expectReject(_build(b, ANSWER, OTHER, ANSWER), WorkSettlement.Reason.OverBudget);
        b.budget = CHARGE_A + CHARGE_T + FLAT;
        ws.settle(_build(b, ANSWER, OTHER, ANSWER));

        // Unresolved costs nothing, so a zero budget is enough even with a flat fee set.
        WorkSettlement.JobAuthorization memory c = _auth(2);
        c.budget = 0;
        _afterTrustedWindow();
        ws.settle(_build(c, ANSWER, OTHER, 0));
    }

    function test_FlatFee_InsufficientCreditByOneUnit() public {
        _setFlat(FLAT);
        uint256 need = CHARGE_A + CHARGE_B + FLAT;
        vm.prank(caller);
        ws.withdraw(address(token), FUNDING - need + 1, caller);
        WorkSettlement.Settlement memory s = _build(_auth(0), ANSWER, ANSWER, 0);
        _expectReject(s, WorkSettlement.Reason.InsufficientCredit);
        _deposit(caller, 1);
        ws.settle(s);
        assertEq(_credit(caller), 0);
        assertEq(_credit(treasury), PCT_AGREED + FLAT);
    }

    function test_FlatFee_TreasuryChangeAppliesToBothParts() public {
        _setFlat(FLAT);
        address other = makeAddr("other treasury");
        vm.prank(owner);
        ws.setTreasury(other);
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        assertEq(_credit(other), PCT_AGREED + FLAT);
        assertEq(_credit(treasury), 0);
    }

    /// @dev Conservation with every fee part: for any prices, percentage fee, flat fee and outcome the
    ///      caller is charged sum(price + half) + flat, the treasury gets sum(2 * half) + flat, and the
    ///      credits moved sum to zero. Unresolved moves nothing.
    function testFuzz_FeeIdentitiesWithFlatFee(uint56 priceM, uint56 priceT, uint16 feeBps, uint16 flat, uint8 shape)
        public
    {
        feeBps = uint16(bound(feeBps, 0, 2000));
        flat = uint16(bound(flat, 0, 10_000));
        vm.startPrank(owner);
        ws.setFeeBps(feeBps);
        ws.setFlatFee(flat);
        vm.stopPrank();
        WorkSettlement.JobAuthorization memory a = _authMid(0);
        a.maxPriceMid = priceM;
        a.maxPriceTrusted = priceT;
        a.maxFeeBps = 2000;
        a.maxFlatFee = 10_000;
        _deposit(caller, uint256(type(uint64).max));
        uint256 funded = _credit(caller);
        // shape 0: agreed. 1: mid decides for A. 2: trusted decides, mid agrees. 3: trusted decides,
        // mid does not. 4: unresolved (mid matches nothing, no trusted answer, after the window).
        shape = shape % 5;
        bytes32 hB = shape == 0 ? ANSWER : OTHER;
        bytes32 hM = shape == 0 ? bytes32(0) : (shape >= 3 ? THIRD : ANSWER);
        bytes32 hT = shape == 2 || shape == 3 ? ANSWER : bytes32(0);

        uint256 halfA = PRICE_A * feeBps / 20000;
        uint256 halfB = shape == 0 ? PRICE_B * feeBps / 20000 : 0;
        uint256 halfM = shape == 1 || shape == 2 ? uint256(priceM) * feeBps / 20000 : 0;
        uint256 halfT = shape == 2 || shape == 3 ? uint256(priceT) * feeBps / 20000 : 0;
        uint256 prices = PRICE_A + (shape == 0 ? PRICE_B : 0) + (shape == 1 || shape == 2 ? priceM : 0)
            + (shape == 2 || shape == 3 ? priceT : 0);
        uint256 charge = shape == 4 ? 0 : prices + halfA + halfB + halfM + halfT + flat;
        a.budget = charge;

        bytes32 jobKey = _jobKey(a);
        WorkSettlement.Settlement memory s = _build(a, ANSWER, hB, 0);
        (bytes32 cA, bytes32 cB) = _commitments(a, ANSWER, hB);
        if (hM != bytes32(0)) {
            s.priceMid = priceM;
            s.midHash = hM;
            s.midSig = _sig(mPk, _midDigest(jobKey, priceM, cA, cB, hM));
        }
        if (hT != bytes32(0)) {
            s.priceTrusted = priceT;
            s.trustedHash = hT;
            s.trustedSig = _sig(tPk, _trustedDigest(jobKey, priceT, cA, cB, hT));
        }
        if (shape == 4) {
            // A mid answer that decides nothing can be carried after the window only if it is on record.
            ws.postMidAnswer(a, priceM, cA, cB, hM, s.midSig);
            _afterTrustedWindow();
        }
        Settled memory e = _settle(s);

        assertEq(funded - _credit(caller), charge, "caller charged");
        if (shape == 4) {
            assertEq(_credit(treasury) + _credit(pa) + _credit(pb) + _credit(mp) + _credit(tp), 0);
            assertEq(e.fee + e.flatFee, 0);
            return;
        }
        assertEq(_credit(treasury), 2 * (halfA + halfB + halfM + halfT) + flat, "treasury");
        assertEq(e.fee, _credit(treasury), "event fee");
        assertEq(e.flatFee, flat, "event flat fee");
        assertEq(_credit(pa) + _credit(pb) + _credit(mp) + _credit(tp), prices - halfA - halfB - halfM - halfT);
        assertEq(e.paidA + e.paidB + e.paidMid + e.paidTrusted + e.fee, charge, "event amounts sum to the charge");
        assertEq(_sumOfCredits(), funded, "credits moved sum to zero");
        assertEq(ws.totalCredit(address(token)), funded, "settlement does not change the total");
    }

    // ------------------------------------------------------------------------------------------
    // Total of credits
    // ------------------------------------------------------------------------------------------

    function test_Total_FollowsEveryInflowAndOutflow_NotSettlement() public {
        assertEq(ws.totalCredit(address(token)), FUNDING, "the fixture's pull");
        _deposit(stranger, 5_000);
        assertEq(ws.totalCredit(address(token)), FUNDING + 5_000);

        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(1), ANSWER, OTHER, ANSWER));
        assertEq(ws.totalCredit(address(token)), FUNDING + 5_000, "settlement moves credit, it creates none");

        vm.prank(pa);
        ws.withdraw(address(token), NET_A, pa);
        assertEq(ws.totalCredit(address(token)), FUNDING + 5_000 - NET_A);

        // closeChannel capturing 700 above what was settled.
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 1_000, address(0));
        ws.pull(d, 100, _voucher(strangerPk, d, 100));
        assertEq(ws.totalCredit(address(token)), FUNDING + 5_100 - NET_A);
        bytes memory v = _voucher(strangerPk, d, 800);
        vm.prank(stranger);
        ws.closeChannel(d, 800, 800, v);
        assertEq(ws.totalCredit(address(token)), FUNDING + 5_800 - NET_A);

        assertEq(ws.totalCredit(address(token)), _sumOfCredits());
        assertEq(ws.totalCredit(address(token)), token.balanceOf(address(ws)));
        assertEq(ws.totalCredit(address(0xdead)), 0);
    }

    function test_Total_TokensSentDirectlyAreNotCounted() public {
        token.mint(address(ws), 777);
        assertEq(ws.totalCredit(address(token)), FUNDING);
        assertEq(token.balanceOf(address(ws)), FUNDING + 777);
    }

    // ------------------------------------------------------------------------------------------
    // Caps: configuration
    // ------------------------------------------------------------------------------------------

    function test_Caps_DefaultOff_AndSetter() public {
        assertEq(ws.maxCreditPerAccount(), 0);
        assertEq(ws.maxTotalPerToken(), 0);
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        ws.setCaps(1, 2);

        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.CapsUpdated(1_000_000, 50_000_000);
        _setCaps(1_000_000, 50_000_000);
        assertEq(ws.maxCreditPerAccount(), 1_000_000);
        assertEq(ws.maxTotalPerToken(), 50_000_000);

        vm.prank(owner);
        vm.expectRevert(WorkSettlement.AmountTooLarge.selector);
        ws.setCaps(uint256(type(uint128).max) + 1, 0);
        vm.prank(owner);
        vm.expectRevert(WorkSettlement.AmountTooLarge.selector);
        ws.setCaps(0, uint256(type(uint128).max) + 1);
        _setCaps(0, 0);
        assertEq(ws.maxCreditPerAccount(), 0);
        assertEq(ws.maxTotalPerToken(), 0);
    }

    // ------------------------------------------------------------------------------------------
    // Caps: at the boundary
    // ------------------------------------------------------------------------------------------

    function test_Caps_PerAccount_Deposit_AtTheBoundary() public {
        _setCaps(FUNDING + 1_000, 0);
        _deposit(caller, 1_000); // exactly at the cap
        assertEq(_credit(caller), FUNDING + 1_000);
        token.mint(caller, 1);
        vm.startPrank(caller);
        token.approve(address(ws), 1);
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, FUNDING + 1_000, FUNDING + 1_001)
        );
        ws.deposit(address(token), 1);
        vm.stopPrank();
        assertEq(token.balanceOf(caller), 1, "a refused deposit takes nothing");
        // Another account has its own room.
        _deposit(stranger, FUNDING + 1_000);
        assertEq(_credit(stranger), FUNDING + 1_000);
    }

    function test_Caps_PerAccount_Pull_AtTheBoundary_AndASmallerVoucherRecovers() public {
        _setCaps(1_000, 0);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 5_000, address(0));
        bytes memory tooMuch = _voucher(strangerPk, d, 1_001);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, 1_000, 1_001));
        ws.pull(d, 1_001, tooMuch);
        assertEq(_credit(stranger), 0);
        assertEq(token.balanceOf(address(ws)), FUNDING, "the reserve's settle was undone with the revert");
        // A voucher is cumulative and all of it is pulled or none: the payer signs a smaller one.
        ws.pull(d, 1_000, _voucher(strangerPk, d, 1_000));
        assertEq(_credit(stranger), 1_000);
        // Room comes back when credit is spent or withdrawn; the larger voucher then pulls its delta.
        vm.prank(stranger);
        ws.withdraw(address(token), 400, stranger);
        bytes memory larger = _voucher(strangerPk, d, 1_401);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, 1_000, 1_001));
        ws.pull(d, 1_401, larger);
        ws.pull(d, 1_400, _voucher(strangerPk, d, 1_400));
        assertEq(_credit(stranger), 1_000);
    }

    function test_Caps_Total_AtTheBoundary() public {
        _setCaps(0, FUNDING + 1_000);
        _deposit(stranger, 600);
        _deposit(pa, 400); // exactly at the cap
        assertEq(ws.totalCredit(address(token)), FUNDING + 1_000);
        token.mint(pb, 1);
        vm.startPrank(pb);
        token.approve(address(ws), 1);
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.TotalCapExceeded.selector, FUNDING + 1_000, FUNDING + 1_001)
        );
        ws.deposit(address(token), 1);
        vm.stopPrank();
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 5_000, address(0));
        bytes memory v = _voucher(strangerPk, d, 1);
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.TotalCapExceeded.selector, FUNDING + 1_000, FUNDING + 1_001)
        );
        ws.pull(d, 1, v);
        // A withdrawal makes room for exactly as much.
        vm.prank(pa);
        ws.withdraw(address(token), 250, pa);
        ws.pull(d, 250, _voucher(strangerPk, d, 250));
        assertEq(ws.totalCredit(address(token)), FUNDING + 1_000);
    }

    function test_Caps_BothApply_TheTighterOneRefuses() public {
        _setCaps(2_000, FUNDING + 1_500);
        _deposit(stranger, 1_500);
        token.mint(pa, 1);
        vm.startPrank(pa);
        token.approve(address(ws), 1);
        // pa is far below its own cap, but the token is full.
        vm.expectRevert(
            abi.encodeWithSelector(WorkSettlement.TotalCapExceeded.selector, FUNDING + 1_500, FUNDING + 1_501)
        );
        ws.deposit(address(token), 1);
        vm.stopPrank();
    }

    function test_Caps_ArePerToken_ForTheTotal() public {
        _setCaps(0, FUNDING);
        // The first token is full; a second allowlisted token has its own total.
        vm.etch(address(0x70CE2), address(token).code);
        vm.prank(owner);
        ws.setTokenAllowed(address(0x70CE2), true);
        (bool ok,) = address(0x70CE2).call(abi.encodeWithSignature("mint(address,uint256)", stranger, 500));
        assertTrue(ok);
        vm.startPrank(stranger);
        (ok,) = address(0x70CE2).call(abi.encodeWithSignature("approve(address,uint256)", address(ws), 500));
        assertTrue(ok);
        ws.deposit(address(0x70CE2), 500);
        vm.stopPrank();
        assertEq(ws.totalCredit(address(0x70CE2)), 500);
        assertEq(ws.totalCredit(address(token)), FUNDING);
    }

    // ------------------------------------------------------------------------------------------
    // Caps: only inflows
    // ------------------------------------------------------------------------------------------

    function test_Caps_LoweredBelowExistingBalances_OnlyNewInflowsRefused() public {
        _deposit(stranger, 3_000);
        // Both caps far below what is already there.
        _setCaps(1, 1);
        // Existing credit keeps settling jobs; providers and the treasury are credited above the cap.
        ws.settle(_build(_auth(0), ANSWER, ANSWER, 0));
        ws.settle(_build(_auth(1), ANSWER, OTHER, ANSWER));
        assertEq(_credit(pa), 2 * NET_A);
        assertEq(_credit(tp), NET_T);
        assertGt(_credit(tp), ws.maxCreditPerAccount());
        // Everybody withdraws, in part and in full.
        vm.prank(pa);
        ws.withdraw(address(token), 2 * NET_A, pa);
        vm.prank(stranger);
        ws.withdraw(address(token), 1_000, stranger);
        vm.prank(caller);
        ws.withdraw(address(token), 5_000_000, caller);
        assertEq(_credit(stranger), 2_000);
        // New inflows are refused, each kind.
        token.mint(stranger, 1);
        vm.startPrank(stranger);
        token.approve(address(ws), 1);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, 1, 2_001));
        ws.deposit(address(token), 1);
        vm.stopPrank();
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(aPk, 100, address(0));
        bytes memory v = _voucher(aPk, d, 1);
        // pa has no credit left, so one unit is within its own cap; the total refuses it.
        uint256 total = ws.totalCredit(address(token));
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.TotalCapExceeded.selector, 1, total + 1));
        ws.pull(d, 1, v);
        // The caps come off: inflows work again.
        _setCaps(0, 0);
        ws.pull(d, 1, v);
        assertEq(_credit(pa), 1);
        assertEq(ws.totalCredit(address(token)), _sumOfCredits());
    }

    function test_Caps_SettlementCreditsAreNeverCapped() public {
        _setCaps(FUNDING, FUNDING);
        // The total is exactly at its cap and the caller at its own; jobs still settle, and the
        // trusted provider ends far above nothing it deposited.
        for (uint256 i; i < 5; ++i) {
            ws.settle(_build(_auth(i), ANSWER, OTHER, ANSWER));
        }
        assertEq(_credit(tp), 5 * NET_T);
        assertEq(ws.totalCredit(address(token)), FUNDING);
    }

    function test_Caps_ZeroInflowIsNeverRefused() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 1_000, address(0));
        ws.pull(d, 600, _voucher(strangerPk, d, 600));
        _setCaps(1, 1);
        // Closing with capture equal to what is settled brings nothing in: the caller's exit is open
        // however low the caps are.
        vm.prank(stranger);
        ws.closeChannel(d, 600, 600, "");
        assertEq(token.balanceOf(stranger), 400);
        assertEq(_credit(stranger), 600);
        vm.prank(stranger);
        ws.withdraw(address(token), 600, stranger);
        assertEq(token.balanceOf(stranger), 1_000);
    }

    function test_Caps_CloseChannelCaptureIsAnInflow() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 1_000, address(0));
        ws.pull(d, 600, _voucher(strangerPk, d, 600));
        _setCaps(700, 0);
        bytes memory v = _voucher(strangerPk, d, 800);
        // Capturing 200 more would take the payer to 800.
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, 700, 800));
        ws.closeChannel(d, 800, 800, v);
        // Capturing 100 more fits; the reserve refunds the rest.
        vm.prank(stranger);
        ws.closeChannel(d, 800, 700, v);
        assertEq(_credit(stranger), 700);
        assertEq(token.balanceOf(stranger), 300);
        assertEq(ws.totalCredit(address(token)), FUNDING + 700);
    }

    // ------------------------------------------------------------------------------------------
    // Caps: in a batch
    // ------------------------------------------------------------------------------------------

    function test_Caps_CappedPullInANonStrictBatch_IsSkipped_AndJobsStillSettle() public {
        _setCaps(FUNDING, 0);
        // The caller is exactly at its cap. A further voucher of its own cannot be pulled, a voucher of
        // another payer can, and the caller's jobs settle against the credit it already has.
        ITIP20ChannelReserve.ChannelDescriptor memory capped = _open(callerPk, 50_000, address(0));
        ITIP20ChannelReserve.ChannelDescriptor memory fine = _open(strangerPk, 50_000, address(0));
        WorkSettlement.PullRequest[] memory pulls = new WorkSettlement.PullRequest[](2);
        pulls[0] = WorkSettlement.PullRequest(capped, 40_000, _voucher(callerPk, capped, 40_000));
        pulls[1] = WorkSettlement.PullRequest(fine, 30_000, _voucher(strangerPk, fine, 30_000));
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](2);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        jobs[1] = _build(_auth(1), ANSWER, OTHER, ANSWER);

        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.PullRejected(caller, address(token), 40_000);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.Pulled(stranger, address(token), 30_000, 30_000);
        ws.pullAndSettleBatch(pulls, jobs, false);

        assertEq(_credit(caller), FUNDING - 2 * CHARGE_A - CHARGE_B - CHARGE_T, "jobs settled from existing credit");
        assertEq(_credit(stranger), 30_000);
        assertEq(_credit(pa), 2 * NET_A);
        assertEq(token.balanceOf(address(ws)), FUNDING + 30_000, "the capped pull moved no token");
        assertEq(ws.totalCredit(address(token)), FUNDING + 30_000);
        bytes32 id = reserve.computeChannelId(
            capped.payer,
            capped.payee,
            capped.operator,
            capped.token,
            capped.salt,
            capped.authorizedSigner,
            capped.expiringNonceHash
        );
        assertEq(reserve.getChannelState(id).settled, 0, "the channel is as it was");

        // The settlements made room: the same voucher is good now, nothing was burnt.
        ws.pull(capped, 40_000, pulls[0].signature);
        assertEq(_credit(caller), FUNDING - 2 * CHARGE_A - CHARGE_B - CHARGE_T + 40_000);
    }

    function test_Caps_CappedPullInAStrictBatch_RevertsEverything() public {
        _setCaps(FUNDING, 0);
        ITIP20ChannelReserve.ChannelDescriptor memory capped = _open(callerPk, 50_000, address(0));
        WorkSettlement.PullRequest[] memory pulls = new WorkSettlement.PullRequest[](1);
        pulls[0] = WorkSettlement.PullRequest(capped, 40_000, _voucher(callerPk, capped, 40_000));
        WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](1);
        jobs[0] = _build(_auth(0), ANSWER, ANSWER, 0);
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.AccountCapExceeded.selector, FUNDING, FUNDING + 40_000));
        ws.pullAndSettleBatch(pulls, jobs, true);
        assertFalse(ws.isNonceUsed(caller, 0));
    }

    function test_Caps_TotalCapInANonStrictBatch_IsSkipped() public {
        _setCaps(0, FUNDING + 10);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 50_000, address(0));
        WorkSettlement.PullRequest[] memory pulls = new WorkSettlement.PullRequest[](2);
        pulls[0] = WorkSettlement.PullRequest(d, 11, _voucher(strangerPk, d, 11));
        pulls[1] = WorkSettlement.PullRequest(d, 10, _voucher(strangerPk, d, 10));
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.PullRejected(stranger, address(token), 11);
        vm.expectEmit(true, true, true, true, address(ws));
        emit WorkSettlement.Pulled(stranger, address(token), 10, 10);
        ws.pullAndSettleBatch(pulls, new WorkSettlement.Settlement[](0), false);
        assertEq(_credit(stranger), 10);
    }

    function test_PullForBatch_OnlyTheContractItself() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(strangerPk, 1_000, address(0));
        bytes memory v = _voucher(strangerPk, d, 500);
        vm.expectRevert(WorkSettlement.OnlySelf.selector);
        ws.pullForBatch(d, 500, v);
        vm.prank(owner);
        vm.expectRevert(WorkSettlement.OnlySelf.selector);
        ws.pullForBatch(d, 500, v);
        assertEq(_credit(stranger), 0);
    }

    // ------------------------------------------------------------------------------------------
    // initializeTotals: the one-time migration of an upgraded proxy
    // ------------------------------------------------------------------------------------------

    function test_InitializeTotals_OwnerOnly_Once() public {
        address[] memory tokens = new address[](1);
        tokens[0] = address(token);
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        ws.initializeTotals(tokens);
        vm.prank(owner);
        ws.initializeTotals(tokens);
        assertEq(ws.totalCredit(address(token)), FUNDING);
        vm.prank(owner);
        vm.expectRevert(Initializable.InvalidInitialization.selector);
        ws.initializeTotals(tokens);
        // Not on the implementation.
        vm.expectRevert();
        impl.initializeTotals(tokens);
    }
}
