> **Superseded.** This escrow-based design is replaced by `../settlement` (`WorkSettlement`). It is kept for its testnet deployments and verification record and is not being developed.

# Verified work market: contracts

On-chain part of the prototype: the direct-lane job lifecycle of `../SPEC.md` v0.1 sections 1 and 2, built on
the official ERC-8183 reference escrow. Unaudited prototype. Nothing here is deployed anywhere.

`AgreementEvaluator` is a UUPS implementation that runs behind an `ERC1967Proxy`, the same pattern as the
vendored escrow. What was verified, how, and what was not is in [VERIFICATION.md](VERIFICATION.md).

## Layout

| Path | What |
|---|---|
| `src/AgreementEvaluator.sol` | All custom logic: `AgreementEvaluator` (UUPS implementation, ERC-7201 storage) plus the 35-line `ProviderSeat` forwarder its proxy deploys in `initialize` |
| `src/IReputationSink.sol` | Minimal reputation adapter interface (not the ERC-8004 ABI) |
| `test/AgreementEvaluator.t.sol` | Forge unit tests, 65 cases including one fuzz test |
| `test/Regression.t.sol` | Regression tests for the two defects fixed during verification |
| `test/Upgrade.t.sol` | Proxy, initializer, ownership, upgrade and storage-layout tests |
| `test/Adversarial.t.sol` | Malicious token / sink mocks, front-running, collusion, escrow admin powers, rounding, boundaries, gas |
| `test/DeployScript.t.sol`, `test/UpgradeScript.t.sol` | Deployment and upgrade script logic end to end, in the test EVM |
| `test/Gas.t.sol`, `test/FeeFuzz.t.sol` | Gas and storage writes of the lifecycle calls; fuzz tests of the fee formula |
| `test/harness/MarketHarness.sol` | Differential stateful handler shared by the Foundry invariant suite and Echidna |
| `test/invariant/`, `test/echidna/`, `test/symbolic/` | Foundry invariants, Echidna properties, Halmos proofs |
| `script/Deploy.s.sol` | Local / testnet deployment script (mock token, escrow, evaluator, configuration); refuses chains outside its allowlist |
| `script/Upgrade.s.sol` | Deploys a new implementation and upgrades the evaluator proxy named in `deployments/<chainId>.json`; same allowlist; run `make storage-check` first |
| `tools/` | Storage-layout check, invariant statistics, anvil dry runs, mutation test (works on a temporary copy, never on this tree) |
| `storage-layout.snapshot.json` | Pinned ERC-7201 storage layout, checked by `make storage-check` |
| `VERIFICATION.md` | Verification report: methods, campaigns, findings, limits |
| `test/fixtures/commitment-vectors.json` | Two v0.1 commitment vectors computed with `cast`, outside Solidity |
| `vendor/erc8183/` | ERC-8183 reference escrow, unmodified, see `vendor/erc8183/UPSTREAM.md` |
| `../settlement/lib/` | OpenZeppelin v5.6.1 (contracts and contracts-upgradeable) and forge-std, copied in, no submodules; shared with the settlement project |

## What is vendored

`vendor/erc8183/` holds `ERC8183.sol`, `IERC8183Hook.sol`, `IDisburser.sol` and `mocks/MockUSDC.sol` from
https://github.com/erc-8183/base-contracts at commit `142e669c1fd318486a4628395b629f033654dd06`, byte for
byte, with the upstream MIT `LICENSE`. OpenZeppelin is the version upstream pins (v5.6.1). `forge fmt`
is configured to skip `vendor/` and `lib/`.

## Mapping decision

ERC-8183 has one client, one provider and one evaluator per job. The SPEC job has one caller, three
providers and a rule that decides which of them get paid. The reference also imposes these constraints,
which drive the design:

1. Only the job's provider may call `setBudget`, `submit` and `submitClaim`.
2. The provider may not be the client and may not be the evaluator.
3. `createJob` and `fund` must be called by the client, and `fund` pulls tokens from the client.
4. An evaluator can only release money against something the provider filed (`submit` or `submitClaim`).
5. The escrow's own platform fee is a single deduction from the released amount. It cannot express the
   SPEC v0.1 fee, which is split between caller and provider, so the escrow fees must be zero and
   `AgreementEvaluator` applies the fee itself.

