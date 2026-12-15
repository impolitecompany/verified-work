// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";

import {AgreementEvaluator, ProviderSeat} from "../src/AgreementEvaluator.sol";
import {IReputationSink} from "../src/IReputationSink.sol";
import {EvaluatorDeployer} from "./utils/EvaluatorDeployer.sol";

// =====================================================================================================
// Malicious and non-standard mocks
// =====================================================================================================

/// @dev ERC-20 that calls out on a transfer to a chosen recipient (ERC-777 style callback), once per transfer.
contract CallbackToken is ERC20 {
    address public triggerTo;
    address public target;
    bytes public data;
    bool private _entered;
    uint256 public attempts;
    uint256 public successes;

    constructor() ERC20("Callback", "CB") {}

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }

    function arm(address triggerTo_, address target_, bytes calldata data_) external {
        (triggerTo, target, data) = (triggerTo_, target_, data_);
    }

    function _update(address from, address to, uint256 value) internal override {
        super._update(from, to, value);
        if (to == triggerTo && target != address(0) && !_entered) {
            _entered = true;
            attempts += 1;
            (bool ok,) = target.call(data);
            if (ok) successes += 1;
            _entered = false;
        }
    }
}

/// @dev ERC-20 whose transfer fee can be switched on (USDT-style) and whose balances can be slashed (negative rebase).
contract FeeToken is ERC20 {
    uint256 public feeBps;

    constructor() ERC20("FeeOnTransfer", "FOT") {}

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }

    function setFee(uint256 bps) external {
        feeBps = bps;
    }

    function slash(address who, uint256 amount) external {
        _burn(who, amount);
    }

    function _update(address from, address to, uint256 value) internal override {
        if (from != address(0) && to != address(0) && feeBps != 0) {
            uint256 fee = (value * feeBps) / 10_000;
            super._update(from, address(0), fee);
            value -= fee;
        }
        super._update(from, to, value);
    }
}

/// @dev Reputation sink that tries to re-enter with an arbitrary call and remembers whether it got through.
contract ReentrantSink is IReputationSink {
    address public target;
    bytes public data;
    uint256 public attempts;
    uint256 public successes;
    uint256 public records;

    function arm(address target_, bytes calldata data_) external {
        (target, data) = (target_, data_);
    }

    function recordOutcome(uint256, address, bytes32, bool, bool) external override {
        records += 1;
        if (target != address(0)) {
            attempts += 1;
            (bool ok,) = target.call(data);
            if (ok) successes += 1;
        }
    }
}

contract RevertingSink is IReputationSink {
    function recordOutcome(uint256, address, bytes32, bool, bool) external pure override {
        revert("sink down");
    }
}

contract GasBurnSink is IReputationSink {
    uint256 private _x;

    function recordOutcome(uint256, address, bytes32, bool, bool) external override {
        while (true) {
            _x += 1;
        }
    }
}

/// @dev What a malicious escrow admin could upgrade the UUPS proxy to. Inherits the vendored contract unchanged.
contract EvilEscrow is ERC8183 {
    function sweep(IERC20 token, address to) external {
        token.transfer(to, token.balanceOf(address(this)));
    }
}

interface IMintable {
    function mint(address to, uint256 amount) external;
}

// =====================================================================================================
// Fixture with a pluggable token, sink and settle window
// =====================================================================================================

