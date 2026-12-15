# Audit context: WorkSettlement

Context for an auditor, human or automated. `README.md` in this directory is the full protocol description;
this file says what to audit, what the contract must guarantee, what we already know is weak, and where we
would look first.

## Scope

| File | nSLOC | In scope |
|---|---:|---|
| `src/WorkSettlement.sol` | 827 | yes, the whole audit |
| `src/interfaces/ITIP20ChannelReserve.sol` | 114 | reference only; byte-identical copy of Tempo's interface |
| `script/Deploy.s.sol`, `script/Upgrade.s.sol` | 78, 104 | secondary: chain allowlist, upgrade checks |
| `test/`, `tools/` | | out of scope, useful as executable documentation |

nSLOC counts lines that are neither blank nor comment. Dependencies, unmodified: OpenZeppelin Contracts and
Contracts Upgradeable v5.6.1 (`UUPSUpgradeable`, `Ownable2StepUpgradeable`, `ERC1967Proxy`), copied into `lib/`
with forge-std. The older escrow-based contract in `../contracts` (`AgreementEvaluator`, 440 nSLOC) is
being retired and is not part of this audit.

Build and test, from `settlement/`: `forge build`, `forge test` (116 tests, 2 invariants),
`tools/storage-layout-diff.sh`. Solidity 0.8.28, `via_ir`, optimizer 200 runs, EVM version cancun. Runtime
size 19,585 bytes.

Deployed for testing only, Tempo testnet (chain 42431): proxy `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd`,
implementation `0xC1eEc25315D43D4Fb992CC45FAFFba5Dc4404089`. Nothing is on a mainnet. The intended mainnet is
Tempo (chain 4217) with the stablecoin OUSD as the payment token.

## What it is for

A caller wants an answer to a task that has one canonical answer. Two low-cost providers answer
independently; if their answer hashes are equal both are paid; otherwise an allowlisted trusted provider's
answer decides, and only it and the low-cost providers that matched it are paid. A fee is split between
caller and payee and accrues to a treasury. Everything except custody and final settlement is off-chain:
commit, reveal and the trusted answer are EIP-712 signatures that a relayer collects and submits, one job or
a batch per transaction. The relayer is not trusted with funds or outcomes.

Custody: the caller opens a channel on Tempo's enshrined payment-channel precompile (`TIP20ChannelReserve`,
`0x4D50500000000000000000000000000000000000`, TIP-1034) with this contract as payee. `pull` redeems a signed
cumulative voucher and credits what the contract actually received to the caller's internal balance. All
later movement is on an internal ledger (`credit[token][account]`); `withdraw` pays out.

## Properties that must hold

1. **Solvency.** For every token, the sum of all internal credits is at most the contract's token balance.
   `pull` and `deposit` credit the measured balance change, not the requested amount.
2. **Authorization.** A caller's credit decreases only by its own `withdraw`, or by settlement of a job whose
   `JobAuthorization` it signed, by at most `budget`, with each price at most its signed maximum and the fee
   rate at most `maxFeeBps`. Any other account's credit decreases only by its own `withdraw`.
3. **Once.** Each `(caller, nonce)` settles at most once, in any outcome, including across batches, across
   `settle` / `settleBatch` / `pullAndSettleBatch`, and across an upgrade.
4. **Pay on agreement.** A low-cost provider is paid only if (a) both revealed hashes are equal and nonzero,
   or (b) its revealed hash equals the hash signed by the job's trusted provider, who is allowlisted. The
   trusted provider is paid only when its answer is used.
5. **Binding.** Every paid provider's answer was fixed before it could learn the other answers, as far as
   signatures can show: each reveal opens a commitment and names the counterparty's commitment, and the
   trusted answer signs both commitments. No message of one job, role, chain or contract instance is usable
   in another.
6. **Fee arithmetic.** With `half = floor(price * feeBps / 20000)`: caller charged `price + half`, payee
   credited `price - half`, treasury credited `2 * half`. Credits moved in a settlement sum to zero.
7. **Time.** With T = `revealDeadline + trustedWindow`: a reveal may be claimed missing only from
   `revealDeadline`; a trusted answer is accepted before T, or after T only if posted on-chain before T;
   Unresolved only from T and only if no trusted answer is posted; nothing settles at or after `expiry`.
8. **Exit.** `withdraw`, `closeChannel`, `lock`, `postReveal` and `postTrustedAnswer` work while paused.
   A caller can always recover unlocked credit and the unvouched part of its channel deposit.
9. **Batch isolation.** In a non-strict batch a rejected job changes no state and does not affect the
   others; in a strict batch any rejection reverts the whole call.
