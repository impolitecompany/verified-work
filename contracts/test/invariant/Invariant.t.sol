// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {WorkSettlement} from "../../src/WorkSettlement.sol";
import {ITIP20ChannelReserve} from "../../src/interfaces/ITIP20ChannelReserve.sol";
import {SettlementTest} from "../utils/SettlementTest.sol";

/**
 * @dev Drives WorkSettlement with random pulls, deposits, settlements of every shape (valid and
 *      broken), withdrawals, locks and channel closes by five accounts that take every role.
 *      After each call it compares every account's credit with its credit before the call and records
 *      a violation unless a decrease is explained by that account's own withdrawal or by a job that
 *      the account itself authorized (and then by at most the job's budget).
 */
contract Handler is SettlementTest {
    uint256 internal constant ACTORS = 5;
    uint256[ACTORS] internal pks = [uint256(0x101), 0x202, 0x303, 0x404, 0x505];
    mapping(address => uint256) internal nextNonce;
    ITIP20ChannelReserve.ChannelDescriptor[] internal channels;
    mapping(uint256 => uint96) internal vouched;
    mapping(uint256 => uint96) internal deposited;
    mapping(uint256 => bool) internal closed;

    string public violation;
    uint256 public settled;
    uint256 public rejected;
    uint256 public withdrawn;
    uint256 public pulled;
    uint256 public withMid;
    uint256 public refusedByCap;
    uint256 public withFlatFee;

    function init() external {
        setUp();
        vm.startPrank(owner);
        for (uint256 i; i < ACTORS; ++i) {
            ws.setTrustedProvider(vm.addr(pks[i]), true);
            ws.setMidProvider(vm.addr(pks[i]), true);
        }
        vm.stopPrank();
        for (uint256 i; i < ACTORS; ++i) {
            channels.push(_fund(pks[i], 3_000_000));
            vouched[i] = 3_000_000;
            deposited[i] = 3_000_000;
        }
    }

    function target() external view returns (WorkSettlement) {
        return ws;
    }

    function tokenAddress() external view returns (address) {
        return address(token);
    }

    function accounts() public view returns (address[] memory list) {
        list = new address[](ACTORS + 6);
        for (uint256 i; i < ACTORS; ++i) {
            list[i] = vm.addr(pks[i]);
        }
        list[ACTORS] = treasury;
        list[ACTORS + 1] = caller;
        list[ACTORS + 2] = pa;
        list[ACTORS + 3] = pb;
        list[ACTORS + 4] = tp;
        list[ACTORS + 5] = mp;
    }

    function _snapshot() internal view returns (uint256[] memory credits) {
        address[] memory list = accounts();
        credits = new uint256[](list.length);
        for (uint256 i; i < list.length; ++i) {
            credits[i] = _credit(list[i]);
        }
    }

    /// @dev `allowed` may lose at most `maxLoss`; nobody else may lose anything.
    function _check(uint256[] memory before, address allowed, uint256 maxLoss, string memory what) internal {
        address[] memory list = accounts();
        for (uint256 i; i < list.length; ++i) {
            uint256 nowCredit = _credit(list[i]);
            if (nowCredit < before[i]) {
                if (list[i] != allowed || before[i] - nowCredit > maxLoss) violation = what;
            }
        }
    }

    function openAndPull(uint256 actor, uint96 depositAmount, uint96 voucherAmount) external {
        uint256 pk = pks[actor % ACTORS];
        depositAmount = uint96(bound(depositAmount, 1, 5_000_000));
        voucherAmount = uint96(bound(voucherAmount, 1, depositAmount));
        uint256[] memory before = _snapshot();
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(pk, depositAmount, address(0));
        bool ok = _tryPull(d, voucherAmount, _voucher(pk, d, voucherAmount));
        channels.push(d);
        vouched[channels.length - 1] = ok ? voucherAmount : 0;
        deposited[channels.length - 1] = depositAmount;
        _check(before, address(0), 0, "pull decreased a credit");
    }

    function pullMore(uint256 index, uint96 extra) external {
        if (channels.length == 0) return;
        index = index % channels.length;
        if (closed[index] || vouched[index] == deposited[index]) return;
        ITIP20ChannelReserve.ChannelDescriptor memory d = channels[index];
        uint96 amount = uint96(bound(extra, vouched[index] + 1, deposited[index]));
        uint256 pk = _pkOf(d.payer);
        uint256[] memory before = _snapshot();
        if (_tryPull(d, amount, _voucher(pk, d, amount))) vouched[index] = amount;
        _check(before, address(0), 0, "pull decreased a credit");
    }

    function closeChannel(uint256 index) external {
        if (channels.length == 0) return;
        index = index % channels.length;
        if (closed[index]) return;
        ITIP20ChannelReserve.ChannelDescriptor memory d = channels[index];
        uint256[] memory before = _snapshot();
        vm.prank(d.payer);
        ws.closeChannel(d, vouched[index], vouched[index], "");
        closed[index] = true;
        _check(before, address(0), 0, "close decreased a credit");
    }

    function deposit(uint256 actor, uint96 amount) external {
        address who = vm.addr(pks[actor % ACTORS]);
        amount = uint96(bound(amount, 0, 1_000_000));
        token.mint(who, amount);
        uint256[] memory before = _snapshot();
        uint256 total = ws.totalCredit(address(token));
        vm.startPrank(who);
        token.approve(address(ws), amount);
        try ws.deposit(address(token), amount) {
            // An inflow of zero is never refused, also when a cap was lowered below what is held.
            if (amount != 0) _checkCaps(who);
        } catch {
            _refused(who, amount, total, before);
        }
        vm.stopPrank();
        _check(before, address(0), 0, "deposit decreased a credit");
    }

    /// @dev A pull that may be refused by a cap. A refusal must be one that a cap explains and must
    ///      change nothing; an accepted inflow must leave the account and the total within the caps.
    function _tryPull(ITIP20ChannelReserve.ChannelDescriptor memory d, uint96 amount, bytes memory voucher)
        internal
        returns (bool ok)
    {
        uint256[] memory before = _snapshot();
        uint256 total = ws.totalCredit(address(token));
        bytes32 id = reserve.computeChannelId(
            d.payer, d.payee, d.operator, d.token, d.salt, d.authorizedSigner, d.expiringNonceHash
        );
        uint256 inflow = amount - reserve.getChannelState(id).settled;
        try ws.pull(d, amount, voucher) {
            pulled++;
            _checkCaps(d.payer);
            return true;
        } catch {
            _refused(d.payer, inflow, total, before);
        }
    }

    function _checkCaps(address who) internal {
        uint256 perAccount = ws.maxCreditPerAccount();
        uint256 perToken = ws.maxTotalPerToken();
        if (perAccount != 0 && _credit(who) > perAccount) violation = "inflow accepted above the account cap";
        if (perToken != 0 && ws.totalCredit(address(token)) > perToken) {
            violation = "inflow accepted above the total cap";
        }
    }

    function _refused(address who, uint256 inflow, uint256 totalBefore, uint256[] memory before) internal {
        refusedByCap++;
        uint256 perAccount = ws.maxCreditPerAccount();
        uint256 perToken = ws.maxTotalPerToken();
        bool explained = (perAccount != 0 && _credit(who) + inflow > perAccount)
            || (perToken != 0 && totalBefore + inflow > perToken);
        if (!explained) violation = "inflow refused though within the caps";
        if (ws.totalCredit(address(token)) != totalBefore) violation = "refused inflow changed the total";
        uint256[] memory nowCredits = _snapshot();
        for (uint256 i; i < before.length; ++i) {
            if (nowCredits[i] != before[i]) violation = "refused inflow changed a credit";
        }
    }

    /// @dev The owner moves the caps: off, or somewhere around the amounts in play.
    function setCaps(uint256 perAccount, uint256 perToken) external {
        perAccount = perAccount % 3 == 0 ? 0 : bound(perAccount, 1, 8_000_000);
        perToken = perToken % 3 == 0 ? 0 : bound(perToken, 1, 40_000_000);
        vm.prank(owner);
        ws.setCaps(perAccount, perToken);
    }

    function setFlatFee(uint256 value) external {
        vm.prank(owner);
        ws.setFlatFee(bound(value, 0, 10_000));
    }

    function withdraw(uint256 actor, uint256 amount, uint256 to) external {
        address[] memory list = accounts();
        address who = list[actor % list.length];
        uint256 credit = _credit(who);
        if (credit == 0 || block.timestamp < ws.lockedUntil(address(token), who)) return;
        amount = bound(amount, 1, credit);
        uint256[] memory before = _snapshot();
        vm.prank(who);
        ws.withdraw(address(token), amount, list[to % list.length]);
        withdrawn++;
        _check(before, who, amount, "withdraw took somebody else's credit");
        if (before[actor % list.length] - _credit(who) != amount) violation = "withdraw debited a wrong amount";
    }

    function withdrawTooMuch(uint256 actor, uint256 extra) external {
        address[] memory list = accounts();
        address who = list[actor % list.length];
        uint256[] memory before = _snapshot();
        vm.prank(who);
        try ws.withdraw(address(token), _credit(who) + bound(extra, 1, 1e12), who) {
            violation = "withdrew more than the credit";
        } catch {}
        _check(before, address(0), 0, "failed withdraw changed a credit");
    }

    function lock(uint256 actor, uint256 ahead) external {
        vm.prank(vm.addr(pks[actor % ACTORS]));
        try ws.lock(address(token), block.timestamp + bound(ahead, 1, 2 hours)) {} catch {}
    }

    function warp(uint256 by) external {
        vm.warp(block.timestamp + bound(by, 1, 3 hours));
    }

    /**
     * @param shape  low bits choose the answers; `breakIt` chooses one way to corrupt the settlement.
     *               Half of the jobs name a mid provider (the fifth actor), which answers or not.
     */
    function settle(uint256 seed, uint256 shape, uint256 breakIt, uint96 budget, bool viaBatch) external {
        uint256 c = seed % ACTORS;
        uint256 pkC = pks[c];
        uint256 pkA = pks[(c + 1 + (seed >> 8) % 2) % ACTORS];
        uint256 pkB = pks[(c + 3) % ACTORS];
        uint256 pkT = pks[(c + 4) % ACTORS];
        WorkSettlement.JobAuthorization memory a = _authFor(vm.addr(pkC), nextNonce[vm.addr(pkC)]);
        a.providerA = vm.addr(pkA);
        a.providerB = vm.addr(pkB);
        a.trustedProvider = vm.addr(pkT);
        uint256 pkM = pks[(c + 2 - (seed >> 8) % 2) % ACTORS];
        bool hasMid = (seed >> 3) % 2 == 1;
        if (hasMid) {
            a.midProvider = vm.addr(pkM);
            a.maxPriceMid = PRICE_M;
        }
        a.budget = budget % 4 == 0 ? bound(budget, 0, BUDGET) : (hasMid ? BUDGET + CHARGE_M : BUDGET) + ws.flatFee();
        // One time in three the reveal deadline is still ahead; otherwise it and, half of the time,
        // the trusted window are over, so every path is reachable.
        uint256 timing = (seed >> 16) % 3;
        a.revealDeadline = timing == 0 ? block.timestamp + 1 hours : block.timestamp - (timing - 1) * 2 hours;
        a.expiry = block.timestamp + 1 days;

        bytes32[4] memory answers = [bytes32(0), ANSWER, OTHER, THIRD];
        WorkSettlement.Settlement memory s = _buildWith(
            a, answers[shape % 4], answers[(shape >> 2) % 4], answers[(shape >> 4) % 4 % 3], pkC, pkA, pkB, pkT
        );
        // A mid answer, sometimes also on a job without a mid provider (which must be rejected).
        bool noMidProvider;
        bytes32 midAnswer = answers[(shape / 3) % 4];
        if (midAnswer != bytes32(0) && (hasMid || shape % 7 == 0)) {
            (bytes32 cA, bytes32 cB) = _commitments(a, s.answerHashA, s.answerHashB);
            s.priceMid = PRICE_M;
            s.midHash = midAnswer;
            s.midSig = _sig(pkM, _midDigest(_jobKey(a), PRICE_M, cA, cB, midAnswer));
            if (!hasMid) noMidProvider = true;
        }
        breakIt = breakIt % 20;
        bool badMidSig = breakIt == 8 && s.midHash != bytes32(0);
        if (badMidSig) s.midSig = _sig(pkT, _midDigest(_jobKey(a), PRICE_M, 0, 0, s.midHash));
        if (breakIt == 1) s.callerSig = _sig(pkA, _digest(_jobKey(a)));
        if (breakIt == 2) s.priceA += 1;
        if (breakIt == 3) s.auth.budget += 1; // not what the caller signed
        if (breakIt == 4) {
            if (s.answerHashB != bytes32(0)) s.saltB = bytes32("x");
            else s.commitmentB = bytes32("x");
        }
        if (breakIt == 5) s.auth.caller = vm.addr(pkT); // somebody else's credit, without their signature
        if (breakIt == 6 && a.nonce > 0) s = _buildWith(_replay(a), ANSWER, ANSWER, 0, pkC, pkA, pkB, pkT);

        uint256[] memory before = _snapshot();
        uint256 nonceBefore = ws.isNonceUsed(s.auth.caller, s.auth.nonce) ? 1 : 0;
        uint256 totalBefore = ws.totalCredit(address(token));
        bool ok;
        if (viaBatch) {
            WorkSettlement.Settlement[] memory jobs = new WorkSettlement.Settlement[](1);
            jobs[0] = s;
            ws.settleBatch(jobs, false);
            ok = nonceBefore == 0 && ws.isNonceUsed(s.auth.caller, s.auth.nonce);
        } else {
            try ws.settle(s) {
                ok = true;
            } catch {}
        }
        if (ws.totalCredit(address(token)) != totalBefore) violation = "settlement changed the total of credits";
        if (ok) {
            settled++;
            if (ws.flatFee() != 0 && _credit(vm.addr(pkC)) != before[c]) withFlatFee++;
            nextNonce[vm.addr(pkC)]++;
            if ((breakIt >= 1 && breakIt <= 5) || noMidProvider || badMidSig) {
                violation = "a corrupted settlement was accepted";
            }
            if (s.midHash != bytes32(0)) withMid++;
            if (breakIt == 6 && a.nonce > 0) violation = "a replay was accepted";
            _check(before, vm.addr(pkC), a.budget, "a job charged more than its budget or the wrong account");
        } else {
            rejected++;
            _check(before, address(0), 0, "a rejected job changed a credit");
        }
    }

    function _replay(WorkSettlement.JobAuthorization memory a)
        internal
        pure
        returns (WorkSettlement.JobAuthorization memory)
    {
        a.nonce -= 1;
        return a;
    }

    function _pkOf(address who) internal view returns (uint256) {
        for (uint256 i; i < ACTORS; ++i) {
            if (vm.addr(pks[i]) == who) return pks[i];
        }
        return callerPk;
    }
}