abstract contract AdvBase is Test {
    uint16 constant FEE_BPS = 250;
    uint256 constant PRICE_A = 1_000_000;
    uint256 constant PRICE_B = 1_500_000;
    uint256 constant PRICE_T = 4_000_000;
    uint256 constant BUDGET = 10_000_000;
    uint256 constant TRUSTED_WINDOW = 1 hours;
    bytes32 constant TASK = keccak256("math.arith.v0");
    bytes32 constant HASH_X = keccak256("Hello World");
    bytes32 constant HASH_Y = keccak256("Goodbye World");
    bytes32 constant HASH_Z = keccak256("Something else");
    bytes32 constant SALT_A = keccak256("salt a");
    bytes32 constant SALT_B = keccak256("salt b");

    ERC8183 escrow;
    AgreementEvaluator ae;
    IERC20 tok;
    address seat;
    uint256 settleWindow;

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

    function _deploy(address token, IReputationSink sink, uint256 settleWindow_) internal {
        vm.warp(1_800_000_000);
        tok = IERC20(token);
        settleWindow = settleWindow_;
        ERC8183 impl = new ERC8183();
        escrow =
            ERC8183(address(new ERC1967Proxy(address(impl), abi.encodeCall(ERC8183.initialize, (treasury, admin)))));
        ae = EvaluatorDeployer.deploy(escrow, tok, sink, admin, treasury, FEE_BPS, TRUSTED_WINDOW, settleWindow_);
        seat = address(ae.seat());
        vm.startPrank(admin);
        escrow.setHookWhitelist(address(ae), true);
        escrow.setPaymentTokenAllowed(token, true);
        vm.stopPrank();
        _price(provA, PRICE_A);
        _price(provB, PRICE_B);
        _price(trusted, PRICE_T);
        commitDeadline = uint48(block.timestamp + 10 minutes);
        revealDeadline = uint48(block.timestamp + 20 minutes);
        expiredAt = uint48(revealDeadline + TRUSTED_WINDOW + settleWindow_);
    }

    function _price(address who, uint256 price) internal {
        vm.prank(who);
        ae.setPrice(TASK, price);
    }

    function _params(address a, address b, address t, uint256 budget, uint48 cd, uint48 rd)
        internal
        pure
        returns (AgreementEvaluator.OpenParams memory)
    {
        return AgreementEvaluator.OpenParams({
            providerA: a,
            providerB: b,
            trustedProvider: t,
            taskClass: TASK,
            specHash: keccak256("spec"),
            budget: budget,
            maxPriceA: type(uint256).max,
            maxPriceB: type(uint256).max,
            maxPriceTrusted: type(uint256).max,
            commitDeadline: cd,
            revealDeadline: rd
        });
    }

    function _openAs(address client, AgreementEvaluator.OpenParams memory p, uint48 exp, string memory description)
        internal
        returns (uint256 jobId)
    {
        IMintable(address(tok)).mint(client, p.budget);
        vm.startPrank(client);
        jobId = escrow.createJob(seat, address(ae), exp, description, address(ae), 0);
        ae.openJob(jobId, p);
        tok.approve(address(escrow), p.budget);
        escrow.fund(jobId, address(tok), p.budget, "");
        vm.stopPrank();
    }

    function _open(uint256 budget) internal returns (uint256) {
        return _openAs(caller, _params(provA, provB, trusted, budget, commitDeadline, revealDeadline), expiredAt, "job");
    }

    function _commit(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt) internal {
        bytes32 c = ae.commitmentOf(jobId, provider, answerHash, salt);
        vm.prank(provider);
        ae.commit(jobId, c);
    }

    function _reveal(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt) internal {
        vm.prank(provider);
        ae.reveal(jobId, answerHash, salt);
    }

    function _agree(uint256 jobId) internal {
        _commit(jobId, provA, HASH_X, SALT_A);
        _commit(jobId, provB, HASH_X, SALT_B);
        _reveal(jobId, provA, HASH_X, SALT_A);
        _reveal(jobId, provB, HASH_X, SALT_B);
    }

    function _disagree(uint256 jobId) internal {
        _commit(jobId, provA, HASH_X, SALT_A);
        _commit(jobId, provB, HASH_Y, SALT_B);
        _reveal(jobId, provA, HASH_X, SALT_A);
        _reveal(jobId, provB, HASH_Y, SALT_B);
    }

    function _half(uint256 p) internal pure returns (uint256) {
        return (p * FEE_BPS) / 20_000;
    }

    function _state(uint256 jobId) internal view returns (uint256) {
        return uint256(ae.stateOf(jobId));
    }
}

// =====================================================================================================
// Reentrancy through a malicious ERC-20
// =====================================================================================================

contract ReentrantTokenTest is AdvBase {
    CallbackToken cb;

    function setUp() public {
        cb = new CallbackToken();
        _deploy(address(cb), IReputationSink(address(0)), 1 days);
    }

    /// @dev For every transfer recipient inside finalize (evaluator, both providers, treasury, client) and
    ///      every re-entry target, the nested call fails and the settlement is exact.
    function test_ReentrantToken_NoNestedCallGetsThrough() public {
        address[5] memory recipients = [address(ae), provA, provB, treasury, caller];
        for (uint256 r = 0; r < recipients.length; r++) {
            for (uint256 kind = 0; kind < 6; kind++) {
                uint256 snap = vm.snapshotState();
                uint256 jobId = _open(BUDGET);
                uint256 other = _open(BUDGET);
                _agree(jobId);
                _agree(other);
                bytes memory data;
                address target = address(ae);
                if (kind == 0) {
                    data = abi.encodeCall(ae.finalize, (jobId));
                } else if (kind == 1) {
                    data = abi.encodeCall(ae.finalize, (other)); // cross-job re-entry
                } else if (kind == 2) {
                    target = address(escrow);
                    data = abi.encodeCall(escrow.claimRefund, (jobId));
                } else if (kind == 3) {
                    target = address(escrow);
                    data = abi.encodeCall(escrow.approveClaim, (jobId, BUDGET, bytes32(uint256(1)), ""));
                } else if (kind == 4) {
                    target = seat;
                    data = abi.encodeCall(ProviderSeat.claim, (jobId, BUDGET, bytes32(uint256(1))));
                } else {
                    data = abi.encodeCall(ae.afterAction, (other, ERC8183.fund.selector, ""));
                }
                cb.arm(recipients[r], target, data);
                ae.finalize(jobId);
                cb.arm(address(0), address(0), "");

                assertGt(cb.attempts(), 0, "callback never fired");
                assertEq(cb.successes(), 0, "a nested call got through");
                assertEq(cb.balanceOf(provA), PRICE_A - _half(PRICE_A));
                assertEq(cb.balanceOf(provB), PRICE_B - _half(PRICE_B));
                assertEq(cb.balanceOf(treasury), 2 * (_half(PRICE_A) + _half(PRICE_B)));
                assertEq(cb.balanceOf(caller), BUDGET - PRICE_A - _half(PRICE_A) - PRICE_B - _half(PRICE_B));
                assertEq(cb.balanceOf(address(ae)), 0);
                assertEq(cb.balanceOf(address(escrow)), BUDGET, "the other job's budget is untouched");
                // the other job is intact and still settles exactly once
                ae.finalize(other);
                assertEq(cb.balanceOf(address(escrow)), 0);
                vm.expectRevert(AgreementEvaluator.WrongState.selector);
                ae.finalize(other);
                vm.revertToState(snap);
            }
        }
    }

    /// @dev commit / reveal / submitTrusted have no reentrancy guard. A callback into them from inside
    ///      finalize can only act as the token contract itself, which is no party of any job.
    function test_ReentrantToken_UnguardedFunctionsRejectTheTokenAsSender() public {
        uint256 jobId = _open(BUDGET);
        uint256 other = _open(BUDGET);
        _agree(jobId);
        bytes[3] memory calls = [
            abi.encodeCall(ae.commit, (other, bytes32(uint256(1)))),
            abi.encodeCall(ae.reveal, (other, HASH_X, SALT_A)),
            abi.encodeCall(ae.submitTrusted, (other, HASH_X))
        ];
        for (uint256 i = 0; i < 3; i++) {
            uint256 snap = vm.snapshotState();
            cb.arm(provA, address(ae), calls[i]);
            ae.finalize(jobId);
            assertEq(cb.attempts(), 1);
            assertEq(cb.successes(), 0);
            vm.revertToState(snap);
        }
    }
}

