// SPDX-License-Identifier: GPL-3.0-only
// TEST FIXTURE, DO NOT EDIT. This is src/WorkSettlement.sol exactly as committed in 57a426d and deployed
// on Tempo testnet (implementation 0xC1eEc25315D43D4Fb992CC45FAFFba5Dc4404089), with the contract renamed
// to WorkSettlementV2 and the interface import path adjusted. test/UpgradeScript.t.sol upgrades from it
// and tools/storage-layout-diff.sh compares its storage struct with the current one.
pragma solidity ^0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuardTransient} from "@openzeppelin/contracts/utils/ReentrancyGuardTransient.sol";
import {Initializable} from "@openzeppelin/contracts-upgradeable/proxy/utils/Initializable.sol";
import {UUPSUpgradeable} from "@openzeppelin/contracts-upgradeable/proxy/utils/UUPSUpgradeable.sol";
import {Ownable2StepUpgradeable} from "@openzeppelin/contracts-upgradeable/access/Ownable2StepUpgradeable.sol";
import {ITIP20ChannelReserve} from "../../src/interfaces/ITIP20ChannelReserve.sol";

/**
 * @title WorkSettlement
 * @dev Signature-based settlement of verified-work jobs for Tempo. One transaction settles one job or a
 *      batch of jobs; nothing is stored per job. Custody of the caller's money and the caller's payment run
 *      on Tempo's enshrined MPP payment channel (TIP-1034, `TIP20ChannelReserve`), with this contract as
 *      the channel payee.
 *
 *      MONEY FLOW
 *        1. The caller opens a channel on the reserve with payee = this contract, operator = address(0).
 *        2. The caller signs cumulative vouchers. Anyone holding a voucher calls `pull`, which calls the
 *           reserve's `settle` (this contract is the payee, so it may) and credits the tokens actually
 *           received to the PAYER's internal credit. A voucher is therefore not a payment to anybody but
 *           the payer's own credit here: over-vouched money stays the caller's.
 *        3. `settle` / `settleBatch` debit the caller's credit by the actual charges of a job and credit
 *           the providers and the treasury. Everybody takes tokens out with `withdraw`.
 *        4. The caller closes the channel with `closeChannel` (immediate) or with the reserve's own
 *           `requestClose` + `withdraw` (900 s grace, needs nobody's cooperation).
 *
 *      HOW VOUCHER AND JOB AUTHORIZATION COMBINE
 *        A voucher moves money from the channel into the caller's credit. A JobAuthorization lets a job
 *        spend at most `budget` of that credit. A job settles only against credit that is already in this
 *        contract; a voucher that has not been pulled backs nothing. Off-chain rule for the relayer and
 *        the providers: before any provider works on a job, the caller's credit must cover the budgets of
 *        all of the caller's unsettled jobs, and `lockedUntil(token, caller)` must be at or after the
 *        job's `expiry`. `lock` is the caller's promise not to withdraw credit before a timestamp; with it
 *        the provider exposure to a channel close or a credit withdrawal is zero by construction, because
 *        the money has left the channel and cannot leave this contract before the job expires. The one
 *        thing the contract does not enforce is that budgets of concurrent jobs do not add up to more
 *        than the credit (that would need a storage slot per job): the relayer accounts for that.
 *
 *      MESSAGES (EIP-712, domain name "WorkSettlement", version "1", chainId, verifyingContract = proxy)
 *        JobAuthorization by the caller; `jobKey` is its struct hash.
 *        ProviderCommit by each low-cost provider: price and commitment, where
 *          commitment = keccak256(abi.encodePacked(jobKey, provider, answerHash, salt)).
 *        ProviderReveal by each low-cost provider: price, the opening and the counterparty's commitment.
 *        TrustedAnswer by the trusted provider: price, answer and BOTH low-cost commitments.
 *
 *      WHICH SIGNATURES ARE VERIFIED
 *        For a provider that revealed, only its ProviderReveal signature is verified: it carries the
 *        price and the opening, from which the contract recomputes the provider's own commitment, so a
 *        ProviderCommit signature would add nothing. For a provider that did not reveal, its
 *        ProviderCommit signature is verified: it proves the provider took the job, which is what makes
 *        the "did not reveal" record attributable. Each reveal signs the other provider's commitment and
 *        the contract requires it to equal the commitment used for the other provider in this
 *        settlement, so nobody can swap in a commitment made after seeing an answer. The reveal signature
 *        cannot be dropped: an opening is a bearer secret, and only a signature made after seeing the
 *        counterparty's commitment can tie it to that commitment.
 *        The TrustedAnswer signs both low-cost commitments used in the settlement. A signature has no
 *        timestamp, so this is what orders things on the escalated path: both commitments existed when
 *        the trusted provider answered, and a provider is paid only for an opening of exactly the
 *        commitment the trusted provider signed. A reveal (or a commit) made after seeing the trusted
 *        answer has a different commitment and the settlement is rejected. Off-chain rule: the trusted
 *        provider answers only after it holds both signed ProviderCommit messages.
 *
 *      TIME AND EVIDENCE
 *        T = revealDeadline + trustedWindow is the end of the trusted window. For one job:
 *          - Agreed (both reveals, same answer): any time before `expiry`.
 *          - A reveal may be claimed missing only from `revealDeadline` on.
 *          - A trusted answer is accepted in a settlement before T. From T on it is accepted only if it
 *            was put on record with `postTrustedAnswer` before T, and then until `expiry`.
 *          - Unresolved: only from T on and only if no trusted answer is on record for the job.
 *          - Nothing settles and nothing is recorded from `expiry` on.
 *        So at T exactly one of "this trusted answer" and "unresolved" stays possible, and which one
 *        was decided before T, on-chain; there is no instant at which a settler can choose between them.
 *        `postReveal` (before `revealDeadline`) does the same for a reveal: a settlement that claims the
 *        provider did not reveal the commitment it posted is rejected. Evidence is keyed by commitment,
 *        so it never affects a settlement that uses another commitment for that provider.
 *        WATCHER DUTY. Signatures carry no time, so the contract can only honour what reached the chain.
 *        A provider that revealed and sees no JobSettled should call `postReveal` with enough margin
 *        before `revealDeadline`; a trusted provider that answered and sees no JobSettled should call
 *        `postTrustedAnswer` with enough margin before T. Margin: the time to get one transaction
 *        included under load; at least a minute, and a few percent of the window, is a sane default.
 *        A party that did neither can be settled around: unpaid, with the caller keeping the answer.
 *        Settlement as Unresolved is open to anyone, the caller included. Restricting it to the
 *        providers would not help (an unresolved job and an expired one move the same money, and a
 *        caller needs only one colluding provider), and it would stop the relayer from recording
 *        failures to reveal and to answer.
 *
 *      STORAGE LAYOUT RULES
 *        1. No ordinary state variables. All state lives in the ERC-7201 struct `SettlementStorage` at
 *           `STORAGE_LOCATION` (namespace id "verifiedwork.storage.WorkSettlement").
 *        2. Never reorder, remove or retype a member; append new members at the end.
 *        3. `Account` and `Config` fill exactly one slot each and must stay that way.
 */
