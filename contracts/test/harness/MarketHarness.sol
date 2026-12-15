// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";

import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {IReputationSink} from "../../src/IReputationSink.sol";
import {EvaluatorDeployer} from "../utils/EvaluatorDeployer.sol";

/// @dev The two cheatcodes this harness needs. Foundry and Echidna (hevm) both implement them at the same
///      address, so the same harness runs under `forge test` invariants and under Echidna.
interface IHevm {
    function prank(address sender) external;
    function warp(uint256 timestamp) external;
}

/// @dev Reputation sink that remembers how often and with what it was called per (job, provider).
contract GhostSink is IReputationSink {
    struct Rec {
        uint8 count;
        bool paid;
        bool matched;
    }

    mapping(uint256 => mapping(address => Rec)) public recs;
    uint256 public total;

    function recordOutcome(uint256 jobId, address provider, bytes32, bool paid, bool matchedFinal) external override {
        Rec storage r = recs[jobId][provider];
        r.count += 1;
        r.paid = paid;
        r.matched = matchedFinal;
        total += 1;
    }
}

/**
 * @title MarketHarness
 * @dev Stateful fuzzing handler for AgreementEvaluator on the real vendored ERC-8183 escrow (behind its
 *      ERC1967 proxy) and MockUSDC. It is a differential harness: next to the real system it keeps an
 *      independent reference model of every job (the ghost struct `G`) and predicts, for every call it
 *      makes, whether the call must succeed and exactly which balances must move. Any disagreement is
 *      recorded with `_fail`; the invariants then only have to assert `violations == 0` plus the global
 *      properties in the `check*` functions.
 *
 *      No handler ever reverts on purpose: calls into the system go through try/catch so the fuzzers do
 *      not discard sequences. Counters per operation (`attempts`, `successes`) report how many calls
 *      actually reached the system and how many of those succeeded on chain.
 *
 *      Out of scope here, on purpose: escrow admin actions (pause, fee, hook detach, upgrade). They break
 *      liveness by design and are covered by test/Adversarial.t.sol.
 */
