// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {IERC8183Hook} from "erc8183/IERC8183Hook.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";

import {AgreementEvaluator, ProviderSeat} from "../src/AgreementEvaluator.sol";
import {IReputationSink} from "../src/IReputationSink.sol";
import {EvaluatorDeployer} from "./utils/EvaluatorDeployer.sol";

contract RecordingSink is IReputationSink {
    struct Record {
        uint256 jobId;
        address provider;
        bytes32 taskClass;
        bool paid;
        bool matchedFinal;
    }

    Record[] public records;

    function recordOutcome(uint256 jobId, address provider, bytes32 taskClass, bool paid, bool matchedFinal)
        external
        override
    {
        records.push(Record(jobId, provider, taskClass, paid, matchedFinal));
    }

    function count() external view returns (uint256) {
        return records.length;
    }
}

abstract contract Fixture is Test {
    uint256 constant FEE_BPS = 250; // 2.5%
    uint256 constant PRICE_A = 1_000_000; // 1.00 USDC
    uint256 constant PRICE_B = 1_500_000; // 1.50 USDC
    uint256 constant PRICE_T = 4_000_000; // 4.00 USDC
    uint256 constant BUDGET = 10_000_000; // 10.00 USDC
    uint256 constant TRUSTED_WINDOW = 1 hours;
    uint256 constant SETTLE_WINDOW = 1 days;
    bytes32 constant TASK = keccak256("math.arith.v0");
    bytes32 constant SPEC_HASH = keccak256("what is 2 + 2");

    bytes32 constant HASH_X = keccak256("Hello World");
    bytes32 constant HASH_Y = keccak256("Goodbye World");
    bytes32 constant HASH_Z = keccak256("Something else");
    bytes32 constant SALT_A = keccak256("salt a");
    bytes32 constant SALT_B = keccak256("salt b");

    ERC8183 escrow;
    MockUSDC usdc;
    AgreementEvaluator ae;
    RecordingSink sink;
    address seat;

    address admin = makeAddr("admin");
    address treasury = makeAddr("treasury");
    address caller = makeAddr("caller");
    address provA = makeAddr("providerA");
    address provB = makeAddr("providerB");
    address trusted = makeAddr("trustedProvider");
    address stranger = makeAddr("stranger");

    uint48 commitDeadline;
    uint48 revealDeadline;
    uint48 expiredAt;

    event Outcome(
        uint256 indexed jobId, address indexed provider, bytes32 indexed taskClass, bool paid, bool matchedFinal
    );

    function setUp() public virtual {
        vm.warp(1_800_000_000);
        usdc = new MockUSDC();
        ERC8183 impl = new ERC8183();
        escrow =
            ERC8183(address(new ERC1967Proxy(address(impl), abi.encodeCall(ERC8183.initialize, (treasury, admin)))));
        sink = new RecordingSink();
        ae = EvaluatorDeployer.deploy(
            escrow, IERC20(address(usdc)), sink, admin, treasury, uint16(FEE_BPS), TRUSTED_WINDOW, SETTLE_WINDOW
        );

        seat = address(ae.seat());

        vm.startPrank(admin);
        escrow.setHookWhitelist(address(ae), true);
        escrow.setPaymentTokenAllowed(address(usdc), true);
        vm.stopPrank();

        _setPrices(PRICE_A, PRICE_B, PRICE_T);

        commitDeadline = uint48(block.timestamp + 10 minutes);
        revealDeadline = uint48(block.timestamp + 20 minutes);
        expiredAt = uint48(revealDeadline + TRUSTED_WINDOW + SETTLE_WINDOW);
    }

    function _setPrices(uint256 a, uint256 b, uint256 t) internal {
        vm.prank(provA);
        ae.setPrice(TASK, a);
        vm.prank(provB);
        ae.setPrice(TASK, b);
        vm.prank(trusted);
        ae.setPrice(TASK, t);
    }

    function _params(uint256 budget) internal view returns (AgreementEvaluator.OpenParams memory) {
        return AgreementEvaluator.OpenParams({
            providerA: provA,
            providerB: provB,
            trustedProvider: trusted,
            taskClass: TASK,
            specHash: SPEC_HASH,
            budget: budget,
            maxPriceA: type(uint256).max,
            maxPriceB: type(uint256).max,
            maxPriceTrusted: type(uint256).max,
            commitDeadline: commitDeadline,
            revealDeadline: revealDeadline
        });
    }

    function _create() internal returns (uint256 jobId) {
        vm.prank(caller);
        jobId = escrow.createJob(seat, address(ae), expiredAt, "verified-work", address(ae), 0);
    }

    /// @dev createJob on the escrow, openJob here, fund on the escrow. The caller ends with exactly 0 tokens
    ///      so that its balance after settlement equals the refund.
    function _open(uint256 budget) internal returns (uint256 jobId) {
        jobId = _create();
        usdc.mint(caller, budget);
        vm.startPrank(caller);
        ae.openJob(jobId, _params(budget));
        usdc.approve(address(escrow), budget);
        escrow.fund(jobId, address(usdc), budget, "");
        vm.stopPrank();
    }

    function _commit(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt) internal {
        bytes32 c1 = ae.commitmentOf(jobId, provider, answerHash, salt);
        vm.prank(provider);
        ae.commit(jobId, c1);
    }

    function _reveal(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt) internal {
        vm.prank(provider);
        ae.reveal(jobId, answerHash, salt);
    }

    function _commitBoth(uint256 jobId, bytes32 hashA, bytes32 hashB) internal {
        _commit(jobId, provA, hashA, SALT_A);
        _commit(jobId, provB, hashB, SALT_B);
    }

    function _revealBoth(uint256 jobId, bytes32 hashA, bytes32 hashB) internal {
        _reveal(jobId, provA, hashA, SALT_A);
        _reveal(jobId, provB, hashB, SALT_B);
    }

    /// @dev half = floor(p * feeBps / 20000): added to the caller's charge and taken from the provider.
    function _half(uint256 price) internal pure returns (uint256) {
        return (price * FEE_BPS) / 20_000;
    }

    /// @dev What the treasury receives for one payment.
    function _fee(uint256 price) internal pure returns (uint256) {
        return 2 * _half(price);
    }

    /// @dev What the provider receives.
    function _net(uint256 price) internal pure returns (uint256) {
        return price - _half(price);
    }

    /// @dev What the caller is charged.
    function _charge(uint256 price) internal pure returns (uint256) {
        return price + _half(price);
    }

    function _state(uint256 jobId) internal view returns (AgreementEvaluator.State) {
        return ae.stateOf(jobId);
    }

    /// @dev Every token is with a provider, the treasury or the caller; nothing rests in our contracts or the escrow.
    function _assertConserved(uint256 budget) internal view {
        assertEq(usdc.balanceOf(address(ae)), 0, "evaluator holds funds");
        assertEq(usdc.balanceOf(seat), 0, "seat holds funds");
        assertEq(usdc.balanceOf(address(escrow)), 0, "escrow holds funds");
        assertEq(
            usdc.balanceOf(provA) + usdc.balanceOf(provB) + usdc.balanceOf(trusted) + usdc.balanceOf(treasury)
                + usdc.balanceOf(caller),
            budget,
            "paid + fees + refund != budget"
        );
    }

    function _assertRecord(uint256 i, uint256 jobId, address provider, bool paid, bool matchedFinal) internal view {
        (uint256 rJob, address rProvider, bytes32 rTask, bool rPaid, bool rMatched) = sink.records(i);
        assertEq(rJob, jobId);
        assertEq(rProvider, provider);
        assertEq(rTask, TASK);
        assertEq(rPaid, paid);
        assertEq(rMatched, matchedFinal);
    }
}

