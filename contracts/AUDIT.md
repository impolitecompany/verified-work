# Audit context: WorkSettlement

Context for an auditor, human or automated. `README.md` in this directory is the full protocol description;
this file says what to audit, what the contract must guarantee, what we already know is weak, and where we
would look first.

## Scope

| File | nSLOC | In scope |
|---|---:|---|
| `src/WorkSettlement.sol` | 1,016 | yes, the whole audit |
| `src/interfaces/ITIP20ChannelReserve.sol` | 114 | reference only; byte-identical copy of Tempo's interface |
| `script/Deploy.s.sol`, `script/Upgrade.s.sol` | 78, 127 | secondary: chain allowlist, upgrade checks, the totals migration |
| `test/`, `tools/` | | out of scope, useful as executable documentation |

nSLOC counts lines that are neither blank nor comment. Dependencies, unmodified: OpenZeppelin Contracts and
Contracts Upgradeable v5.6.1 (`UUPSUpgradeable`, `Ownable2StepUpgradeable`, `ERC1967Proxy`), copied into `lib/`
with forge-std. The older escrow-based contract (`AgreementEvaluator`, 440 nSLOC) is
retired and removed from the repository (it is in git history up to commit 34dc9b4); it is not part of this audit.

Build and test, from `contracts/`: `forge build`, `forge test` (194 tests, 2 invariants),
`tools/storage-layout-diff.sh`. Solidity 0.8.28, `via_ir`, optimizer 200 runs, EVM version cancun. Runtime
size 22,445 bytes (limit 24,576).

Deployed for testing only, Tempo testnet (chain 42431): proxy `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd`,
which runs the previous implementation `0xEC05BbC1b756977C25AD3f8974293ff237b65b7f` (source:
`test/fixtures/WorkSettlementV3.sol`: the same ladder without the flat fee and the deposit caps) until it is
upgraded to the source in scope. Nothing is on a mainnet. The intended mainnet is Tempo (chain 4217) with
6-decimal dollar stablecoins as payment tokens, at first unaudited with small balances; the deposit caps
exist for that period.

## What it is for

A caller wants an answer to a task that has one canonical answer. Two low-cost providers answer
independently; if their answer hashes are equal both are paid. Otherwise the job climbs a ladder: an
allowlisted mid provider, if the job names one, decides when its answer equals one of the two revealed
answers; failing that, an allowlisted trusted provider's answer decides alone. The provider that decided is
paid, and so is every other provider whose answer equals the final one. A percentage fee is split between
caller and payee, and a flat fee per job that pays anybody is charged to the caller; both accrue to a
treasury. Everything except custody and final settlement is off-chain: commits,
reveals and the mid and trusted answers are EIP-712 signatures that a relayer collects and submits, one job
or a batch per transaction. The relayer is not trusted with funds or outcomes.

Custody: the caller opens a channel on Tempo's enshrined payment-channel precompile (`TIP20ChannelReserve`,
`0x4D50500000000000000000000000000000000000`, TIP-1034) with this contract as payee. `pull` redeems a signed
cumulative voucher and credits what the contract actually received to the caller's internal balance. All
later movement is on an internal ledger (`credit[token][account]`); `withdraw` pays out.

## Properties that must hold

1. **Solvency.** For every token, `totalCredit(token)` equals the sum of all internal credits and is at
   most the contract's token balance. `pull`, `deposit` and `closeChannel` credit the measured balance
   change, not the requested amount. The total changes only there and in `withdraw`; settlement neither
   reads nor writes it. (On a proxy upgraded from a version without the total, it starts at the balance at
   the upgrade: at least the sum of credits, above it by any tokens ever sent directly. Then: sum of
   credits <= total <= balance.)
2. **Authorization.** A caller's credit decreases only by its own `withdraw`, or by settlement of a job whose
   `JobAuthorization` it signed, by at most `budget`, with each price at most its signed maximum, the fee
   rate at most `maxFeeBps` and the flat fee at most `maxFlatFee`. Any other account's credit decreases only by its own `withdraw`.
3. **Once.** Each `(caller, nonce)` settles at most once, in any outcome, including across batches, across
   `settle` / `settleBatch` / `pullAndSettleBatch`, and across an upgrade.