Chosen mapping: one SPEC job is one ERC-8183 job, and the SPEC `jobId` is the ERC-8183 job id.

| ERC-8183 role | Who |
|---|---|
| client | the caller; creates and funds the job on the escrow directly |
| provider | `ProviderSeat`, a stateless forwarder owned by `AgreementEvaluator` |
| evaluator | `AgreementEvaluator` |
| hook | `AgreementEvaluator` |
| payoutReceiver | `AgreementEvaluator`, which forwards each payout to the provider and the treasury in the same call |
| fee and treasury | `AgreementEvaluator` settings; the escrow's `platformFeeBP` and `evaluatorFeeBP` must be 0 |

Settlement (`finalize`) uses the escrow's claim path. For each provider that earned its price `p`, with
`half = floor(p * feeBps / 20000)`, the seat files a claim for `p + half`, `AgreementEvaluator` approves it
as evaluator, the escrow sends `p + half` to `AgreementEvaluator`, and in the same call it forwards
`p - half` to the provider and `2 * half` to the treasury. If anything other than exactly `p + half`
arrives, the call reverts. Then `AgreementEvaluator` calls `reject` as evaluator, which in ERC-8183 refunds
`budget - settledAmount` to the client and closes the job.

Why this mapping:

- The vendored escrow is untouched and is the only contract that custodies funds at rest. The budget goes
  caller to escrow and refunds go escrow to caller. `AgreementEvaluator` holds one provider's `p + half`
  only inside `finalize`, between the escrow's transfer and its own two forwards. Tests assert a zero
  balance on it and on the seat after every scenario.
- One claim per provider makes the fee exact per payment, with no pro-rata split or dust handling.

What the reference could not express, stated plainly:

- A single contract cannot be both the party that files the claim and the party that approves it
  (constraint 2). That is why there is a second contract, `ProviderSeat`. It has no state, no token
  handling and only obeys `AgreementEvaluator`, but it is a second contract, not one.
- ERC-8183 cannot pay three recipients from one job (the payout receiver is fixed once funded), and its
  fee is a one-sided deduction. So each payout passes through `AgreementEvaluator` for the duration of one
  call, and the SPEC fee split is implemented there, not in the escrow.
- ERC-8183 has no "close and refund the remainder" transition other than `reject`. Every settled job,
  including a passed one, therefore ends in ERC-8183 status `Rejected`. The SPEC state lives in
  `AgreementEvaluator`; the reject reason is the numeric SPEC end state.
- Opening is three caller transactions (plus the ERC-20 approval), not one, because of constraint 3.
  This is accepted for the prototype.

Alternative considered and rejected: one ERC-8183 job per provider with `AgreementEvaluator` as evaluator.
Constraint 1 means each real provider would have to call `setBudget` on the escrow for every job before the
caller can fund, which breaks standing prices and "caller escrows at open"; it also needs three create and
three fund transactions and has nowhere to hold the budget slack. Making `AgreementEvaluator` the ERC-8183
client would give a one-transaction open, but refunds would then land in our contract, including through
the permissionless `claimRefund`, which means custody at rest.

## Lifecycle

```
caller    escrow.createJob(seat, evaluator, expiredAt, description, evaluator, 0)   -> jobId
caller    evaluator.openJob(jobId, params)        state Registered, budget set on escrow
caller    token.approve(escrow, budget); escrow.fund(jobId, token, budget, "")      state Open (via hook)
A, B      evaluator.commit(jobId, commitment)     before commitDeadline; both in -> Committed
A, B      evaluator.reveal(jobId, answerHash, salt)  before revealDeadline
            equal hashes -> Revealed; different -> Escalated; reveal missing at revealDeadline -> Escalated
trusted   evaluator.submitTrusted(jobId, answerHash) before revealDeadline + trustedWindow
anyone    evaluator.finalize(jobId)               -> Passed | Resolved | Refunded, pays and refunds
```

