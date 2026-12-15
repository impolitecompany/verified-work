# Verification report: AgreementEvaluator

Scope: `src/AgreementEvaluator.sol` (the UUPS `AgreementEvaluator` implementation run behind an
`ERC1967Proxy`, and the `ProviderSeat` forwarder) against `../SPEC.md` v0.1 sections 1 and 2. The vendored
ERC-8183 reference escrow (`vendor/erc8183`, byte-identical to upstream, checksums in section 9) and
OpenZeppelin v5.6.1 are dependencies: they are executed by every test and proof here, but nothing in this
report is a proof about them.

Everything below was run against the upgradeable version, deployed the way it will be deployed: a fresh
implementation behind an `ERC1967Proxy`, initialised in the proxy constructor
(`test/utils/EvaluatorDeployer.sol`). Results that were only obtained on the earlier constructor-based
version are marked as such.

Nothing was deployed or broadcast to any network. The only node used was a local anvil started and stopped
by `tools/deploy-dry-run.sh`, and only for a simulation without `--broadcast`.

## 0. Status at hand-off

The work was stopped on request before every campaign had been repeated on the final source. What that
means, precisely:

| Item | State |
|---|---|
| Default `forge test` on the final source | Run: 133 tests, 21 suites, all pass |
| Invariant suite, default size, on the final source | Run: 256 runs x 100 calls, 7 invariants pass |
| Invariant suite, `deep` profile (`make fuzz-deep`) | NOT RUN. The profile exists (2000 runs x depth 250) but was never calibrated or executed |
| Echidna, 500k calls | Run only on the constructor-based version (before the UUPS conversion) |
| Echidna on the final proxy version | Run at reduced size: 150,538 calls, 7 properties pass |
| Echidna reachability canaries | Run only on the constructor-based version, 20k calls |
| Halmos: commitment, budget, access control | Run on the final source: proved, with the exceptions listed in section 3 |
| Halmos: fee formula over symbolic price and fee | Timed out with yices (60 s) and z3 (240 s); the fixed-fee reduction also timed out. Fuzz only |
| Halmos: single-job settlement conservation | NOT ESTABLISHED: stopped after 45 minutes without a result |
| Halmos: state machine | Run on the final source: 12 of 12 proved under the assumption that the caller is not the escrow; without it, 8 counterexamples (finding I-01) |
| solc SMTChecker | Run: proves nothing useful; one true but harmless overflow (I-09) |
| Slither | Run on the final source, triaged |
| Mutation test | Run on the final source, in a temporary copy: 21 of 21 killed |
| bitwuzla / cvc5 for the nonlinear proofs | Not tried: Halmos would have to download them |

## 1. Tool versions and commands

| Tool | Version | Command (from `contracts/`) |
|---|---|---|
| forge | 1.8.6 (6bad0a6), solc 0.8.28, evm cancun, optimizer 200 runs | `make ci` = `forge fmt --check`, `forge build`, `forge test`, `make storage-check` |
| forge invariant, default | 256 runs x depth 100 | `forge test --match-path 'test/invariant/*'` |
| forge invariant, deep | profile `deep` in `foundry.toml` | `make fuzz-deep` |
| Echidna | 2.3.2 (crytic-compile from `~/.local/bin`) | `make echidna`, `make echidna-reach` |
| Halmos | 0.3.3 via `uvx halmos` | `make halmos` |
| solc SMTChecker | solc 0.8.28, engine CHC | `make smt` |
| Slither | 0.11.6 via `uvx --from slither-analyzer slither` | `make slither` |
| mutation test | `tools/mutation-test.py`, 21 hand-written mutants, in a temporary copy | `make mutation` |
| dry runs | anvil 1.8.6, local only | `make deploy-dry-run`, `make upgrade-dry-run` |

`forge fmt --check` is clean. The default `forge test` takes about 21 seconds (25 seconds wall clock including the build check) on the machine used (Apple
silicon laptop, other jobs running).

Halmos needs `dynamic_test_linking = false` (set in `foundry.toml`): forge's dynamic test linking replaces
`new` in tests with `vm.deployCode`, which Halmos does not implement. Halmos builds into `out-halmos/`
(profile `halmos`) so that it does not race with `forge test`.

## 2. Changes made to `src/AgreementEvaluator.sol`

| # | Change | Reason |
|---|---|---|
| 1 | `reveal` and `submitTrusted` revert with the new error `EmptyAnswerHash()` when `answerHash == bytes32(0)` | F-01: two providers revealing zero were paid as an agreement; a zero trusted hash read as "no final answer" off chain |
| 2 | `finalize`: when the job is Escalated and the trusted provider never answered, no `Outcome` event and no `recordOutcome` call for a cheap provider that revealed | F-02: nobody could judge that answer, yet it counted as a failed job in the reputation record. Providers that did not reveal and the trusted provider still get the failed record. Jobs that were judged but expired on the escrow are unchanged (`paid=false`, `matchedFinal` as judged) |
| 3 | Constructor replaced by `initialize(...)` (same eight arguments, same order) with `_disableInitializers()` in the implementation constructor; contract now inherits `Initializable`, `Ownable2StepUpgradeable`, `UUPSUpgradeable`; `_authorizeUpgrade` is `onlyOwner` | Scope addition: upgradeable behind a proxy, same pattern as the escrow |
| 4 | All state moved into one ERC-7201 struct `EvaluatorStorage` at `0x874ebe994e6d2c07fbb55a09444140fa41bf9dd458c7028b932ea50e9343aa00` (`verifiedwork.storage.AgreementEvaluator`); the former immutables `escrow`, `token`, `seat`, `reputationSink`, `trustedWindow`, `settleWindow` are storage with explicit getters of the same names and signatures; `treasury`, `feeBps`, `priceOf` likewise; layout rules documented at the top of the contract | Upgrade safety |
| 5 | `owner` is no longer an immutable: `owner()` comes from `Ownable2StepUpgradeable`, with `transferOwnership` / `acceptOwnership` / `pendingOwner` / `renounceOwnership` | Two-step ownership; closes the gap that the owner could never be rotated |