4. **Who decides.** The final answer of a settled job is: the common revealed hash (Agreed); else the hash
   signed by the job's allowlisted trusted provider, if the settlement presents one (Escalated); else the
   hash signed by the job's allowlisted mid provider, and only if it equals the revealed hash of A or B
   (MidDecided). Otherwise there is none (Unresolved) and nobody is paid. A job whose `midProvider` is zero
   accepts no mid answer.
5. **Who is paid.** The provider that decided, and each of A, B and the mid provider whose presented answer
   equals the final hash, each at most once and at most its signed maximum price. A provider whose answer
   differs from the final hash, or that did not reveal or answer, is never paid. Caller, A, B, mid and
   trusted are pairwise different.
6. **Binding.** Every paid provider's answer was fixed before it could learn the other answers, as far as
   signatures can show: each reveal opens a commitment and names the counterparty's commitment, and a mid or
   trusted answer signs both commitments. No message of one job, role, chain or contract instance is usable
   in another; in particular a `MidAnswer` is never accepted as a `TrustedAnswer` or the reverse.
7. **Fee arithmetic.** With `half = floor(price * feeBps / 20000)`: caller charged `price + half`, payee
   credited `price - half`, treasury credited `2 * half`. In addition the caller is charged, and the
   treasury credited, `flatFee` exactly once for a job that settles as Agreed, MidDecided or Escalated, and
   nothing for Unresolved. `flatFee <= MAX_FLAT_FEE` (10,000). Credits moved in a settlement sum to zero.
   In `JobSettled`, `fee` is the treasury's whole credit and `flatFee` its flat part.
8. **Time and evidence.** With T = `revealDeadline + trustedWindow`: a reveal may be claimed missing only
   from `revealDeadline`, and not if that reveal of that commitment is on record. For the mid answer and for
   the trusted answer alike, in every settlement that is not Agreed: the answer presented must be the answer
   on record, except that before T an answer may be presented while none is on record. Unresolved only from
   T. Hence: an answer on record cannot be left out or replaced by a settler; Unresolved is impossible while
   an answer that decides is on record; a mid provider that posted is paid exactly when its answer equals
   the final hash. Nothing settles and nothing is recorded at or after `expiry`.
9. **Exit.** `withdraw`, `closeChannel`, `lock`, `postReveal`, `postMidAnswer` and `postTrustedAnswer` work
   while paused. A caller can always recover unlocked credit and the unvouched part of its channel deposit,
   whatever the caps are: `withdraw` ignores them and a `closeChannel` that captures nothing new is not an
   inflow.
10. **Caps.** With a cap set (not zero), no inflow (`pull`, a pull of `pullAndSettleBatch`, `deposit`,
    `closeChannel` capture) of a non-zero amount leaves the credited account above `maxCreditPerAccount` or
    the token's total above `maxTotalPerToken`; a refused inflow moves no token and changes no state. The
    caps are never applied to credits from settlement or to `withdraw`: lowering a cap below what is held
    takes nothing from anybody and blocks no settlement of jobs that existing credit covers.
11. **Batch isolation.** In a non-strict batch a rejected job or a failed pull (one refused by a cap
    included) changes no state and does not affect the others; in a strict batch any of them reverts the
    whole call.
12. **Upgrade safety.** Storage is one ERC-7201 namespace, append-only (at the end of the struct or in the
    unused high bytes of the packed configuration slot); `initialize` runs once, `initializeTotals` once
    and only by the owner; only the owner upgrades. Credits, locks and used nonces survive an upgrade.

## Trust and accepted risks

These are known and accepted for now. Findings that only restate them are not useful; findings that show
they are worse than described are.

- The owner can upgrade the implementation and so take every credit; there is no timelock or multisig in
  the contract. The owner can also change the fee (0 to 2000 bps) between a provider's commit and
  settlement, change the flat fee (0 to 10,000 units) and the deposit caps, change the treasury, the token
  allowlist and the mid- and trusted-provider allowlists, and pause new settlements. A flat fee raised
  above a signed `maxFlatFee` stops that job from settling (also as Unresolved) until it is lowered.
