// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IERC165} from "@openzeppelin/contracts/utils/introspection/IERC165.sol";
import {ReentrancyGuardTransient} from "@openzeppelin/contracts/utils/ReentrancyGuardTransient.sol";
import {Initializable} from "@openzeppelin/contracts-upgradeable/proxy/utils/Initializable.sol";
import {UUPSUpgradeable} from "@openzeppelin/contracts-upgradeable/proxy/utils/UUPSUpgradeable.sol";
import {Ownable2StepUpgradeable} from "@openzeppelin/contracts-upgradeable/access/Ownable2StepUpgradeable.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {IERC8183Hook} from "erc8183/IERC8183Hook.sol";
import {IReputationSink} from "./IReputationSink.sol";

/**
 * @title ProviderSeat
 * @dev The ERC-8183 `provider` of every verified-work job. ERC-8183 has one provider per job and
 *      forbids the provider from also being the evaluator, while only the provider may set the
 *      budget and file claims. The seat is that provider: a stateless forwarder that only obeys
 *      the AgreementEvaluator that deployed it (the controller is the evaluator's PROXY address: the seat
 *      is created inside `initialize`, which runs as a delegatecall of the proxy). It is not upgradeable
 *      and survives evaluator upgrades unchanged. It never holds tokens (the payout receiver of every
 *      job is the controller) and has no logic of its own.
 */
contract ProviderSeat {
    /// @notice The vendored ERC-8183 escrow.
    ERC8183 public immutable escrow;
    /// @notice The AgreementEvaluator that deployed this seat and is its only caller.
    address public immutable controller;

    /// @notice Thrown when the caller is not the controller.
    error NotController();

    constructor(ERC8183 escrow_) {
        escrow = escrow_;
        controller = msg.sender;
    }

    modifier onlyController() {
        if (msg.sender != controller) revert NotController();
        _;
    }

    /// @notice Routes payouts of `jobId` to the controller and sets the job budget.
    /// @param jobId  ERC-8183 job id.
    /// @param token  Payment token.
    /// @param budget Budget the client must escrow.
    function open(uint256 jobId, address token, uint256 budget) external onlyController {
        escrow.setPayoutReceiver(jobId, controller);
        escrow.setBudget(jobId, token, budget, "");
    }

    /// @notice Files a pending claim that the controller (as evaluator) approves in the same transaction.
    /// @param jobId            ERC-8183 job id.
    /// @param cumulativeAmount Cumulative gross amount released after this claim.
    /// @param deliverable      Non-zero claim tag.
    function claim(uint256 jobId, uint256 cumulativeAmount, bytes32 deliverable) external onlyController {
        escrow.submitClaim(jobId, cumulativeAmount, deliverable, "");
    }
}

/**
 * @title AgreementEvaluator
 * @dev Direct-lane job lifecycle of the verified work market (SPEC sections 1 and 2) on top of an
 *      unmodified ERC-8183 reference escrow.
 *
 *      One SPEC job is one ERC-8183 job whose id is the SPEC jobId:
 *        client    = the caller (creates and funds the job on the escrow directly)
 *        provider  = the ProviderSeat owned by this contract
 *        evaluator = this contract
 *        hook      = this contract
 *        payoutReceiver = this contract (forwards each payout to the real provider in the same call)
 *
 *      The escrow holds the budget for the whole life of the job and refunds the client. Its own
 *      platform and evaluator fees must be zero. This contract decides who is paid and applies the
 *      SPEC fee split: for a paid provider with price p and half = floor(p * feeBps / 20000), the seat
 *      files a claim for p + half, this contract approves it as evaluator, receives p + half and in the
 *      same call forwards p - half to the provider and 2 * half to the treasury. It then closes the
 *      job with `reject`, which in ERC-8183 refunds `budget - settledAmount` to the client.
 *
 *      Upgradeability. This is a UUPS implementation meant to run behind an ERC1967Proxy, the same
 *      pattern as the vendored escrow. `address(this)` is the proxy everywhere it matters: the seat's
 *      controller, the escrow's evaluator / hook / payout receiver fields, and the commitment binding.
 *      The owner (Ownable2Step) authorises upgrades and sets treasury and fee.
 *
 *      STORAGE LAYOUT RULES (read before changing any state):
 *        1. This contract declares NO ordinary state variables. All of its state lives in the single
 *           ERC-7201 namespaced struct `EvaluatorStorage` at `EVALUATOR_STORAGE_LOCATION`
 *           (namespace id "verifiedwork.storage.AgreementEvaluator"). The inherited OpenZeppelin
 *           contracts (Initializable, OwnableUpgradeable, Ownable2StepUpgradeable) use their own ERC-7201
 *           namespaces; UUPSUpgradeable and ReentrancyGuardTransient use no regular storage.
 *        2. Never reorder, remove or change the type of an existing member of `EvaluatorStorage` or of
 *           `JobData`. Never insert a member in the middle.
 *        3. New top-level state is appended at the END of `EvaluatorStorage`.
 *        4. `JobData` is the value type of a mapping, so new per-job fields may be appended at the END of
 *           `JobData` (they read as zero for jobs opened before the upgrade). The fixed-size arrays
 *           inside it must keep their length.
 *        5. Do not change the namespace id or the inheritance of storage-bearing parents.
 *        6. The layout is pinned by `storage-layout.snapshot.json` (`make storage-check`) and by
 *           test/Upgrade.t.sol. Update the snapshot only together with a reviewed, append-only change.
 */