`expiredAt` must be at least `revealDeadline + trustedWindow + settleWindow`. `finalize` must run before
`expiredAt`.

Fee rule (SPEC v0.1). For a paid provider with snapshotted price `p`:

```
half     = floor(p * feeBps / 20000)
caller   is charged   p + half
provider receives     p - half
treasury receives     2 * half
```

`feeBps` is the total fee, 0..2000, snapshotted per job at `openJob`. The fee is computed per payment and
kept by the treasury. `openJob` requires `(pA + halfA) + (pB + halfB) + (pT + halfT) <= budget`.

Zero escrow fee requirement: the escrow's `platformFeeBP` and `evaluatorFeeBP` must both be 0. `openJob`
reverts with `EscrowFeeNotZero` otherwise. If the escrow admin enables a fee while a job is in flight,
`finalize` reverts with the same error instead of paying inexact amounts, and the job falls back to the
ERC-8183 expiry refund (tested).

Payment rules, as implemented (charge = `p + half` of each paid provider):

| Situation | Paid | Refund to caller |
|---|---|---|
| Both revealed, equal | A and B | budget - chargeA - chargeB |
| Escalated, trusted answered | trusted, plus each cheap provider whose revealed hash equals the trusted hash | budget minus the charges of the paid providers |
| Escalated, trusted silent until its deadline | nobody | full budget |
| Committed but not revealed | that provider is never paid | |
| `finalize` not called before the ERC-8183 expiry | nobody | full budget |

All deadlines are strict: an action is allowed only while `now < deadline`. The trusted deadline is
`revealDeadline + trustedWindow`.

## Public interface of AgreementEvaluator

Deployment: deploy the implementation (its constructor only calls `_disableInitializers()`), then an
`ERC1967Proxy(implementation, abi.encodeCall(initialize, (...)))`. Everything else talks to the proxy address.

`initialize(ERC8183 escrow, IERC20 token, IReputationSink reputationSink, address owner, address treasury, uint16 feeBps, uint256 trustedWindow, uint256 settleWindow)`,
callable once. `escrow`, `token`, `reputationSink`, `seat`, `trustedWindow` and `settleWindow` are set there
and have no setter (they are storage now, not immutables, so only an upgrade can change them).
`reputationSink` may be `address(0)`. `initialize` deploys the `ProviderSeat`; because it runs as a
delegatecall of the proxy, the seat's controller is the proxy. SPEC default for `trustedWindow` is 3600.

Upgrades and ownership: UUPS (`upgradeToAndCall`, owner only) and `Ownable2StepUpgradeable`
(`transferOwnership` then `acceptOwnership` by the new owner). All state is in one ERC-7201 namespace,
`verifiedwork.storage.AgreementEvaluator`; the layout rules are in the contract documentation and the layout
is pinned by `storage-layout.snapshot.json` (`make storage-check`) and `test_Upgrade_StorageLayoutIsPinned`.
`setTreasury` and `setFeeBps` revert with `Unauthorized()` for a non-owner; the inherited ownership and
upgrade functions revert with OpenZeppelin's `OwnableUnauthorizedAccount(address)`.