contract SpecVectorsTest is Fixture {
    function test_SpecVector_KeccakEmpty() public pure {
        assertEq(keccak256(""), 0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470);
    }

    function test_SpecVector_KeccakHelloWorld() public pure {
        assertEq(keccak256("Hello World"), 0x592fa743889fc7f92ac2a37bb1f5ba1daf2a5c84741ca0e0061d243a2e6707ba);
        assertEq(keccak256(bytes("Hello World")), HASH_X);
    }

    function test_SpecVector_CommitmentIsPackedEncoding() public view {
        uint256 jobId = 7;
        bytes memory packed = abi.encodePacked(block.chainid, address(ae), jobId, provA, HASH_X, SALT_A);
        // 32 + 20 + 32 + 20 + 32 + 32 bytes, no padding of the addresses.
        assertEq(packed.length, 168);
        assertEq(ae.commitmentOf(jobId, provA, HASH_X, SALT_A), keccak256(packed));
        assertEq(ae.computeCommitment(block.chainid, address(ae), jobId, provA, HASH_X, SALT_A), keccak256(packed));
    }

    function test_SpecVector_CommitmentBindsChainAndEvaluator() public view {
        bytes32 here = ae.commitmentOf(7, provA, HASH_X, SALT_A);
        assertTrue(here != ae.computeCommitment(block.chainid + 1, address(ae), 7, provA, HASH_X, SALT_A));
        assertTrue(here != ae.computeCommitment(block.chainid, address(escrow), 7, provA, HASH_X, SALT_A));
    }

    /// @dev Vectors computed outside Solidity with cast; always present.
    function test_SpecVector_LocalCommitmentVectors() public view {
        uint256 checked = _checkCommitmentVectors(vm.readFile("test/fixtures/commitment-vectors.json"));
        assertEq(checked, 2);
    }

    /// @dev Cross-component vectors owned by the client. Skips until that file carries the v0.1 fields.
    function test_SpecVector_ClientCommitmentVectors() public {
        string memory path = "../client/vectors.json";
        if (!vm.exists(path)) {
            vm.skip(true, "client/vectors.json not found");
            return;
        }
        string memory json = vm.readFile(path);
        if (!vm.keyExistsJson(json, ".commitments[0].chainId") || !vm.keyExistsJson(json, ".commitments[0].evaluator"))
        {
            vm.skip(true, "client/vectors.json has no v0.1 commitment fields yet");
            return;
        }
        assertGt(_checkCommitmentVectors(json), 0);
    }

    function _checkCommitmentVectors(string memory json) internal view returns (uint256 n) {
        while (vm.keyExistsJson(json, string.concat(".commitments[", vm.toString(n), "]"))) {
            string memory k = string.concat(".commitments[", vm.toString(n), "]");
            bytes32 got = ae.computeCommitment(
                vm.parseJsonUint(json, string.concat(k, ".chainId")),
                vm.parseJsonAddress(json, string.concat(k, ".evaluator")),
                vm.parseJsonUint(json, string.concat(k, ".jobId")),
                vm.parseJsonAddress(json, string.concat(k, ".provider")),
                vm.parseJsonBytes32(json, string.concat(k, ".answerHash")),
                vm.parseJsonBytes32(json, string.concat(k, ".salt"))
            );
            assertEq(got, vm.parseJsonBytes32(json, string.concat(k, ".commitment")), k);
            n++;
        }
    }
}

