// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test, Vm} from "forge-std/Test.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {WorkSettlement} from "../../src/WorkSettlement.sol";
import {ITIP20ChannelReserve} from "../../src/interfaces/ITIP20ChannelReserve.sol";
import {MockTIP20} from "../mocks/MockTIP20.sol";
import {MockChannelReserve} from "../mocks/MockChannelReserve.sol";

/// @dev Shared fixture: a proxy deployment, a mock token, the mock reserve etched at the precompile
///      address, four keyed parties, and builders that sign every message without using the contract's
///      own hashing (so the tests also pin the EIP-712 encoding).
abstract contract SettlementTest is Test {
    address internal constant RESERVE_ADDR = 0x4d50500000000000000000000000000000000000;

    uint256 internal constant FEE_BPS = 200;
    uint256 internal constant TRUSTED_WINDOW = 3600;
    uint256 internal constant PRICE_A = 10_000;
    uint256 internal constant PRICE_B = 12_345;
    uint256 internal constant PRICE_M = 30_001;
    uint256 internal constant PRICE_T = 100_000;
    // price + floor(price * 200 / 20000)
    uint256 internal constant CHARGE_A = 10_100;
    uint256 internal constant CHARGE_B = 12_468;
    uint256 internal constant CHARGE_M = 30_301;
    uint256 internal constant CHARGE_T = 101_000;
    uint256 internal constant NET_A = 9_900;
    uint256 internal constant NET_B = 12_222;
    uint256 internal constant NET_M = 29_701;
    uint256 internal constant NET_T = 99_000;
    uint256 internal constant BUDGET = CHARGE_A + CHARGE_B + CHARGE_T;
    // The most a job with a mid provider can cost: trusted, mid and one low-cost provider (B, the dearer).
    uint256 internal constant BUDGET_MID = CHARGE_B + CHARGE_M + CHARGE_T;
    uint256 internal constant FUNDING = 10_000_000;

    bytes32 internal constant ANSWER = keccak256("95095");
    bytes32 internal constant OTHER = keccak256("101");
    bytes32 internal constant THIRD = keccak256("777");

    WorkSettlement internal ws;
    WorkSettlement internal impl;
    MockTIP20 internal token;
    MockChannelReserve internal reserve = MockChannelReserve(RESERVE_ADDR);

    address internal owner = makeAddr("owner");
    address internal treasury = makeAddr("treasury");
    uint256 internal callerPk = 0xCA11E4;
    uint256 internal aPk = 0xA11CE;
    uint256 internal bPk = 0xB0B;
    uint256 internal mPk = 0x311D;
    uint256 internal tPk = 0x7457ED;
    uint256 internal strangerPk = 0x5744;
    address internal caller = vm.addr(callerPk);
    address internal pa = vm.addr(aPk);
    address internal pb = vm.addr(bPk);
    address internal mp = vm.addr(mPk);
    address internal tp = vm.addr(tPk);
    address internal stranger = vm.addr(strangerPk);

    uint256 internal revealDeadline;
    uint256 internal expiry;

    function setUp() public virtual {
        vm.warp(1_800_000_000);
        vm.etch(RESERVE_ADDR, address(new MockChannelReserve()).code);
        token = new MockTIP20();
        impl = new WorkSettlement();
        ws = WorkSettlement(
            address(
                new ERC1967Proxy(
                    address(impl), abi.encodeCall(WorkSettlement.initialize, (owner, treasury, FEE_BPS, TRUSTED_WINDOW))
                )
            )
        );
        vm.startPrank(owner);
        ws.setTokenAllowed(address(token), true);
        ws.setTrustedProvider(tp, true);
        ws.setMidProvider(mp, true);
        vm.stopPrank();
        revealDeadline = block.timestamp + 1 hours;
        expiry = block.timestamp + 1 days;
        _fund(callerPk, FUNDING);
    }

    // ------------------------------------------------------------------------------------------
    // Channel helpers
    // ------------------------------------------------------------------------------------------

    function _open(uint256 payerPk, uint96 deposit, address operator)
        internal
        returns (ITIP20ChannelReserve.ChannelDescriptor memory d)
    {
        address payer = vm.addr(payerPk);
        token.mint(payer, deposit);
        vm.recordLogs();
        vm.prank(payer);
        reserve.open(address(ws), operator, address(token), deposit, bytes32(0), address(0));
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bytes32 expiringNonceHash;
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].topics[0] == ITIP20ChannelReserve.ChannelOpened.selector) {
                (,,,, expiringNonceHash,) =
                    abi.decode(logs[i].data, (address, address, address, bytes32, bytes32, uint96));
            }
        }
        d = ITIP20ChannelReserve.ChannelDescriptor({
            payer: payer,
            payee: address(ws),
            operator: operator,
            token: address(token),
            salt: bytes32(0),
            authorizedSigner: address(0),
            expiringNonceHash: expiringNonceHash
        });
    }

    function _voucher(uint256 pk, ITIP20ChannelReserve.ChannelDescriptor memory d, uint96 cumulative)
        internal
        view
        returns (bytes memory)
    {
        bytes32 id = reserve.computeChannelId(
            d.payer, d.payee, d.operator, d.token, d.salt, d.authorizedSigner, d.expiringNonceHash
        );
        return _sig(pk, reserve.getVoucherDigest(id, cumulative));
    }

    /// @dev Opens a channel for `amount`, vouches all of it and pulls it into the payer's credit.
    function _fund(uint256 payerPk, uint256 amount) internal returns (ITIP20ChannelReserve.ChannelDescriptor memory d) {
        d = _open(payerPk, uint96(amount), address(0));
        ws.pull(d, uint96(amount), _voucher(payerPk, d, uint96(amount)));
    }

    // ------------------------------------------------------------------------------------------
    // EIP-712, computed independently of the contract
    // ------------------------------------------------------------------------------------------

    function _domain() internal view returns (bytes32) {
        return keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("WorkSettlement"),
                keccak256("3"),
                block.chainid,
                address(ws)
            )
        );
    }

    function _digest(bytes32 structHash) internal view returns (bytes32) {
        return keccak256(abi.encodePacked("\x19\x01", _domain(), structHash));
    }

    function _jobKey(WorkSettlement.JobAuthorization memory a) internal pure returns (bytes32) {
        return keccak256(
            abi.encode(
                keccak256(
                    "JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,address midProvider,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,uint256 maxPriceB,uint256 maxPriceMid,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 maxFlatFee,uint256 budget,uint256 revealDeadline,uint256 expiry)"
                ),
                a
            )
        );
    }

    function _commitment(bytes32 jobKey, address provider, bytes32 answerHash, bytes32 salt)
        internal
        pure
        returns (bytes32)
    {
        return keccak256(abi.encodePacked(jobKey, provider, answerHash, salt));
    }

    function _commitDigest(bytes32 jobKey, address provider, uint256 price, bytes32 commitment)
        internal
        view
        returns (bytes32)
    {
        return _digest(
            keccak256(
                abi.encode(
                    keccak256("ProviderCommit(bytes32 jobKey,address provider,uint256 price,bytes32 commitment)"),
                    jobKey,
                    provider,
                    price,
                    commitment
                )
            )
        );
    }

    function _revealDigest(
        bytes32 jobKey,
        address provider,
        uint256 price,
        bytes32 answerHash,
        bytes32 salt,
        bytes32 counterparty
    ) internal view returns (bytes32) {
        return _digest(
            keccak256(
                abi.encode(
                    keccak256(
                        "ProviderReveal(bytes32 jobKey,address provider,uint256 price,bytes32 answerHash,bytes32 salt,bytes32 counterpartyCommitment)"
                    ),
                    jobKey,
                    provider,
                    price,
                    answerHash,
                    salt,
                    counterparty
                )
            )
        );
    }

    function _midDigest(bytes32 jobKey, uint256 price, bytes32 cA, bytes32 cB, bytes32 answerHash)
        internal
        view
        returns (bytes32)
    {
        return _digest(
            keccak256(
                abi.encode(
                    keccak256(
                        "MidAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
                    ),
                    jobKey,
                    price,
                    cA,
                    cB,
                    answerHash
                )
            )
        );
    }

    function _trustedDigest(bytes32 jobKey, uint256 price, bytes32 cA, bytes32 cB, bytes32 answerHash)
        internal
        view
        returns (bytes32)
    {
        return _digest(
            keccak256(
                abi.encode(
                    keccak256(
                        "TrustedAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
                    ),
                    jobKey,
                    price,
                    cA,
                    cB,
                    answerHash
                )
            )
        );
    }

    function _sig(uint256 pk, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        return abi.encodePacked(r, s, v);
    }

    function _sigCompact(uint256 pk, bytes32 digest) internal pure returns (bytes memory) {
        (bytes32 r, bytes32 vs) = vm.signCompact(pk, digest);
        return abi.encodePacked(r, vs);
    }

    // ------------------------------------------------------------------------------------------
    // Job builders
    // ------------------------------------------------------------------------------------------

    function _auth(uint256 nonce) internal view returns (WorkSettlement.JobAuthorization memory) {
        return _authFor(caller, nonce);
    }

    function _authFor(address caller_, uint256 nonce) internal view returns (WorkSettlement.JobAuthorization memory) {
        return WorkSettlement.JobAuthorization({
            caller: caller_,
            nonce: nonce,
            token: address(token),
            providerA: pa,
            providerB: pb,
            midProvider: address(0),
            trustedProvider: tp,
            taskClass: bytes32("arith"),
            specHash: keccak256(abi.encode("spec", nonce)),
            maxPriceA: PRICE_A,
            maxPriceB: PRICE_B,
            maxPriceMid: 0,
            maxPriceTrusted: PRICE_T,
            maxFeeBps: FEE_BPS,
            maxFlatFee: 10_000,
            budget: BUDGET,
            revealDeadline: revealDeadline,
            expiry: expiry
        });
    }

    /// @dev A job with the middle rung: the fixture's mid provider, its price and a budget that covers it.
    function _authMid(uint256 nonce) internal view returns (WorkSettlement.JobAuthorization memory a) {
        a = _authFor(caller, nonce);
        a.midProvider = mp;
        a.maxPriceMid = PRICE_M;
        a.budget = BUDGET_MID;
    }

    /// @dev What each low-cost provider committed to when it does not reveal.
    bytes32 internal constant HIDDEN = keccak256("never revealed");

    function _saltA(bytes32 jobKey) internal pure returns (bytes32) {
        return keccak256(abi.encode("saltA", jobKey));
    }

    function _saltB(bytes32 jobKey) internal pure returns (bytes32) {
        return keccak256(abi.encode("saltB", jobKey));
    }

    /**
     * @dev Builds a fully signed settlement of `a` by the fixture keys. A zero `hA` / `hB` means that
     *      provider committed (to HIDDEN) and did not reveal; a zero `hT` means no trusted answer.
     */
    function _build(WorkSettlement.JobAuthorization memory a, bytes32 hA, bytes32 hB, bytes32 hT)
        internal
        view
        returns (WorkSettlement.Settlement memory s)
    {
        return _buildWith(a, hA, hB, hT, callerPk, aPk, bPk, tPk);
    }

    function _buildWith(
        WorkSettlement.JobAuthorization memory a,
        bytes32 hA,
        bytes32 hB,
        bytes32 hT,
        uint256 callerKey,
        uint256 aKey,
        uint256 bKey,
        uint256 tKey
    ) internal view returns (WorkSettlement.Settlement memory s) {
        bytes32 jobKey = _jobKey(a);
        s.auth = a;
        s.priceA = PRICE_A;
        s.priceB = PRICE_B;
        s.callerSig = _sig(callerKey, _digest(jobKey));
        bytes32 cA = _commitment(jobKey, a.providerA, hA == bytes32(0) ? HIDDEN : hA, _saltA(jobKey));
        bytes32 cB = _commitment(jobKey, a.providerB, hB == bytes32(0) ? HIDDEN : hB, _saltB(jobKey));
        if (hA != bytes32(0)) {
            s.answerHashA = hA;
            s.saltA = _saltA(jobKey);
            s.sigA = _sig(aKey, _revealDigest(jobKey, a.providerA, PRICE_A, hA, s.saltA, cB));
        } else {
            s.commitmentA = cA;
            s.sigA = _sig(aKey, _commitDigest(jobKey, a.providerA, PRICE_A, cA));
        }
        if (hB != bytes32(0)) {
            s.answerHashB = hB;
            s.saltB = _saltB(jobKey);
            s.sigB = _sig(bKey, _revealDigest(jobKey, a.providerB, PRICE_B, hB, s.saltB, cA));
        } else {
            s.commitmentB = cB;
            s.sigB = _sig(bKey, _commitDigest(jobKey, a.providerB, PRICE_B, cB));
        }
        if (hT != bytes32(0)) {
            s.priceTrusted = PRICE_T;
            s.trustedHash = hT;
            s.trustedSig = _sig(tKey, _trustedDigest(jobKey, PRICE_T, cA, cB, hT));
        }
    }

    /// @dev `_build` plus a mid answer `hM` (zero: none) signed by the fixture's mid key.
    function _buildMid(WorkSettlement.JobAuthorization memory a, bytes32 hA, bytes32 hB, bytes32 hM, bytes32 hT)
        internal
        view
        returns (WorkSettlement.Settlement memory s)
    {
        s = _build(a, hA, hB, hT);
        if (hM != bytes32(0)) {
            bytes32 jobKey = _jobKey(a);
            (bytes32 cA, bytes32 cB) = _commitments(a, hA, hB);
            s.priceMid = PRICE_M;
            s.midHash = hM;
            s.midSig = _sig(mPk, _midDigest(jobKey, PRICE_M, cA, cB, hM));
        }
    }

    /// @dev The two commitments `_build` uses for the given answers (zero: committed to HIDDEN).
    function _commitments(WorkSettlement.JobAuthorization memory a, bytes32 hA, bytes32 hB)
        internal
        pure
        returns (bytes32 cA, bytes32 cB)
    {
        bytes32 jobKey = _jobKey(a);
        cA = _commitment(jobKey, a.providerA, hA == bytes32(0) ? HIDDEN : hA, _saltA(jobKey));
        cB = _commitment(jobKey, a.providerB, hB == bytes32(0) ? HIDDEN : hB, _saltB(jobKey));
    }

    function _expectReject(WorkSettlement.Settlement memory s, WorkSettlement.Reason reason) internal {
        vm.expectRevert(abi.encodeWithSelector(WorkSettlement.SettlementRejected.selector, _jobKey(s.auth), reason));
        ws.settle(s);
    }

    function _credit(address account) internal view returns (uint256) {
        return ws.creditOf(address(token), account);
    }

    function _afterRevealDeadline() internal {
        vm.warp(revealDeadline);
    }

    function _afterTrustedWindow() internal {
        vm.warp(revealDeadline + TRUSTED_WINDOW);
    }
}