// =====================================================================================================
// Malicious, reverting and gas-burning reputation sinks
// =====================================================================================================

contract SinkTest is AdvBase {
    function test_ReentrantSink_CannotReenterFinalize() public {
        ReentrantSink s = new ReentrantSink();
        _deploy(address(new MockUSDC()), s, 1 days);
        uint256 jobId = _open(BUDGET);
        uint256 other = _open(BUDGET);
        _agree(jobId);
        _agree(other);

        s.arm(address(ae), abi.encodeCall(ae.finalize, (other)));
        ae.finalize(jobId);
        assertEq(s.records(), 2);
        assertEq(s.attempts(), 2);
        assertEq(s.successes(), 0, "sink re-entered finalize");
        assertEq(tok.balanceOf(address(escrow)), BUDGET, "other job untouched");

        s.arm(address(ae), abi.encodeCall(ae.finalize, (other)));
        ae.finalize(other);
        assertEq(s.successes(), 0);
        assertEq(tok.balanceOf(address(escrow)), 0);
        assertEq(tok.balanceOf(provA), 2 * (PRICE_A - _half(PRICE_A)), "paid exactly once per job");
        assertEq(tok.balanceOf(address(ae)), 0);
    }

    /// @dev The sink can re-enter openJob neither (nonReentrant), and a sink calling the escrow directly is just a stranger there.
    function test_ReentrantSink_CannotReachEscrowOrOpen() public {
        ReentrantSink s = new ReentrantSink();
        _deploy(address(new MockUSDC()), s, 1 days);
        uint256 jobId = _open(BUDGET);
        uint256 other = _open(BUDGET);
        _agree(jobId);
        s.arm(address(escrow), abi.encodeCall(escrow.reject, (other, bytes32("x"), "")));
        ae.finalize(jobId);
        assertEq(s.successes(), 0);
        assertEq(tok.balanceOf(address(escrow)), BUDGET);
    }

    /// @dev F-07. A reverting sink blocks every settlement. Funds are not lost (expiry refund), but the
    ///      providers that earned their price are never paid and the job never reaches a terminal state.
    function test_Finding_RevertingSinkBlocksSettlement() public {
        _deploy(address(new MockUSDC()), new RevertingSink(), 1 days);
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        vm.expectRevert(bytes("sink down"));
        ae.finalize(jobId);

        vm.warp(expiredAt);
        vm.expectRevert(bytes("sink down"));
        ae.finalize(jobId);
        vm.prank(stranger);
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(caller), BUDGET, "caller is made whole by the escrow");
        assertEq(tok.balanceOf(provA), 0, "providers lose what they earned");
        vm.expectRevert(bytes("sink down"));
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Revealed), "job is stuck non-terminal forever");
    }

    function test_Finding_GasBurningSinkBlocksSettlement() public {
        _deploy(address(new MockUSDC()), new GasBurnSink(), 1 days);
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        (bool ok,) = address(ae).call{gas: 30_000_000}(abi.encodeCall(ae.finalize, (jobId)));
        assertFalse(ok, "finalize cannot complete at a full block of gas");
        assertEq(tok.balanceOf(address(escrow)), BUDGET);
        vm.warp(expiredAt);
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(caller), BUDGET);
    }
}

// =====================================================================================================
// Commit-reveal: front-running and free-riding
// =====================================================================================================