contract OpenTest is Fixture {
    function test_Open_BudgetSmallerThanPricesRejected() public {
        uint256 jobId = _create();
        uint256 required = _charge(PRICE_A) + _charge(PRICE_B) + _charge(PRICE_T);
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSelector(AgreementEvaluator.BudgetTooSmall.selector, required, required - 1));
        ae.openJob(jobId, _params(required - 1));
    }

    function test_Open_BudgetEqualToPricesAccepted() public {
        uint256 jobId = _open(_charge(PRICE_A) + _charge(PRICE_B) + _charge(PRICE_T));
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Open));
    }

    function test_Open_PriceAboveMaxRejected() public {
        uint256 jobId = _create();
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        p.maxPriceB = PRICE_B - 1;
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSelector(AgreementEvaluator.PriceAboveMax.selector, provB, PRICE_B, PRICE_B - 1));
        ae.openJob(jobId, p);
    }

    function test_Open_TrustedPriceAboveMaxRejected() public {
        uint256 jobId = _create();
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        p.maxPriceTrusted = PRICE_T - 1;
        vm.prank(caller);
        vm.expectRevert(
            abi.encodeWithSelector(AgreementEvaluator.PriceAboveMax.selector, trusted, PRICE_T, PRICE_T - 1)
        );
        ae.openJob(jobId, p);
    }

    function test_Open_PriceEqualToMaxAccepted() public {
        uint256 jobId = _create();
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        (p.maxPriceA, p.maxPriceB, p.maxPriceTrusted) = (PRICE_A, PRICE_B, PRICE_T);
        vm.prank(caller);
        ae.openJob(jobId, p);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Registered));
    }

    /// @dev A provider raises its price just before the caller opens: the max turns that into a revert.
    function test_Open_PriceRaisedBeforeOpenIsCaughtByMax() public {
        uint256 jobId = _create();
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        (p.maxPriceA, p.maxPriceB, p.maxPriceTrusted) = (PRICE_A, PRICE_B, PRICE_T);
        vm.prank(provA);
        ae.setPrice(TASK, PRICE_A + 1);
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSelector(AgreementEvaluator.PriceAboveMax.selector, provA, PRICE_A + 1, PRICE_A));
        ae.openJob(jobId, p);
    }

    function test_Open_RejectsEscrowPlatformFee() public {
        vm.prank(admin);
        escrow.setPlatformFee(1, treasury);
        uint256 jobId = _create();
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.EscrowFeeNotZero.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_RejectsEscrowEvaluatorFee() public {
        vm.prank(admin);
        escrow.setEvaluatorFee(1);
        uint256 jobId = _create();
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.EscrowFeeNotZero.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_FundsGoStraightToEscrow() public {
        uint256 jobId = _open(BUDGET);
        assertEq(usdc.balanceOf(address(escrow)), BUDGET);
        assertEq(usdc.balanceOf(address(ae)), 0);
        assertEq(usdc.balanceOf(seat), 0);
        AgreementEvaluator.JobData memory j = ae.getJob(jobId);
        assertEq(j.client, caller);
        assertEq(j.budget, BUDGET);
        assertEq(j.price[0], PRICE_A);
        assertEq(j.price[1], PRICE_B);
        assertEq(j.trustedPrice, PRICE_T);
        assertEq(j.specHash, SPEC_HASH);
        assertEq(j.feeBps, FEE_BPS);
    }

    function test_Open_RegisteredUntilFunded() public {
        uint256 jobId = _create();
        vm.prank(caller);
        ae.openJob(jobId, _params(BUDGET));
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Registered));
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.commit(jobId, bytes32(uint256(1)));
    }

    function test_Open_OnlyEscrowClient() public {
        uint256 jobId = _create();
        vm.prank(stranger);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_RejectsJobNotBoundToSeat() public {
        vm.prank(caller);
        uint256 jobId = escrow.createJob(stranger, address(ae), expiredAt, "x", address(ae), 0);
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.JobNotBound.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_RejectsProviderWithoutPrice() public {
        vm.prank(provB);
        ae.setPrice(TASK, 0);
        uint256 jobId = _create();
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSelector(AgreementEvaluator.NoPrice.selector, provB));
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_RejectsExpiryThatLeavesNoSettleWindow() public {
        vm.prank(caller);
        uint256 jobId = escrow.createJob(seat, address(ae), expiredAt - 1, "x", address(ae), 0);
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.ExpiryTooEarly.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_RejectsDuplicateProviders() public {
        uint256 jobId = _create();
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        p.providerB = provA;
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.DuplicateParty.selector);
        ae.openJob(jobId, p);
    }

    function test_Open_CannotOpenTwice() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.openJob(jobId, _params(BUDGET));
    }

    function test_Open_PriceChangeAfterOpenDoesNotAffectJob() public {
        uint256 jobId = _open(BUDGET);
        _setPrices(PRICE_A * 5, PRICE_B * 5, PRICE_T * 5);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        _assertConserved(BUDGET);
    }
}