- The caps bound inflows, not losses: they limit how much the contract can come to hold, not what a bug or
  an upgrade could take from it. The per-account cap is per address. Anybody can fill the total cap with
  their own deposit and keep other inflows out until the owner raises it. One pair of values serves every
  token, which assumes tokens of the same unit (6-decimal dollar tokens).
- A non-strict `pullAndSettleBatch` treats any failure of a pull as "skip", including one caused by the
  submitter (too little gas for the inner call); the voucher stays valid and anyone can pull it later.
- The trusted provider is trusted for the truth and for not leaking its answer before signing.
- The mid provider is trusted to answer independently. Its independence is not provable on-chain: a mid
  provider shown a reveal can copy it, so a mid provider together with one low-cost provider can decide any
  job that names them both, unless a trusted answer is presented. The allowlist is the control.
- Two colluding low-cost providers can agree on any answer. A relayer colluding with a provider before that
  provider commits can feed it an answer if the other parties break the off-chain rules in `README.md`.
- An answer that is not on record can be left out of a settlement. A settler that leaves out a mid answer
  that would have decided makes the caller pay the trusted provider instead and the mid provider go unpaid;
  one that leaves out a trusted answer leaves the job to a mid answer or, from T, to nothing. The provider
  that answered prevents this by posting before T (the watcher duty). The same holds for a reveal and
  `postReveal` before `revealDeadline`.
- The record of a mid or trusted answer is per job, not per pair of commitments. An allowlisted mid or
  trusted provider can therefore block every outcome except Agreed for a job that names it, by posting an
  answer over commitments no settlement can use; the job expires, nobody is charged. Removing the provider
  from the allowlist afterwards does not lift the record. A provider that signed two answers for one job
  lets whoever holds them choose which is posted; a later post replaces an earlier one until T.
- A caller's credit is one balance, not per-job escrow. `lock` stops withdrawal, but authorizations given to
  several relayers can exceed the credit; the last settlement is rejected with `InsufficientCredit`.
- An upgrade that changes a signed type or the domain version voids every open job. The operator must drain
  open jobs first; the contract cannot check it (`script/Upgrade.s.sol` header).
- The token issuer can blacklist or pause. A TIP-20 receive policy can divert a transfer without reverting;
  `withdraw` debits `amount` without checking what `to` received.
- Tokens sent directly to the contract are credited to nobody.
- Channels with a non-zero operator are refused by design.

## Where we would look first

1. `_settleOne` (about 150 lines) and its four numbered steps: the outcome decision, which signatures are
   required in which case, who is paid. Is the outcome right in every combination of {A, B revealed or not}
   x {mid provider named or not, mid answer presented or not, equal to A, to B, to neither} x {trusted
   answer presented or not}? A revealing provider's commit signature is deliberately not required; the
   argument is in `README.md` ("What the contract verifies").
2. Precedence. A trusted answer overrides a mid answer presented with it, and the `TrustedAnswer` does not
   sign the mid answer. Is there a sequence in which a settler gains by choosing which of two valid answers
   to present, beyond what "Trust and accepted risks" lists?
3. Evidence: `_checkEvidence`, `postReveal`, `postMidAnswer`, `postTrustedAnswer`, `_recordAnswer`,
   `clearEvidence`. Can evidence be forged, front-run, cleared early, or used to block an honest settlement
   by anyone other than the job's own allowlisted provider? Can an answer on record be left out, or an
   Unresolved settlement pass while a deciding answer is on record? `test/Ladder.t.sol` and
   `test/ReviewAttacks.t.sol` hold the attacks we tried.
4. Time boundaries: every comparison at `revealDeadline`, T and `expiry`, including equality and the
   subtraction in `_windowOver`.
5. The two answer types: same fields, different type hash (`_answerHash`). Any path where a mid signature is
   checked against the trusted type hash, the trusted allowlist stands in for the mid allowlist, or the
   reverse.
6. Signature validation `_validSignature`: ecrecover, EIP-2098 compact form, malleability, the EIP-1271
   path (a contract signer that changes its answer, or reenters), and the path through Tempo's signature
   verifier precompile `0x5165300000000000000000000000000000000000`. The precompile path is untested with a
   real non-secp256k1 signature.
