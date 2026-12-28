// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuardTransient} from "@openzeppelin/contracts/utils/ReentrancyGuardTransient.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";

/// @notice Separately funded, single-generator delivery. The sponsor selects a signed offer off chain.
/// @dev One immutable sponsor, settlement asset, checker and dispute reviewer per deployment.
/// Each run is a finite supplier budget. No access to buyer prepaid balances or WorkSettlement.
/// A checker attests timely conforming delivery. Neither the auction ranking nor quality is proved here.
contract DeliveryEscrow is EIP712, ReentrancyGuardTransient {
    using SafeERC20 for IERC20;

    error Invalid();
    error WrongPhase();
    error Unbacked();
    error Unauthorized();

    IERC20 public immutable asset;
    address public immutable sponsor;
    address public immutable checker;
    address public immutable reviewer;
    uint256 public constant REVIEW_WINDOW = 1 days;
    uint256 public constant APPEAL_WINDOW = 2 days;
    bytes32 public constant BID_TYPEHASH = keccak256(
        "Bid(bytes32 job,bytes32 run,bytes32 terms,address provider,uint128 price,uint64 acceptBy,uint64 deliverBy)"
    );
    bytes32 public constant DELIVERY_TYPEHASH = keccak256("Delivery(bytes32 bidDigest,bytes32 result)");
    bytes32 public constant APPROVAL_TYPEHASH = keccak256("Approval(bytes32 deliveryDigest)");

    struct Bid {
        bytes32 job;
        bytes32 run;
        bytes32 terms;
        address provider;
        uint128 price;
        uint64 acceptBy;
        uint64 deliverBy;
    }

    struct Run {
        uint128 limit;
        uint128 spent;
        bytes32 active;
        bool closed;
    }

    struct Order {
        bytes32 digest;
        bytes32 delivery;
        uint64 deadline;
        address provider;
        uint128 price;
    }

    mapping(bytes32 => Run) public runs;
    mapping(bytes32 => Order) public orders;
    mapping(address => uint256) public earned;

    event Funded(bytes32 indexed run, uint128 amount);
    event Reserved(
        bytes32 indexed run,
        bytes32 indexed job,
        bytes32 digest,
        address indexed provider,
        uint128 price,
        uint64 deadline
    );
    event Delivered(bytes32 indexed job, bytes32 result, bytes32 deliveryDigest);
    event Awarded(bytes32 indexed job, address indexed provider, uint128 price, address indexed attestor);
    event Released(bytes32 indexed job, bool deliveryPosted);
    event Closed(bytes32 indexed run, uint128 returned);
    event Withdrawn(address indexed provider, uint256 amount);

    constructor(IERC20 token, address payer, address verifier, address arbiter) EIP712("ImpoliteDelivery", "1") {
        if (
            address(token) == address(0) || payer == address(0) || verifier == address(0) || arbiter == address(0)
                || payer == verifier || payer == arbiter || verifier == arbiter || payer == address(this)
        ) revert Invalid();
        asset = token;
        sponsor = payer;
        checker = verifier;
        reviewer = arbiter;
    }

    modifier onlySponsor() {
        if (msg.sender != sponsor) revert Unauthorized();
        _;
    }

    function fund(bytes32 run, uint128 limit) external nonReentrant onlySponsor {
        if (run == 0 || limit == 0 || runs[run].limit != 0) revert Invalid();
        runs[run].limit = limit;
        uint256 beforeBalance = asset.balanceOf(address(this));
        asset.safeTransferFrom(msg.sender, address(this), limit);
        if (asset.balanceOf(address(this)) != beforeBalance + limit) revert Unbacked();
        emit Funded(run, limit);
    }

    function bidDigest(Bid calldata b) public view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(BID_TYPEHASH, b)));
    }

    function deliveryDigest(bytes32 bid, bytes32 result) public view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(DELIVERY_TYPEHASH, bid, result)));
    }

    function approvalDigest(bytes32 delivery) public view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(APPROVAL_TYPEHASH, delivery)));
    }

    /// @dev Provider begins only after finalized reservation and a fresh deadline check.
    function reserve(Bid calldata b, bytes calldata signature) external nonReentrant onlySponsor {
        Run storage r = runs[b.run];
        if (
            b.provider == address(0) || b.provider == address(this) || b.provider == sponsor || b.provider == checker
                || b.provider == reviewer || b.terms == 0 || b.job == 0 || b.price == 0 || orders[b.job].price != 0
        ) revert Invalid();
        if (r.closed || r.active != 0 || block.timestamp > b.acceptBy || b.acceptBy >= b.deliverBy) {
            revert WrongPhase();
        }
        if (b.price > r.limit - r.spent) revert Unbacked();
        bytes32 digest = bidDigest(b);
        if (!SignatureChecker.isValidSignatureNowCalldata(b.provider, digest, signature)) revert Unauthorized();
        r.active = b.job;
        orders[b.job] = Order(digest, 0, b.deliverBy, b.provider, b.price);
        emit Reserved(b.run, b.job, digest, b.provider, b.price, b.deliverBy);
    }

    /// @notice Anyone can relay a signed delivery before the deadline. With an approval it also pays immediately.
    /// A supplier can post without the checker, preserving its right to review.
    function deliver(bytes32 run, bytes32 job, bytes32 result, bytes calldata proof, bytes calldata approval)
        external
        nonReentrant
    {
        Order storage o = orders[job];
        if (job == 0 || runs[run].active != job || block.timestamp > o.deadline || o.delivery != 0) {
            revert WrongPhase();
        }
        if (result == 0) revert Invalid();
        bytes32 digest = deliveryDigest(o.digest, result);
        if (!SignatureChecker.isValidSignatureNowCalldata(o.provider, digest, proof)) revert Unauthorized();
        o.delivery = digest;
        emit Delivered(job, result, digest);
        if (approval.length != 0) _award(run, job, checker, approval);
    }

    /// @notice After the normal review period, only the independent dispute reviewer can award.
    function award(bytes32 run, bytes32 job, bytes calldata approval) external nonReentrant {
        Order storage o = orders[job];
        uint256 cutoff = uint256(o.deadline) + REVIEW_WINDOW;
        if (job == 0 || runs[run].active != job || o.delivery == 0 || block.timestamp > cutoff + APPEAL_WINDOW) {
            revert WrongPhase();
        }
        _award(run, job, block.timestamp <= cutoff ? checker : reviewer, approval);
    }

    function _award(bytes32 run, bytes32 job, address attestor, bytes calldata approval) private {
        Order storage o = orders[job];
        if (!SignatureChecker.isValidSignatureNowCalldata(attestor, approvalDigest(o.delivery), approval)) {
            revert Unauthorized();
        }
        Run storage r = runs[run];
        r.spent += o.price;
        r.active = 0;
        earned[o.provider] += o.price;
        emit Awarded(job, o.provider, o.price, attestor);
    }

    function release(bytes32 run, bytes32 job) external nonReentrant {
        Order storage o = orders[job];
        uint256 end = uint256(o.deadline) + (o.delivery == 0 ? 0 : REVIEW_WINDOW + APPEAL_WINDOW);
        if (job == 0 || runs[run].active != job || block.timestamp <= end) revert WrongPhase();
        runs[run].active = 0;
        emit Released(job, o.delivery != 0);
    }

    function close(bytes32 run) external nonReentrant onlySponsor {
        Run storage r = runs[run];
        if (r.closed || r.limit == 0 || r.active != 0) revert WrongPhase();
        r.closed = true;
        uint128 refund = r.limit - r.spent;
        if (refund != 0) _pay(sponsor, refund);
        emit Closed(run, refund);
    }

    function withdraw() external nonReentrant {
        uint256 amount = earned[msg.sender];
        if (amount == 0) revert Invalid();
        earned[msg.sender] = 0;
        _pay(msg.sender, amount);
        emit Withdrawn(msg.sender, amount);
    }

    function _pay(address to, uint256 amount) private {
        uint256 beforeBalance = asset.balanceOf(address(this));
        uint256 recipient = asset.balanceOf(to);
        asset.safeTransfer(to, amount);
        if (asset.balanceOf(address(this)) + amount != beforeBalance || asset.balanceOf(to) != recipient + amount) {
            revert Unbacked();
        }
    }
}