contract CommitRevealTest is Fixture {
    function test_Commit_LateRejected() public {
        uint256 jobId = _open(BUDGET);
        vm.warp(commitDeadline);
        bytes32 late1 = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.commit(jobId, late1);
    }

    function test_Commit_LastSecondAccepted() public {
        uint256 jobId = _open(BUDGET);
        vm.warp(commitDeadline - 1);
        _commit(jobId, provA, HASH_X, SALT_A);
        assertEq(ae.getJob(jobId).commitment[0], ae.commitmentOf(jobId, provA, HASH_X, SALT_A));
    }

    function test_Commit_OnlyCheapProviders() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.commit(jobId, bytes32(uint256(1)));
    }

    function test_Commit_CannotOverwrite() public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        bytes32 late2 = ae.commitmentOf(jobId, provA, HASH_Y, SALT_A);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.AlreadyDone.selector);
        ae.commit(jobId, late2);
    }

    function test_Commit_BothInMovesToCommitted() public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Open));
        _commit(jobId, provB, HASH_X, SALT_B);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Committed));
    }

    function test_Reveal_WrongSaltRejected() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_B);
    }

    function test_Reveal_WrongHashRejected() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_Y, SALT_A);
    }

    function test_Reveal_LateRejected() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        vm.warp(revealDeadline);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
    }

    function test_Reveal_BlockedWhileOtherCanStillCommit() public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.RevealNotOpen.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
    }

    /// @dev B replays A's commitment bytes. The commitment binds A's address, so B can never open it,
    ///      even knowing A's answer hash and salt after A reveals.
    function test_Reveal_CopiedCommitmentCannotBeOpenedOrPaid() public {
        uint256 jobId = _open(BUDGET);
        bytes32 commitmentA = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        vm.prank(provA);
        ae.commit(jobId, commitmentA);
        vm.prank(provB);
        ae.commit(jobId, commitmentA);

        _reveal(jobId, provA, HASH_X, SALT_A);
        vm.prank(provB);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_A);

        // B never reveals; the job escalates and the trusted provider confirms A.
        vm.warp(revealDeadline);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);

        assertEq(usdc.balanceOf(provB), 0);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        _assertRecord(1, jobId, provB, false, false);
        _assertConserved(BUDGET);
    }

    /// @dev A commitment made for another chain id or another evaluator address cannot be opened here.
    function test_Commitment_BindsChainAndEvaluator() public {
        uint256 jobId = _open(BUDGET);
        bytes32 otherChain = ae.computeCommitment(block.chainid + 1, address(ae), jobId, provA, HASH_X, SALT_A);
        bytes32 otherEvaluator = ae.computeCommitment(block.chainid, address(escrow), jobId, provB, HASH_X, SALT_B);
        vm.prank(provA);
        ae.commit(jobId, otherChain);
        vm.prank(provB);
        ae.commit(jobId, otherEvaluator);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
        vm.prank(provB);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_B);
    }

    function test_Commitment_BindsJobId() public {
        uint256 job1 = _open(BUDGET);
        uint256 job2 = _open(BUDGET);
        bytes32 c2 = ae.commitmentOf(job1, provA, HASH_X, SALT_A);
        vm.prank(provA);
        ae.commit(job2, c2);
        _commit(job2, provB, HASH_X, SALT_B);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(job2, HASH_X, SALT_A);
    }
}