contract WorkSettlementV2 is Initializable, Ownable2StepUpgradeable, UUPSUpgradeable, ReentrancyGuardTransient {
    using SafeERC20 for IERC20;

    // ---------------------------------------------------------------------------------------------
    // Types
    // ---------------------------------------------------------------------------------------------

    /// @notice What the caller signs. Field order is the EIP-712 order; all fields are one word.
    struct JobAuthorization {
        address caller;
        uint256 nonce;
        address token;
        address providerA;
        address providerB;
        address trustedProvider;
        bytes32 taskClass;
        bytes32 specHash;
        uint256 maxPriceA;
        uint256 maxPriceB;
        uint256 maxPriceTrusted;
        uint256 maxFeeBps;
        uint256 budget;
        uint256 revealDeadline;
        uint256 expiry;
    }

    /**
     * @notice One job to settle.
     * @dev For provider X in {A, B}:
     *        answerHashX != 0: X revealed. `sigX` is X's ProviderReveal signature over
     *          (jobKey, X, priceX, answerHashX, saltX, commitment of the other provider). `commitmentX`
     *          is ignored; X's commitment is recomputed from the opening.
     *        answerHashX == 0: X did not reveal. `sigX` is X's ProviderCommit signature over
     *          (jobKey, X, priceX, commitmentX). `saltX` is ignored.
     *      trustedHash != 0: the trusted provider answered; `trustedSig` is its TrustedAnswer signature.
     *      A signature is 65 bytes (r, s, v), 64 bytes (EIP-2098), or anything an EIP-1271 contract
     *      signer or Tempo's signature verifier precompile accepts.
     */
    struct Settlement {
        JobAuthorization auth;
        uint256 priceA;
        bytes32 answerHashA;
        bytes32 saltA;
        bytes32 commitmentA;
        uint256 priceB;
        bytes32 answerHashB;
        bytes32 saltB;
        bytes32 commitmentB;
        uint256 priceTrusted;
        bytes32 trustedHash;
        bytes callerSig;
        bytes sigA;
        bytes sigB;
        bytes trustedSig;
    }

    /// @notice A voucher to pull as part of a batch.
    struct PullRequest {
        ITIP20ChannelReserve.ChannelDescriptor descriptor;
        uint96 cumulativeAmount;
        bytes signature;
    }

    /// @notice Agreed: both low-cost answers equal. Escalated: the trusted answer decided.
    ///         Unresolved: no trusted answer used or put on record by the end of its window; nobody paid.
    enum Outcome {
        Agreed,
        Escalated,
        Unresolved
    }

    /// @notice Why a job was not settled.
    enum Reason {
        None,
        Expired,
        PartiesNotDistinct,
        FeeAboveMax,
        UnneededTrustedAnswer,
        RevealDeadlineNotReached,
        TrustedWindowNotOver,
        PriceAboveMax,
        BadCallerSignature,
        ZeroCommitment,
        BadSignatureA,
        BadSignatureB,
        TrustedProviderNotAllowed,
        BadTrustedSignature,
        OverBudget,
        NonceUsed,
        InsufficientCredit,
        EvidenceContradicts,
        TrustedAnswerLate,
        TrustedAnswerPosted
    }

    /// @dev One slot. `lockedUntil` is the account's own promise not to withdraw before that time.
    struct Account {
        uint208 balance;
        uint48 lockedUntil;
    }

    /// @dev One slot, read once per settlement transaction.
    struct Config {
        address treasury;
        uint16 feeBps;
        uint32 trustedWindow;
        bool paused;
    }

    /// @custom:storage-location erc7201:verifiedwork.storage.WorkSettlement
    struct SettlementStorage {
        Config config;
        mapping(address token => mapping(address account => Account)) accounts;
        mapping(address caller => mapping(uint256 word => uint256 bits)) nonceBitmap;
        mapping(address token => bool) tokenAllowed;
        mapping(address provider => bool) trustedAllowed;
        // Unused since the evidence rework; kept so that the layout stays append-only.
        mapping(bytes32 jobKey => uint256 flags) deprecatedEvidence;
        // jobKey => role => what was posted on-chain in time. Roles 0 and 1 (providers A and B): the
        // commitment that the reveal posted with `postReveal` opens. Role 2 (trusted provider): the
        // EIP-712 struct hash of the TrustedAnswer posted with `postTrustedAnswer`.
        mapping(bytes32 jobKey => mapping(uint256 role => bytes32 value)) posted;
    }

    // ---------------------------------------------------------------------------------------------
    // Constants
    // ---------------------------------------------------------------------------------------------

    /// @notice Tempo's enshrined MPP channel precompile (TIP-1034), same address on mainnet and testnet.
    ITIP20ChannelReserve public constant RESERVE = ITIP20ChannelReserve(0x4d50500000000000000000000000000000000000);
    /// @notice Tempo's signature verifier precompile; used for signers that are neither secp256k1 keys
    ///         nor contracts (for example passkey accounts). Absent on other chains, where it is skipped.
    address public constant SIGNATURE_VERIFIER = 0x5165300000000000000000000000000000000000;

    uint256 public constant MAX_FEE_BPS = 2000;
    uint256 public constant MIN_TRUSTED_WINDOW = 5 minutes;
    uint256 public constant MAX_TRUSTED_WINDOW = 7 days;
    /// @notice Longest self-imposed withdrawal lock, measured from the time `lock` is called.
    uint256 public constant MAX_LOCK = 30 days;
    /// @notice Upper bound of any single price (about 72 billion units of a 6-decimal token). Keeps the
    ///         fee arithmetic far from overflow and lets every amount of a job fit the packed event word.
    uint256 public constant MAX_PRICE = type(uint56).max;
    /// @notice Gas forwarded to an EIP-1271 signer or to the signature verifier precompile.
    uint256 public constant SIGNATURE_CALL_GAS = 250_000;

    bytes32 public constant JOB_AUTHORIZATION_TYPEHASH = keccak256(
        "JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,uint256 maxPriceB,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 budget,uint256 revealDeadline,uint256 expiry)"
    );
    bytes32 public constant PROVIDER_COMMIT_TYPEHASH =
        keccak256("ProviderCommit(bytes32 jobKey,address provider,uint256 price,bytes32 commitment)");
    bytes32 public constant PROVIDER_REVEAL_TYPEHASH = keccak256(
        "ProviderReveal(bytes32 jobKey,address provider,uint256 price,bytes32 answerHash,bytes32 salt,bytes32 counterpartyCommitment)"
    );
    bytes32 public constant TRUSTED_ANSWER_TYPEHASH = keccak256(
        "TrustedAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
    );

    bytes32 private constant _DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");
    bytes32 private constant _NAME_HASH = keccak256("WorkSettlement");
    bytes32 private constant _VERSION_HASH = keccak256("1");

    // keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.WorkSettlement")) - 1)) & ~bytes32(uint256(0xff))
    bytes32 internal constant STORAGE_LOCATION = 0x8e0b2be745d3d755b86f928c47e651356f2b7a54d0c9f17d1e4c1d7bd349e000;

    uint256 private constant _HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0;

    uint256 private constant _FLAG_REVEALED_A = 1;
    uint256 private constant _FLAG_REVEALED_B = 2;
    uint256 private constant _FLAG_MATCHED_A = 4;
    uint256 private constant _FLAG_MATCHED_B = 8;

    uint256 private constant _ROLE_A = 0;
    uint256 private constant _ROLE_B = 1;
    uint256 private constant _ROLE_TRUSTED = 2;

    // ---------------------------------------------------------------------------------------------
    // Events and errors
    // ---------------------------------------------------------------------------------------------

    /**
     * @notice A job was settled. The only per-job record there is.
     * @param result  Six values packed into one word to keep the event small (least significant first):
     *                  bits   0..7    outcome (the `Outcome` enum)
     *                  bits   8..15   flags: bit 0 A revealed, bit 1 B revealed,
     *                                 bit 2 A's answer equals `finalHash`, bit 3 B's answer equals it
     *                  bits  16..75   paidA: net amount credited to provider A (price minus its half fee)
     *                  bits  76..135  paidB
     *                  bits 136..195  paidTrusted
     *                  bits 196..255  fee: total credited to the treasury
     *                The caller was charged paidA + paidB + paidTrusted + fee. `decodeResult` unpacks it.
     * @dev Reputation records `(provider, taskClass, paid, matchedFinal)` follow from one event:
     *      Agreed: A and B (true, true). Escalated: the trusted provider (true, true); A and B
     *      (matched, matched), where a provider that did not reveal has matched = false. Unresolved: the
     *      trusted provider (false, false); a low-cost provider that did not reveal (false, false); a
     *      low-cost provider that revealed gets no record, because nobody could judge its answer.
     */
    event JobSettled(
        bytes32 indexed jobKey,
        address indexed caller,
        address token,
        address providerA,
        address providerB,
        address trustedProvider,
        bytes32 taskClass,
        bytes32 specHash,
        bytes32 finalHash,
        uint256 result
    );
    event JobRejected(bytes32 indexed jobKey, Reason reason);
    event Pulled(address indexed payer, address indexed token, uint256 cumulativeAmount, uint256 received);
    event PullRejected(address indexed payer, address indexed token, uint256 cumulativeAmount);
    event ChannelClosed(address indexed payer, address indexed token, uint256 captureAmount, uint256 received);
    event Deposited(address indexed account, address indexed token, uint256 received);
    event Withdrawn(address indexed account, address indexed token, address to, uint256 amount);
    event CreditLocked(address indexed account, address indexed token, uint256 until);
    event RevealPosted(
        bytes32 indexed jobKey,
        address indexed provider,
        uint256 price,
        bytes32 answerHash,
        bytes32 salt,
        bytes32 counterpartyCommitment,
        bytes signature
    );
    event TrustedAnswerPosted(
        bytes32 indexed jobKey,
        address indexed trustedProvider,
        uint256 price,
        bytes32 commitmentA,
        bytes32 commitmentB,
        bytes32 answerHash,
        bytes signature
    );
    event TreasuryUpdated(address indexed previousTreasury, address indexed newTreasury);
    event FeeUpdated(uint256 previousFeeBps, uint256 newFeeBps);
    event TokenAllowed(address indexed token, bool allowed);
    event TrustedProviderAllowed(address indexed provider, bool allowed);
    event PausedSet(bool paused);

    error SettlementRejected(bytes32 jobKey, Reason reason);
    error SettlementsPaused();
    error ZeroAddress();
    error FeeTooHigh();
    error TrustedWindowOutOfRange();
    error TokenNotAllowed(address token);
    error NotPayee();
    error NotPayer();
    error OperatorNotSupported();
    error CreditIsLocked(uint256 until);
    error InsufficientCredit(uint256 available, uint256 needed);
    error LockOutOfRange();
    error AmountTooLarge();
    error NotAProvider();
    error RevealDeadlinePassed();
    error InvalidEvidence();
    error TrustedWindowPassed();

    // ---------------------------------------------------------------------------------------------
    // Setup and owner functions
    // ---------------------------------------------------------------------------------------------

    /// @custom:oz-upgrades-unsafe-allow constructor
    constructor() {
        _disableInitializers();
    }

    /// @param owner_         Owner: upgrades, fee, treasury, allowlists, pause.
    /// @param treasury_      Account credited with fees.
    /// @param feeBps_        Total fee in basis points, 0..2000, split between caller and provider.
    /// @param trustedWindow_ Seconds after `revealDeadline` the trusted provider has to answer.
    function initialize(address owner_, address treasury_, uint256 feeBps_, uint256 trustedWindow_)
        external
        initializer
    {
        if (treasury_ == address(0)) revert ZeroAddress();
        if (feeBps_ > MAX_FEE_BPS) revert FeeTooHigh();
        if (trustedWindow_ < MIN_TRUSTED_WINDOW || trustedWindow_ > MAX_TRUSTED_WINDOW) {
            revert TrustedWindowOutOfRange();
        }
        __Ownable_init(owner_);
        Config storage c = _s().config;
        c.treasury = treasury_;
        c.feeBps = uint16(feeBps_);
        c.trustedWindow = uint32(trustedWindow_);
        emit TreasuryUpdated(address(0), treasury_);
        emit FeeUpdated(0, feeBps_);
    }

    function _authorizeUpgrade(address) internal override onlyOwner {}

    /// @notice Fees accrued so far stay with the previous treasury account.
    function setTreasury(address treasury_) external onlyOwner {
        if (treasury_ == address(0)) revert ZeroAddress();
        Config storage c = _s().config;
        emit TreasuryUpdated(c.treasury, treasury_);
        c.treasury = treasury_;
    }

    /// @notice Applies to every job settled afterwards whose caller signed `maxFeeBps` at or above it.
    function setFeeBps(uint256 feeBps_) external onlyOwner {
        if (feeBps_ > MAX_FEE_BPS) revert FeeTooHigh();
        Config storage c = _s().config;
        emit FeeUpdated(c.feeBps, feeBps_);
        c.feeBps = uint16(feeBps_);
    }

    /// @notice Gates `pull` and `deposit`. Credit that already exists keeps settling and withdrawing.
    function setTokenAllowed(address token, bool allowed) external onlyOwner {
        if (token == address(0)) revert ZeroAddress();
        _s().tokenAllowed[token] = allowed;
        emit TokenAllowed(token, allowed);
    }

    /// @notice Only an allowed trusted provider can decide an escalated job and be paid for it.
    function setTrustedProvider(address provider, bool allowed) external onlyOwner {
        if (provider == address(0)) revert ZeroAddress();
        _s().trustedAllowed[provider] = allowed;
        emit TrustedProviderAllowed(provider, allowed);
    }

    /// @notice Stops `settle`, `settleBatch`, `pull` and `deposit`. Never stops `withdraw`,
    ///         `closeChannel`, `lock`, `postReveal` or `postTrustedAnswer`.
    function setPaused(bool paused_) external onlyOwner {
        _s().config.paused = paused_;
        emit PausedSet(paused_);
    }

    // ---------------------------------------------------------------------------------------------
    // Money in
    // ---------------------------------------------------------------------------------------------

    /**
     * @notice Redeems a voucher of a channel whose payee is this contract and credits what arrives to
     *         the channel's payer. Anyone may call; the voucher is the authorization.
     * @return received Tokens that actually arrived (balance after minus balance before).
     */
    function pull(
        ITIP20ChannelReserve.ChannelDescriptor calldata descriptor,
        uint96 cumulativeAmount,
        bytes calldata signature
    ) external nonReentrant returns (uint256 received) {
        SettlementStorage storage $ = _s();
        if ($.config.paused) revert SettlementsPaused();
        _checkChannel($, descriptor);
        uint256 balanceBefore = IERC20(descriptor.token).balanceOf(address(this));
        RESERVE.settle(descriptor, cumulativeAmount, signature);
        received = IERC20(descriptor.token).balanceOf(address(this)) - balanceBefore;
        _credit($, descriptor.token, descriptor.payer, received);
        emit Pulled(descriptor.payer, descriptor.token, cumulativeAmount, received);
    }

    /**
     * @notice Closes the payer's channel at once: optionally captures up to `captureAmount` into the
     *         payer's credit (needs a voucher when above what is already settled), and the reserve
     *         refunds the rest of the deposit to the payer. Only the payer may call, so nobody else can
     *         close a channel under it. Never paused.
     */
    function closeChannel(
        ITIP20ChannelReserve.ChannelDescriptor calldata descriptor,
        uint96 cumulativeAmount,
        uint96 captureAmount,
        bytes calldata signature
    ) external nonReentrant returns (uint256 received) {
        if (msg.sender != descriptor.payer) revert NotPayer();
        if (descriptor.payee != address(this)) revert NotPayee();
        SettlementStorage storage $ = _s();
        uint256 balanceBefore = IERC20(descriptor.token).balanceOf(address(this));
        RESERVE.close(descriptor, cumulativeAmount, captureAmount, signature);
        received = IERC20(descriptor.token).balanceOf(address(this)) - balanceBefore;
        if (received != 0) {
            if (!$.tokenAllowed[descriptor.token]) revert TokenNotAllowed(descriptor.token);
            _credit($, descriptor.token, descriptor.payer, received);
        }
        emit ChannelClosed(descriptor.payer, descriptor.token, captureAmount, received);
    }

    /// @notice Plain funding without a channel: needs an allowance. Credits what actually arrives.
    function deposit(address token, uint256 amount) external nonReentrant returns (uint256 received) {
        SettlementStorage storage $ = _s();
        if ($.config.paused) revert SettlementsPaused();
        if (!$.tokenAllowed[token]) revert TokenNotAllowed(token);
        uint256 balanceBefore = IERC20(token).balanceOf(address(this));
        IERC20(token).safeTransferFrom(msg.sender, address(this), amount);
        received = IERC20(token).balanceOf(address(this)) - balanceBefore;
        _credit($, token, msg.sender, received);
        emit Deposited(msg.sender, token, received);
    }

    // ---------------------------------------------------------------------------------------------
    // Money out
    // ---------------------------------------------------------------------------------------------

    /// @notice Sends `amount` of the sender's own credit to `to`. Never paused. Fails only while the
    ///         sender's own `lock` is running.
    /// @dev Leaving one unit behind keeps the storage slot alive and the next credit cheap on Tempo.
    function withdraw(address token, uint256 amount, address to) external nonReentrant {
        if (to == address(0)) revert ZeroAddress();
        Account storage acct = _s().accounts[token][msg.sender];
        uint256 until = acct.lockedUntil;
        if (block.timestamp < until) revert CreditIsLocked(until);
        uint256 balance = acct.balance;
        if (amount > balance) revert InsufficientCredit(balance, amount);
        unchecked {
            acct.balance = uint208(balance - amount);
        }
        IERC20(token).safeTransfer(to, amount);
        emit Withdrawn(msg.sender, token, to, amount);
    }

    /// @notice The sender promises not to withdraw its `token` credit before `until`. Can only be
    ///         extended, and by at most `MAX_LOCK` from now. Jobs keep settling against locked credit.
    function lock(address token, uint256 until) external {
        Account storage acct = _s().accounts[token][msg.sender];
        if (until <= acct.lockedUntil || until > block.timestamp + MAX_LOCK) revert LockOutOfRange();
        acct.lockedUntil = uint48(until);
        emit CreditLocked(msg.sender, token, until);
    }

    // ---------------------------------------------------------------------------------------------
    // Settlement
    // ---------------------------------------------------------------------------------------------

    /// @notice Settles one job or reverts with `SettlementRejected`. Anyone may call.
    function settle(Settlement calldata s) external nonReentrant {
        SettlementStorage storage $ = _s();
        Config memory cfg = $.config;
        if (cfg.paused) revert SettlementsPaused();
        (bytes32 jobKey, Reason reason) = _settleOne($, s, cfg, _domainSeparator());
        if (reason != Reason.None) revert SettlementRejected(jobKey, reason);
    }

    /// @notice Settles many jobs. With `strict` the first invalid job reverts the batch; without it an
    ///         invalid job emits `JobRejected` and is skipped. Anyone may call.
    function settleBatch(Settlement[] calldata jobs, bool strict) external nonReentrant {
        SettlementStorage storage $ = _s();
        Config memory cfg = $.config;
        if (cfg.paused) revert SettlementsPaused();
        _settleMany($, jobs, cfg, strict);
    }

    /// @notice `pull` for each voucher, then `settleBatch`, in one transaction. With `strict` a failing
    ///         pull reverts; without it a failing pull emits `PullRejected` and is skipped.
    function pullAndSettleBatch(PullRequest[] calldata pulls, Settlement[] calldata jobs, bool strict)
        external
        nonReentrant
    {
        SettlementStorage storage $ = _s();
        Config memory cfg = $.config;
        if (cfg.paused) revert SettlementsPaused();
        for (uint256 i; i < pulls.length; ++i) {
            PullRequest calldata p = pulls[i];
            ITIP20ChannelReserve.ChannelDescriptor calldata d = p.descriptor;
            if (strict) _checkChannel($, d);
            bool ok = d.payee == address(this) && d.operator == address(0) && $.tokenAllowed[d.token];
            uint256 received;
            if (ok) {
                uint256 balanceBefore = IERC20(d.token).balanceOf(address(this));
                bytes memory ret;
                (ok, ret) = address(RESERVE)
                    .call(abi.encodeCall(ITIP20ChannelReserve.settle, (d, p.cumulativeAmount, p.signature)));
                if (ok) {
                    received = IERC20(d.token).balanceOf(address(this)) - balanceBefore;
                } else if (strict) {
                    assembly ("memory-safe") {
                        revert(add(ret, 0x20), mload(ret))
                    }
                }
            }
            if (ok) {
                _credit($, d.token, d.payer, received);
                emit Pulled(d.payer, d.token, p.cumulativeAmount, received);
            } else {
                emit PullRejected(d.payer, d.token, p.cumulativeAmount);
            }
        }
        _settleMany($, jobs, cfg, strict);
    }

    /**
     * @notice Fallback against a submitter that withholds a reveal: a low-cost provider publishes its
     *         signed reveal on-chain before the reveal deadline. The reveal data is in the event, so
     *         anyone can build the settlement, and a settlement that claims this provider did not reveal
     *         the commitment it posted is rejected. Costs the provider one new storage slot per job.
     * @dev The evidence is the commitment the posted reveal opens, and it only ever contradicts a
     *      settlement that uses that same commitment for this provider. The provider's own signed
     *      ProviderCommit over that commitment is required, so a posted reveal always opens a commitment
     *      the provider signed; a reveal of anything else cannot be posted, and a provider that signed
     *      two commitments cannot use the evidence of one against a settlement of the other.
     *      The counterparty's signed ProviderCommit must be supplied as well, so that the posted reveal
     *      names a commitment the counterparty made.
     * @param auth                    The job (not verified here; a wrong one only wastes the sender's gas).
     * @param price                   The provider's price as signed in its commit and its reveal.
     * @param counterpartyPrice       The other provider's price as signed in its commit.
     * @param counterpartyCommitment  The other provider's commitment.
     * @param revealSig               The sender's ProviderReveal signature.
     * @param commitSig               The sender's ProviderCommit signature.
     * @param counterpartyCommitSig   The other provider's ProviderCommit signature.
     */
    function postReveal(
        JobAuthorization calldata auth,
        uint256 price,
        bytes32 answerHash,
        bytes32 salt,
        uint256 counterpartyPrice,
        bytes32 counterpartyCommitment,
        bytes calldata revealSig,
        bytes calldata commitSig,
        bytes calldata counterpartyCommitSig
    ) external {
        bool isA = msg.sender == auth.providerA;
        if (!isA && msg.sender != auth.providerB) revert NotAProvider();
        if (block.timestamp >= auth.revealDeadline) revert RevealDeadlinePassed();
        if (answerHash == bytes32(0) || counterpartyCommitment == bytes32(0)) revert InvalidEvidence();
        bytes32 jobKey = _hashAuthorization(auth);
        bytes32 separator = _domainSeparator();
        bytes32 commitment = _commitment(jobKey, msg.sender, answerHash, salt);
        if (
            !_validSignature(
                    msg.sender,
                    _typedHash(
                        separator, _revealHash(jobKey, msg.sender, price, answerHash, salt, counterpartyCommitment)
                    ),
                    revealSig
                )
                || !_validSignature(
                    msg.sender, _typedHash(separator, _commitHash(jobKey, msg.sender, price, commitment)), commitSig
                )
        ) revert InvalidEvidence();
        {
            address other = isA ? auth.providerB : auth.providerA;
            if (!_validSignature(
                    other,
                    _typedHash(separator, _commitHash(jobKey, other, counterpartyPrice, counterpartyCommitment)),
                    counterpartyCommitSig
                )) revert InvalidEvidence();
        }
        SettlementStorage storage $ = _s();
        if (_nonceUsed($, auth.caller, auth.nonce)) revert SettlementRejected(jobKey, Reason.NonceUsed);
        $.posted[jobKey][isA ? _ROLE_A : _ROLE_B] = commitment;
        emit RevealPosted(jobKey, msg.sender, price, answerHash, salt, counterpartyCommitment, revealSig);
    }

    /**
     * @notice Puts a trusted answer on record before the trusted window ends. Anyone holding the signed
     *         answer may call this; the trusted provider should, whenever the job is not settled shortly
     *         before `revealDeadline + trustedWindow`.
     * @dev Two effects. (1) The job can no longer be settled as Unresolved, whatever commitments the
     *      settler presents, so the answer cannot be made worthless by leaving it out. (2) The posted
     *      answer, and only it, stays usable in a settlement after the window (until `expiry`).
     *      A trusted answer that was neither used in a settlement nor posted before the window ended is
     *      worthless afterwards. Blocking Unresolved costs nobody anything: an unresolved job and an
     *      expired job move the same money (none).
     *      A later valid post replaces an earlier one while the window is open; a trusted provider that
     *      signs two answers for one job lets whoever holds them choose.
     */
    function postTrustedAnswer(
        JobAuthorization calldata auth,
        uint256 price,
        bytes32 commitmentA,
        bytes32 commitmentB,
        bytes32 answerHash,
        bytes calldata trustedSig
    ) external {
        if (block.timestamp >= auth.expiry || _trustedWindowOver(auth.revealDeadline, _s().config.trustedWindow)) {
            revert TrustedWindowPassed();
        }
        if (
            answerHash == bytes32(0) || commitmentA == bytes32(0) || commitmentB == bytes32(0)
                || price > auth.maxPriceTrusted || price > MAX_PRICE
        ) revert InvalidEvidence();
        SettlementStorage storage $ = _s();
        if (!$.trustedAllowed[auth.trustedProvider]) revert InvalidEvidence();
        bytes32 jobKey = _hashAuthorization(auth);
        bytes32 structHash = _trustedHash(jobKey, price, commitmentA, commitmentB, answerHash);
        if (!_validSignature(auth.trustedProvider, _typedHash(_domainSeparator(), structHash), trustedSig)) {
            revert InvalidEvidence();
        }
        if (_nonceUsed($, auth.caller, auth.nonce)) revert SettlementRejected(jobKey, Reason.NonceUsed);
        $.posted[jobKey][_ROLE_TRUSTED] = structHash;
        emit TrustedAnswerPosted(jobKey, auth.trustedProvider, price, commitmentA, commitmentB, answerHash, trustedSig);
    }

    /// @notice Frees the evidence slots of a job whose nonce is used. Settlement never clears them, to
    ///         keep it cheap.
    function clearEvidence(JobAuthorization calldata auth) external {
        SettlementStorage storage $ = _s();
        if (!_nonceUsed($, auth.caller, auth.nonce)) revert InvalidEvidence();
        bytes32 jobKey = _hashAuthorization(auth);
        mapping(uint256 => bytes32) storage posted = $.posted[jobKey];
        delete posted[_ROLE_A];
        delete posted[_ROLE_B];
        delete posted[_ROLE_TRUSTED];
        delete $.deprecatedEvidence[jobKey];
    }

    // ---------------------------------------------------------------------------------------------
    // Views
    // ---------------------------------------------------------------------------------------------

    function creditOf(address token, address account) external view returns (uint256) {
        return _s().accounts[token][account].balance;
    }

    function lockedUntil(address token, address account) external view returns (uint256) {
        return _s().accounts[token][account].lockedUntil;
    }

    function isNonceUsed(address caller, uint256 nonce) external view returns (bool) {
        return _nonceUsed(_s(), caller, nonce);
    }

    function nonceBitmap(address caller, uint256 word) external view returns (uint256) {
        return _s().nonceBitmap[caller][word];
    }

    /// @notice What was posted on-chain for a job: the commitment opened by each provider's posted reveal
    ///         and the struct hash of the posted trusted answer (zero where nothing was posted).
    function postedEvidence(bytes32 jobKey)
        external
        view
        returns (bytes32 commitmentA, bytes32 commitmentB, bytes32 trustedAnswer)
    {
        mapping(uint256 => bytes32) storage posted = _s().posted[jobKey];
        return (posted[_ROLE_A], posted[_ROLE_B], posted[_ROLE_TRUSTED]);
    }

    function treasury() external view returns (address) {
        return _s().config.treasury;
    }

    function feeBps() external view returns (uint256) {
        return _s().config.feeBps;
    }

    function trustedWindow() external view returns (uint256) {
        return _s().config.trustedWindow;
    }

    function paused() external view returns (bool) {
        return _s().config.paused;
    }

    function isTokenAllowed(address token) external view returns (bool) {
        return _s().tokenAllowed[token];
    }

    function isTrustedProvider(address provider) external view returns (bool) {
        return _s().trustedAllowed[provider];
    }

    /// @notice Unpacks the `result` word of a `JobSettled` event.
    function decodeResult(uint256 result)
        external
        pure
        returns (Outcome outcome, uint8 flags, uint256 paidA, uint256 paidB, uint256 paidTrusted, uint256 fee)
    {
        uint256 mask = (1 << 60) - 1;
        outcome = Outcome(uint8(result));
        flags = uint8(result >> 8);
        paidA = (result >> 16) & mask;
        paidB = (result >> 76) & mask;
        paidTrusted = (result >> 136) & mask;
        fee = result >> 196;
    }

    function domainSeparator() external view returns (bytes32) {
        return _domainSeparator();
    }

    /// @notice `jobKey`: the EIP-712 struct hash of the authorization (not the signing digest).
    function hashJobAuthorization(JobAuthorization calldata auth) external pure returns (bytes32) {
        return _hashAuthorization(auth);
    }

    function commitmentOf(bytes32 jobKey, address provider, bytes32 answerHash, bytes32 salt)
        external
        pure
        returns (bytes32)
    {
        return _commitment(jobKey, provider, answerHash, salt);
    }

    /// @notice Digest the caller signs.
    function authorizationDigest(JobAuthorization calldata auth) external view returns (bytes32) {
        return _typedHash(_domainSeparator(), _hashAuthorization(auth));
    }

    /// @notice Digest a low-cost provider signs to commit.
    function commitDigest(bytes32 jobKey, address provider, uint256 price, bytes32 commitment)
        external
        view
        returns (bytes32)
    {
        return _typedHash(_domainSeparator(), _commitHash(jobKey, provider, price, commitment));
    }

    /// @notice Digest a low-cost provider signs to reveal.
    function revealDigest(
        bytes32 jobKey,
        address provider,
        uint256 price,
        bytes32 answerHash,
        bytes32 salt,
        bytes32 counterpartyCommitment
    ) external view returns (bytes32) {
        return _typedHash(
            _domainSeparator(), _revealHash(jobKey, provider, price, answerHash, salt, counterpartyCommitment)
        );
    }

    /// @notice Digest the trusted provider signs.
    function trustedDigest(bytes32 jobKey, uint256 price, bytes32 commitmentA, bytes32 commitmentB, bytes32 answerHash)
        external
        view
        returns (bytes32)
    {
        return _typedHash(_domainSeparator(), _trustedHash(jobKey, price, commitmentA, commitmentB, answerHash));
    }

    // ---------------------------------------------------------------------------------------------
    // Internals: settlement
    // ---------------------------------------------------------------------------------------------

    function _settleMany(SettlementStorage storage $, Settlement[] calldata jobs, Config memory cfg, bool strict)
        private
    {
        uint256 n = jobs.length;
        bytes32 separator = _domainSeparator();
        for (uint256 i; i < n; ++i) {
            uint256 freePointer;
            assembly ("memory-safe") {
                freePointer := mload(0x40)
            }
            (bytes32 jobKey, Reason reason) = _settleOne($, jobs[i], cfg, separator);
            if (reason != Reason.None) {
                if (strict) revert SettlementRejected(jobKey, reason);
                emit JobRejected(jobKey, reason);
            }
            // Nothing allocated while settling one job is used afterwards; reuse the memory.
            assembly ("memory-safe") {
                mstore(0x40, freePointer)
            }
        }
    }

    /// @dev Scratch values of one settlement, in memory to keep the stack shallow.
    struct Work {
        bytes32 commitmentA;
        bytes32 commitmentB;
        bytes32 finalHash;
        uint256 flags;
        uint256 paidA;
        uint256 paidB;
        uint256 paidTrusted;
        uint256 fee;
        uint256 charge;
        Outcome outcome;
    }

    /// @dev Checks everything, then writes. Returns a reason instead of reverting so that a batch can
    ///      skip the job. No state is written before the last check has passed.
    function _settleOne(SettlementStorage storage $, Settlement calldata s, Config memory cfg, bytes32 separator)
        private
        returns (bytes32 jobKey, Reason)
    {
        JobAuthorization calldata a = s.auth;
        jobKey = _hashAuthorization(a);
        Work memory w;

        // 1. Checks that need no signature and no storage.
        if (block.timestamp >= a.expiry) return (jobKey, Reason.Expired);
        {
            address caller = a.caller;
            address pa = a.providerA;
            address pb = a.providerB;
            address tp = a.trustedProvider;
            if (caller == pa || caller == pb || caller == tp || pa == pb || pa == tp || pb == tp) {
                return (jobKey, Reason.PartiesNotDistinct);
            }
        }
        if (cfg.feeBps > a.maxFeeBps) return (jobKey, Reason.FeeAboveMax);

        bool revealedA = s.answerHashA != bytes32(0);
        bool revealedB = s.answerHashB != bytes32(0);
        bool answered = s.trustedHash != bytes32(0);
        if (revealedA && revealedB && s.answerHashA == s.answerHashB) {
            if (answered) return (jobKey, Reason.UnneededTrustedAnswer);
            w.outcome = Outcome.Agreed;
        } else {
            if (!(revealedA && revealedB) && block.timestamp < a.revealDeadline) {
                return (jobKey, Reason.RevealDeadlineNotReached);
            }
            if (answered) {
                w.outcome = Outcome.Escalated;
            } else {
                if (!_trustedWindowOver(a.revealDeadline, cfg.trustedWindow)) {
                    return (jobKey, Reason.TrustedWindowNotOver);
                }
                w.outcome = Outcome.Unresolved;
            }
        }
        if (
            (revealedA && (s.priceA > a.maxPriceA || s.priceA > MAX_PRICE))
                || (revealedB && (s.priceB > a.maxPriceB || s.priceB > MAX_PRICE))
                || (answered && (s.priceTrusted > a.maxPriceTrusted || s.priceTrusted > MAX_PRICE))
        ) return (jobKey, Reason.PriceAboveMax);

        // 2. Signatures.
        if (!_validSignature(a.caller, _typedHash(separator, jobKey), s.callerSig)) {
            return (jobKey, Reason.BadCallerSignature);
        }
        w.commitmentA = revealedA ? _commitment(jobKey, a.providerA, s.answerHashA, s.saltA) : s.commitmentA;
        w.commitmentB = revealedB ? _commitment(jobKey, a.providerB, s.answerHashB, s.saltB) : s.commitmentB;
        if (w.commitmentA == bytes32(0) || w.commitmentB == bytes32(0)) return (jobKey, Reason.ZeroCommitment);
        if (!_validSignature(
                a.providerA,
                _typedHash(
                    separator,
                    revealedA
                        ? _revealHash(jobKey, a.providerA, s.priceA, s.answerHashA, s.saltA, w.commitmentB)
                        : _commitHash(jobKey, a.providerA, s.priceA, w.commitmentA)
                ),
                s.sigA
            )) return (jobKey, Reason.BadSignatureA);
        if (!_validSignature(
                a.providerB,
                _typedHash(
                    separator,
                    revealedB
                        ? _revealHash(jobKey, a.providerB, s.priceB, s.answerHashB, s.saltB, w.commitmentA)
                        : _commitHash(jobKey, a.providerB, s.priceB, w.commitmentB)
                ),
                s.sigB
            )) return (jobKey, Reason.BadSignatureB);
        if (answered) {
            if (!$.trustedAllowed[a.trustedProvider]) return (jobKey, Reason.TrustedProviderNotAllowed);
            bytes32 structHash = _trustedHash(jobKey, s.priceTrusted, w.commitmentA, w.commitmentB, s.trustedHash);
            if (!_validSignature(a.trustedProvider, _typedHash(separator, structHash), s.trustedSig)) {
                return (jobKey, Reason.BadTrustedSignature);
            }
            // After its window a trusted answer counts only if it was put on record in time.
            if (
                _trustedWindowOver(a.revealDeadline, cfg.trustedWindow) && $.posted[jobKey][_ROLE_TRUSTED] != structHash
            ) return (jobKey, Reason.TrustedAnswerLate);
        }

        // 3. Who is paid what. Prices are below 2^56 and feeBps at most 2000: no overflow.
        unchecked {
            uint256 halfBps = cfg.feeBps;
            w.flags = (revealedA ? _FLAG_REVEALED_A : 0) | (revealedB ? _FLAG_REVEALED_B : 0);
            if (w.outcome != Outcome.Unresolved) {
                if (w.outcome == Outcome.Agreed) {
                    w.finalHash = s.answerHashA;
                } else {
                    w.finalHash = s.trustedHash;
                    uint256 half = s.priceTrusted * halfBps / 20000;
                    w.paidTrusted = s.priceTrusted - half;
                    w.fee = 2 * half;
                    w.charge = s.priceTrusted + half;
                }
                if (s.answerHashA == w.finalHash) {
                    uint256 half = s.priceA * halfBps / 20000;
                    w.paidA = s.priceA - half;
                    w.fee += 2 * half;
                    w.charge += s.priceA + half;
                    w.flags |= _FLAG_MATCHED_A;
                }
                if (s.answerHashB == w.finalHash) {
                    uint256 half = s.priceB * halfBps / 20000;
                    w.paidB = s.priceB - half;
                    w.fee += 2 * half;
                    w.charge += s.priceB + half;
                    w.flags |= _FLAG_MATCHED_B;
                }
            }
        }
        if (w.charge > a.budget) return (jobKey, Reason.OverBudget);

        // 4. Storage checks, then writes.
        mapping(uint256 => uint256) storage bitmap = $.nonceBitmap[a.caller];
        uint256 word = bitmap[a.nonce >> 8];
        uint256 bit = 1 << (a.nonce & 0xff);
        if (word & bit != 0) return (jobKey, Reason.NonceUsed);
        if (w.flags & (_FLAG_REVEALED_A | _FLAG_REVEALED_B) != (_FLAG_REVEALED_A | _FLAG_REVEALED_B)) {
            // A reveal is claimed missing: reject if that provider published, with `postReveal`, the
            // reveal of the very commitment this settlement uses for it.
            mapping(uint256 => bytes32) storage posted = $.posted[jobKey];
            if (
                (w.flags & _FLAG_REVEALED_A == 0 && posted[_ROLE_A] == w.commitmentA)
                    || (w.flags & _FLAG_REVEALED_B == 0 && posted[_ROLE_B] == w.commitmentB)
            ) return (jobKey, Reason.EvidenceContradicts);
        }
        // A trusted answer on record: the job is not unresolved, whatever this settlement presents.
        if (w.outcome == Outcome.Unresolved && $.posted[jobKey][_ROLE_TRUSTED] != bytes32(0)) {
            return (jobKey, Reason.TrustedAnswerPosted);
        }
        if (w.charge != 0) {
            mapping(address => Account) storage accounts = $.accounts[a.token];
            Account storage payer = accounts[a.caller];
            uint256 balance = payer.balance;
            if (balance < w.charge) return (jobKey, Reason.InsufficientCredit);
            unchecked {
                // The sum of all credits of a token never exceeds what the contract received, which fit
                // into uint208 when it was credited, so the additions below cannot overflow.
                payer.balance = uint208(balance - w.charge);
                if (w.paidA != 0) accounts[a.providerA].balance += uint208(w.paidA);
                if (w.paidB != 0) accounts[a.providerB].balance += uint208(w.paidB);
                if (w.paidTrusted != 0) accounts[a.trustedProvider].balance += uint208(w.paidTrusted);
                if (w.fee != 0) accounts[cfg.treasury].balance += uint208(w.fee);
            }
        }
        bitmap[a.nonce >> 8] = word | bit;

        _emitSettled(jobKey, a, w);
        return (jobKey, Reason.None);
    }

    /// @dev True from `revealDeadline + trustedWindow` on; written without the sum so it cannot overflow.
    function _trustedWindowOver(uint256 revealDeadline, uint256 window) private view returns (bool) {
        return block.timestamp >= revealDeadline && block.timestamp - revealDeadline >= window;
    }

    function _emitSettled(bytes32 jobKey, JobAuthorization calldata a, Work memory w) private {
        // Each amount is below 2^60: a price is at most 2^56 - 1 and the fee at most 3 * 10% of that.
        uint256 result = uint256(w.outcome) | (w.flags << 8) | (w.paidA << 16) | (w.paidB << 76)
            | (w.paidTrusted << 136) | (w.fee << 196);
        emit JobSettled(
            jobKey,
            a.caller,
            a.token,
            a.providerA,
            a.providerB,
            a.trustedProvider,
            a.taskClass,
            a.specHash,
            w.finalHash,
            result
        );
    }

    // ---------------------------------------------------------------------------------------------
    // Internals: money, hashing, signatures
    // ---------------------------------------------------------------------------------------------

    function _checkChannel(SettlementStorage storage $, ITIP20ChannelReserve.ChannelDescriptor calldata d)
        private
        view
    {
        if (d.payee != address(this)) revert NotPayee();
        // An operator could settle or close on the reserve directly, and the tokens would arrive here
        // without being credited to anybody. Channels with an operator are refused.
        if (d.operator != address(0)) revert OperatorNotSupported();
        if (!$.tokenAllowed[d.token]) revert TokenNotAllowed(d.token);
    }

    function _credit(SettlementStorage storage $, address token, address account, uint256 amount) private {
        if (amount == 0) return;
        Account storage acct = $.accounts[token][account];
        uint256 balance = uint256(acct.balance) + amount;
        if (balance > type(uint208).max) revert AmountTooLarge();
        acct.balance = uint208(balance);
    }

    function _nonceUsed(SettlementStorage storage $, address caller, uint256 nonce) private view returns (bool) {
        return $.nonceBitmap[caller][nonce >> 8] & (1 << (nonce & 0xff)) != 0;
    }

    function _s() private pure returns (SettlementStorage storage $) {
        assembly {
            $.slot := STORAGE_LOCATION
        }
    }

    function _domainSeparator() private view returns (bytes32) {
        return keccak256(abi.encode(_DOMAIN_TYPEHASH, _NAME_HASH, _VERSION_HASH, block.chainid, address(this)));
    }

    function _typedHash(bytes32 separator, bytes32 structHash) private pure returns (bytes32 digest) {
        assembly ("memory-safe") {
            let m := mload(0x40)
            mstore(m, hex"1901")
            mstore(add(m, 0x02), separator)
            mstore(add(m, 0x22), structHash)
            digest := keccak256(m, 0x42)
        }
    }

    /// @dev keccak256(abi.encode(JOB_AUTHORIZATION_TYPEHASH, auth)): the struct is fifteen static words,
    ///      copied straight from calldata. A dirty address word makes the hash differ from what the
    ///      caller signed, and the typed accessors revert on it.
    function _hashAuthorization(JobAuthorization calldata auth) private pure returns (bytes32 h) {
        bytes32 typeHash = JOB_AUTHORIZATION_TYPEHASH;
        assembly ("memory-safe") {
            let m := mload(0x40)
            mstore(m, typeHash)
            calldatacopy(add(m, 0x20), auth, 0x1e0)
            h := keccak256(m, 0x200)
        }
    }

    function _commitment(bytes32 jobKey, address provider, bytes32 answerHash, bytes32 salt)
        private
        pure
        returns (bytes32)
    {
        return keccak256(abi.encodePacked(jobKey, provider, answerHash, salt));
    }

    function _commitHash(bytes32 jobKey, address provider, uint256 price, bytes32 commitment)
        private
        pure
        returns (bytes32)
    {
        return keccak256(abi.encode(PROVIDER_COMMIT_TYPEHASH, jobKey, provider, price, commitment));
    }

    function _revealHash(
        bytes32 jobKey,
        address provider,
        uint256 price,
        bytes32 answerHash,
        bytes32 salt,
        bytes32 counterpartyCommitment
    ) private pure returns (bytes32) {
        return keccak256(
            abi.encode(PROVIDER_REVEAL_TYPEHASH, jobKey, provider, price, answerHash, salt, counterpartyCommitment)
        );
    }

    function _trustedHash(bytes32 jobKey, uint256 price, bytes32 commitmentA, bytes32 commitmentB, bytes32 answerHash)
        private
        pure
        returns (bytes32)
    {
        return keccak256(abi.encode(TRUSTED_ANSWER_TYPEHASH, jobKey, price, commitmentA, commitmentB, answerHash));
    }

    /**
     * @dev secp256k1 first (65-byte or EIP-2098 64-byte signature, low s only). If that does not
     *      recover `signer`: EIP-1271 when `signer` has code, otherwise Tempo's signature verifier
     *      precompile when the chain has it. External calls are static, gas-capped, and a failure of
     *      any kind is "invalid", never a revert.
     */
    function _validSignature(address signer, bytes32 digest, bytes calldata signature) private view returns (bool) {
        uint256 length = signature.length;
        if (length == 65 || length == 64) {
            bytes32 r;
            bytes32 sv;
            uint256 v;
            assembly ("memory-safe") {
                r := calldataload(signature.offset)
                sv := calldataload(add(signature.offset, 0x20))
                v := byte(0, calldataload(add(signature.offset, 0x40)))
            }
            if (length == 64) {
                v = (uint256(sv) >> 255) + 27;
                sv = sv & bytes32(uint256(type(uint256).max >> 1));
            }
            if (uint256(sv) <= _HALF_N && (v == 27 || v == 28)) {
                address recovered = ecrecover(digest, uint8(v), r, sv);
                if (recovered != address(0) && recovered == signer) return true;
            }
        }
        bytes memory data;
        address target;
        bytes32 expected;
        if (signer.code.length != 0) {
            target = signer;
            // bytes4(keccak256("isValidSignature(bytes32,bytes)")), left-aligned in a word
            expected = bytes32(bytes4(0x1626ba7e));
            data = abi.encodeWithSelector(0x1626ba7e, digest, signature);
        } else if (SIGNATURE_VERIFIER.code.length != 0) {
            target = SIGNATURE_VERIFIER;
            expected = bytes32(uint256(1));
            // verify(address,bytes32,bytes)
            data = abi.encodeWithSignature("verify(address,bytes32,bytes)", signer, digest, signature);
        } else {
            return false;
        }
        bool ok;
        bytes32 result;
        uint256 gasCap = SIGNATURE_CALL_GAS;
        assembly ("memory-safe") {
            mstore(0x00, 0)
            ok := staticcall(gasCap, target, add(data, 0x20), mload(data), 0x00, 0x20)
            ok := and(ok, gt(returndatasize(), 0x1f))
            result := mload(0x00)
        }
        return ok && result == expected;
    }
}