contract FreeRideTest is AdvBase {
    function setUp() public {
        _deploy(address(new MockUSDC()), IReputationSink(address(0)), 1 days);
    }

    function _try(address who, bytes memory data) internal returns (bool ok) {
        uint256 snap = vm.snapshotState();
        vm.prank(who);
        (ok,) = address(ae).call(data);
        vm.revertToState(snap);
    }

    /// @dev At no timestamp can B still commit while A can already reveal: the two windows never overlap,
    ///      so a late committer cannot have seen a reveal (on chain or in the mempool) before committing.
    function testFuzz_FreeRide_CommitAndRevealWindowsNeverOverlap(uint256 t) public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        t = bound(t, block.timestamp, uint256(revealDeadline) + 10);
        vm.warp(t);
        bool bCanCommit = _try(provB, abi.encodeCall(ae.commit, (jobId, keccak256("anything"))));
        bool aCanReveal = _try(provA, abi.encodeCall(ae.reveal, (jobId, HASH_X, SALT_A)));
        assertFalse(bCanCommit && aCanReveal, "commit and reveal windows overlap");
        assertEq(bCanCommit, t < commitDeadline);
        assertEq(aCanReveal, t >= commitDeadline && t < revealDeadline);
    }

    /// @dev Once both commitments are in, reveals open early, but then B is already bound to its own commitment.
    function testFuzz_FreeRide_CommittedProviderCannotSwitchToTheRevealedAnswer(bytes32 saltGuess) public {
        uint256 jobId = _open(BUDGET);
        _commit(jobId, provA, HASH_X, SALT_A);
        _commit(jobId, provB, HASH_Y, SALT_B);
        _reveal(jobId, provA, HASH_X, SALT_A); // B now sees HASH_X and SALT_A on chain
        bytes32 switched = ae.commitmentOf(jobId, provB, HASH_X, SALT_B);
        vm.startPrank(provB);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_B);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, saltGuess);
        vm.expectRevert(AgreementEvaluator.WrongState.selector); // Committed: no second commit
        ae.commit(jobId, switched);
        vm.stopPrank();
    }

    /// @dev Copying A's commitment from the mempool and landing it first does not help: the copy is bound to A's address.
    function test_FreeRide_FrontRunCopiedCommitment() public {
        uint256 jobId = _open(BUDGET);
        bytes32 cA = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        vm.prank(provB);
        ae.commit(jobId, cA); // B front-runs with A's commitment
        vm.prank(provA);
        ae.commit(jobId, cA); // A's own commit is not blocked by the copy
        _reveal(jobId, provA, HASH_X, SALT_A);
        vm.prank(provB);
        vm.expectRevert(AgreementEvaluator.CommitmentMismatch.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
        vm.warp(revealDeadline);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        ae.finalize(jobId);
        assertEq(tok.balanceOf(provB), 0, "the copier is never paid");
        assertEq(tok.balanceOf(provA), PRICE_A - _half(PRICE_A));
    }
}

// =====================================================================================================
// Caller collusion, griefing and the finalize window
// =====================================================================================================

contract CallerCollusionTest is AdvBase {
    address sybilA = makeAddr("callerSybilA");
    address sybilT = makeAddr("callerSybilTrusted");

    function setUp() public {
        _deploy(address(new MockUSDC()), IReputationSink(address(0)), 1 days);
        _price(sybilA, 1);
        _price(sybilT, 1);
    }

    event Outcome(
        uint256 indexed jobId, address indexed provider, bytes32 indexed taskClass, bool paid, bool matchedFinal
    );

    /// @dev F-03 (open). The caller chooses the "trusted" provider freely. With its own account as trusted
    ///      provider and as provider A it forces an escalation, learns the honest provider's answer hash,
    ///      rules against it, pays nothing to anybody but itself and gives the honest provider a failed record.
    function test_Finding_CallerNamedTrustedProviderStarvesHonestProvider() public {
        uint256 budget = PRICE_B + _half(PRICE_B) + 2; // B's full charge plus 1 unit for each sybil
        uint256 jobId =
            _openAs(caller, _params(sybilA, provB, sybilT, budget, commitDeadline, revealDeadline), expiredAt, "job");
        _commit(jobId, sybilA, HASH_Z, SALT_A); // garbage
        _commit(jobId, provB, HASH_X, SALT_B); // honest work
        _reveal(jobId, sybilA, HASH_Z, SALT_A);
        _reveal(jobId, provB, HASH_X, SALT_B); // the caller now knows B's answer hash
        assertEq(ae.getJob(jobId).answerHash[1], HASH_X);

        vm.prank(sybilT);
        ae.submitTrusted(jobId, HASH_Z); // "final" answer chosen by the caller
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, sybilA, TASK, true, true);
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, provB, TASK, false, false);
        ae.finalize(jobId);

        assertEq(tok.balanceOf(provB), 0, "honest provider unpaid");
        assertEq(tok.balanceOf(treasury), 0, "no fee: half rounds to zero at a price of 1 unit");
        assertEq(
            tok.balanceOf(caller) + tok.balanceOf(sybilA) + tok.balanceOf(sybilT),
            budget,
            "the caller and its sybils end with the whole budget"
        );
    }

    /// @dev F-04 (open). Naming a provider needs nothing but its standing price. With deadlines one second
    ///      apart nobody can commit, and the named providers get failed records at zero cost to the caller.
    function test_Finding_ReputationGriefingWithImpossibleDeadlines() public {
        uint48 cd = uint48(block.timestamp + 1);
        uint48 rd = uint48(block.timestamp + 2);
        uint48 exp = uint48(rd + TRUSTED_WINDOW + settleWindow);
        uint256 budget = PRICE_A + _half(PRICE_A) + PRICE_B + _half(PRICE_B) + 1;
        uint256 jobId = _openAs(caller, _params(provA, provB, sybilT, budget, cd, rd), exp, "grief");

        vm.warp(rd); // two seconds later
        vm.prank(sybilT);
        ae.submitTrusted(jobId, HASH_Z);
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, provA, TASK, false, false);
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, provB, TASK, false, false);
        ae.finalize(jobId);
        assertEq(tok.balanceOf(caller) + tok.balanceOf(sybilT), budget, "cost to the attacker: gas only");
    }

    /// @dev Same against an honest trusted provider that cannot answer in time: it gets a failed record too.
    function test_Finding_ReputationGriefingOfTheTrustedProvider() public {
        uint256 jobId = _open(BUDGET);
        vm.warp(revealDeadline + TRUSTED_WINDOW);
        vm.expectEmit(true, true, true, true, address(ae));
        emit Outcome(jobId, trusted, TASK, false, false);
        ae.finalize(jobId);
        assertEq(tok.balanceOf(caller), BUDGET);
    }

    /// @dev F-05. The payment window for an escalated job whose trusted provider answers in its last second
    ///      is exactly settleWindow: finalize one second before expiry pays, at expiry everything goes back
    ///      to the caller. finalize is permissionless, so the caller has to censor it for that long.
    function test_Window_WorstCasePaymentWindowIsSettleWindow() public {
        uint256 jobId = _open(BUDGET);
        _disagree(jobId);
        uint256 trustedDeadline = uint256(revealDeadline) + TRUSTED_WINDOW;
        vm.warp(trustedDeadline - 1);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        assertEq(expiredAt - (trustedDeadline - 1), settleWindow + 1, "seconds in which finalize pays");

        uint256 snap = vm.snapshotState();
        vm.warp(expiredAt - 1);
        vm.prank(provA);
        ae.finalize(jobId);
        assertEq(tok.balanceOf(provA), PRICE_A - _half(PRICE_A));
        assertEq(tok.balanceOf(trusted), PRICE_T - _half(PRICE_T));
        vm.revertToState(snap);

        vm.warp(expiredAt);
        vm.prank(caller);
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(caller), BUDGET, "full refund despite a delivered answer");
        assertEq(tok.balanceOf(provA) + tok.balanceOf(trusted), 0);
    }
}