contract MarketHarness {
    IHevm internal constant hevm = IHevm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    uint256 internal constant TRUSTED_WINDOW = 1 hours;
    uint256 internal constant SETTLE_WINDOW = 30 minutes;
    uint256 internal constant POOL = 6;
    uint256 internal constant MAX_LIVE = 8;

    address internal constant ADMIN = address(0xAD0001);
    address internal constant OWNER = address(0xAD0002);
    address internal constant ESCROW_TREASURY = address(0xAD0003);

    ERC8183 public escrow;
    MockUSDC public usdc;
    AgreementEvaluator public ae;
    GhostSink public sink;
    address public seat;

    address[POOL] internal pool;
    address[2] internal strangers;
    address[3] internal treasuries;
    bytes32[2] internal tasks;
    bytes32[3] internal hashes;

    // ------------------------------------------------------------------ ghost state

    /// @dev Reference model of one job. Index 0 = provider A, 1 = provider B, 2 = trusted provider.
    struct G {
        uint256 id;
        address client;
        address[3] prov;
        uint256[3] price;
        uint16 fee;
        uint256 budget;
        bytes32 task;
        uint48 commitDeadline;
        uint48 revealDeadline;
        uint48 expiredAt;
        uint8 escrowStatus; // 0 = created, not funded; 1 = funded, budget in escrow; 2 = closed
        bool wasFunded;
        bytes32[2] stored; // commitment each cheap provider has on chain
        bytes32[2] planHash; // answer hash the provider intends to reveal
        bytes32[2] planSalt;
        bool[2] revealed;
        bytes32[2] revealedHash;
        bool trustedDone;
        bytes32 trustedHash;
        uint8 state; // model of the stored AgreementEvaluator.State
        uint8 lastSeen; // last stored state observed on chain
        bool finalized;
        uint256 closeCount; // number of calls that moved this job's escrowed budget out
        uint256 refund; // tokens returned to the client
        uint256[3] receipt; // tokens received by each provider
        uint256 fees; // tokens received by the treasury
    }

    G[] internal jobs;

    mapping(address => mapping(bytes32 => uint256)) internal gPrice;
    uint16 internal gFee;
    address internal gTreasury;
    uint256 public totalMinted;
    uint256 public donatedAe;
    uint256 public donatedSeat;

    uint256 public violations;
    string public firstViolation;

    enum Op {
        SetPrice,
        SetFee,
        SetTreasury,
        OpenJob,
        OpenJobBad,
        Fund,
        Commit,
        CommitBad,
        Reveal,
        RevealBad,
        SubmitTrusted,
        SubmitTrustedBad,
        Finalize,
        ClaimRefund,
        Warp,
        Adversary,
        Donate,
        ClientRejectOpen
    }

    uint256 internal constant OPS = 18;
    uint256[OPS] public attempts;
    uint256[OPS] public successes;

    // terminal-state reach counters (coverage evidence)
    uint256 public reachedPassed;
    uint256 public reachedResolved;
    uint256 public reachedRefunded;
    uint256 public reachedRefundedByExpiry;
    uint256 public paidPayments;

    error Probe(bool ok);

    constructor() {
        for (uint256 i = 0; i < POOL; i++) {
            pool[i] = address(uint160(0xA11CE000 + i));
        }
        strangers = [address(0xBAD0001), address(0xBAD0002)];
        treasuries = [address(0xFEE0001), address(0xFEE0002), address(0xFEE0003)];
        tasks = [keccak256("math.arith.v0"), keccak256("text.capital.v0")];
        hashes = [keccak256("Hello World"), keccak256("Goodbye World"), keccak256("Something else")];

        usdc = new MockUSDC();
        ERC8183 impl = new ERC8183();
        escrow = ERC8183(
            address(new ERC1967Proxy(address(impl), abi.encodeCall(ERC8183.initialize, (ESCROW_TREASURY, ADMIN))))
        );
        sink = new GhostSink();
        gFee = 250;
        gTreasury = treasuries[0];
        ae = EvaluatorDeployer.deploy(
            escrow, IERC20(address(usdc)), sink, OWNER, gTreasury, gFee, TRUSTED_WINDOW, SETTLE_WINDOW
        );
        seat = address(ae.seat());
        hevm.prank(ADMIN);
        escrow.setHookWhitelist(address(ae), true);
        hevm.prank(ADMIN);
        escrow.setPaymentTokenAllowed(address(usdc), true);
    }

    // ------------------------------------------------------------------ small helpers

    function _fail(string memory why) internal {
        if (violations == 0) firstViolation = why;
        violations += 1;
    }

    function _expect(bool cond, string memory why) internal {
        if (!cond) _fail(why);
    }

    function _attempt(Op op) internal {
        attempts[uint256(op)] += 1;
    }

    function _success(Op op) internal {
        successes[uint256(op)] += 1;
    }

    function _anyone(uint256 seed) internal view returns (address) {
        uint256 i = seed % (POOL + 2);
        return i < POOL ? pool[i] : strangers[i - POOL];
    }

    function _half(uint256 price, uint256 fee) internal pure returns (uint256) {
        return (price * fee) / 20000;
    }

    function jobCount() external view returns (uint256) {
        return jobs.length;
    }

    /// @dev Mostly one of the four newest jobs, sometimes any job.
    function _pick(uint256 seed) internal view returns (bool has, uint256 k) {
        uint256 n = jobs.length;
        if (n == 0) return (false, 0);
        if (seed % 4 != 0) {
            uint256 window = n < 4 ? n : 4;
            return (true, n - 1 - ((seed / 4) % window));
        }
        return (true, (seed / 4) % n);
    }

    function _liveCount() internal view returns (uint256 live) {
        for (uint256 i = 0; i < jobs.length; i++) {
            if (!jobs[i].finalized && jobs[i].escrowStatus != 2) live++;
        }
    }

    function _both(G storage g) internal view returns (bool) {
        return g.revealed[0] && g.revealed[1];
    }

    function _agree(G storage g) internal view returns (bool) {
        return g.revealedHash[0] == g.revealedHash[1];
    }

    function _trustedDeadline(G storage g) internal view returns (uint256) {
        return uint256(g.revealDeadline) + TRUSTED_WINDOW;
    }

    /// @dev Time-adjusted escalation of the reference model.
    function _escalated(G storage g) internal view returns (bool) {
        if (!g.wasFunded || g.finalized) return false;
        bool pass = _both(g) && _agree(g);
        return (_both(g) && !pass) || (block.timestamp >= g.revealDeadline && !pass);
    }

    function _commitment(G storage g, uint256 i, bytes32 answerHash, bytes32 salt) internal view returns (bytes32) {
        // Independent of the contract's own helper on purpose.
        return keccak256(abi.encodePacked(block.chainid, address(ae), g.id, g.prov[i], answerHash, salt));
    }

    // ------------------------------------------------------------------ settings

    function setPrice(uint256 who, uint256 taskSeed, uint256 priceSeed) public {
        address p = pool[who % POOL];
        bytes32 task = tasks[taskSeed % 2];
        uint256 price = _priceFrom(priceSeed);
        _attempt(Op.SetPrice);
        hevm.prank(p);
        try ae.setPrice(task, price) {
            _success(Op.SetPrice);
            gPrice[p][task] = price;
        } catch {
            _fail("setPrice reverted");
        }
        _expect(ae.priceOf(p, task) == gPrice[p][task], "priceOf != model");
    }

    /// @dev Tiny prices (1..3 units), ordinary ones, very large ones, and occasionally 0 (offer withdrawn).
    function _priceFrom(uint256 seed) internal pure returns (uint256) {
        uint256 kind = seed % 8;
        uint256 r = seed / 8;
        if (kind == 0) return 0;
        if (kind <= 2) return 1 + (r % 3);
        if (kind <= 5) return 100_000 + (r % 50_000_000);
        if (kind == 6) return 1 + (r % 20_000);
        return 1e18 + (r % 1e27);
    }

    function setFeeBps(uint256 seed) public {
        uint16 fee = uint16(seed % 2001);
        _attempt(Op.SetFee);
        hevm.prank(OWNER);
        try ae.setFeeBps(fee) {
            _success(Op.SetFee);
            gFee = fee;
        } catch {
            _fail("setFeeBps by owner reverted");
        }
    }

    function setTreasury(uint256 seed) public {
        address t = treasuries[seed % 3];
        _attempt(Op.SetTreasury);
        hevm.prank(OWNER);
        try ae.setTreasury(t) {
            _success(Op.SetTreasury);
            gTreasury = t;
        } catch {
            _fail("setTreasury by owner reverted");
        }
    }

    // ------------------------------------------------------------------ open and fund

    struct OpenPlan {
        address client;
        address[3] prov;
        bytes32 task;
        uint256[3] price;
        uint256 required;
        uint48 commitDeadline;
        uint48 revealDeadline;
        uint48 expiredAt;
    }

    function _plan(uint256 seed, uint256 timeSeed) internal returns (OpenPlan memory o) {
        // four distinct pool members
        uint256[POOL] memory idx;
        for (uint256 i = 0; i < POOL; i++) {
            idx[i] = i;
        }
        uint256 s = seed;
        for (uint256 i = 0; i < 4; i++) {
            uint256 jx = i + (s % (POOL - i));
            s /= POOL;
            (idx[i], idx[jx]) = (idx[jx], idx[i]);
        }
        o.client = pool[idx[0]];
        o.prov = [pool[idx[1]], pool[idx[2]], pool[idx[3]]];
        o.task = tasks[s % 2];
        for (uint256 i = 0; i < 3; i++) {
            if (gPrice[o.prov[i]][o.task] == 0) {
                // a provider without a standing price sets one first
                uint256 p = _priceFrom(uint256(keccak256(abi.encode(seed, i))));
                if (p == 0) p = 1;
                hevm.prank(o.prov[i]);
                ae.setPrice(o.task, p);
                gPrice[o.prov[i]][o.task] = p;
            }
            o.price[i] = gPrice[o.prov[i]][o.task];
            o.required += o.price[i] + _half(o.price[i], gFee);
        }
        o.commitDeadline = uint48(block.timestamp + 30 + (timeSeed % 1800));
        o.revealDeadline = uint48(uint256(o.commitDeadline) + 30 + ((timeSeed / 1800) % 1800));
        uint256 extra = (timeSeed / 3_240_000) % 3 == 0 ? 0 : (timeSeed / 9_720_000) % 7200;
        o.expiredAt = uint48(uint256(o.revealDeadline) + TRUSTED_WINDOW + SETTLE_WINDOW + extra);
    }

    function _params(OpenPlan memory o, uint256 budget, bool exactMax)
        internal
        pure
        returns (AgreementEvaluator.OpenParams memory)
    {
        return AgreementEvaluator.OpenParams({
            providerA: o.prov[0],
            providerB: o.prov[1],
            trustedProvider: o.prov[2],
            taskClass: o.task,
            specHash: keccak256("spec"),
            budget: budget,
            maxPriceA: exactMax ? o.price[0] : type(uint256).max,
            maxPriceB: exactMax ? o.price[1] : type(uint256).max,
            maxPriceTrusted: exactMax ? o.price[2] : type(uint256).max,
            commitDeadline: o.commitDeadline,
            revealDeadline: o.revealDeadline
        });
    }

    function _create(OpenPlan memory o) internal returns (uint256 id) {
        hevm.prank(o.client);
        id = escrow.createJob(seat, address(ae), o.expiredAt, "verified-work", address(ae), 0);
    }

    /// @notice Opens a well-formed job (createJob + openJob) and funds it straight away most of the time.
    function openJob(uint256 seed, uint256 timeSeed, uint256 slackSeed) public {
        if (_liveCount() >= MAX_LIVE) {
            advance(seed, timeSeed);
            return;
        }
        OpenPlan memory o = _plan(seed, timeSeed);
        uint256 slack = slackSeed % 4 == 0 ? 0 : (slackSeed % 4 == 1 ? 1 : (slackSeed / 4) % 10_000_000);
        uint256 budget = o.required + slack;
        uint256 id = _create(o);
        _attempt(Op.OpenJob);
        hevm.prank(o.client);
        try ae.openJob(id, _params(o, budget, slackSeed % 2 == 0)) {
            _success(Op.OpenJob);
        } catch {
            _fail("well-formed openJob reverted");
            return;
        }
        G storage g = jobs.push();
        g.id = id;
        g.client = o.client;
        g.prov = o.prov;
        g.price = o.price;
        g.fee = gFee;
        g.budget = budget;
        g.task = o.task;
        g.commitDeadline = o.commitDeadline;
        g.revealDeadline = o.revealDeadline;
        g.expiredAt = o.expiredAt;
        g.state = uint8(AgreementEvaluator.State.Registered);
        g.lastSeen = uint8(AgreementEvaluator.State.Registered);
        if (slackSeed % 5 != 0) _fund(jobs.length - 1);
        _observe(jobs.length - 1);
    }

    /// @notice Malformed opens. Every one of them must revert and leave no job behind.
    function openJobBad(uint256 seed, uint256 timeSeed, uint256 kind) public {
        OpenPlan memory o = _plan(seed, timeSeed);
        kind = kind % 8;
        uint256 budget = o.required;
        address sender = o.client;
        AgreementEvaluator.OpenParams memory p = _params(o, budget, false);
        if (kind == 0) {
            p.budget = budget - 1; // one unit short
        } else if (kind == 1) {
            p.maxPriceA = o.price[0] - 1;
        } else if (kind == 2) {
            p.maxPriceTrusted = o.price[2] - 1;
        } else if (kind == 3) {
            p.providerB = p.providerA;
        } else if (kind == 4) {
            p.trustedProvider = o.client;
        } else if (kind == 5) {
            p.commitDeadline = uint48(block.timestamp); // not strictly in the future
        } else if (kind == 6) {
            p.revealDeadline = o.expiredAt - uint48(TRUSTED_WINDOW + SETTLE_WINDOW) + 1; // expiry one second early
        } else {
            sender = strangers[seed % 2]; // not the escrow client
        }
        uint256 id = _create(o);
        _attempt(Op.OpenJobBad);
        hevm.prank(sender);
        try ae.openJob(id, p) {
            _success(Op.OpenJobBad);
            _fail("malformed openJob accepted");
        } catch {}
        _expect(uint256(ae.getJob(id).state) == 0, "failed openJob left state behind");
    }

    function fund(uint256 jobSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        _fund(k);
        _observe(k);
    }

    function _fund(uint256 k) internal {
        G storage g = jobs[k];
        bool expectOk = g.escrowStatus == 0 && block.timestamp < g.commitDeadline;
        usdc.mint(g.client, g.budget);
        totalMinted += g.budget;
        hevm.prank(g.client);
        usdc.approve(address(escrow), g.budget);
        _attempt(Op.Fund);
        hevm.prank(g.client);
        bool ok;
        try escrow.fund(g.id, address(usdc), g.budget, "") {
            ok = true;
            _success(Op.Fund);
        } catch {}
        if (ok != expectOk) _fail(ok ? "fund succeeded against the model" : "fund reverted against the model");
        if (ok) {
            g.escrowStatus = 1;
            g.wasFunded = true;
            g.state = uint8(AgreementEvaluator.State.Open);
        }
    }

    // ------------------------------------------------------------------ commit

    /// @notice Honest commit by provider A or B to one of three answers.
    function commit(uint256 jobSeed, uint256 who, uint256 hashSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        _commit(k, who % 2, hashSeed);
        _observe(k);
    }

    function _commit(uint256 k, uint256 i, uint256 hashSeed) internal {
        G storage g = jobs[k];
        // B agrees with A's planned answer half of the time, so that both outcomes are common.
        bytes32 h = hashes[hashSeed % 3];
        if (i == 1 && g.planHash[0] != bytes32(0) && (hashSeed / 3) % 2 == 0) h = g.planHash[0];
        bytes32 salt = keccak256(abi.encode("salt", hashSeed, k, i));
        bytes32 c = _commitment(g, i, h, salt);
        if (_doCommit(g, i, g.prov[i], c, Op.Commit)) {
            g.planHash[i] = h;
            g.planSalt[i] = salt;
        }
    }

    /// @dev Sends the commit and checks it against the model. Returns true when it was stored.
    function _doCommit(G storage g, uint256 i, address sender, bytes32 c, Op op) internal returns (bool ok) {
        bool expectOk = sender == g.prov[i] && g.wasFunded && !g.finalized && block.timestamp < g.commitDeadline
            && c != bytes32(0) && g.stored[i] == bytes32(0);
        _attempt(op);
        hevm.prank(sender);
        try ae.commit(g.id, c) {
            ok = true;
            _success(op);
        } catch {}
        if (ok != expectOk) _fail(ok ? "commit succeeded against the model" : "commit reverted against the model");
        if (ok) {
            g.stored[i] = c;
            if (g.stored[1 - i] != bytes32(0)) g.state = uint8(AgreementEvaluator.State.Committed);
        }
    }

    /// @notice Adversarial commits: replay of the other provider's commitment, zero commitment, wrong
    ///         sender, a commitment to the zero answer hash, and a second commit.
    function commitBad(uint256 jobSeed, uint256 who, uint256 kind) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        uint256 i = who % 2;
        kind = kind % 5;
        if (kind == 0) {
            // replay: copy the other provider's commitment and its opening
            bytes32 c = g.stored[1 - i];
            if (c == bytes32(0)) c = keccak256(abi.encode("junk", k, i));
            if (_doCommit(g, i, g.prov[i], c, Op.CommitBad)) {
                g.planHash[i] = g.planHash[1 - i];
                g.planSalt[i] = g.planSalt[1 - i];
            }
        } else if (kind == 1) {
            _doCommit(g, i, g.prov[i], bytes32(0), Op.CommitBad);
        } else if (kind == 2) {
            // a stranger, the client, the trusted provider or the other cheap provider: not provider i
            address sender = who % 3 == 0 ? strangers[who % 2] : (who % 3 == 1 ? g.client : g.prov[2]);
            bytes32 c = keccak256(abi.encode("intruder", k, who));
            _attempt(Op.CommitBad);
            hevm.prank(sender);
            try ae.commit(g.id, c) {
                _success(Op.CommitBad);
                _fail("commit by a non-provider accepted");
            } catch {}
        } else if (kind == 3) {
            // valid commitment to the zero answer hash: accepted as a commitment, can never be revealed
            bytes32 salt = keccak256(abi.encode("zsalt", k, i));
            if (_doCommit(g, i, g.prov[i], _commitment(g, i, bytes32(0), salt), Op.CommitBad)) {
                g.planHash[i] = bytes32(0);
                g.planSalt[i] = salt;
            }
        } else {
            // overwrite attempt: only succeeds if nothing was stored yet
            bytes32 salt = keccak256(abi.encode("again", k, i));
            bytes32 h = hashes[who % 3];
            if (_doCommit(g, i, g.prov[i], _commitment(g, i, h, salt), Op.CommitBad)) {
                g.planHash[i] = h;
                g.planSalt[i] = salt;
            }
        }
        _observe(k);
    }

    // ------------------------------------------------------------------ reveal

    function reveal(uint256 jobSeed, uint256 who) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        uint256 i = who % 2;
        _doReveal(g, i, g.prov[i], g.planHash[i], g.planSalt[i], Op.Reveal);
        _observe(k);
    }

    function _doReveal(G storage g, uint256 i, address sender, bytes32 h, bytes32 salt, Op op) internal {
        bool expectOk = sender == g.prov[i] && g.wasFunded && !g.finalized && block.timestamp < g.revealDeadline
            && ((g.stored[0] != bytes32(0) && g.stored[1] != bytes32(0)) || block.timestamp >= g.commitDeadline)
            && g.stored[i] != bytes32(0) && !g.revealed[i] && h != bytes32(0)
            && _commitment(g, i, h, salt) == g.stored[i];
        _attempt(op);
        hevm.prank(sender);
        bool ok;
        try ae.reveal(g.id, h, salt) {
            ok = true;
            _success(op);
        } catch {}
        if (ok != expectOk) _fail(ok ? "reveal succeeded against the model" : "reveal reverted against the model");
        if (ok) {
            g.revealed[i] = true;
            g.revealedHash[i] = h;
            if (g.revealed[1 - i]) {
                g.state = uint8(_agree(g) ? AgreementEvaluator.State.Revealed : AgreementEvaluator.State.Escalated);
            }
        }
    }

    /// @notice Adversarial reveals: wrong salt, the other provider's opening, the zero hash, a different
    ///         answer than committed, a wrong sender. The model decides which of them may succeed (none
    ///         should, except by construction when the "wrong" data happens to be the right data).
    function revealBad(uint256 jobSeed, uint256 who, uint256 kind) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        uint256 i = who % 2;
        kind = kind % 6;
        if (kind == 0) {
            _doReveal(g, i, g.prov[i], g.planHash[i], keccak256(abi.encode("wrong salt", k)), Op.RevealBad);
        } else if (kind == 1) {
            // free-riding attempt: open with the other provider's answer and salt
            bytes32 h = g.revealed[1 - i] ? g.revealedHash[1 - i] : g.planHash[1 - i];
            _doReveal(g, i, g.prov[i], h, g.planSalt[1 - i], Op.RevealBad);
        } else if (kind == 2) {
            _doReveal(g, i, g.prov[i], bytes32(0), g.planSalt[i], Op.RevealBad);
        } else if (kind == 3) {
            // switch to the other provider's revealed answer while keeping the own salt
            bytes32 h = g.revealed[1 - i] ? g.revealedHash[1 - i] : hashes[who % 3];
            if (h == g.planHash[i]) h = keccak256(abi.encode(h));
            _doReveal(g, i, g.prov[i], h, g.planSalt[i], Op.RevealBad);
        } else if (kind == 4) {
            // somebody who is not a cheap provider submits provider i's correct opening
            address sender = who % 3 == 0 ? strangers[0] : (who % 3 == 1 ? g.client : g.prov[2]);
            _attempt(Op.RevealBad);
            hevm.prank(sender);
            try ae.reveal(g.id, g.planHash[i], g.planSalt[i]) {
                _success(Op.RevealBad);
                _fail("reveal by a non-provider accepted");
            } catch {}
        } else {
            // second reveal
            _doReveal(g, i, g.prov[i], g.planHash[i], g.planSalt[i], Op.RevealBad);
        }
        _observe(k);
    }

    // ------------------------------------------------------------------ trusted

    function submitTrusted(uint256 jobSeed, uint256 hashSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        _submitTrusted(k, hashSeed);
        _observe(k);
    }

    function _submitTrusted(uint256 k, uint256 hashSeed) internal {
        G storage g = jobs[k];
        bytes32 h = hashes[hashSeed % 3];
        if (hashSeed % 4 == 0 && g.revealed[0]) h = g.revealedHash[0];
        if (hashSeed % 4 == 1 && g.revealed[1]) h = g.revealedHash[1];
        _doTrusted(g, g.prov[2], h, Op.SubmitTrusted);
    }

    function _doTrusted(G storage g, address sender, bytes32 h, Op op) internal {
        bool expectOk = sender == g.prov[2] && _escalated(g) && block.timestamp < _trustedDeadline(g) && !g.trustedDone
            && h != bytes32(0);
        _attempt(op);
        hevm.prank(sender);
        bool ok;
        try ae.submitTrusted(g.id, h) {
            ok = true;
            _success(op);
        } catch {}
        if (ok != expectOk) {
            _fail(ok ? "submitTrusted succeeded against the model" : "submitTrusted reverted against the model");
        }
        if (ok) {
            g.trustedDone = true;
            g.trustedHash = h;
            g.state = uint8(AgreementEvaluator.State.Escalated);
        }
    }

    function submitTrustedBad(uint256 jobSeed, uint256 who, uint256 kind) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        if (kind % 3 == 0) {
            _doTrusted(g, g.prov[2], bytes32(0), Op.SubmitTrustedBad);
        } else if (kind % 3 == 1) {
            address sender = who % 4 == 0 ? strangers[0] : (who % 4 == 1 ? g.client : g.prov[who % 2]);
            _doTrusted(g, sender, hashes[who % 3], Op.SubmitTrustedBad);
        } else {
            // second answer (or an early one); the model decides
            _doTrusted(g, g.prov[2], hashes[who % 3], Op.SubmitTrustedBad);
        }
        _observe(k);
    }

    // ------------------------------------------------------------------ finalize and expiry

    struct Snap {
        uint256 client;
        uint256[3] prov;
        uint256 treasury;
        uint256 escrow;
    }

    function _snap(G storage g, address treasury_) internal view returns (Snap memory s) {
        s.client = usdc.balanceOf(g.client);
        for (uint256 i = 0; i < 3; i++) {
            s.prov[i] = usdc.balanceOf(g.prov[i]);
        }
        s.treasury = usdc.balanceOf(treasury_);
        s.escrow = usdc.balanceOf(address(escrow));
    }

    /// @notice `finalize` from any account, at any state of the job.
    function finalize(uint256 jobSeed, uint256 senderSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        _finalize(k, senderSeed);
        _observe(k);
    }

    function _finalize(uint256 k, uint256 senderSeed) internal {
        G storage g = jobs[k];
        bool pass = _both(g) && _agree(g);
        bool esc = _escalated(g);
        bool expectOk =
            g.wasFunded && !g.finalized && (pass || (esc && (g.trustedDone || block.timestamp >= _trustedDeadline(g))));
        bool pay = g.escrowStatus == 1 && block.timestamp < g.expiredAt && (pass || g.trustedDone);
        address treasury_ = gTreasury;
        Snap memory b = _snap(g, treasury_);
        address sender = _anyone(senderSeed);
        _attempt(Op.Finalize);
        hevm.prank(sender);
        bool ok;
        try ae.finalize(g.id) {
            ok = true;
            _success(Op.Finalize);
        } catch {}
        if (ok != expectOk) _fail(ok ? "finalize succeeded against the model" : "finalize reverted against the model");
        if (!ok) return;
        if (g.finalized) _fail("job finalized twice");
        _settleChecks(g, _snap(g, treasury_), b, pass, pay);
    }

    /// @dev Compares every balance movement of a successful finalize with the SPEC and records it.
    function _settleChecks(G storage g, Snap memory a, Snap memory b, bool pass, bool pay) internal {
        bool funded = g.escrowStatus == 1;
        uint256 charges;
        uint256 fees;
        uint256 receipts;
        bool[3] memory matched;
        matched[0] = pass || (g.trustedDone && g.revealed[0] && g.revealedHash[0] == g.trustedHash);
        matched[1] = pass || (g.trustedDone && g.revealed[1] && g.revealedHash[1] == g.trustedHash);
        matched[2] = !pass && g.trustedDone;
        for (uint256 i = 0; i < 3; i++) {
            uint256 got = a.prov[i] - b.prov[i];
            uint256 half = _half(g.price[i], g.fee);
            uint256 want = pay && matched[i] ? g.price[i] - half : 0;
            if (got != want) _fail("provider receipt != SPEC amount");
            if (got != 0) {
                // direct statements of the safety properties, independent of `want`
                if (i < 2) {
                    bytes32 finalHash = pass ? g.revealedHash[0] : g.trustedHash;
                    if (!g.revealed[i]) _fail("cheap provider paid without a reveal");
                    if (g.revealedHash[i] != finalHash) _fail("cheap provider paid with a hash != final hash");
                    if (g.revealedHash[i] == bytes32(0)) _fail("paid on a zero answer hash");
                } else if (!g.trustedDone) {
                    _fail("trusted provider paid without an answer");
                }
                if (g.receipt[i] != 0) _fail("provider paid twice for one job");
                charges += g.price[i] + half;
                fees += 2 * half;
                receipts += got;
                paidPayments += 1;
            }
            g.receipt[i] += got;
        }
        uint256 refund = a.client - b.client;
        uint256 fee = a.treasury - b.treasury;
        if (fee != fees) _fail("treasury fee != 2 * half of the paid providers");
        if (receipts + fee != charges) _fail("provider receipts + treasury fee != caller charges");
        if (funded) {
            if (refund + charges != g.budget) _fail("caller charges + refund != budget");
            if (b.escrow - a.escrow != g.budget) _fail("escrow did not release exactly the budget");
            g.closeCount += 1;
        } else {
            if (refund != 0 || charges != 0 || a.escrow != b.escrow) _fail("tokens moved for a job already closed");
        }
        g.refund += refund;
        g.fees += fee;
        g.finalized = true;
        g.escrowStatus = 2;
        if (pay) {
            g.state = uint8(pass ? AgreementEvaluator.State.Passed : AgreementEvaluator.State.Resolved);
            if (pass) reachedPassed += 1;
            else reachedResolved += 1;
        } else {
            g.state = uint8(AgreementEvaluator.State.Refunded);
            reachedRefunded += 1;
        }
        _sinkChecks(g, matched, pass, pay);
    }

    /// @dev Outcome records: at most one per provider per job, with the SPEC values; none for a cheap
    ///      provider that revealed on a job whose trusted provider timed out; none for the trusted
    ///      provider on a job that never escalated.
    function _sinkChecks(G storage g, bool[3] memory matched, bool pass, bool pay) internal {
        bool unjudged = !pass && !g.trustedDone;
        for (uint256 i = 0; i < 3; i++) {
            (uint8 count, bool paid, bool m) = sink.recs(g.id, g.prov[i]);
            bool expectRecord = i == 2 ? !pass : !(unjudged && g.revealed[i]);
            if (count != (expectRecord ? 1 : 0)) _fail("wrong number of outcome records");
            if (expectRecord && (paid != (pay && matched[i]) || m != matched[i])) _fail("outcome record != SPEC");
            if (paid != (g.receipt[i] != 0)) _fail("outcome.paid disagrees with the token transfer");
        }
    }

    /// @notice The permissionless ERC-8183 expiry refund, from any account.
    function claimRefund(uint256 jobSeed, uint256 senderSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        _claimRefund(k, senderSeed);
        _observe(k);
    }

    function _claimRefund(uint256 k, uint256 senderSeed) internal {
        G storage g = jobs[k];
        bool expectOk = g.escrowStatus != 2 && block.timestamp >= g.expiredAt;
        Snap memory b = _snap(g, gTreasury);
        address sender = _anyone(senderSeed);
        _attempt(Op.ClaimRefund);
        hevm.prank(sender);
        bool ok;
        try escrow.claimRefund(g.id) {
            ok = true;
            _success(Op.ClaimRefund);
        } catch {}
        if (ok != expectOk) {
            _fail(ok ? "claimRefund succeeded against the model" : "claimRefund reverted against the model");
        }
        if (!ok) return;
        Snap memory a = _snap(g, gTreasury);
        uint256 refund = a.client - b.client;
        if (g.escrowStatus == 1) {
            if (refund != g.budget) _fail("expiry refund != budget");
            if (b.escrow - a.escrow != g.budget) _fail("escrow did not release the budget on expiry");
            g.closeCount += 1;
            reachedRefundedByExpiry += 1;
        } else if (refund != 0) {
            _fail("refund for an unfunded job");
        }
        for (uint256 i = 0; i < 3; i++) {
            if (a.prov[i] != b.prov[i]) _fail("provider balance moved on claimRefund");
        }
        if (a.treasury != b.treasury) _fail("treasury balance moved on claimRefund");
        g.refund += refund;
        g.escrowStatus = 2;
    }

    /// @notice The client may reject its own job on the escrow while it is still unfunded; never after.
    function clientRejectOpen(uint256 jobSeed) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        bool expectOk = g.escrowStatus == 0;
        uint256 before = usdc.balanceOf(address(escrow));
        _attempt(Op.ClientRejectOpen);
        hevm.prank(g.client);
        bool ok;
        try escrow.reject(g.id, bytes32("client"), "") {
            ok = true;
            _success(Op.ClientRejectOpen);
        } catch {}
        if (ok != expectOk) _fail(ok ? "client rejected a funded job" : "client could not reject an unfunded job");
        if (ok) g.escrowStatus = 2;
        _expect(usdc.balanceOf(address(escrow)) == before, "client reject moved tokens");
        _observe(k);
    }

    // ------------------------------------------------------------------ time

    /// @notice Moves time forward: by a small step, or onto / one second around a deadline of a job.
    function warp(uint256 jobSeed, uint256 seed) public {
        uint256 target = block.timestamp + 1 + (seed % 120);
        (bool has, uint256 k) = _pick(jobSeed);
        if (has && seed % 3 == 0) {
            G storage g = jobs[k];
            uint256 which = (seed / 3) % 4;
            uint256 t = which == 0
                ? g.commitDeadline
                : (which == 1 ? g.revealDeadline : (which == 2 ? _trustedDeadline(g) : g.expiredAt));
            t = t + ((seed / 12) % 3) - 1; // deadline - 1, deadline, deadline + 1
            if (t > block.timestamp) target = t;
        }
        _attempt(Op.Warp);
        _success(Op.Warp);
        hevm.warp(target);
    }

    // ------------------------------------------------------------------ adversary on the escrow and wiring

    /// @notice Calls that must never succeed: the client or a stranger trying to move escrowed funds around
    ///         the evaluator, strangers driving the seat or the hook, non-owners changing settings.
    function adversary(uint256 jobSeed, uint256 kind, uint256 amount) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        kind = kind % 14;
        amount = 1 + (amount % (g.budget == 0 ? 1 : g.budget));
        uint256 escrowBefore = usdc.balanceOf(address(escrow));
        uint8 stateBefore = uint8(ae.getJob(g.id).state);
        address stranger = strangers[amount % 2];
        bytes32 tag = bytes32(uint256(uint160(g.client)));
        bool ok;
        if (kind == 3 && g.escrowStatus == 0) return; // a client may reject its own unfunded job
        _attempt(Op.Adversary);
        if (kind == 0) {
            hevm.prank(g.client);
            try escrow.settleClaim(g.id, amount, tag, "") {
                ok = true;
            } catch {}
        } else if (kind == 1) {
            hevm.prank(g.client);
            try escrow.approveClaim(g.id, amount, tag, "") {
                ok = true;
            } catch {}
        } else if (kind == 2) {
            hevm.prank(g.client);
            try escrow.rejectClaim(g.id, amount, tag, bytes32("x"), "") {
                ok = true;
            } catch {}
        } else if (kind == 3) {
            hevm.prank(g.client);
            try escrow.reject(g.id, bytes32("x"), "") {
                ok = true;
            } catch {}
        } else if (kind == 4) {
            hevm.prank(stranger);
            try escrow.submitClaim(g.id, amount, tag, "") {
                ok = true;
            } catch {}
        } else if (kind == 5) {
            hevm.prank(g.client);
            try escrow.setBudget(g.id, address(usdc), amount, "") {
                ok = true;
            } catch {}
        } else if (kind == 6) {
            hevm.prank(g.client);
            try escrow.setPayoutReceiver(g.id, g.client) {
                ok = true;
            } catch {}
        } else if (kind == 7) {
            hevm.prank(g.client);
            try escrow.submit(g.id, tag, "") {
                ok = true;
            } catch {}
        } else if (kind == 8) {
            hevm.prank(g.client);
            try escrow.complete(g.id, tag, "") {
                ok = true;
            } catch {}
        } else if (kind == 9) {
            hevm.prank(amount % 3 == 0 ? g.client : stranger);
            try ae.seat().claim(g.id, amount, tag) {
                ok = true;
            } catch {}
        } else if (kind == 10) {
            hevm.prank(g.client);
            try ae.seat().open(g.id, address(usdc), amount) {
                ok = true;
            } catch {}
        } else if (kind == 11) {
            // forge the escrow's "funded" callback
            hevm.prank(g.client);
            try ae.afterAction(g.id, ERC8183.fund.selector, abi.encode(g.client, bytes(""))) {
                ok = true;
            } catch {}
        } else if (kind == 12) {
            hevm.prank(g.prov[amount % 3]);
            try ae.setFeeBps(uint16(amount % 2001)) {
                ok = true;
            } catch {}
        } else {
            hevm.prank(g.client);
            try ae.setTreasury(g.client) {
                ok = true;
            } catch {}
        }
        if (ok) {
            _success(Op.Adversary);
            _fail("an unauthorised call succeeded");
        }
        _expect(usdc.balanceOf(address(escrow)) == escrowBefore, "adversary moved escrowed tokens");
        _expect(uint8(ae.getJob(g.id).state) == stateBefore, "adversary changed job state");
        _expect(ae.feeBps() == gFee && ae.treasury() == gTreasury, "adversary changed settings");
        _observe(k);
    }

    /// @notice Unsolicited token transfers to the evaluator or the seat. They must not disturb settlement.
    function donate(uint256 amount, bool toSeat) public {
        amount = 1 + (amount % 1_000_000);
        address to = toSeat ? seat : address(ae);
        usdc.mint(to, amount);
        totalMinted += amount;
        if (toSeat) donatedSeat += amount;
        else donatedAe += amount;
        _attempt(Op.Donate);
        _success(Op.Donate);
    }

    // ------------------------------------------------------------------ guided progress

    /// @notice Performs the next sensible lifecycle step of one job, so that deep states are reached often
    ///         even when the purely random handlers would mostly miss the deadlines.
    function advance(uint256 jobSeed, uint256 r) public {
        (bool has, uint256 k) = _pick(jobSeed);
        if (!has) return;
        G storage g = jobs[k];
        if (g.finalized || g.escrowStatus == 2) {
            return;
        } else if (!g.wasFunded) {
            if (block.timestamp < g.commitDeadline) _fund(k);
            else if (block.timestamp >= g.expiredAt) _claimRefund(k, r);
            else _warpTo(g.expiredAt);
        } else if (block.timestamp < g.commitDeadline && (g.stored[0] == bytes32(0) || g.stored[1] == bytes32(0))) {
            if (r % 8 == 0) _warpTo(g.commitDeadline); // somebody misses the commit
            else _commit(k, g.stored[0] == bytes32(0) ? 0 : 1, r / 8);
        } else if (block.timestamp < g.revealDeadline && _canReveal(g, 0) && r % 8 != 1) {
            _doReveal(g, 0, g.prov[0], g.planHash[0], g.planSalt[0], Op.Reveal);
        } else if (block.timestamp < g.revealDeadline && _canReveal(g, 1) && r % 8 != 2) {
            _doReveal(g, 1, g.prov[1], g.planHash[1], g.planSalt[1], Op.Reveal);
        } else if (_both(g) && _agree(g)) {
            if (r % 16 == 3) _warpTo(g.expiredAt);
            else _finalize(k, r);
        } else if (_escalated(g)) {
            if (!g.trustedDone && block.timestamp < _trustedDeadline(g)) {
                if (r % 4 == 0) _warpTo(_trustedDeadline(g));
                else _submitTrusted(k, r / 4);
            } else if (r % 16 == 5) {
                _warpTo(g.expiredAt);
            } else {
                _finalize(k, r);
            }
        } else {
            _warpTo(block.timestamp < g.commitDeadline ? g.commitDeadline : g.revealDeadline);
        }
        _observe(k);
    }

    function _canReveal(G storage g, uint256 i) internal view returns (bool) {
        return g.stored[i] != bytes32(0) && !g.revealed[i]
            && ((g.stored[0] != bytes32(0) && g.stored[1] != bytes32(0)) || block.timestamp >= g.commitDeadline);
    }

    function _warpTo(uint256 t) internal {
        if (t > block.timestamp) {
            _attempt(Op.Warp);
            _success(Op.Warp);
            hevm.warp(t);
        }
    }

    // ------------------------------------------------------------------ per-job consistency

    /// @dev Forward reachability of the stored state machine. Terminal states reach nothing.
    function _reachable(uint8 from, uint8 to) internal pure returns (bool) {
        if (from == to) return true;
        // None=0 Registered=1 Open=2 Committed=3 Revealed=4 Passed=5 Escalated=6 Resolved=7 Refunded=8
        if (from == 1) return to >= 2;
        if (from == 2) return to >= 3;
        if (from == 3) return to >= 4;
        if (from == 4) return to == 5 || to == 8;
        if (from == 6) return to == 7 || to == 8;
        return false;
    }

    /// @dev Runs after every handler call on the touched job; `checkAllJobs` runs it on every job.
    function _observe(uint256 k) internal {
        string memory err = _jobError(k);
        if (bytes(err).length != 0) _fail(err);
        jobs[k].lastSeen = uint8(ae.getJob(jobs[k].id).state);
    }

    function _jobError(uint256 k) internal view returns (string memory) {
        G storage g = jobs[k];
        AgreementEvaluator.JobData memory j = ae.getJob(g.id);
        uint8 s = uint8(j.state);
        if (!_reachable(g.lastSeen, s)) return "state machine moved backwards or left a terminal state";
        if (s != g.state) return "stored state != model state";
        if (j.feeBps != g.fee) return "fee snapshot changed after open";
        if (j.price[0] != g.price[0] || j.price[1] != g.price[1] || j.trustedPrice != g.price[2]) {
            return "price snapshot changed after open";
        }
        if (j.budget != g.budget || j.client != g.client) return "budget or client changed after open";
        if (j.cheap[0] != g.prov[0] || j.cheap[1] != g.prov[1] || j.trustedProvider != g.prov[2]) {
            return "providers changed after open";
        }
        if (j.commitDeadline != g.commitDeadline || j.revealDeadline != g.revealDeadline || j.taskClass != g.task) {
            return "deadlines or task class changed after open";
        }
        if (j.commitment[0] != g.stored[0] || j.commitment[1] != g.stored[1]) return "commitment != model";
        if (j.revealed[0] != g.revealed[0] || j.revealed[1] != g.revealed[1]) return "revealed flag != model";
        if (j.answerHash[0] != g.revealedHash[0] || j.answerHash[1] != g.revealedHash[1]) {
            return "answer hash != model";
        }
        if (j.trustedAnswered != g.trustedDone || j.trustedHash != g.trustedHash) return "trusted answer != model";
        if ((s == 5 || s == 7 || s == 8) != g.finalized) return "terminal state != model";
        if (g.closeCount > 1) return "job budget released more than once";
        if (g.closeCount == 1 && g.refund + g.receipt[0] + g.receipt[1] + g.receipt[2] + g.fees != g.budget) {
            return "refund + receipts + fees != budget";
        }
        if (g.closeCount == 0 && g.refund + g.receipt[0] + g.receipt[1] + g.receipt[2] + g.fees != 0) {
            return "tokens paid for a job whose budget was never released";
        }
        // the time-adjusted view
        uint8 view_ = uint8(ae.stateOf(g.id));
        uint8 want = (s == 2 || s == 3) && block.timestamp >= g.revealDeadline ? 6 : s;
        if (view_ != want) return "stateOf != model";
        // the escrow's own record of the job
        ERC8183.Job memory ej = escrow.getJob(g.id);
        if (ej.budget != g.budget || ej.client != g.client || ej.expiredAt != g.expiredAt) {
            return "escrow job changed after open";
        }
        if (ej.payoutReceiver != address(ae) || ej.provider != seat || ej.hook != address(ae)) {
            return "escrow wiring changed";
        }
        if ((ej.status == ERC8183.JobStatus.Funded) != (g.escrowStatus == 1)) return "escrow status != model";
        uint256 charged = g.receipt[0] + g.receipt[1] + g.receipt[2] + g.fees;
        if (ej.settledAmount != charged) return "escrow settledAmount != receipts + fees";
        if (escrow.pendingClaimHash(g.id) != bytes32(0)) return "a claim is left pending outside finalize";
        return "";
    }

    // ------------------------------------------------------------------ global checks (the invariants)

    /// @notice Every job agrees with its model, moved only forward and kept its snapshots.
    function checkAllJobs() public view returns (string memory) {
        for (uint256 k = 0; k < jobs.length; k++) {
            string memory err = _jobError(k);
            if (bytes(err).length != 0) return err;
        }
        return "";
    }

    /// @notice The evaluator and the seat hold nothing but what was donated to them.
    function checkZeroBalances() public view returns (bool) {
        return usdc.balanceOf(address(ae)) == donatedAe && usdc.balanceOf(seat) == donatedSeat;
    }

    /// @notice Total supply only grows by what the harness minted, and every token is accounted for.
    function checkSupply() public view returns (bool) {
        uint256 sum = usdc.balanceOf(address(escrow)) + usdc.balanceOf(address(ae)) + usdc.balanceOf(seat);
        for (uint256 i = 0; i < POOL; i++) {
            sum += usdc.balanceOf(pool[i]);
        }
        for (uint256 i = 0; i < 3; i++) {
            sum += usdc.balanceOf(treasuries[i]);
        }
        return usdc.totalSupply() == totalMinted && sum == totalMinted && usdc.balanceOf(strangers[0]) == 0
            && usdc.balanceOf(strangers[1]) == 0 && usdc.balanceOf(ESCROW_TREASURY) == 0;
    }

    /// @notice The escrow holds exactly the budgets of the jobs that are funded and not yet closed.
    function checkEscrowSolvent() public view returns (bool) {
        uint256 locked;
        for (uint256 k = 0; k < jobs.length; k++) {
            if (jobs[k].escrowStatus == 1) locked += jobs[k].budget;
        }
        return usdc.balanceOf(address(escrow)) == locked;
    }

    /// @notice Treasuries only ever hold fees, and exactly the fees of the settled jobs.
    function checkTreasuryTotal() public view returns (bool) {
        uint256 fees;
        for (uint256 k = 0; k < jobs.length; k++) {
            fees += jobs[k].fees;
        }
        return usdc.balanceOf(treasuries[0]) + usdc.balanceOf(treasuries[1]) + usdc.balanceOf(treasuries[2]) == fees;
    }

    /// @notice No funds are locked forever: from the current state, warping past every deadline and expiry
    ///         and then calling only permissionless functions (finalize, then claimRefund) from a stranger
    ///         empties the escrow. Runs in a call frame that always reverts, so it leaves no trace.
    function checkLiveness() public returns (bool ok) {
        uint256 t0 = block.timestamp;
        try this.probeDrain() {
            ok = false;
        } catch (bytes memory reason) {
            ok = reason.length == 36 && bytes4(reason) == Probe.selector && reason[35] == 0x01;
        }
        hevm.warp(t0);
    }

    function probeDrain() external {
        require(msg.sender == address(this), "probe");
        uint256 t = block.timestamp;
        for (uint256 k = 0; k < jobs.length; k++) {
            if (jobs[k].escrowStatus == 1 && jobs[k].expiredAt > t) t = jobs[k].expiredAt;
        }
        hevm.warp(t + 1);
        uint256 owed;
        for (uint256 k = 0; k < jobs.length; k++) {
            G storage g = jobs[k];
            if (g.escrowStatus != 1) continue;
            uint256 before = usdc.balanceOf(g.client);
            hevm.prank(strangers[0]);
            try ae.finalize(g.id) {} catch {}
            if (escrow.getJob(g.id).status == ERC8183.JobStatus.Funded) {
                hevm.prank(strangers[1]);
                try escrow.claimRefund(g.id) {} catch {}
            }
            // after expiry nobody can be paid any more: the whole budget goes back to the client
            if (usdc.balanceOf(g.client) - before != g.budget) owed += 1;
        }
        revert Probe(owed == 0 && usdc.balanceOf(address(escrow)) == 0 && usdc.balanceOf(address(ae)) == donatedAe
                && usdc.balanceOf(seat) == donatedSeat);
    }
}