contract InvariantTest is SettlementTest {
    Handler internal handler;

    function setUp() public override {
        handler = new Handler();
        handler.init();
        targetContract(address(handler));
        bytes4[] memory selectors = new bytes4[](11);
        selectors[0] = Handler.openAndPull.selector;
        selectors[1] = Handler.pullMore.selector;
        selectors[2] = Handler.closeChannel.selector;
        selectors[3] = Handler.deposit.selector;
        selectors[4] = Handler.withdraw.selector;
        selectors[5] = Handler.withdrawTooMuch.selector;
        selectors[6] = Handler.lock.selector;
        selectors[7] = Handler.settle.selector;
        selectors[8] = Handler.warp.selector;
        selectors[9] = Handler.setCaps.selector;
        selectors[10] = Handler.setFlatFee.selector;
        targetSelector(FuzzSelector({addr: address(handler), selectors: selectors}));
        // more weight on settle
        bytes4[] memory more = new bytes4[](2);
        more[0] = Handler.settle.selector;
        more[1] = Handler.openAndPull.selector;
        targetSelector(FuzzSelector({addr: address(handler), selectors: more}));
    }

    /// @dev Sum of internal credits == token balance of the contract.
    function invariant_CreditsEqualBalance() public view {
        address[] memory list = handler.accounts();
        WorkSettlement target = handler.target();
        address tokenAddress = handler.tokenAddress();
        uint256 sum;
        for (uint256 i; i < list.length; ++i) {
            sum += target.creditOf(tokenAddress, list[i]);
        }
        (bool ok, bytes memory ret) =
            tokenAddress.staticcall(abi.encodeWithSignature("balanceOf(address)", address(target)));
        assertTrue(ok);
        assertEq(sum, abi.decode(ret, (uint256)), "credits != balance");
        // The running total is exactly the sum of credits (nothing is sent to the contract directly
        // in this campaign; if it were, the balance would be above both).
        assertEq(target.totalCredit(tokenAddress), sum, "total != sum of credits");
    }

    /// @dev No credit decreases except by its owner's withdrawal or a job its owner authorized.
    function invariant_NoUnexplainedDecrease() public view {
        assertEq(handler.violation(), "");
    }

    /// @dev Reach statistics of each run (shown with -vv); the campaign is only meaningful if it
    ///      settles jobs, see `test_HandlerReachesSettlements` for the hard check.
    function afterInvariant() public {
        emit log_named_uint("settled", handler.settled());
        emit log_named_uint("rejected", handler.rejected());
        emit log_named_uint("pulled", handler.pulled());
        emit log_named_uint("withdrawn", handler.withdrawn());
        emit log_named_uint("settled with a mid answer", handler.withMid());
        emit log_named_uint("inflows refused by a cap", handler.refusedByCap());
        emit log_named_uint("settled with a flat fee", handler.withFlatFee());
    }

    /// @dev A fixed handler sequence must settle jobs both ways and reject the corrupted ones.
    function test_HandlerReachesSettlements() public {
        for (uint256 i; i < 60; ++i) {
            // shape i: every combination of answers; no corruption; alternate single and batch, and
            // the time just after the reveal deadline with the time after the window
            handler.settle(i | ((1 + (i / 2) % 2) << 16), i, 0, 1, i % 2 == 0);
        }
        uint256 clean = handler.settled();
        assertGt(clean, 10);
        for (uint256 i; i < 30; ++i) {
            handler.settle(i | (2 << 16), 5, 1 + (i % 5), 1, i % 2 == 0);
        }
        assertEq(handler.settled(), clean, "corrupted jobs must not settle");
        assertGt(handler.withMid(), 3, "jobs carrying a mid answer must settle");
        assertEq(handler.violation(), "");
        invariant_CreditsEqualBalance();
    }

    /// @dev The same with a flat fee and with caps at and below what is held: jobs keep settling, the
    ///      refused inflows are the ones the caps explain, and the total stays the sum of credits.
    function test_HandlerReachesFlatFeeAndCaps() public {
        handler.setFlatFee(2_500);
        for (uint256 i; i < 40; ++i) {
            handler.settle(i | (1 << 16), i, 0, 1, i % 2 == 0);
        }
        assertGt(handler.withFlatFee(), 5, "jobs must settle with a flat fee");
        handler.setCaps(3_500_000, 30_000_000);
        uint256 settledBefore = handler.settled();
        for (uint256 i; i < 40; ++i) {
            handler.openAndPull(i, uint96(200_000 + i * 50_000), uint96(100_000 + i * 40_000));
            handler.deposit(i + 1, uint96(300_000 + i * 20_000));
            handler.pullMore(i, uint96(i * 77_777));
            handler.settle(i | (1 << 16), i, 0, 1, i % 2 == 0);
            handler.withdraw(i, 50_000, i + 2);
        }
        assertGt(handler.refusedByCap(), 5, "the caps must refuse inflows");
        assertGt(handler.pulled(), 5, "and accept others");
        assertGt(handler.settled(), settledBefore + 5, "jobs must settle while the caps refuse inflows");
        assertEq(handler.violation(), "");
        invariant_CreditsEqualBalance();
    }
}