contract AgreementEvaluator is
    Initializable,
    Ownable2StepUpgradeable,
    UUPSUpgradeable,
    IERC8183Hook,
    ReentrancyGuardTransient
{
    using SafeERC20 for IERC20;

    /// @notice SPEC section 2 states, plus None (unknown job) and Registered (opened here, not funded yet).
    enum State {
        None,
        Registered,
        Open,
        Committed,
        Revealed,
        Passed,
        Escalated,
        Resolved,
        Refunded
    }

    /// @notice Parameters of `openJob`.
    /// @param providerA       First cheap provider.
    /// @param providerB       Second cheap provider.
    /// @param trustedProvider Provider whose answer is final after an escalation.
    /// @param taskClass       Task class; selects each provider's standing price.
    /// @param specHash        Hash of the task specification (opaque to this contract).
    /// @param budget          Amount the caller escrows; must cover price + half fee of all three providers.
    /// @param maxPriceA       Highest standing price of provider A the caller accepts.
    /// @param maxPriceB       Highest standing price of provider B the caller accepts.
    /// @param maxPriceTrusted Highest standing price of the trusted provider the caller accepts.
    /// @param commitDeadline  Commitments are accepted strictly before this timestamp.
    /// @param revealDeadline  Reveals are accepted strictly before this timestamp.
    struct OpenParams {
        address providerA;
        address providerB;
        address trustedProvider;
        bytes32 taskClass;
        bytes32 specHash;
        uint256 budget;
        uint256 maxPriceA;
        uint256 maxPriceB;
        uint256 maxPriceTrusted;
        uint48 commitDeadline;
        uint48 revealDeadline;
    }

    /// @notice Stored job. Index 0 of every two-element array is provider A, index 1 is provider B.
    struct JobData {
        State state;
        uint48 commitDeadline;
        uint48 revealDeadline;
        bool trustedAnswered;
        uint16 feeBps;
        address client;
        address trustedProvider;
        bytes32 taskClass;
        bytes32 specHash;
        uint256 budget;
        uint256 trustedPrice;
        bytes32 trustedHash;
        address[2] cheap;
        uint256[2] price;
        bytes32[2] commitment;
        bytes32[2] answerHash;
        bool[2] revealed;
    }

    /// @notice All state of this contract. See the storage layout rules in the contract documentation.
    /// @custom:storage-location erc7201:verifiedwork.storage.AgreementEvaluator
    struct EvaluatorStorage {
        /// The vendored ERC-8183 escrow (proxy address). Set once in `initialize`.
        ERC8183 escrow;
        /// The only payment token this contract opens jobs in (6-decimal, USDC-style). Set once.
        IERC20 token;
        /// The ERC-8183 provider of every job opened here. Deployed once in `initialize`.
        ProviderSeat seat;
        /// Optional reputation adapter; address(0) disables the call. Set once.
        IReputationSink reputationSink;
        /// Seconds after `revealDeadline` during which the trusted provider may answer. Set once.
        uint256 trustedWindow;
        /// Minimum seconds between the trusted deadline and the ERC-8183 expiry. Set once.
        uint256 settleWindow;
        /// Address that receives and keeps the fees.
        address treasury;
        /// Total fee in basis points for jobs opened from now on; each job snapshots it at `openJob`.
        uint16 feeBps;
        /// provider => taskClass => standing price in token units (0 = not offered).
        mapping(address => mapping(bytes32 => uint256)) priceOf;
        /// jobId => job.
        mapping(uint256 => JobData) jobs;
    }

    /// @dev keccak256(abi.encode(uint256(keccak256("verifiedwork.storage.AgreementEvaluator")) - 1)) & ~bytes32(uint256(0xff))
    bytes32 internal constant EVALUATOR_STORAGE_LOCATION =
        0x874ebe994e6d2c07fbb55a09444140fa41bf9dd458c7028b932ea50e9343aa00;

    /// @notice Highest total fee the owner can configure, in basis points (SPEC: 0..2000).
    uint256 public constant MAX_FEE_BPS = 2000;

    /// @notice Emitted when a provider sets its standing price for a task class.
    event PriceSet(address indexed provider, bytes32 indexed taskClass, uint256 price);
    /// @notice Emitted when the owner changes the treasury.
    event TreasurySet(address indexed treasury);
    /// @notice Emitted when the owner changes the fee applied to jobs opened afterwards.
    event FeeBpsSet(uint256 feeBps);
    /// @notice Emitted when the client registers the job parameters (before funding).
    event JobRegistered(uint256 indexed jobId, address indexed client, OpenParams params);
    /// @notice Emitted when the escrow reports the budget as funded; the job is Open from here.
    event JobOpened(uint256 indexed jobId);
    /// @notice Emitted when a cheap provider commits.
    event Committed(uint256 indexed jobId, address indexed provider, bytes32 commitment);
    /// @notice Emitted when a cheap provider reveals.
    event Revealed(uint256 indexed jobId, address indexed provider, bytes32 answerHash);
    /// @notice Emitted when the job escalates to the trusted provider.
    event Escalated(uint256 indexed jobId);
    /// @notice Emitted when the trusted provider submits the final answer hash.
    event TrustedAnswered(uint256 indexed jobId, address indexed trustedProvider, bytes32 answerHash);
    /// @notice Emitted when the job reaches Passed, Resolved or Refunded. `finalHash` is zero when Refunded
    ///         without a trusted answer.
    event Finalized(uint256 indexed jobId, State state, bytes32 finalHash);
    /// @notice Outcome record per provider per job (SPEC section 2).
    event Outcome(
        uint256 indexed jobId, address indexed provider, bytes32 indexed taskClass, bool paid, bool matchedFinal
    );

    /// @notice Thrown when a required address is address(0).
    error ZeroAddress();
    /// @notice Thrown when the job is unknown to this contract.
    error UnknownJob();
    /// @notice Thrown when the job is not in a state that allows the call.
    error WrongState();
    /// @notice Thrown when the caller has no role that allows the call.
    error Unauthorized();
    /// @notice Thrown when the ERC-8183 job was not created with this contract's seat, evaluator and hook.
    error JobNotBound();
    /// @notice Thrown when two of the three providers are equal, or one of them is the client.
    error DuplicateParty();
    /// @notice Thrown when the deadlines are not ordered now < commit < reveal.
    error BadDeadlines();
    /// @notice Thrown when the ERC-8183 expiry leaves less than trustedWindow + settleWindow after the reveal deadline.
    error ExpiryTooEarly();
    /// @notice Thrown when a named provider has no standing price for the task class.
    error NoPrice(address provider);
    /// @notice Thrown when a provider's standing price at open exceeds the caller's maximum for it.
    error PriceAboveMax(address provider, uint256 price, uint256 maxPrice);
    /// @notice Thrown when a fee above MAX_FEE_BPS is configured.
    error FeeTooHigh();
    /// @notice Thrown when the escrow charges a platform or evaluator fee of its own; both must be zero.
    error EscrowFeeNotZero();
    /// @notice Thrown when budget < sum of (price + half fee) over the three providers.
    error BudgetTooSmall(uint256 required, uint256 budget);
    /// @notice Thrown when a commitment or trusted answer arrives at or after its deadline.
    error DeadlinePassed();
    /// @notice Thrown when a provider commits, reveals or answers twice.
    error AlreadyDone();
    /// @notice Thrown when a commitment is bytes32(0).
    error EmptyCommitment();
    /// @notice Thrown when a revealed or trusted answer hash is bytes32(0), which is not a valid answer hash.
    error EmptyAnswerHash();
    /// @notice Thrown when a reveal is attempted without a prior commitment.
    error NotCommitted();
    /// @notice Thrown when (chainId, this, jobId, msg.sender, answerHash, salt) does not hash to the stored commitment.
    error CommitmentMismatch();
    /// @notice Thrown when reveals are not open yet (the other provider may still commit).
    error RevealNotOpen();
    /// @notice Thrown when `finalize` is called while the trusted provider may still answer.
    error TrustedWindowOpen();
    /// @notice Thrown by the hook on ERC-8183 actions that would bypass this contract.
    error ActionDisabled();

    /// @custom:oz-upgrades-unsafe-allow constructor
    constructor() {
        _disableInitializers();
    }

    /// @notice Initializes the proxy. Callable once, and never on the implementation itself.
    /// @param escrow_         Vendored ERC-8183 escrow (proxy address). Must whitelist this contract's proxy as a hook.
    /// @param token_          Payment token; must be on the escrow's payment token allowlist.
    /// @param reputationSink_ Optional reputation adapter, or address(0).
    /// @param owner_          Account that may upgrade this contract and change the treasury and the fee for later jobs.
    /// @param treasury_       Address that receives and keeps the fees.
    /// @param feeBps_         Total fee in basis points, 0..2000, split evenly between caller and provider.
    /// @param trustedWindow_  Seconds the trusted provider has after `revealDeadline`.
    /// @param settleWindow_   Minimum seconds between the trusted deadline and the ERC-8183 expiry.
    function initialize(
        ERC8183 escrow_,
        IERC20 token_,
        IReputationSink reputationSink_,
        address owner_,
        address treasury_,
        uint16 feeBps_,
        uint256 trustedWindow_,
        uint256 settleWindow_
    ) external initializer {
        if (
            address(escrow_) == address(0) || address(token_) == address(0) || owner_ == address(0)
                || treasury_ == address(0)
        ) revert ZeroAddress();
        if (feeBps_ > MAX_FEE_BPS) revert FeeTooHigh();
        __Ownable_init(owner_);
        EvaluatorStorage storage $ = _s();
        $.treasury = treasury_;
        $.feeBps = feeBps_;
        $.escrow = escrow_;
        $.token = token_;
        $.reputationSink = reputationSink_;
        $.trustedWindow = trustedWindow_;
        $.settleWindow = settleWindow_;
        // Runs as a delegatecall of the proxy, so the seat's controller is the proxy address.
        $.seat = new ProviderSeat(escrow_);
    }

    /// @dev UUPS: only the owner may upgrade.
    function _authorizeUpgrade(address newImplementation) internal override onlyOwner {}

    function _s() internal pure returns (EvaluatorStorage storage $) {
        assembly {
            $.slot := EVALUATOR_STORAGE_LOCATION
        }
    }

    // ---------------------------------------------------------------- Settings getters

    /// @notice The vendored ERC-8183 escrow.
    function escrow() public view returns (ERC8183) {
        return _s().escrow;
    }

    /// @notice The only payment token this contract opens jobs in (6-decimal, USDC-style).
    function token() public view returns (IERC20) {
        return _s().token;
    }

    /// @notice The ERC-8183 provider of every job opened here.
    function seat() public view returns (ProviderSeat) {
        return _s().seat;
    }

    /// @notice Optional reputation adapter; address(0) disables the call.
    function reputationSink() public view returns (IReputationSink) {
        return _s().reputationSink;
    }

    /// @notice Seconds after `revealDeadline` during which the trusted provider may answer.
    function trustedWindow() public view returns (uint256) {
        return _s().trustedWindow;
    }

    /// @notice Minimum seconds between the trusted deadline and the ERC-8183 expiry, reserved for `finalize`.
    function settleWindow() public view returns (uint256) {
        return _s().settleWindow;
    }

    /// @notice Address that receives and keeps the fees.
    function treasury() public view returns (address) {
        return _s().treasury;
    }

    /// @notice Total fee in basis points for jobs opened from now on; each job snapshots it at `openJob`.
    function feeBps() public view returns (uint16) {
        return _s().feeBps;
    }

    /// @notice Standing price of `provider` for `taskClass` in token units (0 = not offered).
    function priceOf(address provider, bytes32 taskClass) public view returns (uint256) {
        return _s().priceOf[provider][taskClass];
    }

    // ---------------------------------------------------------------- Owner settings

    /// @notice Changes the address that receives fees. Applies to every later settlement. Owner only.
    /// @param treasury_ New treasury; cannot be address(0).
    function setTreasury(address treasury_) external {
        if (msg.sender != owner()) revert Unauthorized();
        if (treasury_ == address(0)) revert ZeroAddress();
        _s().treasury = treasury_;
        emit TreasurySet(treasury_);
    }

    /// @notice Changes the total fee for jobs opened afterwards. Jobs already opened keep theirs. Owner only.
    /// @param feeBps_ Total fee in basis points, 0..2000.
    function setFeeBps(uint16 feeBps_) external {
        if (msg.sender != owner()) revert Unauthorized();
        if (feeBps_ > MAX_FEE_BPS) revert FeeTooHigh();
        _s().feeBps = feeBps_;
        emit FeeBpsSet(feeBps_);
    }

    // ---------------------------------------------------------------- Prices

    /// @notice Sets the caller's standing price for a task class. Open jobs keep the price they were opened at.
    /// @param taskClass Task class.
    /// @param price     Gross price in token units; 0 withdraws the offer.
    function setPrice(bytes32 taskClass, uint256 price) external {
        _s().priceOf[msg.sender][taskClass] = price;
        emit PriceSet(msg.sender, taskClass, price);
    }

    // ---------------------------------------------------------------- Lifecycle

    /// @notice Registers the SPEC parameters of an ERC-8183 job and sets its budget on the escrow.
    /// @dev    Call order for the client: `escrow.createJob(seat, this, expiredAt, description, this, 0)`,
    ///         then `openJob`, then `escrow.fund(jobId, token, budget, "")`. The job becomes Open when the
    ///         escrow confirms funding through the hook. Snapshots the three standing prices and the
    ///         current feeBps. Reverts if a price exceeds its maximum, if the escrow charges a fee of its
    ///         own, or unless the sum of (price + half) over the three providers is <= budget, where
    ///         half = floor(price * feeBps / 20000).
    /// @param jobId ERC-8183 job id returned by `createJob`; this is the SPEC jobId.
    /// @param p     Job parameters, see OpenParams.
    function openJob(uint256 jobId, OpenParams calldata p) external nonReentrant {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        if (j.state != State.None) revert WrongState();

        ERC8183.Job memory ej = $.escrow.getJob(jobId);
        if (ej.client != msg.sender) revert Unauthorized();
        if (
            ej.status != ERC8183.JobStatus.Open || ej.provider != address($.seat) || ej.evaluator != address(this)
                || ej.hook != address(this)
        ) revert JobNotBound();

        if (p.providerA == address(0) || p.providerB == address(0) || p.trustedProvider == address(0)) {
            revert ZeroAddress();
        }
        if (
            p.providerA == p.providerB || p.providerA == p.trustedProvider || p.providerB == p.trustedProvider
                || p.providerA == msg.sender || p.providerB == msg.sender || p.trustedProvider == msg.sender
        ) revert DuplicateParty();
        if (p.commitDeadline <= block.timestamp || p.revealDeadline <= p.commitDeadline) revert BadDeadlines();
        if (ej.expiredAt < uint256(p.revealDeadline) + $.trustedWindow + $.settleWindow) revert ExpiryTooEarly();

        if ($.escrow.platformFeeBP() != 0 || $.escrow.evaluatorFeeBP() != 0) revert EscrowFeeNotZero();

        uint16 fee = $.feeBps;
        uint256 priceA = _snapshotPrice(p.providerA, p.taskClass, p.maxPriceA);
        uint256 priceB = _snapshotPrice(p.providerB, p.taskClass, p.maxPriceB);
        uint256 priceT = _snapshotPrice(p.trustedProvider, p.taskClass, p.maxPriceTrusted);
        uint256 required = priceA + halfFee(priceA, fee) + priceB + halfFee(priceB, fee) + priceT + halfFee(priceT, fee);
        if (required > p.budget) revert BudgetTooSmall(required, p.budget);

        j.state = State.Registered;
        j.commitDeadline = p.commitDeadline;
        j.revealDeadline = p.revealDeadline;
        j.feeBps = fee;
        j.client = msg.sender;
        j.trustedProvider = p.trustedProvider;
        j.taskClass = p.taskClass;
        j.specHash = p.specHash;
        j.budget = p.budget;
        j.trustedPrice = priceT;
        j.cheap = [p.providerA, p.providerB];
        j.price = [priceA, priceB];

        emit JobRegistered(jobId, msg.sender, p);

        $.seat.open(jobId, address($.token), p.budget);
    }

    /// @notice Posts the caller's commitment. Only provider A or B, only while Open, strictly before commitDeadline.
    /// @param jobId      Job id.
    /// @param commitment `commitmentOf(jobId, msg.sender, answerHash, salt)`: binds this chain, this contract,
    ///                   the job and the provider.
    function commit(uint256 jobId, bytes32 commitment) external {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        if (j.state != State.Open) revert WrongState();
        uint256 i = _cheapIndex(j, msg.sender);
        if (block.timestamp >= j.commitDeadline) revert DeadlinePassed();
        if (commitment == bytes32(0)) revert EmptyCommitment();
        if (j.commitment[i] != bytes32(0)) revert AlreadyDone();

        j.commitment[i] = commitment;
        emit Committed(jobId, msg.sender, commitment);
        if (j.commitment[1 - i] != bytes32(0)) j.state = State.Committed;
    }

    /// @notice Reveals the caller's answer hash and salt. Strictly before revealDeadline. A zero answer hash
    ///         is rejected, so a provider that committed to one can never reveal.
    /// @dev    Reveals open once both commitments are in, or once commitDeadline has passed, so that
    ///         a late committer can never read the other provider's answer first.
    /// @param jobId      Job id.
    /// @param answerHash keccak256 of the canonical answer (SPEC section 1).
    /// @param salt       Salt used in the commitment.
    function reveal(uint256 jobId, bytes32 answerHash, bytes32 salt) external {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        State s = j.state;
        if (s != State.Open && s != State.Committed) revert WrongState();
        uint256 i = _cheapIndex(j, msg.sender);
        if (block.timestamp >= j.revealDeadline) revert DeadlinePassed();
        if (s == State.Open && block.timestamp < j.commitDeadline) revert RevealNotOpen();
        if (j.commitment[i] == bytes32(0)) revert NotCommitted();
        if (j.revealed[i]) revert AlreadyDone();
        if (answerHash == bytes32(0)) revert EmptyAnswerHash();
        if (commitmentOf(jobId, msg.sender, answerHash, salt) != j.commitment[i]) revert CommitmentMismatch();

        j.revealed[i] = true;
        j.answerHash[i] = answerHash;
        emit Revealed(jobId, msg.sender, answerHash);

        if (j.revealed[1 - i]) {
            if (j.answerHash[1 - i] == answerHash) {
                j.state = State.Revealed;
            } else {
                j.state = State.Escalated;
                emit Escalated(jobId);
            }
        }
    }

    /// @notice Trusted provider submits the final answer hash of an escalated job.
    /// @dev    Allowed once the cheap reveals differ, or once revealDeadline has passed with a reveal
    ///         missing, and strictly before revealDeadline + trustedWindow.
    /// @param jobId      Job id.
    /// @param answerHash keccak256 of the canonical answer; cannot be bytes32(0).
    function submitTrusted(uint256 jobId, bytes32 answerHash) external {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        if (msg.sender != j.trustedProvider) revert Unauthorized();
        if (_sync(jobId, j) != State.Escalated) revert WrongState();
        if (block.timestamp >= uint256(j.revealDeadline) + $.trustedWindow) revert DeadlinePassed();
        if (j.trustedAnswered) revert AlreadyDone();
        if (answerHash == bytes32(0)) revert EmptyAnswerHash();

        j.trustedAnswered = true;
        j.trustedHash = answerHash;
        emit TrustedAnswered(jobId, msg.sender, answerHash);
    }

    /// @notice Settles a job: pays every provider that earned its price, refunds the rest to the client
    ///         and emits one Outcome per provider. Callable by anyone.
    /// @dev    Revealed (hashes equal)            -> Passed: A and B paid.
    ///         Escalated with a trusted answer    -> Resolved: trusted paid, plus each cheap provider whose
    ///                                               revealed hash equals the trusted hash.
    ///         Escalated, trusted window elapsed  -> Refunded: nobody paid. A cheap provider that revealed gets
    ///                                               no Outcome (nobody could judge it); one that did not
    ///                                               reveal, and the trusted provider, get a failed Outcome.
    ///         If the ERC-8183 job has expired or is no longer Funded, nobody can be paid any more and the
    ///         job ends Refunded regardless of the reveals. For a paid provider with price p the client is
    ///         charged p + half, the provider receives p - half and the treasury 2 * half, with
    ///         half = floor(p * feeBps / 20000) and feeBps as snapshotted at `openJob`.
    /// @param jobId Job id.
    function finalize(uint256 jobId) external nonReentrant {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        State s = _sync(jobId, j);

        bool[2] memory matched;
        bool trustedDelivered;
        bytes32 finalHash;
        if (s == State.Revealed) {
            matched = [true, true];
            finalHash = j.answerHash[0];
        } else if (s == State.Escalated) {
            if (j.trustedAnswered) {
                trustedDelivered = true;
                finalHash = j.trustedHash;
                matched[0] = j.revealed[0] && j.answerHash[0] == finalHash;
                matched[1] = j.revealed[1] && j.answerHash[1] == finalHash;
            } else if (block.timestamp < uint256(j.revealDeadline) + $.trustedWindow) {
                revert TrustedWindowOpen();
            }
        } else {
            revert WrongState();
        }

        ERC8183.Job memory ej = $.escrow.getJob(jobId);
        bool funded = ej.status == ERC8183.JobStatus.Funded;
        bool pay = funded && block.timestamp < ej.expiredAt && (s == State.Revealed || trustedDelivered);
        State end = !pay ? State.Refunded : (s == State.Revealed ? State.Passed : State.Resolved);
        j.state = end;

        if (pay) {
            uint256 settled = ej.settledAmount;
            uint16 fee = j.feeBps;
            if (matched[0]) settled = _pay(jobId, j.cheap[0], j.price[0], fee, settled);
            if (matched[1]) settled = _pay(jobId, j.cheap[1], j.price[1], fee, settled);
            if (trustedDelivered) _pay(jobId, j.trustedProvider, j.trustedPrice, fee, settled);
        }
        // ERC-8183 `reject` by the evaluator is the only transition that closes a Funded job and
        // refunds `budget - settledAmount` to the client. It is used here as "close and refund the rest".
        if (funded) $.escrow.reject(jobId, bytes32(uint256(end)), "");

        emit Finalized(jobId, end, finalHash);
        // When the trusted provider timed out there is no final answer, so a cheap provider that did reveal
        // cannot be judged: it gets no Outcome and no reputation-sink call. One that failed to reveal still
        // gets a failed record, and so does the trusted provider below.
        bool unjudged = s == State.Escalated && !trustedDelivered;
        if (!(unjudged && j.revealed[0])) _record(jobId, j.cheap[0], j.taskClass, pay && matched[0], matched[0]);
        if (!(unjudged && j.revealed[1])) _record(jobId, j.cheap[1], j.taskClass, pay && matched[1], matched[1]);
        if (s == State.Escalated) {
            _record(jobId, j.trustedProvider, j.taskClass, pay && trustedDelivered, trustedDelivered);
        }
    }

    // ---------------------------------------------------------------- Views

    /// @notice Commitment format of SPEC section 1 for an arbitrary chain and evaluator address.
    /// @param chainId    Chain id the commitment is bound to.
    /// @param evaluator  Address of the contract that receives the commitment.
    /// @param jobId      Job id.
    /// @param provider   Provider the commitment is bound to.
    /// @param answerHash keccak256 of the canonical answer.
    /// @param salt       Provider-chosen salt.
    /// @return keccak256(abi.encodePacked(chainId, evaluator, jobId, provider, answerHash, salt)).
    function computeCommitment(
        uint256 chainId,
        address evaluator,
        uint256 jobId,
        address provider,
        bytes32 answerHash,
        bytes32 salt
    ) public pure returns (bytes32) {
        return keccak256(abi.encodePacked(chainId, evaluator, jobId, provider, answerHash, salt));
    }

    /// @notice The commitment this contract accepts: `computeCommitment` with block.chainid and address(this).
    /// @param jobId      Job id.
    /// @param provider   Provider the commitment is bound to.
    /// @param answerHash keccak256 of the canonical answer.
    /// @param salt       Provider-chosen salt.
    function commitmentOf(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt)
        public
        view
        returns (bytes32)
    {
        return computeCommitment(block.chainid, address(this), jobId, provider, answerHash, salt);
    }

    /// @notice Half of the fee on one payment: floor(price * feeBps_ / 20000). The caller pays price + half,
    ///         the provider receives price - half, the treasury receives 2 * half.
    /// @param price   Provider's price.
    /// @param feeBps_ Total fee in basis points.
    function halfFee(uint256 price, uint256 feeBps_) public pure returns (uint256) {
        return (price * feeBps_) / 20000;
    }

    /// @notice Returns the stored job. `state` is the stored state; use `stateOf` for the time-adjusted one.
    /// @param jobId Job id.
    function getJob(uint256 jobId) external view returns (JobData memory) {
        EvaluatorStorage storage $ = _s();
        return $.jobs[jobId];
    }

    /// @notice Current state of a job, including an escalation that is due by time but not stored yet.
    /// @param jobId Job id.
    function stateOf(uint256 jobId) external view returns (State) {
        EvaluatorStorage storage $ = _s();
        JobData storage j = $.jobs[jobId];
        return _escalationDue(j) ? State.Escalated : j.state;
    }

    // ---------------------------------------------------------------- ERC-8183 hook

    /// @notice ERC-8183 hook: gates escrow actions on jobs that use this contract as hook.
    /// @dev    Blocks `settleClaim` (a client-side payment path that would bypass the reveal logic),
    ///         blocks claim approval or rejection by anyone but this contract, and refuses funding
    ///         once the commit deadline has passed.
    /// @param jobId    ERC-8183 job id.
    /// @param selector Selector of the escrow function being executed.
    /// @param data     ABI-encoded parameters; the first field is always the escrow caller.
    function beforeAction(uint256 jobId, bytes4 selector, bytes calldata data) external view override {
        EvaluatorStorage storage $ = _s();
        if (msg.sender != address($.escrow)) revert Unauthorized();
        JobData storage j = $.jobs[jobId];
        if (j.state == State.None) revert UnknownJob();
        if (selector == ERC8183.settleClaim.selector) revert ActionDisabled();
        if (selector == ERC8183.approveClaim.selector || selector == ERC8183.rejectClaim.selector) {
            if (abi.decode(data[:32], (address)) != address(this)) revert ActionDisabled();
        }
        if (selector == ERC8183.fund.selector && block.timestamp >= j.commitDeadline) revert DeadlinePassed();
    }

    /// @notice ERC-8183 hook: marks the job Open once the escrow has pulled the budget from the client.
    /// @param jobId    ERC-8183 job id.
    /// @param selector Selector of the escrow function that just executed.
    function afterAction(uint256 jobId, bytes4 selector, bytes calldata) external override {
        EvaluatorStorage storage $ = _s();
        if (msg.sender != address($.escrow)) revert Unauthorized();
        if (selector == ERC8183.fund.selector) {
            $.jobs[jobId].state = State.Open;
            emit JobOpened(jobId);
        }
    }

    /// @notice ERC-165: advertises IERC8183Hook so the escrow accepts this contract as a hook.
    /// @param interfaceId Interface id to query.
    function supportsInterface(bytes4 interfaceId) external pure override returns (bool) {
        return interfaceId == type(IERC8183Hook).interfaceId || interfaceId == type(IERC165).interfaceId;
    }

    // ---------------------------------------------------------------- Internals

    function _snapshotPrice(address provider, bytes32 taskClass, uint256 maxPrice)
        private
        view
        returns (uint256 price)
    {
        price = _s().priceOf[provider][taskClass];
        if (price == 0) revert NoPrice(provider);
        if (price > maxPrice) revert PriceAboveMax(provider, price, maxPrice);
    }

    function _cheapIndex(JobData storage j, address who) private view returns (uint256) {
        if (who == j.cheap[0]) return 0;
        if (who == j.cheap[1]) return 1;
        revert Unauthorized();
    }

    /// @dev A reveal is missing at the reveal deadline.
    function _escalationDue(JobData storage j) private view returns (bool) {
        return (j.state == State.Open || j.state == State.Committed) && block.timestamp >= j.revealDeadline;
    }

    /// @dev Stores a time-driven escalation and returns the resulting state.
    function _sync(uint256 jobId, JobData storage j) private returns (State) {
        if (_escalationDue(j)) {
            j.state = State.Escalated;
            emit Escalated(jobId);
        }
        return j.state;
    }

    /// @dev Releases price + half for one provider through the escrow, then forwards price - half to the
    ///      provider and 2 * half to the treasury. Reverts unless exactly price + half arrived here, which
    ///      fails if the escrow has started charging a fee of its own since `openJob`. Returns the new
    ///      cumulative settled amount.
    function _pay(uint256 jobId, address provider, uint256 price, uint256 fee, uint256 settled)
        private
        returns (uint256 cumulative)
    {
        EvaluatorStorage storage $ = _s();
        uint256 half = halfFee(price, fee);
        cumulative = settled + price + half;
        bytes32 tag = bytes32(uint256(uint160(provider)));
        $.seat.claim(jobId, cumulative, tag);
        uint256 balanceBefore = $.token.balanceOf(address(this));
        $.escrow.approveClaim(jobId, cumulative, tag, "");
        if ($.token.balanceOf(address(this)) - balanceBefore != price + half) revert EscrowFeeNotZero();
        $.token.safeTransfer(provider, price - half);
        if (half != 0) $.token.safeTransfer($.treasury, 2 * half);
    }

    function _record(uint256 jobId, address provider, bytes32 taskClass, bool paid, bool matchedFinal) private {
        emit Outcome(jobId, provider, taskClass, paid, matchedFinal);
        IReputationSink sink = _s().reputationSink;
        if (address(sink) != address(0)) {
            sink.recordOutcome(jobId, provider, taskClass, paid, matchedFinal);
        }
    }
}