Deliberately unchanged: `setTreasury` and `setFeeBps` still revert with `Unauthorized()` for a non-owner (so
the error surface the client maps stays the same); only the inherited ownership and upgrade functions use
OpenZeppelin's `OwnableUnauthorizedAccount(address)`. The external ABI of every pre-existing function, event
and error is unchanged. The ABI gained `initialize`, `upgradeToAndCall`, `proxiableUUID`,
`UPGRADE_INTERFACE_VERSION`, the ownership functions, the events `Initialized`, `Upgraded` (emitted by the
proxy), `OwnershipTransferStarted`, `OwnershipTransferred`, and the error `EmptyAnswerHash`. The
constructor arguments are gone.

`ProviderSeat` is unchanged and not upgradeable. It is deployed inside `initialize`, which runs as a
delegatecall of the proxy, so its immutable `controller` is the proxy address. No open finding was "fixed"
beyond the table above: the others need a SPEC decision (section 6).

## 3. Properties and how each was established

Legend. PROVED: Halmos explored every path and the solver discharged every assertion, within the stated
bounds. FUZZ-I: Foundry stateful invariant campaign. FUZZ-E: Echidna campaign. UNIT: example-based or
stateless fuzz tests only. NOT ESTABLISHED: no evidence beyond review.

| # | Property | Method | Result and bounds |
|---|---|---|---|
| 1 | Commitment preimage is exactly 168 bytes: chainId (32) evaluator (20) jobId (32) provider (20) answerHash (32) salt (32) | PROVED | `check_commitment_layoutIs168Bytes`, all inputs symbolic, full width |
| 2 | The packed preimage is injective in all six fields | PROVED | `check_commitment_preimageIsInjective`, `check_commitment_bindsEveryField`; equality of commitments implies equality of fields under Halmos' collision-free keccak model |
| 3 | `commitmentOf` binds the current chain id and the proxy address | PROVED, plus UNIT | `check_commitmentOf_bindsChainAndContract`; `test_Upgrade_EverythingBindsToTheProxyAddress` |
| 4 | Budget check implies every payout path is funded: for each of the 8 subsets of paid providers the cumulative claims are strictly increasing, never exceed the budget, and the refund does not underflow | PROVED | `check_budgetCoversEveryPayoutSubset`: three symbolic prices up to max/2000, symbolic fee 0..2000, symbolic budget, 22 paths |
| 5 | `half <= p / 10`, no underflow or overflow in receipt and charge, receipt + treasury fee == charge | FUZZ only | `check_halfFee_bounds` TIMEOUT (yices 60 s, z3 240 s); fixed-fee reduction `check_halfFee_bounds_atTenFees` TIMEOUT. `testFuzz_halfFee_bounds`, 512 runs per `forge test`; also inside invariant 1 |
| 6 | `halfFee` is exact floor division | FUZZ only | `check_halfFee_isFloor` and `..._atTenFees` TIMEOUT. `testFuzz_halfFee_isFloor` |
| 7 | `halfFee` reverts exactly when `p * fee` overflows | FUZZ only | `check_halfFee_revertsIffMulOverflows` TIMEOUT. `testFuzz_halfFee_revertsIffMulOverflows` and `..._nearBoundary` |
| 8 | Single-job conservation for every outcome combination: caller charges + refund == budget, receipts + fee == charges, evaluator and seat end at zero | FUZZ-I, FUZZ-E, UNIT. Symbolic proof NOT ESTABLISHED | `check_settlement_conservation_allOutcomes` did not finish in 45 minutes (yices, 300 s per query, loop 3, prices up to 2^96) and was stopped. Covered by invariants 1 to 5 and the pre-existing fuzz test |
| 9 | A zero answer hash is never accepted | FUZZ-I, FUZZ-E, UNIT. Symbolic proof NOT ESTABLISHED | `check_zeroHash_neverAccepted` is in the same suite as 8 and did not get a result. Regression tests and invariant 1 |
| 10 | Owner-only: `setTreasury`, `setFeeBps`, `upgradeToAndCall`, `transferOwnership`, `renounceOwnership`; pending-owner-only `acceptOwnership`; `initialize` never again | PROVED | 7 checks in `AccessControlSymbolic`, symbolic caller and arguments, through the proxy |
| 11 | Provider-only: `commit`, `reveal` (the two cheap providers), `submitTrusted` (the trusted provider); `setPrice` writes only the sender's entry | PROVED | 4 checks, symbolic caller, one concrete job |
| 12 | Hook callable only by the escrow; seat callable only by its controller; the escrow's claim paths cannot be driven by outsiders | PROVED | `check_beforeAction_onlyEscrow`, `check_afterAction_onlyEscrow` (calldata lengths 0, 65, 1024), `check_seatOpen_onlyController`, `check_seatClaim_onlyController`, `check_escrowClaimPaths_blocked` |
| 13 | `openJob` only by the escrow client | UNIT, FUZZ-I. Symbolic NOT ESTABLISHED | `check_openJob_onlyEscrowClient` ended with a Halmos ERROR that I did not diagnose. `check_openJob_onlyOnce` PROVED |
| 14 | State machine: from each of twelve concrete states, one arbitrary call by an arbitrary non-escrow caller at an arbitrary later time only moves along the SPEC edges, never changes snapshots, never leaves a terminal state or moves escrowed funds of a finished job | PROVED under one assumption | 12 `check_step_from_*`, 12 to 33 paths each. Symbolic: which of 9 calls (commit, reveal, submitTrusted, finalize, openJob, afterAction, setPrice, escrow fund, escrow claimRefund), caller, two 32-byte arguments, time up to 2^40. Concrete: the job, its parties, prices, fee 250, deadlines. One step only, not an induction. ASSUMPTION: caller != escrow; without it 8 of the 12 fail with the I-01 counterexample |
| 15 | Seven stateful invariants of section 3.1 over many concurrent jobs | FUZZ-I, FUZZ-E | Section 4 |
| 16 | Upgrade: initializer once, implementation inert, owner-only, two-step ownership, mid-flight job settles identically after an upgrade, fee snapshot survives, storage layout pinned | UNIT | `test/Upgrade.t.sol` (14 tests), `test/UpgradeScript.t.sol` (6), `make storage-check` |
| 17 | No arithmetic overflow, underflow or division by zero in `AgreementEvaluator` | NOT ESTABLISHED | SMTChecker (CHC, 10 s per query, 5 minutes): 13 overflow, 5 underflow and 1 division target reported as "might happen" (undecided, mostly behind external calls it cannot model, 233 unsupported constructs), nothing proved safe, 1 real overflow (I-09). A first run with 60 s per query crashed solc with SIGSEGV after 20 minutes |