```solidity
struct OpenParams {
    address providerA;
    address providerB;
    address trustedProvider;
    bytes32 taskClass;
    bytes32 specHash;
    uint256 budget;
    uint256 maxPriceA;        // openJob reverts with PriceAboveMax if the standing price is higher
    uint256 maxPriceB;
    uint256 maxPriceTrusted;
    uint48 commitDeadline;
    uint48 revealDeadline;
}

function initialize(...) external;                                        // once, through the proxy constructor
function upgradeToAndCall(address newImplementation, bytes data) external payable; // owner only (UUPS)
function transferOwnership(address newOwner) external;                    // owner only; pending until accepted
function acceptOwnership() external;                                      // pending owner only
function setTreasury(address treasury) external;                          // owner only
function setFeeBps(uint16 feeBps) external;                               // owner only, <= 2000, later jobs only
function setPrice(bytes32 taskClass, uint256 price) external;             // provider's standing price
function openJob(uint256 jobId, OpenParams calldata p) external;          // escrow client only
function commit(uint256 jobId, bytes32 commitment) external;              // provider A or B
function reveal(uint256 jobId, bytes32 answerHash, bytes32 salt) external; // provider A or B
function submitTrusted(uint256 jobId, bytes32 answerHash) external;       // trusted provider
function finalize(uint256 jobId) external;                                // anyone

function computeCommitment(uint256 chainId, address evaluator, uint256 jobId, address provider, bytes32 answerHash, bytes32 salt)
    external pure returns (bytes32);                                      // SPEC format, any chain and evaluator
function commitmentOf(uint256 jobId, address provider, bytes32 answerHash, bytes32 salt)
    external view returns (bytes32);                                      // same with block.chainid and address(this)
function halfFee(uint256 price, uint256 feeBps) external pure returns (uint256);
function priceOf(address provider, bytes32 taskClass) external view returns (uint256);
function getJob(uint256 jobId) external view returns (JobData memory);    // arrays: index 0 = A, 1 = B
function stateOf(uint256 jobId) external view returns (State);            // includes time-driven escalation
function feeBps() external view returns (uint16);                         // applies to jobs opened from now on
function treasury() external view returns (address);
function owner() / escrow() / token() / seat() / reputationSink() / trustedWindow() / settleWindow() / MAX_FEE_BPS()

// IERC8183Hook, callable by the escrow only
function beforeAction(uint256 jobId, bytes4 selector, bytes calldata data) external;
function afterAction(uint256 jobId, bytes4 selector, bytes calldata data) external;
function supportsInterface(bytes4 interfaceId) external pure returns (bool);
```

`enum State { None, Registered, Open, Committed, Revealed, Passed, Escalated, Resolved, Refunded }`

Commitment, exactly as SPEC v0.1 section 1:
`keccak256(abi.encodePacked(uint256 chainId, address evaluator, uint256 jobId, address provider, bytes32 answerHash, bytes32 salt))`
(168 bytes preimage) with `chainId = block.chainid` and `evaluator = address(AgreementEvaluator)`. The
contract only ever sees `answerHash`; canonicalisation is off-chain.

Events:

```solidity
event TreasurySet(address indexed treasury);
event FeeBpsSet(uint256 feeBps);
event PriceSet(address indexed provider, bytes32 indexed taskClass, uint256 price);
event JobRegistered(uint256 indexed jobId, address indexed client, OpenParams params);
event JobOpened(uint256 indexed jobId);
event Committed(uint256 indexed jobId, address indexed provider, bytes32 commitment);
event Revealed(uint256 indexed jobId, address indexed provider, bytes32 answerHash);
event Escalated(uint256 indexed jobId);
event TrustedAnswered(uint256 indexed jobId, address indexed trustedProvider, bytes32 answerHash);
event Finalized(uint256 indexed jobId, State state, bytes32 finalHash);
event Outcome(uint256 indexed jobId, address indexed provider, bytes32 indexed taskClass, bool paid, bool matchedFinal);
```

`Outcome` is emitted in `finalize`: for A and B, and for the trusted provider only when the job escalated.
One exception: when the trusted provider timed out (job Refunded with no final answer), a cheap provider
that did reveal gets no `Outcome` at all, because nobody could judge its answer; a cheap provider that did
not reveal and the trusted provider still get a failed one. If a reputation sink is set, `recordOutcome` is
called with the same five values, exactly when the event is emitted.

A zero `answerHash` is rejected in `reveal` and `submitTrusted` (`EmptyAnswerHash`).

The hook blocks `settleClaim` on our jobs (a client-side payment path that would bypass the reveal logic),
blocks claim approval or rejection by anyone but `AgreementEvaluator`, refuses funding after the commit
deadline, and rejects every hooked action on a job that was not registered through `openJob`.

Deployment prerequisites on the escrow (admin actions, not done by this code): whitelist
`AgreementEvaluator` as a hook, allowlist the payment token, and keep `platformFeeBP` and `evaluatorFeeBP`
at 0.

## Resolved with SPEC v0.1

