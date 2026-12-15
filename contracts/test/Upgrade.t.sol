// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {Initializable} from "@openzeppelin/contracts-upgradeable/proxy/utils/Initializable.sol";
import {OwnableUpgradeable} from "@openzeppelin/contracts-upgradeable/access/OwnableUpgradeable.sol";
import {ERC8183} from "erc8183/ERC8183.sol";

import {AgreementEvaluator, ProviderSeat} from "../src/AgreementEvaluator.sol";
import {Fixture} from "./AgreementEvaluator.t.sol";

/// @dev A harmless next version: new code, plus new state in its own ERC-7201 namespace.
contract AgreementEvaluatorV2 is AgreementEvaluator {
    /// @custom:storage-location erc7201:verifiedwork.storage.AgreementEvaluatorV2
    struct V2Storage {
        uint256 counter;
    }

    // keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.AgreementEvaluatorV2")) - 1)) & ~bytes32(uint256(0xff))
    bytes32 private constant V2_LOCATION = 0x40a2762322b42ab928bd1e291e2e3e9c52cb60a960e85be813074b4bf120b600;

    function version() external pure returns (uint256) {
        return 2;
    }

    function bump() external returns (uint256) {
        V2Storage storage v;
        assembly {
            v.slot := V2_LOCATION
        }
        return ++v.counter;
    }
}

/// @dev What a malicious or compromised upgrade key can do: an implementation that releases the whole
///      remaining budget of any funded, unexpired job to an address of the owner's choosing.
contract EvilEvaluator is AgreementEvaluator {
    function steal(uint256 jobId, address to) external onlyOwner {
        EvaluatorStorage storage $ = _s();
        ERC8183.Job memory ej = $.escrow.getJob(jobId);
        $.seat.claim(jobId, ej.budget, bytes32(uint256(0xbad)));
        $.escrow.approveClaim(jobId, ej.budget, bytes32(uint256(0xbad)), "");
        $.token.transfer(to, $.token.balanceOf(address(this)));
    }
}