### 3.1 The differential harness (what "FUZZ-I" and "FUZZ-E" mean here)

`test/harness/MarketHarness.sol` is shared by Foundry and Echidna. It deploys the real stack (MockUSDC,
escrow implementation + proxy, evaluator implementation + proxy, seat) and keeps an independent reference
model of every job. Six accounts take every role (caller in one job, cheap or trusted provider in another),
up to eight jobs are live at once, prices (1 to 3 units, ordinary, and up to 1e27), fee (0 to 2000) and
treasury (three addresses) change between jobs, and time moves by small steps or jumps onto `deadline - 1`,
`deadline`, `deadline + 1` of the commit, reveal, trusted and expiry times of a job.

For every call the model predicts whether it must succeed and, for `finalize` and `claimRefund`, every
balance change; any disagreement is a violation. Adversarial handlers: commits by a stranger, the client or
the trusted provider; replay of the other provider's commitment and opening; zero commitment; commitment to
the zero hash; second commit; reveal with a wrong salt, with the other provider's opening, with the zero
hash, with a switched answer, by a non-provider, twice; trusted answer from a wrong sender, zero, twice,
early; `finalize` by anyone at every state; `claimRefund` by anyone at every state; the client rejecting its
own job; malformed `openJob` (budget one unit short, price above maximum, duplicate parties, deadline not in
the future, expiry one second early, wrong sender); 14 unauthorised calls on the escrow, the seat, the hook
and the owner functions; unsolicited token transfers to the evaluator and the seat.

Invariants (same seven in both tools):

1. `NoModelViolation`: every call agreed with the model; every settlement paid exactly `p - half` to each
   provider the SPEC pays and nothing to the others, `2 * half` per payment to the treasury, with caller
   charges + refund == budget and provider receipts + treasury fee == caller charges; no provider paid
   without a reveal (cheap) or an answer (trusted); no cheap provider paid on a hash different from the final
   hash; nobody paid twice; no payment on a zero hash; outcome records exactly as specified (including the
   F-02 rule); no unauthorised call succeeded or moved anything.
2. `JobsConsistent`: for every job, stored state == model state, state only moved forward and never left a
   terminal state, fee / price / budget / party / deadline snapshots never changed, budget released at most
   once, refund + receipts + fees == budget once released, the escrow's record (budget, client, expiry,
   wiring, status, settledAmount, no pending claim) agrees.