7. The channel boundary: `pull`, `closeChannel`, `pullAndSettleBatch`, `pullForBatch`, `_pull`,
   `_checkChannel`. Reentrancy through the reserve or token, a descriptor that does not belong to the payer
   credited, `captureAmount` handling on close, a `PullRejected` in a batch followed by settlements that
   assume the credit. `pullForBatch` is external so that a non-strict batch can undo one pull after the
   reserve has moved tokens (`try this.pullForBatch`); it accepts only the contract itself as sender and
   runs inside the caller's reentrancy guard and after its pause check. Is there any way to reach it
   otherwise (delegatecall, the proxy, a callback)?
8. Caps and the total: `_creditInflow` is the only place where credit is created and the only place where
   the caps are read; `withdraw` is the only place where credit is destroyed. Any path that creates or
   destroys credit without moving `totalCredit`, any inflow that bypasses the caps, any way a cap blocks a
   withdrawal or a settlement. `initializeTotals` (`reinitializer(2)`): on a proxy deployed with this
   version the owner can still call it once; it sets the total to the balance, which can only raise it.
9. The flat fee in `_settleOne` step 3: charged once whatever the number of payees, never for Unresolved,
   inside `budget`, and within the 60-bit `fee` field of the result word.
10. The packed result word in `JobSettled` and `decodeResult` (prices capped at 2^56 - 1, up to three payees
    and their fees plus the flat fee in 60-bit fields), `paidMid` and `flatFee` beside it, and other
    narrowing casts (`uint16`, `uint96`, `uint128`, `uint208`).
11. The nonce bitmap and `lock` (range limits, extension only, interaction with `withdraw`).
12. Hand-written assembly in hashing (`_typedHash`, `_hashAuthorization`: eighteen words copied from
    calldata) against the EIP-712 encoding. `vectors.json` and `test/Vectors.t.sol` pin the type hashes and
    digests to an independent implementation.
13. Upgrade from the deployed implementation: `test/fixtures/WorkSettlementV3.sol` is its source (runtime
    code checked equal to the testnet implementation, immutables masked) and `test/UpgradeScript.t.sol`
    upgrades from it through `script/Upgrade.s.sol`, which calls `initializeTotals` in the same
    transaction. Without that call every `withdraw` would revert (the total starts at zero); a token missing
    from the list has that problem. `flatFee` was added inside the packed configuration slot (bytes 27 and
    28, zero on the proxy). Slot 5 of the storage struct (`deprecatedEvidence`) is kept and no longer read.

## Tempo differences that matter

- No native token: `msg.value` and `BALANCE` are zero; fees are paid in a stablecoin.
- TIP-20 tokens are precompiles (code is `0xef`), 6 decimals, with issuer policies (blacklist, pause,
  receive policies).
- A new storage slot costs about 250,000 gas and an update about 5,000; clearing a slot creates a storage
  credit. The contract is written to avoid new slots in the steady state; this is why state is packed and
  balances are an internal ledger.
- `PREVRANDAO` is zero. Per-transaction gas limit 30M; deploying the implementation takes 23.8M.
- The testnet channel precompile does not implement `verifyVoucher`, although the interface lists it. The
  contract does not call it.

## What has been done so far

- 194 Foundry tests including two handler-based invariants (solvency with `totalCredit` equal to the sum of
  credits; no unexplained credit decrease, no inflow accepted above a cap or refused within the caps, no
  change of the total by settlement; the handler drives jobs with and without a mid provider while the
  owner moves the flat fee and the caps), attack reproductions, an upgrade from the deployed implementation,
  and EIP-712 vectors for four jobs.
- Behaviour on Tempo's own nodes by `eth_simulateV1` (`tools/tempo_sim.py`: every outcome, every evidence
  rejection, the channel precompile), and every transaction of the end-to-end script executed in simulation
  (`tools/e2e_verify.py`). Steady agreed settle 91,809 gas, 38,464 per additional job in a batch,
  mid-decided 106,076, full escalation 114,300; settlement does not touch the caps or the total (same gas
  with caps set), a later pull costs 89,320, a withdrawal 61,736.
- Not done: the end-to-end script with real transactions against this source (the testnet proxy is not yet
  upgraded), fuzzing beyond Foundry's, symbolic execution, mutation testing, any external review.