- Fee: split evenly between caller and provider, computed per payment, applied by `AgreementEvaluator`.
- Commitment binds chain id and evaluator address.
- Trusted deadline is `revealDeadline + trustedWindow`; every deadline is strict `now < deadline`.
- `OpenParams` carries a maximum price per provider; prices are snapshotted at open.
- A mismatch with a silent trusted provider is a full refund; neither cheap provider is paid.
- `Outcome.paid` is a bool. The trusted provider gets an outcome only on escalated jobs.
- Deadlines are `uint48`. The three-transaction open is accepted.

## Remaining interpretations

- Reveals open when both commitments are in, or at `commitDeadline` if only one provider committed, so a
  late committer never sees an answer first. A sole committer can still be paid if the trusted provider
  confirms it.
- The SPEC states are extended with `None` and `Registered` (parameters stored, escrow not funded yet).
  `Revealed` is only stored when the two hashes are equal; a mismatch stores `Escalated` directly.
- A standing price of 0 means "not offered" and `openJob` reverts.
- The three providers must be distinct and none may be the caller.
- `feeBps` is snapshotted per job; the treasury address is not, so a treasury change by the owner applies
  to jobs already open.
- Ownership is two-step transferable (`Ownable2StepUpgradeable`). `renounceOwnership` is inherited and not
  disabled: renouncing freezes the fee, the treasury and the implementation for good.

## Known gaps and risks

Unaudited. An auditor should look at these first, in this order:

1. `finalize` and `_pay`. This is the only place our code moves tokens. It relies on the escrow's
   `nonReentrant` guard, on the payment token being a plain ERC-20 (the escrow allowlist), and on
   checking that the balance delta equals `p + half` before forwarding `p - half` and `2 * half`. A token with transfer callbacks would need a fresh review.
2. Liveness of `finalize`. Someone must call it before the ERC-8183 `expiredAt`. After that, anyone can
   call `claimRefund` on the escrow, the caller gets the full budget back, and providers who earned a
   payment get nothing (`Outcome` then says `paid = false, matchedFinal = true`). `settleWindow` is the
   only protection. A caller who is also able to censor `finalize` for that long avoids paying.
3. Escrow admin trust. The vendored escrow is UUPS-upgradeable and its admin can pause, call
   `emergencyWithdraw`, enable an escrow fee for jobs in flight (settlement then reverts and those jobs end
   in the expiry refund, so the admin can deny providers their pay), and detach our hook
   (`batchDetachHook`). With the hook detached, the client can call `settleClaim`, which sends money to
   `AgreementEvaluator` outside `finalize`; those tokens would be stuck there, because there is no sweep
   function.
4. The hook gate in `beforeAction`. It must keep blocking every escrow path that releases or redirects
   money without the reveal logic. Re-check it against any newer upstream version: new hookable functions
   appear as new selectors and are allowed by default.
5. Reputation sink. `recordOutcome` is called without try/catch at the end of `finalize`. A reverting sink
   blocks settlement, and jobs then fall back to the expiry refund. This was chosen over try/catch because a
   caught failure can be forced by whoever calls `finalize` with a tight gas limit, which would let a
   provider skip a bad record. The sink has no setter (only an upgrade can replace it) and must be trusted. No ERC-8004 adapter exists yet;
   writing one against the real registry ABI is future work.
6. Trusted provider. It sees both revealed hashes before answering and its answer is final. It can pay or
   starve either cheap provider at will. There is no dispute path in this lane.
7. Commit-reveal limits. Two colluding cheap providers can agree on any answer off-chain and both get
   paid; the SPEC relies on unpredictable pairing for this, which is outside this contract. A provider
   whose address is blacklisted by the token makes `finalize` revert, so the whole job falls back to the
   expiry refund. The same holds for a blacklisted treasury.