contract ZeroSettleWindowTest is AdvBase {
    /// @dev F-05. The constructor accepts settleWindow = 0. Then the escrow may expire at the trusted
    ///      deadline, and a trusted provider answering in the last allowed second can only be paid in that same second.
    function test_Finding_ZeroSettleWindowLeavesOneSecondToFinalize() public {
        _deploy(address(new MockUSDC()), IReputationSink(address(0)), 0);
        uint256 jobId = _open(BUDGET);
        _disagree(jobId);
        vm.warp(uint256(revealDeadline) + TRUSTED_WINDOW - 1);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        vm.warp(block.timestamp + 1); // the next second is already the expiry
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Refunded));
        assertEq(tok.balanceOf(trusted), 0);
        assertEq(tok.balanceOf(provA), 0);
        assertEq(tok.balanceOf(caller), BUDGET);
    }
}

// =====================================================================================================
// Escrow admin powers over funds in flight
// =====================================================================================================

contract EscrowAdminTest is AdvBase {
    function setUp() public {
        _deploy(address(new MockUSDC()), IReputationSink(address(0)), 1 days);
    }

    function test_Admin_PauseFreezesSettlementAndExpiryRefund() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        vm.prank(admin);
        escrow.pause();
        vm.expectRevert(bytes4(keccak256("EnforcedPause()")));
        ae.finalize(jobId);
        vm.warp(expiredAt);
        vm.expectRevert(bytes4(keccak256("EnforcedPause()")));
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(address(escrow)), BUDGET, "frozen for as long as the admin likes");

        // Pausing past the expiry converts earned payments into a refund.
        vm.prank(admin);
        escrow.unpause();
        ae.finalize(jobId);
        assertEq(tok.balanceOf(caller), BUDGET);
        assertEq(tok.balanceOf(provA), 0);
    }

    function test_Admin_EmergencyWithdrawTakesEscrowedBudgets() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        vm.startPrank(admin);
        escrow.pause();
        escrow.emergencyWithdraw(address(tok), admin, BUDGET);
        escrow.unpause();
        vm.stopPrank();
        assertEq(tok.balanceOf(admin), BUDGET);
        vm.expectRevert();
        ae.finalize(jobId);
        vm.warp(expiredAt);
        vm.expectRevert();
        escrow.claimRefund(jobId);
    }

    function test_Admin_UpgradeTakesEscrowedBudgets() public {
        _open(BUDGET);
        EvilEscrow evil = new EvilEscrow();
        vm.startPrank(admin);
        escrow.upgradeToAndCall(address(evil), "");
        EvilEscrow(address(escrow)).sweep(tok, admin);
        vm.stopPrank();
        assertEq(tok.balanceOf(admin), BUDGET);
    }

    function test_Admin_HookDewhitelistOnlyBlocksNewJobs() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        vm.prank(admin);
        escrow.setHookWhitelist(address(ae), false);
        ae.finalize(jobId); // job in flight is unaffected
        assertEq(tok.balanceOf(provA), PRICE_A - _half(PRICE_A));
        vm.prank(caller);
        vm.expectRevert(ERC8183.HookNotWhitelisted.selector);
        escrow.createJob(seat, address(ae), expiredAt, "job", address(ae), 0);
    }

    /// @dev F-08. With the hook detached the client may use settleClaim. The payout receiver is the
    ///      evaluator, which has no way to send those tokens anywhere: they are stuck for good and the
    ///      providers cannot be paid any more.
    function test_Finding_HookDetachLetsClientStrandBudgetInEvaluator() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        uint256[] memory ids = new uint256[](1);
        ids[0] = jobId;
        vm.prank(admin);
        escrow.batchDetachHook(ids);
        vm.prank(caller);
        escrow.settleClaim(jobId, BUDGET, bytes32(uint256(1)), "");
        assertEq(tok.balanceOf(address(ae)), BUDGET, "budget is now inside the evaluator");
        vm.expectRevert(ERC8183.ExceedsBudget.selector);
        ae.finalize(jobId);
        vm.warp(expiredAt);
        ae.finalize(jobId); // closes the job as Refunded, moves nothing
        assertEq(tok.balanceOf(address(ae)), BUDGET, "and stays there");
        assertEq(tok.balanceOf(provA) + tok.balanceOf(provB) + tok.balanceOf(caller), 0);
    }

    /// @dev Detaching the hook before funding leaves the evaluator's job Registered forever; the budget
    ///      comes back through the expiry refund only.
    function test_Admin_HookDetachBeforeFundingLeavesJobRegistered() public {
        IMintable(address(tok)).mint(caller, BUDGET);
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(seat, address(ae), expiredAt, "job", address(ae), 0);
        ae.openJob(jobId, _params(provA, provB, trusted, BUDGET, commitDeadline, revealDeadline));
        vm.stopPrank();
        uint256[] memory ids = new uint256[](1);
        ids[0] = jobId;
        vm.prank(admin);
        escrow.batchDetachHook(ids);
        vm.startPrank(caller);
        tok.approve(address(escrow), BUDGET);
        escrow.fund(jobId, address(tok), BUDGET, "");
        vm.stopPrank();
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Registered));
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.commit(jobId, bytes32(uint256(1)));
        vm.warp(expiredAt);
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(caller), BUDGET);
    }
}