10. **Upgrade safety.** Storage is one ERC-7201 namespace, append-only; `initialize` runs once; only the
    owner upgrades.

## Trust and accepted risks

These are known and accepted for now. Findings that only restate them are not useful; findings that show
they are worse than described are.

- The owner can upgrade the implementation and so take every credit; there is no timelock or multisig in
  the contract. The owner can also change the fee (0 to 2000 bps) between a provider's commit and
  settlement, change the treasury, the token allowlist and the trusted-provider allowlist, and pause new
  settlements.
- The trusted provider is trusted for the truth and for not leaking its answer before signing.
- Two colluding low-cost providers can agree on any answer. A relayer colluding with a provider before that
  provider commits can feed it an answer if the other parties break the off-chain rules in `README.md`.
- A caller's credit is one balance, not per-job escrow. `lock` stops withdrawal, but authorizations given to
  several relayers can exceed the credit; the last settlement is rejected with `InsufficientCredit`.
- Signatures carry no time. A provider that revealed, or a trusted provider that answered, must post its
  evidence on-chain before its deadline if the job is still unsettled (the watcher duty), or it can be
  settled around.
- The token issuer can blacklist or pause. A TIP-20 receive policy can divert a transfer without reverting;
  `withdraw` debits `amount` without checking what `to` received.
- Tokens sent directly to the contract are credited to nobody.
- Channels with a non-zero operator are refused by design.

## Where we would look first

1. `_settleOne` (about 160 lines): the outcome decision, which signatures are required in which case, and
   the evidence checks. A revealing provider's commit signature is deliberately not required; the argument
   is in `README.md` ("What the contract verifies"). Is it sound in every combination of revealed and not
   revealed, with and without a trusted answer?
2. Evidence: `postReveal`, `postTrustedAnswer`, `clearEvidence`, and how posted commitments interact with a
   settlement that uses different commitments for the same job. Can evidence be forged, front-run, cleared
   early, or used to block an honest settlement? Two bugs of this kind were found in review and fixed
   (`test/ReviewAttacks.t.sol`).
3. Time boundaries: every comparison at `revealDeadline`, T and `expiry`, including equality and the
   subtraction in the trusted-window check.
4. Signature validation `_validSignature`: ecrecover, EIP-2098 compact form, malleability, the EIP-1271
   path (a contract signer that changes its answer, or reenters), and the path through Tempo's signature
   verifier precompile `0x5165300000000000000000000000000000000000`. The precompile path is untested with a
   real non-secp256k1 signature.
5. The channel boundary: `pull`, `closeChannel`, `pullAndSettleBatch`, `_checkChannel`. Reentrancy through
   the reserve or token, a descriptor that does not belong to the payer credited, `captureAmount` handling
   on close, a `PullRejected` in a batch followed by settlements that assume the credit.
6. The packed result word in `JobSettled` and `decodeResult` (prices capped at 2^56 - 1), and other
   narrowing casts (`uint96` amounts).
7. The nonce bitmap and `lock` (range limits, extension only, interaction with `withdraw`).
8. Hand-written assembly in hashing (`_typedHash`, `_hashAuthorization`) against the EIP-712 encoding.
   `vectors.json` and `test/Vectors.t.sol` pin the digests to an independent implementation.
9. Upgrade from the first deployed version: `test/fixtures/WorkSettlementV1.sol` is that source. The old
   evidence mapping is kept in the layout and no longer read.

## Tempo differences that matter

- No native token: `msg.value` and `BALANCE` are zero; fees are paid in a stablecoin.
- TIP-20 tokens are precompiles (code is `0xef`), 6 decimals, with issuer policies (blacklist, pause,
  receive policies).
- A new storage slot costs about 250,000 gas and an update about 5,000; clearing a slot creates a storage
  credit. The contract is written to avoid new slots in the steady state; this is why state is packed and
  balances are an internal ledger.
- `PREVRANDAO` is zero. Per-transaction gas limit 30M.
- The testnet channel precompile does not implement `verifyVoucher`, although the interface lists it. The
  contract does not call it.

## What has been done so far

- 116 Foundry tests including two handler-based invariants (solvency; no unexplained credit decrease),
  attack reproductions, upgrade tests from the deployed version, and EIP-712 vectors.
- Behaviour of the channel precompile checked on Tempo's own nodes by simulation, and end to end with real
  transactions on testnet (`tools/e2e.sh`): single settle 89,653 gas, 35,729 per additional job in a batch.
- Not done: fuzzing beyond Foundry's, symbolic execution, mutation testing, any external review.