8. Owner powers and the upgrade key. Without an upgrade the owner can redirect fees of jobs already open by
   changing the treasury, and can change `feeBps` for later jobs up to 2000; it cannot touch budgets, prices
   or outcomes. With an upgrade it can do anything the evaluator can do, and the evaluator decides who the
   escrow pays. Precisely, a malicious or compromised owner key can, in one upgrade plus one call per job:
   - release the whole remaining budget of every job of this evaluator that is funded and not yet expired
     on the escrow, to any address (`test_Upgrade_MaliciousUpgradeTakesBudgetsInFlight`): the new
     implementation files a claim through the seat and approves it as evaluator;
   - instead, close any such job with a full refund to the caller, so providers that earned their price get
     nothing, or simply refuse to settle until expiry with the same result;
   - rewrite any stored job, price, fee snapshot or outcome, emit arbitrary `Outcome` events and call the
     reputation sink with arbitrary records;
   - change the settings that have no setter (escrow, token, seat, sink, windows) and brick the contract.
   It cannot take tokens that are not escrowed for a job of this evaluator: the evaluator and the seat
   hold no tokens between calls, callers approve the escrow and not the evaluator, and a job whose escrow
   entry has expired or was settled has nothing left to release
   (`test_Upgrade_MaliciousUpgradeCannotTakeAfterExpiryOrSettlement`). So the exposure at any moment is the
   sum of the budgets of the funded, unexpired jobs. There is no timelock, no multisig and no guardian in
   this repository: the owner is a single address chosen at `initialize`. For anything beyond a testnet
   the owner must be a timelock controlled by a multisig or a KMS-held key, so that callers and providers
   can see an upgrade coming and let their jobs finish first. That is NOT implemented here.
9. `ProviderSeat` is the provider of every job. Its only authority check is `msg.sender == controller`.
10. No batched lane (SPEC section 3), no gas optimisation. `script/Deploy.s.sol` is a local / testnet
    script with a mock token; there is no production deployment procedure.
11. Findings of the verification pass that are still open (caller-chosen trusted provider, reputation
    griefing with short deadlines, the settle window, the job description gas cost and others) are listed
    with reproductions in VERIFICATION.md.

## Running the tests

Requires Foundry (written against forge 1.8.6). No network access is needed after the first solc
download, and nothing is deployed or broadcast.

```shell
cd contracts
make ci            # forge fmt --check, forge build, forge test, storage layout check
make gas           # gas of openJob / commit / reveal / finalize
make fuzz-deep     # heavy invariant campaign with call statistics (about 15 minutes)
make echidna       # Echidna campaign, 500k calls (needs echidna and crytic-compile)
make halmos        # symbolic proofs (needs uvx)
make slither       # static analysis (needs uvx)
make smt           # solc SMTChecker on AgreementEvaluator
make deploy-dry-run  # simulate script/Deploy.s.sol against an anvil it starts and stops; no broadcast
make upgrade-dry-run # simulate script/Upgrade.s.sol the same way
make mutation      # mutation test of the default suite, in a temporary copy (about 20 minutes)
```

The suite reads `../client/vectors.json` (read-only `fs_permissions` entry in `foundry.toml`) and checks
`computeCommitment` against every commitment vector in it. That test reports SKIP while the file has no
v0.1 fields (`chainId`, `evaluator`); the same checker always runs against `test/fixtures/commitment-vectors.json`.

`forge build` prints lint notes about `block.timestamp` comparisons and events after external calls;
they are expected.

Test coverage by SPEC rule: matching reveals; mismatch where the trusted provider sides with A, with B,
with neither, or stays silent; missing reveal; missing commit; wrong salt and wrong hash; late commit and
late reveal; copied commitment (bound to the provider address), commitment for another job, chain or
evaluator; budget smaller than the three charges; price above its maximum; escrow fee non-zero at open and
enabled mid-job; split-fee arithmetic including per-payment rounding, the 2000 bps cap and the per-job
snapshot; full refund when nobody delivers; missed settle window; the hook gates; the SPEC keccak and
commitment vectors; and a fuzz test over prices, slack, fee (0..2000) and six outcomes asserting
caller charges + refund == budget and provider receipts + treasury == caller charges, with nothing left in
our contracts or the escrow.

## Testnet deployments

See the table in the repository README; addresses are in `deployments/<chainId>.json` (42431 Tempo testnet, 5042002 Arc testnet).