3. `EvaluatorAndSeatHoldNothing`: balances of the evaluator proxy and the seat equal exactly what was donated
   to them (zero of anybody's job money).
4. `SupplyConserved`: total supply equals what the harness minted; every token is with an actor, a treasury,
   the escrow, or is a donation.
5. `EscrowSolvent`: escrow balance == sum of budgets of funded, unsettled jobs.
6. `TreasuryHoldsExactlyTheFees`.
7. `NoFundsLockedForever`: from the current state, in a call frame that is rolled back afterwards, warp past
   every deadline and expiry, then let strangers call `finalize` and `claimRefund` for every funded job:
   every client gets its full budget back and the escrow is empty.

The harness is not vacuous: `make echidna-reach` and the statistics below show every terminal state is
reached, and the mutation test in section 5 shows it notices injected bugs.

## 4. Campaigns

All on the final source unless marked. Machine: Apple silicon laptop, shared with other jobs.

**Default `forge test`** (last run):

```
Ran 21 test suites in 21.03s (22.23s CPU time): 133 tests passed, 0 failed, 0 skipped (133 total tests)
```

**Foundry invariant suite, default profile** (256 runs x depth 100 = 25,600 calls, `fail_on_revert = true`,
0 reverts, about 17 s), all seven invariants pass. Call distribution from `make fuzz-stats` (257 runs
including the stats pass; "ok" is a call the model predicted to succeed and that did):

```
operation            attempts         ok     ok%
setPrice                  989        989  100.0%
setFeeBps                1057       1057  100.0%
setTreasury              1033       1033  100.0%
openJob                  1079       1079  100.0%
openJobBad               1034          0    0.0%
fund                     1757        983   55.9%
commit                   1634        922   56.4%
commitBad                 816         79    9.7%
reveal                   1454        543   37.3%
revealBad                 790          6    0.8%
submitTrusted            1085        301   27.7%
submitTrustedBad          784         17    2.2%
finalize                 1241        530   42.7%
claimRefund               774         24    3.1%
warp                     1636       1636  100.0%
adversary                 827          0    0.0%
donate                   1051       1051  100.0%
clientRejectOpen          843         38    4.5%
total                   19884      10288   51.7%
jobs opened: 1079 (4.2 per run)
finalized Passed: 103, Resolved: 250, Refunded: 177; budgets refunded by escrow claimRefund: 1
provider payments made: 516
```

The negative handlers (`openJobBad`, `adversary`) are expected at 0 percent: every one of those calls must
revert, and the harness checks that it did. The `...Bad` handlers above zero include variants the contract
must accept (for example a first commit of a copied commitment). Weak spot: only one budget in this run
came back through the escrow's own `claimRefund` path; the expiry path is mostly covered by the unit tests
and by invariant 7's probe.

**Foundry invariant suite, deep profile**: NOT RUN.

**Echidna 2.3.2, constructor-based version** (before the UUPS conversion; property mode, sequence length
100, 8 workers): 7 properties passing, `Total calls: 500324`, 39,659 unique instructions, corpus 45, seed
8700023071356697796, wall time 10:17. Reachability canaries (`EchidnaReach`, 20k calls): the canaries for
Passed, Resolved, Refunded and expiry refund were all falsified, as intended; the "five payments in one
sequence" canary was not reached in 20k calls.

**Echidna 2.3.2, final proxy version** (same configuration and corpus directory, reduced limit):

```
echidna_supply_conserved: passing
echidna_evaluator_and_seat_hold_nothing: passing
echidna_no_model_violation: passing
echidna_no_funds_locked_forever: passing
echidna_escrow_solvent: passing
echidna_jobs_consistent: passing
echidna_treasury_holds_exactly_the_fees: passing
Unique instructions: 40529
Corpus size: 42
Seed: 1108124466569291262
Total calls: 150538
```

Wall time 8:45. The full 500k campaign was not repeated on the proxy version.

**Halmos 0.3.3** (yices, `--loop 3`, 60 s per assertion; raw output in `verification-logs/halmos-first-pass.txt`
and `verification-logs/halmos-statemachine.txt`):

```
AccessControlSymbolic:      Symbolic test result: 17 passed; 1 failed; time: 40.64s   (the 1 is an ERROR, property 13)
FeeAndCommitmentSymbolic:   Symbolic test result: 5 passed; 5 failed; time: 491.14s   (the 5 are TIMEOUTs, properties 5 to 7)
StateMachineSymbolic:       Symbolic test result: 12 passed; 0 failed; time: 177.76s   (first pass, without the assumption: 4 passed; 8 failed)
SettlementSymbolic:         no result (stopped after 45 minutes)
```

Halmos follows the proxy's delegatecall without trouble, so every proof above ran against the real
implementation behind a real `ERC1967Proxy`; no inheriting harness was needed.

**solc SMTChecker**: `verification-logs/smt.txt`; see property 17.

**Deployment and upgrade dry runs** on a local anvil started and stopped by the tool, no `--broadcast`, chain
left at block 0 and nonce 0: `make deploy-dry-run` ("Script ran successfully", estimated total gas
12,638,744) and `make upgrade-dry-run` ("Script ran successfully"; new implementation 3,655,560 execution
gas, `upgradeToAndCall` 11,135 plus the transaction base cost).

## 5. Mutation test of the test suite

`tools/mutation-test.py` copies the project to a temporary directory, checks that the unmutated copy passes,
then applies 21 hand-written mutants to the copy one at a time and runs the default `forge test`. Result on
the final source: **21 of 21 killed** (`verification-logs/mutation.txt`). The stateful invariant suite alone
kills 20 of them, including the two Part 1 fixes, a halved treasury fee, the current fee used in place of
the snapshot, an off-by-one at each deadline, a hook without its access check, a commitment not bound to the
provider, and payment after expiry. The one it cannot see is "upgrade open to anyone" (the harness has no
upgrade handler); `UpgradeTest` kills that. "Second reveal allowed" is killed only by the invariant suite:
there is no unit test for it.

This is a small, hand-picked set, not a mutation score from a tool; it shows the suite is not vacuous, not
that it is complete.

## 6. Findings

Severity is for a deployment with real value; this is a prototype. Every finding has a test that reproduces
it. "Open" means the code was left alone because the fix is a design or SPEC decision.

| ID | Severity | Title | Status |
|---|---|---|---|
| F-03 | High (economic, design) | The caller names the trusted provider, so a caller with two sybils gets an honest provider's work for free | Open, needs a SPEC decision |
| P-01 | High (process, not code) | A mutation-testing run edited `src/` in place while a testnet deployment was made from the same tree | Tool fixed; testnet implementation must be upgraded (section 6.1) |
| F-01 | Medium | Zero answer hash accepted and paid as agreement | Fixed, regression tests |
| F-04 | Medium | Reputation griefing: failed records for providers that never agreed to the job or could not possibly meet its deadlines | Open |
| F-05 | Medium / Low | A caller-side `finalize` delay past escrow expiry voids earned payments; `settleWindow` may be zero | Open, smallest fix proposed |
| F-07 | Medium (known in README) | A reverting or gas-burning reputation sink blocks settlement | Open, fix proposed |
| F-08 | Medium (admin trust) | Escrow admin: hook detach lets the client strand its budget in the evaluator for good; pause, emergencyWithdraw and escrow upgrade reach all budgets | Open, documented |
| F-10 | Medium (owner trust) | The evaluator upgrade key can take every funded, unexpired budget | By design of the scope addition; documented; mitigation not implemented |
| F-02 | Low | Failed `Outcome` for a provider that revealed on a job nobody judged | Fixed, regression tests |
| F-09 | Low | Client-chosen ERC-8183 description inflates `openJob` and `finalize` gas | Open |
| I-01 | Low | Escrow `fund` callback reopens a job in any state (found by Halmos) | Open, one-line fix proposed |
| I-02..I-09 | Informational | See below | Open or accepted |

**F-01 Zero answer hash accepted (fixed).** Before the fix `reveal(jobId, 0, salt)` was valid for a commitment
to the zero hash, so two providers revealing zero reached `Revealed` and were both paid, and
`submitTrusted(jobId, 0)` stored a final hash that is indistinguishable from "no final answer" in
`finalHashOf` and in the `JobFinalized` event. Fix: `EmptyAnswerHash()` in both functions. Tests:
`test_Regression_ZeroHashRevealRejected`, `test_Regression_ZeroHashTrustedAnswerRejected`,
`test_Regression_ZeroHashCannotMatchAnUnrevealedProvider`, `testFuzz_Regression_OnlyZeroIsRejected`; Halmos
`check_zeroHash_neverAccepted`; invariant 1.

**F-02 Outcome on an unjudged job (fixed).** Sequence: A reveals, B does not (or A and B reveal different
hashes), the trusted provider never answers, `finalize` after the trusted window. Before the fix A got
`Outcome(paid=false, matchedFinal=false)` and a sink call, the same record as a provider that was judged
wrong. Fix and tests in section 2 and `test_Regression_RefundedJob_*`,
`test_Regression_ExpiredAfterTrustedAnswer_StillJudged`.

**F-03 Caller-chosen trusted provider (open).** `openJob` accepts any address with a standing price as the
trusted provider. Sequence (`test_Finding_CallerNamedTrustedProviderStarvesHonestProvider`): the caller
controls sybils S_A (cheap) and S_T (trusted), names honest B as the other cheap provider. S_A commits to
garbage, B commits and reveals its real answer, S_A reveals garbage, the job escalates, S_T never answers,
the job is Refunded. The caller gets its whole budget back, B is paid nothing, and B's answer hash is
public (the answer itself was delivered off chain by then). After fix F-02 B at least gets no failed
record. A variant follows from the same rules but has no separate test: S_T answers with S_A's hash, B is
recorded as wrong, and the caller pays only its own sybils (net cost: the fee). Proposed fix: an owner-managed allowlist of trusted providers checked in
`openJob` (one mapping, one setter, one check), or a per-task-class registry. Not implemented: SPEC 2 does
not say who may be trusted, so this is a SPEC change.

**F-04 Reputation griefing (open).** A provider's only consent to a job is its standing price. A caller can
open a job with `commitDeadline = now + 1` and never fund it, or fund it and let nobody commit in time:
`finalize` then records `paid=false, matchedFinal=false` for both cheap providers, and for the trusted
provider one hour later, at the cost of gas only (`test_Finding_ReputationGriefingWithImpossibleDeadlines`,
`test_Finding_ReputationGriefingOfTheTrustedProvider`). Proposed fix, smallest first: no record for a cheap
provider that never committed and for a trusted provider on a job that was never funded; and/or minimum
commit and reveal windows enforced in `openJob`. Not implemented: changes the SPEC's outcome rule.

**F-05 Finalize delay past expiry (open).** Payment needs `finalize` before the escrow's `expiredAt`;
`openJob` only requires `expiredAt >= revealDeadline + trustedWindow + settleWindow`. After the last
needed action (second matching reveal, or the trusted answer at the last second of its window) the time
left to call `finalize` can be as short as `settleWindow`
(`test_Window_WorstCasePaymentWindowIsSettleWindow`), and `initialize` accepts `settleWindow = 0`, which
leaves exactly one second (`test_Finding_ZeroSettleWindowLeavesOneSecondToFinalize`). `finalize` is
permissionless, so a provider can protect itself by calling it; the exposure is a provider that is not
watching, or censorship of that one transaction for `settleWindow` seconds. If nobody finalizes in time,
the caller gets a full refund and the providers nothing, although they are still recorded as
`matchedFinal=true, paid=false`. Smallest fix that leaves the vendored escrow alone: (1) reject
`settleWindow` below a floor (for example 1 hour) in `initialize`; (2) settle inline at the end of the
`reveal` that makes the job Revealed and at the end of `submitTrusted`, so no separate transaction is
needed in the paying cases. (2) roughly doubles the gas of that one call. Not implemented: (1) is a
deployment parameter choice (the script uses 3600), (2) changes who pays the settlement gas.

**F-07 Sink can block settlement (open, already a README risk).** `_record` calls the sink without
try/catch. A sink that reverts or burns all gas makes `finalize` revert, the job stays non-terminal, and
after expiry the client recovers the whole budget with `claimRefund`; providers are not paid
(`test_Finding_RevertingSinkBlocksSettlement`, `test_Finding_GasBurningSinkBlocksSettlement`). The sink has
no setter, so only an upgrade can replace a broken one. A reentrant sink cannot do more than that
(`test_ReentrantSink_*`). Proposed fix: `try sink.recordOutcome{gas: STIPEND}(...) {} catch {}` plus a
`gasleft()` check before the call so the 63/64 rule cannot be used to force the catch branch.

**F-08 Escrow admin powers (open, trust assumption).** With the vendored escrow's admin key:
`setHookWhitelist(evaluator, false)` only blocks new jobs (`test_Admin_HookDewhitelistOnlyBlocksNewJobs`);
pausing freezes `finalize` and the expiry refund (`test_Admin_PauseFreezesSettlementAndExpiryRefund`);
`emergencyWithdraw` and an escrow upgrade take every escrowed budget
(`test_Admin_EmergencyWithdrawTakesEscrowedBudgets`, `test_Admin_UpgradeTakesEscrowedBudgets`). One
interaction is specific to this design: if the admin detaches the hook from a funded job, the client can
complete the job through the escrow directly, the payout goes to the seat's payout receiver, which is the
evaluator, and it stays there for good because the evaluator has no sweep function
(`test_Finding_HookDetachLetsClientStrandBudgetInEvaluator`). The client only hurts itself and the
providers of that job. With upgradeability the owner could recover such tokens by an upgrade.

**F-09 Description length (open).** The escrow stores the client's job description, and both `openJob` and
`finalize` call `getJob`, which copies it to memory. `finalize` costs 443,778 gas with a 13-byte
description and 2,086,888 with 24,000 bytes (`test_Finding_LongDescriptionInflatesFinalizeGas`). The
client pays for the storage; the finalizer, normally a provider, pays for the read. Proposed fix: read
only the fields needed (the escrow exposes no narrower getter, so this needs the evaluator to keep
`expiredAt` at `openJob`, one more slot), or cap the description length in `openJob`.

**F-10 Upgrade key (documented).** See README risk 8 and section 9.
`test_Upgrade_MaliciousUpgradeTakesBudgetsInFlight` upgrades to an implementation that files a claim for the
whole budget through the seat and approves it; `test_Upgrade_MaliciousUpgradeCannotTakeAfterExpiryOrSettlement`
shows the limit. `renounceOwnership` is not disabled.

Informational:

- I-01 (Low, found by Halmos) `afterAction` sets the job Open on any `fund` callback without checking that it
  was Registered, so the escrow calling `afterAction(jobId, fund.selector, "")` moves a job out of any
  state, including a terminal one. Halmos produced exactly this counterexample for eight of the twelve
  `check_step_from_*` proofs (caller = the escrow, selector `0x1f989ec8`). The vendored escrow makes that
  call only from `fund`, once per job, so it is not reachable today; it needs a changed or upgraded escrow.
  Effect when it happens: no funds move (the escrow job is already settled), but the job can be finalized
  again, ends with a different terminal state and emits a second, contradictory set of `Outcome` records
  (`test_Finding_AfterActionFundReopensAFinishedJob`). Proposed fix, one line: `if (j.state !=
  State.Registered) revert WrongState();` before the assignment. Not applied: the request to freeze the
  source for a committed base arrived first; it is the first thing I would change.
- I-02 A sole committer cannot reveal before `commitDeadline` and the job cannot escalate before
  `revealDeadline`, even when the other provider can no longer take part. Latency only.
- I-03 The treasury address is not snapshotted per job (README risk 8); the fee rate is.
- I-04 Fee-free dust: `half = 0` while `p * feeBps < 20000`, that is below 10 units at 2000 bps, below 80 at
  250 bps, below 100 at 200 bps (`test_Rounding_TinyPrices`). At 6 decimals that is under 0.0001 USDC.
- I-05 A price above `type(uint256).max / 2000` makes `openJob` revert with `Panic(0x11)` instead of a named
  error (`test_Rounding_OverflowingPricesRevertAtOpen`); the largest usable prices settle exactly
  (`test_Rounding_LargestPrices`).
- I-06 Non-standard tokens: a fee-on-transfer token is rejected at funding by the escrow, and if the fee is
  switched on mid-job settlement reverts cleanly and the client is refunded at expiry; a negative rebase
  locks the job because the escrow cannot pay out what it no longer holds (`test_FeeOnTransfer_*`,
  `test_Rebasing_NegativeRebaseLocksTheJob`). A blacklisted payee blocks `finalize` (README risk 3).
- I-07 `renounceOwnership` is inherited and enabled.
- I-08 Timestamps: every boundary is exclusive on the earlier side and inclusive on the later one, with no
  second in which two phases are open (`test_Boundaries_EveryDeadline`,
  `test_Boundaries_PaymentStopsExactlyAtExpiry`, `testFuzz_FreeRide_CommitAndRevealWindowsNeverOverlap`).

- I-09 (found by the SMTChecker) `initialize` puts no upper bound on `trustedWindow` and `settleWindow`.
  With a value near 2^256 the sums `revealDeadline + trustedWindow` overflow and revert. `openJob` computes
  the same sum first, so such a deployment cannot open a job at all; nothing can get stuck.

### 6.1 P-01: in-place mutation run during a testnet deployment

What happened. `tools/mutation-test.py`, as first written, applied each mutant to
`src/AgreementEvaluator.sol` in the working tree and restored the file at the end. It ran in place from
12:34:27 to 12:38:14 local time on 2026-12-15 (killed at the coordinator's request). During that window
another agent deployed the stack to the Arc testnet (chain 5042002) from the same tree. I made no other
edit to the source between 12:30 and 12:38; the clean UUPS source was last written before 12:30 and the
backup used to restore it was taken at 12:34:22, five seconds before the run started.

Which code is on the testnet. The deployed implementation's runtime code is 33,050 hex characters with the
`0x` prefix. In the same notation the clean source builds to 33,110, mutants 1 and 2 (the zero-hash check
removed from `reveal`, respectively from `submitTrusted`) both build to 33,050, and mutant 3
(`unjudged = false`) to 33,000. Mutant 1 was the live file from 12:34:27 for roughly a minute, mutant 2
after it. So the testnet implementation is almost certainly mutant 1, possibly mutant 2: the fixed code
except that one of the two functions accepts a zero answer hash again (finding F-01 half reopened). The two
can be told apart by comparing the on-chain code with the two candidate builds saved in
`verification-logs/p01-mutant-01-reveal-zero-check-removed.hex` (keccak256
`0x53d3256e8f5b1ac19aabf98dda962c77ee71fa5aea7ccf52bfa79e3758fa3154`) and
`verification-logs/p01-mutant-02-submitTrusted-zero-check-removed.hex` (keccak256
`0xe48e7951ba83e92209775502ccaf9b8fdd765e06a489ed30bec234777b071813`). The hashes are of the build
artifact, in which the three 32-byte immutable slots at byte offsets 10938, 10979 and 11281 are zero; on
chain they hold the implementation's own address, so mask them before comparing. I did not query the
testnet.

The later Tempo testnet deployment (chain 42431) was made by the coordinator from a private snapshot with
source sha256 `1baabc2e...9d32`, which is the clean source verified here.

Consequences and recovery. No storage variable differs between the clean source and any mutant, so the
proxy's storage layout is the one in `storage-layout.snapshot.json` and an in-place upgrade is safe:
`script/Upgrade.s.sol` deploys a clean implementation and calls `upgradeToAndCall` on the proxy from
`deployments/5042002.json`. It was exercised only in the test EVM and in a simulation against a local
anvil; I did not broadcast it. Until the upgrade, do not treat the testnet deployment as the verified code.

What changed. The tool now copies the project to a temporary directory and mutates only the copy; it
refuses to start if the unmutated copy does not pass. The source was restored and compared against git
(`git diff`) and against every mutation target; its sha256 is in section 9.

## 7. Slither triage

`uvx --from slither-analyzer slither . --filter-paths "lib/|vendor/|test/|script/"`, Slither 0.11.6, solc
0.8.28 through `forge build` (remappings come from `foundry.toml`). 18 results on our code, none real:

| Detector | Count | Where | Verdict | Reason |
|---|---|---|---|---|
| reentrancy-balance | 1 | `_pay`: `balanceBefore` read before `escrow.approveClaim`, compared after | False positive | The before/after delta is the purpose of the check (it detects an escrow fee or a fee-on-transfer token). `finalize` is `nonReentrant`, every escrow entry point is `nonReentrant`, and a callback token cannot re-enter (`test_ReentrantToken_NoNestedCallGetsThrough`). An unsolicited transfer between the two reads can only make the delta too large, which reverts |
| reentrancy-no-eth | 5 | `finalize`, "state written after external call" | False positive | The "write" Slither sees is the assignment of the storage pointer `$` in `_s()` (inline assembly), not a storage write. The only storage write of `finalize`, `j.state = end`, happens before the first external call; the function is `nonReentrant` |
| uninitialized-local | 3 | `finalize`: `matched`, `trustedDelivered`, `finalHash` | False positive | Intentionally zero-initialised and assigned in the branches that need them |
| timestamp | 7 | every deadline comparison | Accepted | Deadlines are the specification. A block proposer can shift a timestamp by seconds, which can flip the last second of a window; windows are minutes to hours (see F-04 for the lower end) |
| assembly | 1 | `_s()` | Accepted | Standard ERC-7201 slot assignment |
| cyclomatic-complexity | 1 | `finalize` (15) | True, informational | It is the one function that settles; left as is |

Slither's default run executes `forge clean` first, which races with anything else building; the Makefile
target passes `--skip-clean`.

## 8. Manual adversarial review

Each item names the test that demonstrates the behaviour. Tests named `test_Finding_*` pin behaviour that I
consider a defect or a risk; they will need to change when the finding is fixed.

- Reentrancy through a malicious ERC-20. `CallbackToken` calls back into the evaluator, the seat and the
  escrow from inside `transfer` / `transferFrom` during funding, payout and refund. No nested call gets
  through: `finalize` and every escrow entry point are `nonReentrant`, and the evaluator functions without
  a guard reject the token as sender (`test_ReentrantToken_NoNestedCallGetsThrough`,
  `test_ReentrantToken_UnguardedFunctionsRejectTheTokenAsSender`).
- Reentrancy through the reputation sink. The sink is called after the terminal state is stored and inside
  the `finalize` guard; it cannot re-enter `finalize`, cannot reach the escrow's claim functions and cannot
  open jobs as anybody else (`test_ReentrantSink_CannotReenterFinalize`,
  `test_ReentrantSink_CannotReachEscrowOrOpen`). A reverting or gas-burning sink does block settlement: F-07.
- Front-running and free-riding the commit-reveal. A provider cannot see an answer before it must commit:
  no reveal is accepted while the other provider can still commit
  (`testFuzz_FreeRide_CommitAndRevealWindowsNeverOverlap`), a committed provider cannot switch to the
  answer it sees revealed (`testFuzz_FreeRide_CommittedProviderCannotSwitchToTheRevealedAnswer`), and a
  copied commitment is useless because the preimage includes the provider address
  (`test_FreeRide_FrontRunCopiedCommitment`; proved in `check_commitment_bindsEveryField`). The trusted
  provider does see both reveals before answering; that is the design.
- Caller collusion with a provider: F-03 and F-04.
- Caller (or anybody) delaying `finalize` past expiry: F-05, with the window quantified.
- Escrow admin powers: F-08.
- Fee-on-transfer and rebasing tokens: I-06.
- Rounding at p = 1, 2, 3 and at the largest prices: I-04, I-05. Conservation holds exactly at every price
  (no dust is created or lost): `test_Rounding_TinyPrices`, `test_Rounding_LargestPrices`, proved for one
  job in `check_settlement_conservation_allOutcomes`.
- Griefing by naming providers that never agreed: F-04. Naming them costs them nothing but the reputation
  record; they are never charged and cannot be made to owe anything.
- Timestamp boundaries: I-08.
- Upgrade key: F-10.

Gas. Cold-storage execution gas of one call (`make gas`, `test/Gas.t.sol`), constructor version before the
UUPS conversion and proxy version after it:

| Call | Before | After | Difference |
|---|---|---|---|
| `openJob` | 417,964 | 435,258 | +17,294 |
| `commit` (first) | 53,435 | 58,358 | +4,923 |
| `commit` (second) | 58,613 | 63,512 | +4,899 |
| `reveal` (first) | 77,336 | 82,278 | +4,942 |
| `reveal` (second) | 67,707 | 72,649 | +4,942 |
| `finalize` (Passed, two payments) | 648,087 | 671,102 | +23,015 |

The increase is the proxy hop (a cold implementation-slot read plus a delegatecall, about 4.9k) and the
former immutables now being cold storage reads (2.1k each; `openJob` and `finalize` read several).

Storage writes per call (`test_Gas_StorageWrites`, printed by `make gas`), counted as SSTOREs that change a
value: "new" takes a slot from zero to non-zero, "cleared" the reverse. This is the number that matters on
chains that price storage creation far above Ethereum.

| Call | Evaluator | Escrow | Token |
|---|---|---|---|
| `createJob` (client, on the escrow) | none | 6 new | none |
| `openJob` | 11 new, 2 changed | 3 new | none |
| `fund` (client, on the escrow) | 1 changed | 1 changed | 1 new, 2 cleared |
| `commit` (first / second) | 1 new / 1 new, 1 changed | none | none |
| `reveal` (first / second) | 2 new / 1 new, 2 changed | none | none |
| `finalize` (Passed, two payments) | 1 changed | 5 new, 2 changed, 2 cleared | 6 new, 5 changed, 3 cleared |

Whole agreed job: 16 new slots in the evaluator, 14 in the escrow, 7 in the token (the token figures
include first-time balances of two providers and the treasury, which a second job would not pay again;
"changed" counts every write, so a slot written twice in one call counts twice). The 11 new evaluator
slots of `openJob` are the redesign target: the escrow already holds budget, client and expiry.

Why `openJob` costs about 0.42M: it writes about eleven fresh storage slots of job data (about 242k at
22.1k each), makes three escrow writes through the seat (`setPayoutReceiver`, `setBudget`), reads the
whole escrow job including its description string, reads three standing prices, and emits one event. What
would cut it, largest first: do not store what the escrow already holds or what only the event needs
(`specHash`, `budget`, `client`): about three slots, 66k; pack each price as `uint96` next to its provider
address: three more slots, 66k; that is roughly 130k, about 30 percent, for a storage-layout change and a
price cap of 7.9e28 units. Not done: it is an optimisation, and the layout is now pinned.
`finalize` is dominated by the escrow: each payment is a `submitClaim` plus `approveClaim` with two token
transfers, and it grows with the description length (F-09).

Deployment gas (simulation of `script/Deploy.s.sol` on a local anvil, nothing broadcast): forge's estimate
for the whole script is 12,638,744, which includes its 30 percent safety margin; about 9.7M is actually
used, of which the escrow implementation is about 4.6M and the evaluator implementation about 3.7M. An
upgrade (`script/Upgrade.s.sol`) is one implementation deployment (about 3.7M execution gas) plus an
`upgradeToAndCall` of about 40k.

## 9. What this does not show

- No proof about the vendored escrow or OpenZeppelin. They are executed concretely by the tests, fuzzers and
  proofs, so the results hold for this exact escrow code (sha256 below) with zero escrow fees and a plain
  ERC-20. A different escrow version, an escrow upgrade or a non-standard token voids them.
- The upgrade key is a trust assumption, not something verified away. Whoever controls the owner address
  can replace the implementation and thereby take every funded, unexpired budget of this evaluator's jobs,
  deny any payment, and rewrite any stored state or reputation record (README, risk 8, and
  `test_Upgrade_MaliciousUpgradeTakesBudgetsInFlight`). The mainnet mitigation, a timelock in front of a
  multisig or KMS-held key, is NOT implemented. Every result in this report is about the implementation in
  this repository; an upgrade invalidates all of it until re-verified. Storage-layout compatibility of a
  future version is only guarded by the snapshot check and one V2 mock, not proved.
- The escrow admin is a second, independent trust assumption with the same reach over escrowed funds
  (pause, `emergencyWithdraw`, upgrade, fee, hook detach); see section 8.
- Symbolic execution is bounded. Halmos proofs are for the stated input ranges, one job, concrete
  addresses, deadlines and call order per outcome, loops unrolled 3 times, and Halmos' model of keccak256
  (no collisions). The state-machine proof is one symbolic step from twelve concrete states, not an
  induction over arbitrary storage. The symbolic proofs did not run with a reputation sink.
- Fuzzing is sampling. The stateful campaigns explored a few million calls with at most eight live jobs,
  six accounts, three hashes and two task classes; they cannot rule out a violation that needs a longer or
  rarer sequence.
- The reference model inside the harness was written by the same reviewer from the same SPEC; an error in
  my reading of the SPEC would be shared by the model and go unnoticed. The independent check is the client
  package's differential test against its own Python reference, which is outside this directory.
- No economic or game-theoretic analysis beyond the scenarios in section 8: collusion between providers,
  pricing strategy, the value of reputation, MEV and censorship costs are not modelled. No analysis of the
  off-chain parts (canonicalisation, provider adapters, ranking, audit sampling) or of key management.
- No gas-limit analysis on any specific chain, no L2-specific behaviour (sequencer timestamps, forced
  inclusion), no analysis of USDC's real blacklist and upgrade behaviour beyond the mocks.
- No external audit. One reviewer, one pass, with tools that have their own bugs.

Vendored files, sha256 (unchanged from the start of this work to the end):

```
c5db4bcdc89dce6cc53629a19fcbcb73e973bc07f83b07a730aa4712bdedb1e4  vendor/erc8183/ERC8183.sol
51e8dae2f2f0e34fa31a777edb67b45bd5d50a8bc341c605e4eaa5f4f3724209  vendor/erc8183/IDisburser.sol
2d7797c0b59e793092cf67db93ac9d715500372b144de3d12dbadca70b63d744  vendor/erc8183/IERC8183Hook.sol
40953fdb2ef029617b15a370dcbee145499b771b591b23caeffbc784a6d0af1c  vendor/erc8183/LICENSE
0991c55348039d6b6d2122e609556ffd5cf4627db6845b84d16738bd503b2c2f  vendor/erc8183/UPSTREAM.md
6279d86a275c6bd105eec5225a544ef39ad9304ea008005a5f8eafcb4a4cb423  vendor/erc8183/mocks/MockUSDC.sol
```

Final source: `src/AgreementEvaluator.sol` sha256
`1baabc2e48b21e7533d32e63f2ca189bfefce94738e52213130553821d449d32`. Its build (solc 0.8.28, optimizer 200,
cancun) has a deployed bytecode of 16,554 bytes (33,110 hex characters with the `0x` prefix), keccak256 of
the artifact `0x3634b40281f79d786bf83ecb433710c74f01402b73b0d36bb320a4646e15d616` (immutables zero).