// =====================================================================================================
// Fee-on-transfer and rebasing tokens
// =====================================================================================================

contract WeirdTokenTest is AdvBase {
    FeeToken fot;

    function setUp() public {
        fot = new FeeToken();
        _deploy(address(fot), IReputationSink(address(0)), 1 days);
    }

    function test_FeeOnTransfer_FundingRejectedByEscrow() public {
        fot.setFee(100);
        fot.mint(caller, BUDGET);
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(seat, address(ae), expiredAt, "job", address(ae), 0);
        ae.openJob(jobId, _params(provA, provB, trusted, BUDGET, commitDeadline, revealDeadline));
        fot.approve(address(escrow), BUDGET);
        vm.expectRevert(ERC8183.UnexpectedFundedAmount.selector);
        escrow.fund(jobId, address(fot), BUDGET, "");
        vm.stopPrank();
    }

    /// @dev Fee switched on after funding: finalize refuses inexact amounts, nothing sticks in the evaluator,
    ///      and the budget (minus the token's own fee) returns through the expiry refund.
    function test_FeeOnTransfer_SwitchedOnMidJob_SettlementRevertsCleanly() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        fot.setFee(100);
        vm.expectRevert(AgreementEvaluator.EscrowFeeNotZero.selector);
        ae.finalize(jobId);
        assertEq(fot.balanceOf(address(ae)), 0);
        assertEq(fot.balanceOf(address(escrow)), BUDGET);
        vm.warp(expiredAt);
        ae.finalize(jobId);
        assertEq(fot.balanceOf(address(escrow)), 0);
        assertEq(fot.balanceOf(caller), BUDGET - BUDGET / 100);
        assertEq(fot.balanceOf(provA), 0);
    }

    /// @dev Negative rebase after funding: the escrow is short, so neither finalize nor the expiry refund
    ///      can complete. This is the escrow's documented reason for its token allowlist.
    function test_Rebasing_NegativeRebaseLocksTheJob() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        fot.slash(address(escrow), 1);
        vm.expectRevert();
        ae.finalize(jobId);
        vm.warp(expiredAt);
        vm.expectRevert();
        escrow.claimRefund(jobId);
        assertEq(fot.balanceOf(address(ae)), 0);
    }
}

// =====================================================================================================
// Rounding at tiny and huge prices, deadline boundaries, gas
// =====================================================================================================