contract UpgradeTest is Fixture {
    bytes32 constant IMPL_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    bytes32 constant LOC = 0x874ebe994e6d2c07fbb55a09444140fa41bf9dd458c7028b932ea50e9343aa00;

    function _impl() internal view returns (address) {
        return address(uint160(uint256(vm.load(address(ae), IMPL_SLOT))));
    }

    // ------------------------------------------------------------ initializer

    function test_Upgrade_InitializeCannotBeCalledTwice() public {
        vm.expectRevert(Initializable.InvalidInitialization.selector);
        ae.initialize(escrow, IERC20(address(usdc)), sink, stranger, stranger, 0, 1, 1);
        vm.prank(admin);
        vm.expectRevert(Initializable.InvalidInitialization.selector);
        ae.initialize(escrow, IERC20(address(usdc)), sink, stranger, stranger, 0, 1, 1);
        assertEq(ae.owner(), admin);
    }

    function test_Upgrade_ImplementationCannotBeInitialized() public {
        AgreementEvaluator impl = AgreementEvaluator(_impl());
        vm.expectRevert(Initializable.InvalidInitialization.selector);
        impl.initialize(escrow, IERC20(address(usdc)), sink, stranger, stranger, 0, 1, 1);
        assertEq(impl.owner(), address(0));
        assertEq(address(impl.seat()), address(0));
        assertEq(address(impl.escrow()), address(0));

        AgreementEvaluator fresh = new AgreementEvaluator();
        vm.expectRevert(Initializable.InvalidInitialization.selector);
        fresh.initialize(escrow, IERC20(address(usdc)), sink, stranger, stranger, 0, 1, 1);
    }

    /// @dev The implementation cannot be upgraded or used directly either (UUPS onlyProxy, no owner).
    function test_Upgrade_ImplementationIsInert() public {
        AgreementEvaluator impl = AgreementEvaluator(_impl());
        AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
        vm.expectRevert();
        impl.upgradeToAndCall(address(v2), "");
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        impl.setFeeBps(1);
    }

    function test_Upgrade_InitializeRejectsZeroAddresses() public {
        AgreementEvaluator impl = new AgreementEvaluator();
        address[4] memory args = [address(escrow), address(usdc), admin, treasury];
        for (uint256 i = 0; i < 4; i++) {
            address[4] memory a = args;
            a[i] = address(0);
            bytes memory init = abi.encodeCall(
                AgreementEvaluator.initialize, (ERC8183(a[0]), IERC20(a[1]), sink, a[2], a[3], 250, 3600, 3600)
            );
            vm.expectRevert(AgreementEvaluator.ZeroAddress.selector);
            new ERC1967Proxy(address(impl), init);
        }
    }

    // ------------------------------------------------------------ who may upgrade

    function test_Upgrade_OnlyOwner() public {
        AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
        address[4] memory others = [stranger, caller, provA, treasury];
        for (uint256 i = 0; i < others.length; i++) {
            vm.prank(others[i]);
            vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, others[i]));
            ae.upgradeToAndCall(address(v2), "");
        }
        address before = _impl();
        vm.prank(admin);
        ae.upgradeToAndCall(address(v2), "");
        assertEq(_impl(), address(v2));
        assertTrue(before != address(v2));
        assertEq(AgreementEvaluatorV2(address(ae)).version(), 2);
    }

    function test_Upgrade_RejectsNonUUPSImplementation() public {
        vm.prank(admin);
        vm.expectRevert();
        ae.upgradeToAndCall(address(usdc), "");
    }

    /// @dev Two-step ownership: the pending owner has no power until it accepts, the old one none afterwards.
    function test_Upgrade_OwnershipIsTwoStep() public {
        AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
        address next = makeAddr("nextOwner");
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        ae.transferOwnership(stranger);

        vm.prank(admin);
        ae.transferOwnership(next);
        assertEq(ae.owner(), admin);
        assertEq(ae.pendingOwner(), next);
        vm.prank(next);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, next));
        ae.upgradeToAndCall(address(v2), "");
        vm.prank(next);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.setFeeBps(1);

        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, stranger));
        ae.acceptOwnership();
        vm.prank(next);
        ae.acceptOwnership();
        assertEq(ae.owner(), next);

        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(OwnableUpgradeable.OwnableUnauthorizedAccount.selector, admin));
        ae.upgradeToAndCall(address(v2), "");
        vm.prank(admin);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.setTreasury(admin);
        vm.startPrank(next);
        ae.setFeeBps(7);
        ae.setTreasury(next);
        ae.upgradeToAndCall(address(v2), "");
        vm.stopPrank();
        assertEq(ae.feeBps(), 7);
        assertEq(ae.treasury(), next);
    }

    // ------------------------------------------------------------ address(this) is the proxy

    function test_Upgrade_EverythingBindsToTheProxyAddress() public {
        address impl = _impl();
        assertTrue(impl != address(ae));
        // the seat obeys the proxy, not the implementation
        assertEq(ProviderSeat(seat).controller(), address(ae));
        assertEq(address(ProviderSeat(seat).escrow()), address(escrow));
        vm.prank(impl);
        vm.expectRevert(ProviderSeat.NotController.selector);
        ProviderSeat(seat).claim(1, 1, bytes32(uint256(1)));

        // the escrow job names the proxy as evaluator, hook and payout receiver
        uint256 jobId = _open(BUDGET);
        ERC8183.Job memory ej = escrow.getJob(jobId);
        assertEq(ej.evaluator, address(ae));
        assertEq(ej.hook, address(ae));
        assertEq(ej.payoutReceiver, address(ae));
        assertEq(ej.provider, seat);

        // commitments bind the proxy address
        bytes32 c = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        assertEq(c, ae.computeCommitment(block.chainid, address(ae), jobId, provA, HASH_X, SALT_A));
        assertEq(c, keccak256(abi.encodePacked(block.chainid, address(ae), jobId, provA, HASH_X, SALT_A)));
        assertTrue(c != ae.computeCommitment(block.chainid, impl, jobId, provA, HASH_X, SALT_A));
        // asking the implementation directly gives a commitment the proxy does not accept
        bytes32 viaImpl = AgreementEvaluator(impl).commitmentOf(jobId, provA, HASH_X, SALT_A);
        assertTrue(viaImpl != c);
        vm.prank(provA);
        ae.commit(jobId, viaImpl);
        _commit(jobId, provB, HASH_X, SALT_B);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
    }

    function test_Upgrade_CommitmentAndSeatSurviveAnUpgrade() public {
        uint256 jobId = _open(BUDGET);
        bytes32 before = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
        vm.prank(admin);
        ae.upgradeToAndCall(address(v2), "");
        assertEq(ae.commitmentOf(jobId, provA, HASH_X, SALT_A), before);
        assertEq(address(ae.seat()), seat);
        assertEq(ProviderSeat(seat).controller(), address(ae));
        assertEq(address(ae.escrow()), address(escrow));
        assertEq(address(ae.token()), address(usdc));
        assertEq(address(ae.reputationSink()), address(sink));
        assertEq(ae.trustedWindow(), TRUSTED_WINDOW);
        assertEq(ae.settleWindow(), SETTLE_WINDOW);
        assertEq(ae.treasury(), treasury);
        assertEq(ae.feeBps(), FEE_BPS);
        assertEq(ae.owner(), admin);
        assertEq(ae.priceOf(provA, TASK), PRICE_A);
    }

    // ------------------------------------------------------------ job state across an upgrade

    struct Result {
        uint256 a;
        uint256 b;
        uint256 t;
        uint256 treasury_;
        uint256 caller_;
        uint256 escrow_;
        uint256 records;
        bytes32 jobHash;
        bytes32 recordHash;
    }

    function _finish(uint256 jobId, bool escalate) internal returns (Result memory r) {
        if (escalate) {
            _revealBoth(jobId, HASH_X, HASH_Y);
            vm.prank(trusted);
            ae.submitTrusted(jobId, HASH_Y);
        } else {
            _revealBoth(jobId, HASH_X, HASH_X);
        }
        ae.finalize(jobId);
        r.a = usdc.balanceOf(provA);
        r.b = usdc.balanceOf(provB);
        r.t = usdc.balanceOf(trusted);
        r.treasury_ = usdc.balanceOf(treasury);
        r.caller_ = usdc.balanceOf(caller);
        r.escrow_ = usdc.balanceOf(address(escrow));
        r.records = sink.count();
        r.jobHash = keccak256(abi.encode(ae.getJob(jobId)));
        bytes memory recs;
        for (uint256 i = 0; i < r.records; i++) {
            (uint256 j, address p, bytes32 task, bool paid, bool matched) = sink.records(i);
            recs = abi.encode(recs, j, p, task, paid, matched);
        }
        r.recordHash = keccak256(recs);
    }

    /// @dev Open, commit, upgrade, reveal, finalize: balances, stored job and outcome records are identical
    ///      to the path without the upgrade. Both for an agreement and for an escalation.
    function test_Upgrade_MidFlightJobSettlesIdentically() public {
        for (uint256 k = 0; k < 2; k++) {
            bool escalate = k == 1;
            uint256 base = vm.snapshotState();
            uint256 jobId = _open(BUDGET);
            _commitBoth(jobId, HASH_X, escalate ? HASH_Y : HASH_X);
            bytes32 jobBefore = keccak256(abi.encode(ae.getJob(jobId)));

            uint256 snap = vm.snapshotState();
            Result memory plain = _finish(jobId, escalate);
            vm.revertToState(snap);

            AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
            vm.prank(admin);
            ae.upgradeToAndCall(address(v2), "");
            assertEq(keccak256(abi.encode(ae.getJob(jobId))), jobBefore, "job state changed by the upgrade");
            assertEq(AgreementEvaluatorV2(address(ae)).bump(), 1);
            assertEq(keccak256(abi.encode(ae.getJob(jobId))), jobBefore, "V2 state collides with job state");
            Result memory upgraded = _finish(jobId, escalate);

            assertEq(keccak256(abi.encode(upgraded)), keccak256(abi.encode(plain)), "upgrade changed the settlement");
            assertGt(upgraded.a + upgraded.b, 0);
            assertEq(upgraded.escrow_, 0);
            assertEq(usdc.balanceOf(address(ae)), 0);
            vm.revertToState(base);
        }
    }

    /// @dev A job opened before an upgrade keeps its fee snapshot, also when the owner changes the fee afterwards.
    function test_Upgrade_FeeSnapshotSurvives() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        AgreementEvaluatorV2 v2 = new AgreementEvaluatorV2();
        vm.startPrank(admin);
        ae.upgradeToAndCall(address(v2), "");
        ae.setFeeBps(2000);
        vm.stopPrank();
        assertEq(ae.getJob(jobId).feeBps, FEE_BPS);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(treasury), _fee(PRICE_A) + _fee(PRICE_B));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_B));
    }

    // ------------------------------------------------------------ the trust assumption, stated as a test

    /// @dev The upgrade key decides who the escrow pays. The evaluator holds no tokens between calls, but as
    ///      evaluator of every job it can release any funded, unexpired budget; a malicious implementation
    ///      takes all of it in one transaction per job.
    function test_Upgrade_MaliciousUpgradeTakesBudgetsInFlight() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        EvilEvaluator evil = new EvilEvaluator();
        vm.startPrank(admin);
        ae.upgradeToAndCall(address(evil), "");
        EvilEvaluator(address(ae)).steal(jobId, admin);
        vm.stopPrank();
        assertEq(usdc.balanceOf(admin), BUDGET);
        assertEq(usdc.balanceOf(address(escrow)), 0);
        assertEq(usdc.balanceOf(provA) + usdc.balanceOf(provB) + usdc.balanceOf(caller), 0);
    }

    /// @dev What it cannot do: a job whose escrow entry already expired or was closed has nothing left to take.
    function test_Upgrade_MaliciousUpgradeCannotTakeAfterExpiryOrSettlement() public {
        uint256 settled = _open(BUDGET);
        _commitBoth(settled, HASH_X, HASH_X);
        _revealBoth(settled, HASH_X, HASH_X);
        ae.finalize(settled);
        uint256 expired = _open(BUDGET);
        vm.warp(expiredAt);
        EvilEvaluator evil = new EvilEvaluator();
        vm.startPrank(admin);
        ae.upgradeToAndCall(address(evil), "");
        vm.expectRevert(ERC8183.WrongStatus.selector);
        EvilEvaluator(address(ae)).steal(settled, admin);
        vm.expectRevert(ERC8183.WrongStatus.selector);
        EvilEvaluator(address(ae)).steal(expired, admin);
        vm.stopPrank();
        escrow.claimRefund(expired);
        assertEq(usdc.balanceOf(admin), 0);
    }

    // ------------------------------------------------------------ storage layout, pinned slot by slot

    function _at(uint256 offset) internal view returns (bytes32) {
        return vm.load(address(ae), bytes32(uint256(LOC) + offset));
    }

    /// @dev Reads raw proxy storage at the positions the ERC-7201 layout promises. If a member of
    ///      EvaluatorStorage or JobData is reordered, removed, retyped or inserted, this fails.
    function test_Upgrade_StorageLayoutIsPinned() public {
        assertEq(
            LOC,
            keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.AgreementEvaluator")) - 1))
                & ~bytes32(uint256(0xff))
        );

        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_Z);

        // EvaluatorStorage
        assertEq(_at(0), bytes32(uint256(uint160(address(escrow)))), "slot 0 escrow");
        assertEq(_at(1), bytes32(uint256(uint160(address(usdc)))), "slot 1 token");
        assertEq(_at(2), bytes32(uint256(uint160(seat))), "slot 2 seat");
        assertEq(_at(3), bytes32(uint256(uint160(address(sink)))), "slot 3 reputationSink");
        assertEq(_at(4), bytes32(TRUSTED_WINDOW), "slot 4 trustedWindow");
        assertEq(_at(5), bytes32(SETTLE_WINDOW), "slot 5 settleWindow");
        assertEq(_at(6), bytes32(uint256(uint160(treasury)) | (FEE_BPS << 160)), "slot 6 treasury | feeBps");
        bytes32 priceSlot = keccak256(abi.encode(TASK, keccak256(abi.encode(provA, uint256(LOC) + 7))));
        assertEq(vm.load(address(ae), priceSlot), bytes32(PRICE_A), "slot 7 priceOf");
        assertEq(_at(9), bytes32(0), "nothing after the last member");

        // JobData
        uint256 j = uint256(keccak256(abi.encode(jobId, uint256(LOC) + 8)));
        uint256 packed = uint256(AgreementEvaluator.State.Escalated) | (uint256(commitDeadline) << 8)
            | (uint256(revealDeadline) << 56) | (uint256(1) << 104) | (FEE_BPS << 112);
        assertEq(vm.load(address(ae), bytes32(j)), bytes32(packed), "job slot 0 packed header");
        assertEq(vm.load(address(ae), bytes32(j + 1)), bytes32(uint256(uint160(caller))), "client");
        assertEq(vm.load(address(ae), bytes32(j + 2)), bytes32(uint256(uint160(trusted))), "trustedProvider");
        assertEq(vm.load(address(ae), bytes32(j + 3)), TASK, "taskClass");
        assertEq(vm.load(address(ae), bytes32(j + 4)), SPEC_HASH, "specHash");
        assertEq(vm.load(address(ae), bytes32(j + 5)), bytes32(BUDGET), "budget");
        assertEq(vm.load(address(ae), bytes32(j + 6)), bytes32(PRICE_T), "trustedPrice");
        assertEq(vm.load(address(ae), bytes32(j + 7)), HASH_Z, "trustedHash");
        assertEq(vm.load(address(ae), bytes32(j + 8)), bytes32(uint256(uint160(provA))), "cheap[0]");
        assertEq(vm.load(address(ae), bytes32(j + 9)), bytes32(uint256(uint160(provB))), "cheap[1]");
        assertEq(vm.load(address(ae), bytes32(j + 10)), bytes32(PRICE_A), "price[0]");
        assertEq(vm.load(address(ae), bytes32(j + 11)), bytes32(PRICE_B), "price[1]");
        assertEq(vm.load(address(ae), bytes32(j + 12)), ae.commitmentOf(jobId, provA, HASH_X, SALT_A), "commitment[0]");
        assertEq(vm.load(address(ae), bytes32(j + 13)), ae.commitmentOf(jobId, provB, HASH_Y, SALT_B), "commitment[1]");
        assertEq(vm.load(address(ae), bytes32(j + 14)), HASH_X, "answerHash[0]");
        assertEq(vm.load(address(ae), bytes32(j + 15)), HASH_Y, "answerHash[1]");
        assertEq(vm.load(address(ae), bytes32(j + 16)), bytes32(uint256(0x0101)), "revealed[0..1]");
        assertEq(vm.load(address(ae), bytes32(j + 17)), bytes32(0), "nothing after the last member");

        // No ordinary storage at all: the first slots of the proxy are empty.
        for (uint256 i = 0; i < 64; i++) {
            assertEq(vm.load(address(ae), bytes32(i)), bytes32(0), "regular storage slot in use");
        }
        // OpenZeppelin namespaces: owner, pending owner, initialized version.
        assertEq(
            vm.load(address(ae), 0x9016d09d72d40fdae2fd8ceac6b6234c7706214fd39c1cd1e609a0528c199300),
            bytes32(uint256(uint160(admin)))
        );
        assertEq(vm.load(address(ae), 0x237e158222e3e6968b72b9db0d8043aacf074ad9f650f0d1606b4d82ee432c00), bytes32(0));
        assertEq(
            vm.load(address(ae), 0xf0c57e16840df040f15088dc2f81fe391c3923bec73e23a9662efc9c229c6a00),
            bytes32(uint256(1))
        );
    }
}