contract SettlementTest is Fixture {
    function test_HappyPath_Match() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Revealed));

        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, provA, TASK, true, true);
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, provB, TASK, true, true);
        vm.prank(stranger);
        ae.finalize(jobId);

        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Passed));
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(provB), _net(PRICE_B));
        assertEq(usdc.balanceOf(trusted), 0);
        assertEq(usdc.balanceOf(treasury), _fee(PRICE_A) + _fee(PRICE_B));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_B));
        _assertConserved(BUDGET);

        // The trusted provider is not part of a passed job: two outcome records only.
        assertEq(sink.count(), 2);
        _assertRecord(0, jobId, provA, true, true);
        _assertRecord(1, jobId, provB, true, true);
        assertEq(uint256(escrow.getJob(jobId).status), uint256(ERC8183.JobStatus.Rejected));
    }

    function test_Mismatch_TrustedMatchesA() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Escalated));

        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);

        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Resolved));
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(provB), 0);
        assertEq(usdc.balanceOf(trusted), _net(PRICE_T));
        assertEq(usdc.balanceOf(treasury), _fee(PRICE_A) + _fee(PRICE_T));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_T));
        _assertConserved(BUDGET);

        assertEq(sink.count(), 3);
        _assertRecord(0, jobId, provA, true, true);
        _assertRecord(1, jobId, provB, false, false);
        _assertRecord(2, jobId, trusted, true, true);
    }

    function test_Mismatch_TrustedMatchesNeither() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_Z);
        ae.finalize(jobId);

        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Resolved));
        assertEq(usdc.balanceOf(provA), 0);
        assertEq(usdc.balanceOf(provB), 0);
        assertEq(usdc.balanceOf(trusted), _net(PRICE_T));
        assertEq(usdc.balanceOf(treasury), _fee(PRICE_T));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_T));
        _assertConserved(BUDGET);
        _assertRecord(0, jobId, provA, false, false);
        _assertRecord(1, jobId, provB, false, false);
        _assertRecord(2, jobId, trusted, true, true);
    }

    function test_Mismatch_TrustedMatchesB() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_Y);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), 0);
        assertEq(usdc.balanceOf(provB), _net(PRICE_B));
        assertEq(usdc.balanceOf(trusted), _net(PRICE_T));
        _assertConserved(BUDGET);
    }

    function test_MissingReveal_EscalatesAndRevealerPaidOnMatch() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _reveal(jobId, provA, HASH_X, SALT_A);

        // Before the reveal deadline the job is not escalated and cannot be settled.
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Committed));
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.submitTrusted(jobId, HASH_X);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.finalize(jobId);

        vm.warp(revealDeadline);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Escalated));
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);

        // B committed the right answer but never revealed: paid nothing.
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(provB), 0);
        assertEq(usdc.balanceOf(trusted), _net(PRICE_T));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_T));
        _assertConserved(BUDGET);
        _assertRecord(0, jobId, provA, true, true);
        _assertRecord(1, jobId, provB, false, false);
    }

    function test_MissingCommit_SoleCommitterCanRevealAfterCommitDeadline() public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        vm.warp(commitDeadline);
        _reveal(jobId, provA, HASH_X, SALT_A);
        vm.warp(revealDeadline);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(provB), 0);
        _assertConserved(BUDGET);
    }

    function test_NobodyDelivers_FullRefund() public {
        uint256 jobId = _open(BUDGET);
        vm.warp(revealDeadline);

        // The trusted provider still has its window.
        vm.expectRevert(AgreementEvaluator.TrustedWindowOpen.selector);
        ae.finalize(jobId);

        vm.warp(revealDeadline + TRUSTED_WINDOW);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.submitTrusted(jobId, HASH_X);

        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(usdc.balanceOf(caller), BUDGET);
        assertEq(usdc.balanceOf(treasury), 0);
        _assertConserved(BUDGET);
        assertEq(sink.count(), 3);
        _assertRecord(0, jobId, provA, false, false);
        _assertRecord(1, jobId, provB, false, false);
        _assertRecord(2, jobId, trusted, false, false);
    }

    function test_MismatchAndTrustedSilent_FullRefund() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.warp(revealDeadline + TRUSTED_WINDOW);
        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(usdc.balanceOf(caller), BUDGET);
        _assertConserved(BUDGET);
    }

    function test_Finalize_OnlyOnce() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.finalize(jobId);
    }

    function test_Trusted_OnlyTrustedProviderAndOnlyOnce() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_Y);
        _revealBoth(jobId, HASH_X, HASH_Y);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.submitTrusted(jobId, HASH_X);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.AlreadyDone.selector);
        ae.submitTrusted(jobId, HASH_Y);
    }

    /// @dev Nobody called finalize inside the settle window and a third party pulled the ERC-8183 refund.
    ///      The earned payments are lost; the outcome records say matched but not paid.
    function test_SettleWindowMissed_RefundedNotPaid() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        vm.warp(expiredAt);
        vm.prank(stranger);
        escrow.claimRefund(jobId);
        assertEq(usdc.balanceOf(caller), BUDGET);

        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        _assertRecord(0, jobId, provA, false, true);
        _assertRecord(1, jobId, provB, false, true);
        _assertConserved(BUDGET);
    }

    function test_SettleWindowMissed_FinalizeAfterExpiryRefundsThroughEscrow() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        vm.warp(expiredAt);
        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(usdc.balanceOf(caller), BUDGET);
        _assertConserved(BUDGET);
    }
}