contract EdgeTest is AdvBase {
    function setUp() public {
        _deploy(address(new MockUSDC()), IReputationSink(address(0)), 1 days);
    }

    function _settleAgreed(uint256 pA, uint256 pB, uint256 pT, uint16 fee) internal returns (uint256 budget) {
        vm.prank(admin);
        ae.setFeeBps(fee);
        _price(provA, pA);
        _price(provB, pB);
        _price(trusted, pT);
        budget = pA + ae.halfFee(pA, fee) + pB + ae.halfFee(pB, fee) + pT + ae.halfFee(pT, fee);
        uint256 jobId = _open(budget);
        _agree(jobId);
        ae.finalize(jobId);
    }

    /// @dev FINDING I-01, found by Halmos (check_step_from_*): `afterAction` moves a job to Open on a `fund`
    ///      callback whatever its state, even a terminal one. Only the escrow can make that call, and the
    ///      vendored escrow makes it once per job, from `fund`, while the job is Registered; so this needs a
    ///      changed or upgraded escrow. Effect: no funds move, but the job can be finalized a second time with
    ///      a different terminal state and new Outcome records. Hardening: require Registered in `afterAction`.
    function test_Finding_AfterActionFundReopensAFinishedJob() public {
        _price(provA, 1_000_000);
        _price(provB, 1_000_000);
        _price(trusted, 1_000_000);
        uint256 jobId = _open(3_000_000 + 3 * ae.halfFee(1_000_000, ae.feeBps()));
        _agree(jobId);
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Passed));

        vm.prank(address(escrow));
        ae.afterAction(jobId, ERC8183.fund.selector, "");
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Open), "terminal state left");

        // No money can move a second time (the escrow job is completed and holds nothing), but the job can be
        // finalized again and ends with a different terminal state and a second, contradictory set of records.
        uint256 balA = tok.balanceOf(provA);
        uint256 balCaller = tok.balanceOf(caller);
        vm.warp(block.timestamp + 30 days);
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Refunded), "Passed job now reads Refunded");
        assertEq(tok.balanceOf(provA), balA);
        assertEq(tok.balanceOf(caller), balCaller);
        assertEq(tok.balanceOf(address(escrow)) + tok.balanceOf(address(ae)), 0);
    }

    /// @dev half = floor(p * feeBps / 20000) is zero while p * feeBps < 20000: at the 20% cap prices below
    ///      10 units pay no fee at all, at 2.5% prices below 80 units (0.00008 USDC).
    function test_Rounding_TinyPrices() public {
        uint256 snap = vm.snapshotState();
        for (uint256 p = 1; p <= 3; p++) {
            _settleAgreed(p, p, p, 2000);
            assertEq(tok.balanceOf(provA), p, "p - half with half == 0");
            assertEq(tok.balanceOf(treasury), 0);
            assertEq(tok.balanceOf(caller), p, "only the unused trusted price comes back");
            assertEq(tok.balanceOf(address(ae)) + tok.balanceOf(address(escrow)), 0);
            vm.revertToState(snap);
        }
        _settleAgreed(9, 10, 19, 2000);
        assertEq(tok.balanceOf(provA), 9);
        assertEq(tok.balanceOf(provB), 9);
        assertEq(tok.balanceOf(treasury), 2);
        vm.revertToState(snap);
        _settleAgreed(79, 80, 159, 250);
        assertEq(tok.balanceOf(provA), 79);
        assertEq(tok.balanceOf(provB), 79);
        assertEq(tok.balanceOf(treasury), 2);
    }

    /// @dev Largest price that can be opened at the fee cap: p * 2000 must not overflow, so p <= max / 2000
    ///      (about 5.7e73 units). Settlement is still exact there.
    function test_Rounding_LargestPrices() public {
        uint256 p = type(uint256).max / 2000;
        p = p - (p % 10);
        uint256 budget = _settleAgreed(p, p, p, 2000);
        assertEq(tok.balanceOf(provA), p - p / 10);
        assertEq(tok.balanceOf(provB), p - p / 10);
        assertEq(tok.balanceOf(treasury), 4 * (p / 10));
        assertEq(tok.balanceOf(caller), budget - 2 * (p + p / 10));
        assertEq(tok.balanceOf(address(ae)) + tok.balanceOf(address(escrow)), 0);
    }

    /// @dev Above that openJob reverts with an arithmetic panic (checked math); nothing is stored.
    function test_Rounding_OverflowingPricesRevertAtOpen() public {
        _price(provA, type(uint256).max / 2000 + 1); // p * feeBps overflows at 2000 bps
        vm.prank(admin);
        ae.setFeeBps(2000);
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(seat, address(ae), expiredAt, "job", address(ae), 0);
        vm.expectRevert(abi.encodeWithSignature("Panic(uint256)", 0x11));
        ae.openJob(jobId, _params(provA, provB, trusted, type(uint256).max, commitDeadline, revealDeadline));
        vm.stopPrank();
        assertEq(uint256(ae.getJob(jobId).state), 0);

        _price(provA, type(uint256).max / 2); // the sum of the three charges overflows
        _price(provB, type(uint256).max / 2);
        vm.prank(admin);
        ae.setFeeBps(0);
        vm.prank(caller);
        vm.expectRevert(abi.encodeWithSignature("Panic(uint256)", 0x11));
        ae.openJob(jobId, _params(provA, provB, trusted, type(uint256).max, commitDeadline, revealDeadline));
    }

    /// @dev Every deadline is strict: the last allowed second is deadline - 1, and the next phase starts at the deadline.
    function test_Boundaries_EveryDeadline() public {
        uint256 jobId = _open(BUDGET);
        bytes32 cA = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);

        // commit deadline
        vm.warp(commitDeadline - 1);
        vm.prank(provA);
        ae.commit(jobId, cA);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.RevealNotOpen.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
        vm.warp(commitDeadline);
        vm.prank(provB);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.commit(jobId, bytes32(uint256(1)));

        // reveal deadline
        vm.warp(revealDeadline - 1);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.WrongState.selector);
        ae.submitTrusted(jobId, HASH_X);
        uint256 snap = vm.snapshotState();
        _reveal(jobId, provA, HASH_X, SALT_A);
        vm.revertToState(snap);
        vm.warp(revealDeadline);
        vm.prank(provA);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.reveal(jobId, HASH_X, SALT_A);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Escalated));

        // trusted deadline
        uint256 trustedDeadline = uint256(revealDeadline) + TRUSTED_WINDOW;
        vm.warp(trustedDeadline - 1);
        vm.expectRevert(AgreementEvaluator.TrustedWindowOpen.selector);
        ae.finalize(jobId);
        snap = vm.snapshotState();
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        vm.revertToState(snap);
        vm.warp(trustedDeadline);
        vm.prank(trusted);
        vm.expectRevert(AgreementEvaluator.DeadlinePassed.selector);
        ae.submitTrusted(jobId, HASH_X);
        snap = vm.snapshotState();
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Refunded));
        vm.revertToState(snap);

        // escrow expiry
        vm.warp(expiredAt - 1);
        vm.expectRevert(ERC8183.WrongStatus.selector);
        escrow.claimRefund(jobId);
        vm.warp(expiredAt);
        escrow.claimRefund(jobId);
        assertEq(tok.balanceOf(caller), BUDGET);
    }

    /// @dev Paying at expiredAt - 1 works, at expiredAt it does not (the escrow refuses claims from then on).
    function test_Boundaries_PaymentStopsExactlyAtExpiry() public {
        uint256 jobId = _open(BUDGET);
        _agree(jobId);
        uint256 snap = vm.snapshotState();
        vm.warp(expiredAt - 1);
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Passed));
        vm.revertToState(snap);
        vm.warp(expiredAt);
        ae.finalize(jobId);
        assertEq(_state(jobId), uint256(AgreementEvaluator.State.Refunded));
    }

    /// @dev Gas hot spots. Numbers are logged (`forge test --match-test test_Gas -vv`) and bounded loosely
    ///      so that a regression is noticed. See VERIFICATION.md for the breakdown.
    function test_Gas_OpenJobAndFinalize() public {
        tokMint(caller, BUDGET);
        vm.startPrank(caller);
        uint256 jobId = escrow.createJob(seat, address(ae), expiredAt, "verified-work", address(ae), 0);
        AgreementEvaluator.OpenParams memory p = _params(provA, provB, trusted, BUDGET, commitDeadline, revealDeadline);
        uint256 g = gasleft();
        ae.openJob(jobId, p);
        uint256 openGas = g - gasleft();
        tok.approve(address(escrow), BUDGET);
        escrow.fund(jobId, address(tok), BUDGET, "");
        vm.stopPrank();
        _disagree(jobId);
        vm.prank(trusted);
        ae.submitTrusted(jobId, HASH_X);
        g = gasleft();
        ae.finalize(jobId);
        uint256 finalizeGas = g - gasleft();
        emit log_named_uint("openJob gas (warm test context)", openGas);
        emit log_named_uint("finalize gas, two payments", finalizeGas);
        assertLt(openGas, 450_000);
        assertLt(finalizeGas, 500_000);
    }

    /// @dev F-09. The client chooses the ERC-8183 job description, and `escrow.getJob` copies it into
    ///      memory inside openJob and finalize. A long description makes whoever finalizes pay for it.
    function test_Finding_LongDescriptionInflatesFinalizeGas() public {
        uint256 small = _finalizeGasWithDescription(13);
        uint256 big = _finalizeGasWithDescription(24_000);
        emit log_named_uint("finalize gas, 13 byte description", small);
        emit log_named_uint("finalize gas, 24000 byte description", big);
        assertGt(big, small + 1_000_000, "24 kB description adds more than 1M gas to finalize");
    }

    function _finalizeGasWithDescription(uint256 len) internal returns (uint256 used) {
        uint256 snap = vm.snapshotState();
        bytes memory d = new bytes(len);
        for (uint256 i = 0; i < len; i++) {
            d[i] = "x";
        }
        uint256 jobId = _openAs(
            caller, _params(provA, provB, trusted, BUDGET, commitDeadline, revealDeadline), expiredAt, string(d)
        );
        _agree(jobId);
        vm.cool(address(escrow)); // a later transaction: the description slots are cold again
        uint256 g = gasleft();
        ae.finalize(jobId);
        used = g - gasleft();
        vm.revertToState(snap);
    }

    function tokMint(address to, uint256 amount) internal {
        IMintable(address(tok)).mint(to, amount);
    }
}