contract FeeTest is Fixture {
    function _chargeAt(uint256 price, uint256 feeBps) internal pure returns (uint256) {
        return price + (price * feeBps) / 20_000;
    }

    function _passWith(uint256 feeBps, uint256 priceA, uint256 priceB) internal returns (uint256 budget) {
        vm.prank(admin);
        ae.setFeeBps(uint16(feeBps));
        _setPrices(priceA, priceB, PRICE_T);
        budget = _chargeAt(priceA, feeBps) + _chargeAt(priceB, feeBps) + _chargeAt(PRICE_T, feeBps);
        uint256 jobId = _open(budget);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
    }

    function test_Fee_ExactValues() public {
        // feeBps 250. A: p = 1.000000, half = 0.012500. B: p = 1.500000, half = 0.018750.
        uint256 budget = _passWith(250, 1_000_000, 1_500_000);
        assertEq(usdc.balanceOf(provA), 987_500); // p - half
        assertEq(usdc.balanceOf(provB), 1_481_250);
        assertEq(usdc.balanceOf(treasury), 62_500); // 2 * 12_500 + 2 * 18_750
        // Caller was charged (p + half) for A and B; the unused trusted allocation comes back.
        assertEq(budget - usdc.balanceOf(caller), 1_012_500 + 1_518_750);
        assertEq(usdc.balanceOf(caller), PRICE_T + 50_000);
        assertEq(ae.feeBps(), 250);
        assertEq(ae.treasury(), treasury);
        _assertConserved(budget);
    }

    function test_Fee_HalfRoundsDownPerPayment() public {
        // feeBps 250: half(79) = floor(0.9875) = 0, half(81) = floor(1.0125) = 1.
        // Computed on the sum it would be half(160) = 2; the rule is per payment.
        uint256 budget = _passWith(250, 79, 81);
        assertEq(usdc.balanceOf(provA), 79);
        assertEq(usdc.balanceOf(provB), 80);
        assertEq(usdc.balanceOf(treasury), 2);
        assertEq(budget - usdc.balanceOf(caller), 79 + 82);
        _assertConserved(budget);
    }

    function test_Fee_Zero() public {
        uint256 budget = _passWith(0, PRICE_A, PRICE_B);
        assertEq(usdc.balanceOf(provA), PRICE_A);
        assertEq(usdc.balanceOf(provB), PRICE_B);
        assertEq(usdc.balanceOf(treasury), 0);
        assertEq(usdc.balanceOf(caller), PRICE_T);
        _assertConserved(budget);
    }

    function test_Fee_MaxIs2000Bps() public {
        uint256 budget = _passWith(2000, PRICE_A, PRICE_B);
        assertEq(usdc.balanceOf(provA), PRICE_A - PRICE_A / 10);
        assertEq(usdc.balanceOf(treasury), (PRICE_A + PRICE_B) / 5);
        _assertConserved(budget);

        vm.prank(admin);
        vm.expectRevert(AgreementEvaluator.FeeTooHigh.selector);
        ae.setFeeBps(2001);
        // the same cap applies at initialisation (the revert bubbles up through the proxy constructor)
        AgreementEvaluator impl = new AgreementEvaluator();
        bytes memory init = abi.encodeCall(
            AgreementEvaluator.initialize, (escrow, IERC20(address(usdc)), sink, admin, treasury, 2001, 1, 1)
        );
        vm.expectRevert(AgreementEvaluator.FeeTooHigh.selector);
        new ERC1967Proxy(address(impl), init);
    }

    function test_Fee_IsKeptByTreasuryNotBurned() public {
        uint256 supplyBefore = usdc.totalSupply();
        uint256 budget = _passWith(1_000, PRICE_A, PRICE_B);
        assertEq(usdc.totalSupply(), supplyBefore + budget);
        assertEq(usdc.balanceOf(treasury), (PRICE_A + PRICE_B) / 10);
    }

    function test_Fee_SnapshottedAtOpen() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(admin);
        ae.setFeeBps(2000);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(treasury), _fee(PRICE_A) + _fee(PRICE_B));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_B));
    }

    function test_Fee_OnlyOwnerSetsFeeAndTreasury() public {
        vm.startPrank(stranger);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.setFeeBps(1);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.setTreasury(stranger);
        vm.stopPrank();
        vm.prank(admin);
        vm.expectRevert(AgreementEvaluator.ZeroAddress.selector);
        ae.setTreasury(address(0));
    }

    function test_Fee_NewTreasuryReceivesLaterSettlements() public {
        address treasury2 = makeAddr("treasury2");
        uint256 jobId = _open(BUDGET);
        vm.prank(admin);
        ae.setTreasury(treasury2);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        ae.finalize(jobId);
        assertEq(usdc.balanceOf(treasury), 0);
        assertEq(usdc.balanceOf(treasury2), _fee(PRICE_A) + _fee(PRICE_B));
    }

    /// @dev The escrow admin turns on an escrow fee after the job was opened. Settlement refuses to pay
    ///      inexact amounts; the job falls back to the ERC-8183 expiry refund.
    function test_Fee_EscrowFeeEnabledMidJobBlocksSettlement() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        vm.prank(admin);
        escrow.setPlatformFee(100, treasury);
        vm.expectRevert(AgreementEvaluator.EscrowFeeNotZero.selector);
        ae.finalize(jobId);

        vm.warp(expiredAt);
        ae.finalize(jobId);
        assertEq(uint256(_state(jobId)), uint256(AgreementEvaluator.State.Refunded));
        assertEq(usdc.balanceOf(caller), BUDGET);
        _assertConserved(BUDGET);
    }

    /// @dev Conservation for every outcome, price and fee:
    ///      caller charges + refund == budget, and provider receipts + treasury == caller charges.
    function testFuzz_Conservation(
        uint256 priceA,
        uint256 priceB,
        uint256 priceT,
        uint256 slack,
        uint256 feeBps,
        uint8 scenario
    ) public {
        priceA = bound(priceA, 1, 1e12);
        priceB = bound(priceB, 1, 1e12);
        priceT = bound(priceT, 1, 1e12);
        slack = bound(slack, 0, 1e12);
        feeBps = bound(feeBps, 0, 2000);
        scenario = uint8(bound(scenario, 0, 5));

        vm.prank(admin);
        ae.setFeeBps(uint16(feeBps));
        _setPrices(priceA, priceB, priceT);
        uint256 budget = _chargeAt(priceA, feeBps) + _chargeAt(priceB, feeBps) + _chargeAt(priceT, feeBps) + slack;
        uint256 jobId = _open(budget);

        (bool paidA, bool paidB, bool paidT) = _play(jobId, scenario);
        ae.finalize(jobId);

        _assertSplit(budget, feeBps, paidA ? priceA : 0, paidB ? priceB : 0, paidT ? priceT : 0);
    }

    function _play(uint256 jobId, uint8 scenario) internal returns (bool paidA, bool paidB, bool paidT) {
        if (scenario == 0) {
            // match
            _commitBoth(jobId, HASH_X, HASH_X);
            _revealBoth(jobId, HASH_X, HASH_X);
            (paidA, paidB) = (true, true);
        } else if (scenario == 1) {
            // mismatch, trusted sides with A
            _commitBoth(jobId, HASH_X, HASH_Y);
            _revealBoth(jobId, HASH_X, HASH_Y);
            vm.prank(trusted);
            ae.submitTrusted(jobId, HASH_X);
            (paidA, paidT) = (true, true);
        } else if (scenario == 2) {
            // mismatch, trusted sides with neither
            _commitBoth(jobId, HASH_X, HASH_Y);
            _revealBoth(jobId, HASH_X, HASH_Y);
            vm.prank(trusted);
            ae.submitTrusted(jobId, HASH_Z);
            paidT = true;
        } else if (scenario == 3) {
            // A never reveals, trusted sides with B
            _commitBoth(jobId, HASH_X, HASH_X);
            _reveal(jobId, provB, HASH_X, SALT_B);
            vm.warp(revealDeadline);
            vm.prank(trusted);
            ae.submitTrusted(jobId, HASH_X);
            (paidB, paidT) = (true, true);
        } else if (scenario == 4) {
            // nobody delivers
            vm.warp(revealDeadline + TRUSTED_WINDOW);
        } else {
            // mismatch, trusted silent
            _commitBoth(jobId, HASH_X, HASH_Y);
            _revealBoth(jobId, HASH_X, HASH_Y);
            vm.warp(revealDeadline + TRUSTED_WINDOW);
        }
    }

    /// @dev A price of 0 means that provider was not paid.
    function _assertSplit(uint256 budget, uint256 feeBps, uint256 pA, uint256 pB, uint256 pT) internal view {
        uint256 halfA = (pA * feeBps) / 20_000;
        uint256 halfB = (pB * feeBps) / 20_000;
        uint256 halfT = (pT * feeBps) / 20_000;
        assertEq(usdc.balanceOf(provA), pA - halfA, "A");
        assertEq(usdc.balanceOf(provB), pB - halfB, "B");
        assertEq(usdc.balanceOf(trusted), pT - halfT, "trusted");
        assertEq(usdc.balanceOf(treasury), 2 * (halfA + halfB + halfT), "treasury");

        uint256 charges = pA + halfA + pB + halfB + pT + halfT;
        uint256 refund = usdc.balanceOf(caller);
        assertEq(charges + refund, budget, "caller charges + refund != budget");
        assertEq(
            usdc.balanceOf(provA) + usdc.balanceOf(provB) + usdc.balanceOf(trusted) + usdc.balanceOf(treasury),
            charges,
            "provider receipts + treasury != caller charges"
        );
        _assertConserved(budget);
    }
}

contract HookAndWiringTest is Fixture {
    function test_Hook_ClientCannotSettleClaimAroundTheEvaluator() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(caller);
        vm.expectRevert(AgreementEvaluator.ActionDisabled.selector);
        escrow.settleClaim(jobId, 1, bytes32(uint256(1)), "");
    }

    function test_Hook_OnlyEscrowMayCall() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(stranger);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.afterAction(jobId, ERC8183.fund.selector, "");
        vm.prank(stranger);
        vm.expectRevert(AgreementEvaluator.Unauthorized.selector);
        ae.beforeAction(jobId, ERC8183.fund.selector, "");
    }

    function test_Hook_FundingAfterCommitDeadlineRejected() public {
        uint256 jobId = _create();
        usdc.mint(caller, BUDGET);
        vm.startPrank(caller);
        ae.openJob(jobId, _params(BUDGET));
        usdc.approve(address(escrow), BUDGET);
        vm.warp(commitDeadline);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        escrow.fund(jobId, address(usdc), BUDGET, "");
        vm.stopPrank();
    }

    function test_Hook_SupportsInterface() public view {
        assertTrue(ae.supportsInterface(type(IERC8183Hook).interfaceId));
        assertFalse(ae.supportsInterface(0xffffffff));
    }

    function test_Seat_OnlyController() public {
        ProviderSeat s = ae.seat();
        vm.startPrank(stranger);
        vm.expectRevert(ProviderSeat.NotController.selector);
        s.open(1, address(usdc), 1);
        vm.expectRevert(ProviderSeat.NotController.selector);
        s.claim(1, 1, bytes32(uint256(1)));
        vm.stopPrank();
    }

    function test_Escrow_ClientCannotRejectFundedJob() public {
        uint256 jobId = _open(BUDGET);
        vm.prank(caller);
        vm.expectRevert(ERC8183.Unauthorized.selector);
        escrow.reject(jobId, bytes32(0), "");
    }

    function test_Escrow_NoRefundBeforeExpiry() public {
        uint256 jobId = _open(BUDGET);
        _commitBoth(jobId, HASH_X, HASH_X);
        _revealBoth(jobId, HASH_X, HASH_X);
        vm.warp(expiredAt - 1);
        vm.prank(caller);
        vm.expectRevert(ERC8183.WrongStatus.selector);
        escrow.claimRefund(jobId);
    }

    function test_NoSink_Works() public {
        AgreementEvaluator bare = EvaluatorDeployer.deploy(
            escrow,
            IERC20(address(usdc)),
            IReputationSink(address(0)),
            admin,
            treasury,
            uint16(FEE_BPS),
            TRUSTED_WINDOW,
            SETTLE_WINDOW
        );
        vm.prank(admin);
        escrow.setHookWhitelist(address(bare), true);
        vm.prank(provA);
        bare.setPrice(TASK, PRICE_A);
        vm.prank(provB);
        bare.setPrice(TASK, PRICE_B);
        vm.prank(trusted);
        bare.setPrice(TASK, PRICE_T);

        address bareSeat = address(bare.seat());
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(bareSeat, address(bare), expiredAt, "x", address(bare), 0);
        usdc.mint(caller, BUDGET);
        bare.openJob(jobId, _params(BUDGET));
        usdc.approve(address(escrow), BUDGET);
        escrow.fund(jobId, address(usdc), BUDGET, "");
        vm.stopPrank();

        bytes32 c3 = bare.commitmentOf(jobId, provA, HASH_X, SALT_A);
        vm.prank(provA);
        bare.commit(jobId, c3);
        bytes32 c4 = bare.commitmentOf(jobId, provB, HASH_X, SALT_B);
        vm.prank(provB);
        bare.commit(jobId, c4);
        vm.prank(provA);
        bare.reveal(jobId, HASH_X, SALT_A);
        vm.prank(provB);
        bare.reveal(jobId, HASH_X, SALT_B);
        bare.finalize(jobId);
        assertEq(usdc.balanceOf(provA), _net(PRICE_A));
        assertEq(usdc.balanceOf(caller), BUDGET - _charge(PRICE_A) - _charge(PRICE_B));
    }
}
