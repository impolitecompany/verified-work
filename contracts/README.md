# WorkSettlement

Settlement for the verified-work market on Tempo. Custody and caller payments run on Tempo's enshrined MPP
payment channel (the `TIP20ChannelReserve` precompile, TIP-1034). Commit and reveal happen off-chain as
EIP-712 signatures; one transaction (or one entry of a batch) settles a whole job, including the
three-rung ladder: two low-cost providers, an optional mid provider, a trusted provider.

Status: not audited; `AUDIT.md` is the context for an auditor. 194 tests locally; measured on Tempo's
own nodes with `eth_simulateV1`. The testnet proxy in `deployments/42431.json` runs this source
(implementation `0x1E238022F568eFc79a1e51195C94952C338c7Fb2`, domain version `3`); "Upgrade note" records
what that upgrade changed.

## Message flow

```
caller                    relayer                providers A, B        mid provider     trusted provider   chain
  | open(payee = WorkSettlement, deposit) ------------------------------------------------------------> reserve
  | Voucher(channelId, cumulativeAmount) -->|
  |                                         | pull(descriptor, amount, voucherSig) -------------------> credit[caller] += received
  | lock(token, until >= expiry) -------------------------------------------------------------------> (caller cannot withdraw)
  | JobAuthorization (signed) ------------->| ----------> A, B
  |                                         | <---------- ProviderCommit (signed) from A and from B
  |                                         | ----------> each provider gets the other's signed commit
  |                                         | <---------- ProviderReveal (signed, names the other's commitment)
  |                                         |   rung 1: both reveals equal -> settle as Agreed
  |                                         |   rung 2, if the job names a mid provider:
  |                                         | --------------------------------> both signed commits
  |                                         | <-------------------------------- MidAnswer (signs both commitments)
  |                                         |           equals a revealed answer -> settle as MidDecided
  |                                         |   rung 3, otherwise:
  |                                         | -------------------------------------------------> both signed commits
  |                                         | <------------------------------------------------- TrustedAnswer (signs both commitments)
  |                                         |           settle as Escalated (carrying the mid answer too)
  |                                         | settleBatch([...]) -----------------------------------> credits move, JobSettled
  |                                   providers: withdraw(token, amount, to) -----------------------> tokens out
  | closeChannel(...) or reserve.requestClose + withdraw --------------------------------------------> unvouched deposit back
```

Messages (EIP-712 domain: name `WorkSettlement`, version `3`, chainId, verifyingContract = the proxy):

- `JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,address
  midProvider,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,uint256
  maxPriceB,uint256 maxPriceMid,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 maxFlatFee,uint256
  budget,uint256 revealDeadline,uint256 expiry)`. Its struct hash is the `jobKey`. `midProvider = 0` (with
  `maxPriceMid = 0`) means the job has no middle rung. `maxFlatFee` is the most the caller accepts as the
  flat per-job fee, in token units.
- `ProviderCommit(bytes32 jobKey,address provider,uint256 price,bytes32 commitment)`, with
  `commitment = keccak256(jobKey ++ provider ++ answerHash ++ salt)`.
- `ProviderReveal(bytes32 jobKey,address provider,uint256 price,bytes32 answerHash,bytes32 salt,bytes32
  counterpartyCommitment)`.
- `MidAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)`.
- `TrustedAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)`.
  Same fields as `MidAnswer`, another type hash: neither can be used as the other.

`vectors.json` has the type hashes and, for four jobs (mid-decided, escalated past a mid answer, no mid
provider, agreed with a flat fee of 2,500 units), typed data, digests and signatures of every message
(anvil keys 0..5), and the expected event amounts. `test/Vectors.t.sol` checks the file against the
contract and settles each job from the file alone, with the contract's flat fee set to the job's
`contractFlatFee`.

## Outcomes

The settlement presents what exists; the highest rung present decides.

| # | Presented | Outcome | Final answer | Paid |
|---|---|---|---|---|
| 1 | both reveals, equal (no mid or trusted answer may be presented) | `Agreed` (0) | the common answer | A and B |
| 2 | otherwise, a trusted answer | `Escalated` (1) | the trusted answer | trusted; A, B and mid if their answer equals it |
| 3 | otherwise, a mid answer equal to the revealed answer of A or B | `MidDecided` (3) | the mid answer | mid; A or B, whichever equals it |
| 4 | otherwise, from T on | `Unresolved` (2) | none | nobody; the nonce is consumed |

- A mid provider never decides alone: its answer counts only when a low-cost provider committed to the same
  answer. A mid answer equal to the commitment of a provider that did not reveal decides nothing.
- A trusted answer overrides a mid answer presented with it; the mid provider is then paid only if the two
  are equal. This is why rung 2 of the table is the trusted provider and not the mid provider: if a matching
  mid answer won over a trusted answer, a settler holding both could choose the winner, and a trusted answer
  that reached the chain could go unpaid.
- A reveal may be claimed missing only from `revealDeadline`; nothing settles from `expiry`.
- Money: each payee costs the caller `price + half` and nets `price - half`, with
  `half = floor(price * feeBps / 20000)`; the treasury gets `2 * half`. A job that pays anybody (Agreed,
  MidDecided, Escalated) also costs the caller the **flat fee** once: `flatFee()` token units, credited to
  the treasury, whatever the number of payees. Unresolved costs nothing. Each price is within its
  `maxPrice*`, the sum of the charges, flat fee included, within `budget`, `feeBps <= maxFeeBps` and
  `flatFee <= maxFlatFee` (else `FeeAboveMax` / `FlatFeeAboveMax`, also for a job that would end
  Unresolved). A budget that covers the worst case is `maxFlatFee` plus `sum(maxPrice + half)` over the
  trusted provider, the mid provider and one low-cost provider, or over the two low-cost providers,
  whichever is larger.
- The flat fee is one owner-set value for all tokens (`setFlatFee`, at most `MAX_FLAT_FEE` = 10,000 units,
  which is 0.01 USD of a 6-decimal dollar token; initially 0). It exists because the percentage fee of a
  small job does not cover the relayer's gas: at 200 bps a 0.003 USD job yields 0.00006 USD, and settling
  it costs 0.000023 (batched, base fee at the floor) to 0.0011 USD (single, at the cap).
- Caller, A, B, mid (if not zero) and trusted are pairwise different addresses.
- Mid and trusted providers are on two separate owner-managed allowlists (`setMidProvider`,
  `setTrustedProvider`), checked when an answer is used or posted. Without an allowlist a caller could name
  a mid provider it controls and side with either honest low-cost provider to deny the other its pay. The
  lists are separate because the powers differ: a mid provider decides only together with a low-cost
  provider, a trusted provider decides alone, so being accepted as the first must not make an address
  acceptable as the second.

## Time and evidence

One window for both answers. It ends at T = `revealDeadline + trustedWindow`. "On record" means posted before
T with `postMidAnswer` / `postTrustedAnswer` (anyone holding the signed answer may post it).

| What a settlement does | Allowed when | Rejected with |
|---|---|---|
| settles as Agreed | any time before `expiry`; records are ignored | |
| claims a reveal is missing | from `revealDeadline`, and not if that reveal of that commitment was posted (`postReveal`, before `revealDeadline`) | `RevealDeadlineNotReached`, `EvidenceContradicts` |
| presents a mid / trusted answer | before T: always. From T: only the one on record | `MidAnswerLate`, `TrustedAnswerLate` |
| presents another answer than the one on record | never | `MidAnswerPosted`, `TrustedAnswerPosted` |
| leaves out a mid / trusted answer | only if none is on record | `MidAnswerPosted`, `TrustedAnswerPosted` |
| settles as MidDecided | no trusted answer on record (follows from the row above) | `TrustedAnswerPosted` |
| settles as Unresolved | from T; no trusted answer on record; the mid answer on record, if any, is presented and equals no revealed answer | `TrustedWindowNotOver`, the two above |
| anything | never from `expiry` | `Expired` |
| `postMidAnswer`, `postTrustedAnswer` | before T and before `expiry`; provider allowlisted; nonce unused | `TrustedWindowPassed`, `InvalidEvidence` |

Rows 3 to 5 are one rule, applied to the mid answer and to the trusted answer alike in every settlement that
is not Agreed: the answer presented and the answer on record must be the same, except that before T an
answer may be presented while none is on record. What follows from it:

- **An answer on record is always presented.** A posted trusted answer decides. A posted mid answer decides
  unless a trusted answer does, and a mid provider that posted is paid exactly when its answer equals the
  final one. Unresolved is impossible while an answer that decides is on record.
- **At T the record is final.** An answer first shown after T is rejected, so there is no instant at which
  a settler can choose between that answer and "no answer".
- **An answer that is not on record can be left out.** The contract cannot tell a withheld answer from one
  that was never made. Leaving out a mid answer that would have decided sends the job to the trusted
  provider: the caller pays more (within its budget, to a provider it named), the mid provider is not paid.
  Leaving out a trusted answer after a mid answer that matched nothing leads, from T, to Unresolved. In both
  cases the provider that answered prevents it by posting; that costs one transaction and is needed only
  when the relayer did not settle.
- **The record is per job, not per pair of commitments.** A posted answer over commitments that no
  settlement can use blocks every outcome except Agreed, and the job expires unsettled; nobody is charged.
  Only the job's allowlisted mid or trusted provider can do that, and removing it from the allowlist
  afterwards does not lift the record. A later valid post replaces an earlier one while the window is open.
- The trusted answer does not sign the mid answer. It need not: the trusted answer wins whenever it is
  presented, so no order between the two is left for a settler to exploit.

**Watcher duty.** Signatures carry no time; the contract can only honour what reached the chain.

- A provider that revealed and sees no `JobSettled`: call `postReveal` before `revealDeadline`.
- A mid or trusted provider that answered and sees no `JobSettled`: call `postMidAnswer` /
  `postTrustedAnswer` before T.
- Margin: the transaction must be included strictly before the deadline's timestamp. Act when the job is
  still unsettled at the deadline minus at least one minute and a few percent of the window (with a 3600 s
  window: five minutes is comfortable). Each post costs about 305,000 gas (one new slot), $0.00018 at the
  floor and $0.0037 at the cap.
- A party that does not can be settled around: unpaid, while the caller keeps the answer. A mid provider is
  paid only together with a low-cost provider, so it also depends on that provider's reveal being presented
  or posted.

Unresolved is open to any sender, the caller included. An unresolved job and an expired job move the same
money, a caller needs only one colluding provider to get around a restriction, and the relayer needs the
path to record failures to reveal or to answer. What protects the honest parties is the evidence, not who
may submit.

## Deposit caps

For the period before an audit the owner can bound what the contract holds (`setCaps(maxCreditPerAccount,
maxTotalPerToken)`, token units, zero = no cap, both initially zero; the same two values apply to every
token).

- An **inflow** is refused if it would take the credit of the account it is for above
  `maxCreditPerAccount`, or the sum of all credits of that token (`totalCredit(token)`) above
  `maxTotalPerToken`. Inflows are `pull`, each pull of `pullAndSettleBatch`, `deposit`, and what
  `closeChannel` captures above the amount already pulled. An inflow of zero is never refused.
- `pull`, `deposit` and `closeChannel` revert with `AccountCapExceeded(cap, wouldBe)` or
  `TotalCapExceeded(cap, wouldBe)`; nothing moves, the channel is untouched. A strict `pullAndSettleBatch`
  reverts the same way. A non-strict one emits `PullRejected` for that pull and goes on: the other pulls
  and every job that existing credit covers still settle.
- **A voucher cannot be pulled in part**: it is cumulative and the reserve redeems it whole. A caller whose
  voucher does not fit signs one for a smaller cumulative amount (room = cap minus current credit; the
  amount pulled is the voucher minus what the channel has already settled). The refused voucher stays valid
  and can be pulled later, when credit was spent or withdrawn.
- The caps are **never applied to settlement or to `withdraw`**. Providers and the treasury are credited
  without limit, and a cap lowered below what is held only stops new inflows: existing credit keeps paying
  for jobs and can be withdrawn. A caller can always leave: `closeChannel` with `captureAmount` equal to
  what was pulled brings nothing in, and the reserve's own `requestClose` + `withdraw` needs nobody.
- `totalCredit(token)` is a running sum, changed only where tokens enter or leave (`pull`, `deposit`,
  `closeChannel` capture, `withdraw`); settlement moves credit between accounts and does not read or write
  it. `totalCredit == sum of credits <= token balance` (tokens sent directly are in the balance only).
- What the caps are not: the per-account cap limits one address, not one person; the bound that matters
  for the contract's exposure is the total. Anybody can fill the total with a deposit of their own and so
  keep others' inflows out until the owner raises it; no credit is at risk from that.

## What the contract verifies, and what it leaves to the parties

On-chain, per job: the caller's signature; for each low-cost provider either its reveal signature (the
contract recomputes its commitment from the opening) or, if it did not reveal, its commit signature; that
each reveal names the other provider's commitment; and, for each answer presented, the mid or trusted
provider's signature over both commitments and its allowlisting.

Off-chain rules the parties must follow to be safe:

1. A provider reveals only after it holds the counterparty's **signed** commit, and names that commitment.
2. A mid or trusted provider answers only after it holds both signed commits, and signs both commitments.
   A mid provider is given the commits, not the reveals.
3. Before working, a provider checks that the caller's credit covers all its outstanding budgets, that
   `lockedUntil(token, caller) >= expiry`, that `isTrustedProvider(trusted)` and, for a job with a mid
   provider, `isMidProvider(mid)` are true, and that the current `feeBps` is one it accepts. (The flat fee is the
   caller's cost only; it never reduces what a provider nets.)
4. The caller signs vouchers only up to what it is ready to have at stake.

A revealed provider's commit signature is not required on-chain because it adds nothing: the reveal is
signed by the same key and opens exactly the commitment that the counterparty's reveal and the mid and
trusted answers name.

Collusion that signatures cannot remove, because a signature has no timestamp: (a) a mid or trusted provider
that colludes can leak its answer before signing, or copy a low-cost answer it was shown; (b) a mid provider
together with one low-cost provider can decide any job that names them both, up to their maximum prices,
unless a trusted answer is presented; (c) two colluding low-cost providers can agree on any answer; (d) the
relayer plus a provider can discard a run and start a new job (a new nonce, signed by the caller).

## Trust

| Party | Trusted for | Not trusted for |
|---|---|---|
| Relayer | liveness, ordering, forwarding messages, giving both rungs the same commitments, off-chain accounting of the caller's concurrent budgets | cannot forge any outcome, cannot move funds except as the signatures say, cannot leave out an answer that is on record |
| Caller | nothing after `lock`; before it, may withdraw credit | cannot be charged above `budget` per job or outside its nonces |
| Mid provider | an independent answer; not copying a reveal; not posting answers over unusable commitments | decides only with a low-cost provider; cannot be paid above `maxPriceMid`; only an allowlisted one counts |
| Trusted provider | the truth in escalations; not leaking its answer before signing | cannot be paid above `maxPriceTrusted`; only an allowlisted one counts |
| Owner | upgrades (UUPS, two-step ownership), fee up to 20%, flat fee up to 10,000 units per job, deposit caps, treasury, the three allowlists, pause | pause and caps never block `withdraw`, a `closeChannel` that captures nothing new, `lock`, `postReveal`, `postMidAnswer`, `postTrustedAnswer`; cannot charge a job above the `maxFeeBps`, `maxFlatFee` and `budget` its caller signed |
| Token (TIP-20) | not blacklisting or pausing the contract or the recipients | |

## What MPP gives, and what it does not

Gives: custody of the caller's deposit in a precompile; `open` needs no approval; a single signed voucher
moves any amount; the caller can always leave (`closeChannel` at once through this contract, or
`requestClose` then `withdraw` on the reserve after 900 s, during which pulls still work); re-opening is
cheap (56k) because the close leaves a storage credit.

Does not give: any link between a voucher and a job. A voucher is an unconditional payment to the payee.
So the voucher is not the caller's exposure to the providers but to this contract: once pulled, the amount is
the caller's internal credit, and only a signed `JobAuthorization` moves it further. Exposure window: between
a voucher's signature and the caller's withdrawal the vouched amount sits in an upgradeable contract; it is
at risk from an upgrade, not from the relayer or providers. A channel also has one payee, so paying providers
directly from the channel is impossible; that is why there is an internal ledger.

Channels with a non-zero `operator` are refused: the operator could settle on the reserve directly and the
tokens would arrive without being credited.

## What is not on-chain

- Data availability and timing proofs: commits and reveals are not on-chain, so "committed before" is
  attested by counter-signatures, not by block order. `postReveal`, `postMidAnswer` and `postTrustedAnswer`
  are the fallback: the data is in the event, so anyone can then build the settlement.
- Per-job escrow: credit is one balance per caller. The self-imposed `lock` stops withdrawal, but two
  relayers given authorizations over the same credit could overspend it; whoever settles last gets
  `InsufficientCredit`.
- Liveness without the relayer: anyone holding the signatures can settle (settlement is permissionless),
  but the providers must have them. Providers should keep every signature they see.

## Interface for a relayer

Struct field order (ABI tuple order):

- `JobAuthorization`: `caller, nonce, token, providerA, providerB, midProvider, trustedProvider, taskClass,
  specHash, maxPriceA, maxPriceB, maxPriceMid, maxPriceTrusted, maxFeeBps, maxFlatFee, budget,
  revealDeadline, expiry` (18 words).
- `Settlement`: `auth, priceA, answerHashA, saltA, commitmentA, priceB, answerHashB, saltB, commitmentB,
  priceMid, midHash, priceTrusted, trustedHash, callerSig, sigA, sigB, midSig, trustedSig`. A zero
  `answerHashX` means X did not reveal (then `commitmentX` and X's commit signature are given); a zero
  `midHash` / `trustedHash` means no such answer (price 0, empty signature).

Functions: `settle(Settlement)`, `settleBatch(Settlement[], bool strict)`,
`pullAndSettleBatch(PullRequest[], Settlement[], bool strict)`, `pull`, `deposit`, `withdraw`, `lock`,
`closeChannel`, `postReveal(auth, price, answerHash, salt, counterpartyPrice, counterpartyCommitment,
revealSig, commitSig, counterpartyCommitSig)`, `postMidAnswer(auth, price, commitmentA, commitmentB,
answerHash, midSig)`, `postTrustedAnswer(auth, price, commitmentA, commitmentB, answerHash, trustedSig)`,
`clearEvidence(auth)`. Views: `hashJobAuthorization`, `authorizationDigest`, `commitmentOf`, `commitDigest`,
`revealDigest`, `midDigest`, `trustedDigest`, `domainSeparator`, `postedEvidence(jobKey) -> (commitmentA,
commitmentB, midAnswer, trustedAnswer)`, `isMidProvider`, `isTrustedProvider`, `isTokenAllowed`,
`isNonceUsed`, `nonceBitmap`, `creditOf`, `lockedUntil`, `decodeResult`, `feeBps`, `flatFee`,
`maxCreditPerAccount`, `maxTotalPerToken`, `totalCredit(token)`. Owner: `setFlatFee(units)`,
`setCaps(maxCreditPerAccount, maxTotalPerToken)`. `pullForBatch` is the contract's call to itself inside a
non-strict `pullAndSettleBatch` and reverts with `OnlySelf` for everybody else.

Before signing or forwarding a job a relayer reads `flatFee()` and sets `maxFlatFee >= flatFee` and a
`budget` that includes it; before pulling it compares the voucher with the caps (above).

Event, the only per-job record:

```
JobSettled(bytes32 indexed jobKey, address indexed caller, address token, address providerA,
           address providerB, address midProvider, address trustedProvider, bytes32 taskClass,
           bytes32 specHash, bytes32 finalHash, uint256 result, uint256 paidMid, uint256 flatFee)
result = outcome (bits 0..7) | flags (8..15) | paidA (16..75) | paidB (76..135) | paidTrusted (136..195) | fee (196..255)
fee:     everything credited to the treasury for the job, the flat fee included
flatFee: the flat part of `fee` (0 for Unresolved); the percentage fees are fee - flatFee
flags:   1 A revealed, 2 B revealed, 4 A matched the final answer, 8 B matched,
         16 the settlement carried a mid answer, 32 the mid answer matched
```

`decodeResult(result)` unpacks the word; the caller was charged `paidA + paidB + paidMid + paidTrusted + fee`.
Reputation records `(provider, taskClass, paid, matchedFinal)` per outcome:

| Outcome | A, B | Mid provider | Trusted provider |
|---|---|---|---|
| Agreed | (true, true) each | none (not asked) | none (not asked) |
| MidDecided | (matched, matched) | (true, true) | none (not asked) |
| Escalated | (matched, matched) | (matched, matched) if flag 16, else none | (true, true) |
| Unresolved | (false, false) if it did not reveal, else none | none | (false, false) |

"none" means the chain cannot judge: either the party was not asked, or nobody ruled on its answer.

`Reason` values in `SettlementRejected(jobKey, reason)` and `JobRejected`: 0 None, 1 Expired,
2 PartiesNotDistinct, 3 FeeAboveMax, 4 UnneededTrustedAnswer, 5 RevealDeadlineNotReached,
6 TrustedWindowNotOver, 7 PriceAboveMax, 8 BadCallerSignature, 9 ZeroCommitment, 10 BadSignatureA,
11 BadSignatureB, 12 TrustedProviderNotAllowed, 13 BadTrustedSignature, 14 OverBudget, 15 NonceUsed,
16 InsufficientCredit, 17 EvidenceContradicts, 18 TrustedAnswerLate, 19 TrustedAnswerPosted,
20 UnneededMidAnswer, 21 NoMidProvider, 22 MidProviderNotAllowed, 23 BadMidSignature, 24 MidAnswerLate,
25 MidAnswerPosted, 26 FlatFeeAboveMax. Checks run in this order: time, parties and fees; outcome; prices; signatures and
allowlists; budget; nonce; evidence; credit.

## Gas

Measured on Tempo's node (testnet 42431, client tempo/v1.19.4) with `eth_simulateV1`, one call per block,
contract deployed inside the simulation. USD = gas x base fee / 1e18, at the floor (0.6 gwei) and at the cap
(12 gwei). Full output: `gas/`. Local numbers are from `forge test --match-contract GasTest --isolate -vv`
(mock token and mock reserve). Jobs in the first block of rows name no mid provider; the flat fee is zero
and the caps are off unless a row says otherwise. Mainnet 4217 gave the same numbers within 0.1% for every
settlement row; rows that call the token or the reserve differ by a constant (6,400 more per token
transfer), and three rows that create a slot were about 240,000 cheaper there than on testnet in this run
(`pull, first`, the first withdrawal to a new holder, an `approve`), which we have not explained: use the
testnet figures as the upper ones.

| Call | Local gas | Tempo gas | USD floor | USD cap |
|---|---:|---:|---:|---:|
| channel open, first / re-open with storage credit | n/a | 294,761 / 56,161 | 0.000177 / 0.000034 | 0.00354 / 0.00067 |
| pull, first ever of a token (3 new slots) / later | 97,883 (later) | 835,220 / 89,320 | 0.000501 / 0.000054 | 0.01002 / 0.00107 |
| settle, agreed, first job of fresh parties (4 new slots) | n/a | 1,083,005 | 0.000650 | 0.01300 |
| **settle, agreed, steady state** | 91,905 | **91,809** | 0.000055 | 0.00110 |
| settle, agreed, EIP-2098 signatures | | 91,692 | 0.000055 | 0.00110 |
| settle, escalated, trusted matches A | 103,241 | 103,177 | 0.000062 | 0.00124 |
| settle, escalated, B did not reveal | | 104,507 | 0.000063 | 0.00125 |
| settle, escalated after the window with the posted answer | | 107,430 | 0.000064 | 0.00129 |
| settle, unresolved | | 72,563 | 0.000044 | 0.00087 |
| settle, first nonce of a new bitmap word (every 256 jobs) | | 341,085 | 0.000205 | 0.00409 |
| settleBatch 1 / 10 / 50 agreed | 93,028 / 438,237 / 1,981,523 | 92,918 / 436,875 / 1,975,445 | 0.000056 / 0.000262 / 0.001185 | 0.00112 / 0.00524 / 0.02370 |
| **batch marginal per agreed job** | 38,582 | **38,464** | 0.000023 | 0.00046 |
| settleBatch 10 escalated | 533,026 | 531,992 | 0.000319 | 0.00638 |
| pullAndSettleBatch, 1 voucher + 10 jobs | 501,797 | 492,026 | 0.000295 | 0.00591 |
| *jobs that name a mid provider* | | | | |
| settle, agreed (mid not asked) | 92,405 | 92,317 | 0.000055 | 0.00111 |
| **settle, mid-decided, steady state** | 106,218 | **106,076** | 0.000064 | 0.00127 |
| settle, mid-decided, B did not reveal | | 107,416 | 0.000064 | 0.00129 |
| **settle, full escalation: mid matches neither, trusted matches A** | 114,488 | **114,300** | 0.000069 | 0.00137 |
| settle, full escalation: mid, trusted and A equal (three payees) | 119,930 | 119,822 | 0.000072 | 0.00144 |
| settle, escalated without a mid answer | | 105,841 | 0.000064 | 0.00127 |
| settle, unresolved | | 75,317 | 0.000045 | 0.00090 |
| settleBatch 10 mid-decided / 10 full escalations | | 561,426 / 625,984 | 0.000337 / 0.000376 | 0.00674 / 0.00751 |
| *flat fee and caps* | | | | |
| settle, agreed, flat fee 0 / 2,500 (consecutive rows) | 91,917 (2,500) | 91,807 / 91,797 | 0.000055 | 0.00110 |
| settleBatch 10 / 50 agreed, flat fee 2,500 | | 436,833 / 1,975,351 | 0.000262 / 0.001185 | 0.00524 / 0.02370 |
| settle, agreed, caps set far below the credits | 91,929 | 91,819 | 0.000055 | 0.00110 |
| pull, later, both caps set and not binding | | 89,366 | 0.000054 | 0.00107 |
| pullAndSettleBatch non-strict, 1 voucher refused by a cap + 10 jobs | | 493,906 | 0.000296 | 0.00593 |
| deposit (after approve) | 78,668 | 78,957 | 0.000047 | 0.00095 |
| setFlatFee / setCaps (first: new slot) / setCaps (later) | | 35,026 / 284,579 / 35,279 | 0.000021 / 0.000171 / 0.000021 | 0.00042 / 0.00341 / 0.00042 |
| *other* | | | | |
| postMidAnswer / postTrustedAnswer / postReveal (one new slot each) | | 304,918 / 304,243 / 312,906 | 0.000183 / 0.000183 / 0.000188 | 0.00366 / 0.00365 / 0.00376 |
| withdraw, to existing holder / all credit / to a new holder | 67,291 / 84,391 (new holder) | 61,736 / 66,648 / 311,036 | 0.000037 / 0.000040 / 0.000187 | 0.00074 / 0.00080 / 0.00373 |
| closeChannel | 92,789 | 79,428 | 0.000048 | 0.00095 |
| lock | 34,041 | 33,921 | 0.000020 | 0.00041 |
| deploy implementation / proxy + initialize | | 23,839,371 / 1,636,006 | 0.0143 / 0.00098 | 0.286 / 0.0196 |

A first payment to a party creates its credit slot: about 250,000 gas more, once (mid-decided, first for the
mid provider: 355,354). Tempo charges about 250,000 gas for every new storage slot and 271,000 for the first
transaction of a new account; the mock chain does not, so local "first" numbers are not comparable.

Against the implementation the testnet proxy runs today (same measurement, flat fee zero, caps off):

| Call | Before | Now | Change | Why |
|---|---:|---:|---:|---|
| settle, agreed, steady state | 91,918 | 91,809 | -109 | see below |
| settle, mid-decided, steady state | 106,207 | 106,076 | -131 | |
| settle, full escalation | 114,533 | 114,300 | -233 | |
| settleBatch 10 agreed | 431,314 | 436,875 | +5,561 | +556 per job |
| settleBatch 50 agreed | 1,946,593 | 1,975,445 | +28,852 | +577 per job |
| batch marginal per agreed job | 37,882 | 38,464 | +582 | |
| pull, later | 81,358 | 89,320 | +7,962 | reads the caps (1 slot), reads and writes the total (1 slot) |
| pull, first ever of a token | 579,958 | 835,220 | +255,262 | creates the token's total slot, once per token |
| deposit | 71,273 | 78,957 | +7,684 | as pull |
| withdraw (each kind) | 56,545 / 61,457 / 305,845 | 61,736 / 66,648 / 311,036 | +5,191 | reads and writes the total |
| closeChannel, capture = pulled | 79,407 | 79,428 | +21 | no inflow: caps and total untouched |
| pullAndSettleBatch, 1 voucher + 10 jobs | 479,611 | 492,026 | +12,415 | the pull +7,962, ten jobs |
| deploy implementation | 22,862,854 | 23,839,371 | +976,517 | 961 more bytes |

Settlement gained no storage access: the flat fee lives in the configuration slot that every settlement
already loads, and it is added to the treasury credit that is written anyway; the caps and the total are
not touched. The rows show it: an agreed settle costs 91,807 with the flat fee off and 91,797 with it on,
91,809 with the caps off and 91,819 with them set. Differences of this size are noise (signatures and
hashes differ from job to job, and with them the count of zero bytes in the calldata; the same row moves
by up to 70 gas between two runs); a storage write would be 2,900 to 5,000. What a job does pay for is one
more signed word (32 bytes of calldata and of hashing) and one more event word, about 450 gas by the
schedule; the batch rows show it (+556 to +577 per job). The single `settle` rows went down by 110 to 230
instead; the same shows locally (92,084 to 91,905, while the local batch marginal went from 38,000 to
38,582), so it comes from how the compiler laid out the single path this time, not from the node.

Where the gas of a steady agreed settle goes (derived, not traced): 21,000 intrinsic; about 12,400 calldata
(1,604 bytes); about 25,000 for five storage updates (four credits and the nonce word); about 9,600 for
three `ecrecover`; about 4,300 for the event; about 7,000 for the proxy hop and cold reads of the config;
the rest is hashing and decoding. Each further answer adds one `ecrecover`, 96 bytes of calldata, one cold
read of its allowlist entry and one of its record, and a credit update if it is paid.

### Flat fee against gas

Per settled job the relayer pays 38,464 gas in a batch of 50 (0.000023 USD at the floor, 0.00046 at the
cap) and 91,809 alone (0.000055 / 0.0011). A flat fee of 500 units (0.0005 USD) covers a batched job at
any base fee; 1,200 units covers a single settle at the cap. The maximum, 10,000 units, is 0.01 USD.

### Total on-chain cost of a session (existing accounts, agreed jobs, Tempo testnet numbers)

Caller pays: open 294,761 + lock 33,921 + closeChannel 79,428 + final withdraw 66,648 = 474,758 gas.
Relayer pays: one pull 89,320 + settlement in batches of 50 (1,975,445 each) + 249,276 for each new nonce
bitmap word (one per 256 nonces).

| Jobs | Total gas | Gas per job | USD floor | USD cap |
|---:|---:|---:|---:|---:|
| 1 | 905,163 (655,887 if the nonce word exists) | 905,163 | 0.00054 | 0.0109 |
| 100 | 4,764,244 | 47,642 | 0.0029 | 0.057 |
| 10,000 | 405,624,118 | 40,562 | 0.243 | 4.87 |

A re-opened channel saves 238,600. First-time costs on top: 250,000 per party for its first credit slot,
250,000 for a token's total slot (once per token), 271,000 for the first transaction of each new account.

## Risks

- **Token blacklist or pause** (TIP-20 / TIP-403): if the token blocks the contract, nothing moves; if it
  blocks one recipient, only that recipient's `withdraw` fails (it can name another `to`).
- **Receive-policy diversion on withdraw**: a TIP-20 receive policy may redirect or refuse a transfer.
  `withdraw` debits exactly `amount` and does not check what `to` received; choose `to` accordingly.
  `pull` and `deposit` credit the measured balance change, so the ledger never exceeds the balance.
- **Relayer liveness and censorship**: the relayer can delay or drop a job until `expiry` (then nobody is
  paid and the caller keeps its credit). Mitigations: permissionless `settle` and the three post functions.
- **A mid or trusted provider can block a job that names it** by posting an answer over commitments nobody
  can use; the job then settles only as Agreed or expires. No money moves; the remedy is the allowlist.
- **Upgrade key**: the owner can replace the implementation and so take every credit. Use a multisig and a
  timelock before real value; none is built in.
- **Base fee can rise 20x** (0.6 to 12 gwei); all USD figures have both ends.
- **Fee change**: the owner can raise `feeBps` (max 20%) between a provider's commit and settlement; the
  caller is protected by `maxFeeBps`, a provider only by the 20% bound. The owner can raise the flat fee
  (max 10,000 units) between a caller's signature and settlement; the caller is protected by `maxFlatFee`
  and `budget`, and a job signed with a lower `maxFlatFee` cannot settle until the fee is lowered or the
  job expires (nobody is charged). Providers are not affected by the flat fee.
- **Caps are a bound on inflows, not a guarantee**: they do not limit what an upgrade or a bug could take
  from what is already held, only how much can be held. A full total cap refuses every further pull and
  deposit, so jobs of callers without enough credit stop until the owner raises it or credit is withdrawn.
- **Over-commitment** of a caller's credit across concurrent jobs is relayer-accounted (see above).
- Tokens sent to the contract directly are not credited to anyone and cannot be recovered without an upgrade.

## Upgrade note

The testnet proxy was upgraded on 2026-12-15 from the implementation in `test/fixtures/WorkSettlementV3.sol`
(the three-rung ladder, domain version `2`, no flat fee, no caps) to this source. That upgrade changed the
`JobAuthorization` type (`maxFlatFee`) and the domain version (`3`), so **every signature made before the
upgrade is void after it**: a job that is open at the upgrade can never be settled, and evidence posted for it is dead. The
contract keeps no list of open jobs, so the script cannot check this. Operator pre-flight, before
`script/Upgrade.s.sol`:

1. Stop the relayer from accepting jobs; wait until every accepted job is settled or past its `expiry`.
2. Check that `tokens` in `deployments/<chainId>.json` lists every token in which anybody holds credit. The
   script upgrades with `upgradeToAndCall(implementation, initializeTotals(tokens))`, which sets each
   token's `totalCredit` to the proxy's balance of it. For a token left out the total would start at zero
   and every `withdraw` of it would revert until a further upgrade repairs it.
3. Run `tools/storage-layout-diff.sh` (the layout only appends: `flatFee` in the unused bytes of the
   configuration slot, which are zero on the proxy; the `totalCredit` mapping; the caps slot).
4. After the upgrade: switch every signer to the types and domain version of `vectors.json`; set
   `setFlatFee` and `setCaps` when wanted. All three values start at zero, so until then the contract
   charges and accepts exactly what it did.

Credits, locks, used nonces, the three allowlists and the configuration are untouched
(`test/UpgradeScript.t.sol` upgrades from the deployed bytecode's source through the script and checks
each). `initializeTotals` runs once per proxy. On the upgraded proxy `totalCredit` equals the balance at
the upgrade, which is the sum of credits plus any tokens that were ever sent to the proxy directly; it is
exact from the first block on a proxy deployed with this version. The `JobAuthorization` tuple (18 words)
and the `JobSettled` event (one more field) changed shape; `Reason` values 0 to 25 and all `Outcome` values
kept their numbers.

## Running

```
forge test                                        # 194 tests
forge test --match-contract GasTest --isolate -vv # local gas report
tools/deploy-dry-run.sh                           # Deploy.s.sol against a local anvil, no broadcast
python tools/tempo_sim.py testnet|mainnet         # read-only measurement on Tempo's node (needs eth-account, eth-abi)
python tools/e2e_verify.py testnet [--batch 10]   # read-only check of every transaction e2e.sh builds
tools/storage-layout-diff.sh                      # deployed storage struct against the current one
python tools/gen_vectors.py                       # regenerate vectors.json
```

Deploy (chains 31337 and 42431 only; owner and treasury = the broadcaster; writes `deployments/<chainId>.json`;
no mid or trusted provider is allowlisted; flat fee zero, caps off):

```
forge script script/Deploy.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <owner> --broadcast
```

Upgrade the proxy in `deployments/<chainId>.json` (same chains; the sender must be the owner; without
`--broadcast` it only simulates and leaves the file alone; read "Upgrade note" first):

```
tools/storage-layout-diff.sh
forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --sender <owner address>
forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <owner> --broadcast --gas-estimate-multiplier 110
```

End to end on testnet (sends transactions; refuses any chain but 42431 and any contract whose domain is not
version 3; reads the contract's flat fee and signs it as `maxFlatFee`; stops before sending anything if the
voucher would exceed a deposit cap):

```
tools/e2e.sh --owner <name> --caller <name> --provider-a <name> --provider-b <name> --mid <name> \
             --trusted <name> --password-file <file> [--settlement <proxy>] [--fee-token <token>] [--batch 10]
```

It settles two jobs in one transaction, one mid-decided and one escalated past a mid answer that matched
neither low-cost answer, and checks the outcome, flags, fee and flat fee of both events, every credit and
every balance.
With `--batch 10` it measures steady-state gas from real receipts instead: a warm-up job, then one `settle`,
one `settleBatch` of 1 and one `settleBatch` of 10 agreed jobs (no mid provider, `--mid` not needed) in the
same nonce word, and it prints the single-settle gas and the marginal gas per job.

## Proposed text for SPEC.md (section 2, direct lane)

> **2. Job lifecycle (direct lane).** Custody is an MPP channel on the TIP20ChannelReserve with
> `payee = WorkSettlement` and `operator = 0`. The caller signs cumulative vouchers; anyone may `pull` them,
> which credits the caller inside WorkSettlement. Before a job the caller locks its credit until at least the
> job's `expiry`. A job is one EIP-712 `JobAuthorization` naming two low-cost providers, optionally a mid
> provider, and a trusted provider; its struct hash is the `jobKey`. Each low-cost provider signs
> `ProviderCommit(jobKey, provider, price, commitment)` with
> `commitment = keccak256(jobKey ++ provider ++ answerHash ++ salt)`. A provider MUST NOT reveal before it
> holds the other provider's signed commit, and its `ProviderReveal` names that commitment. If the revealed
> hashes differ, or a reveal is missing at `revealDeadline`, the mid provider, if the job names one, signs
> `MidAnswer(jobKey, price, commitmentA, commitmentB, answerHash)`; if that answer equals no revealed hash,
> or there is no mid provider, the trusted provider signs `TrustedAnswer` over the same fields. Both MUST
> hold both signed commits first. Anyone submits the signatures to `settle` or `settleBatch` before `expiry`.
> Agreed: both low-cost providers are paid. MidDecided: the mid provider and the low-cost provider whose hash
> equals the mid hash are paid. Escalated: the trusted provider and every other provider, low-cost or mid,
> whose hash equals the trusted hash are paid; a trusted answer overrides a mid answer. Neither by
> `revealDeadline + trustedWindow`: unresolved, nobody is paid. The fee is `feeBps` of each paid price, half
> charged to the caller and half deducted from the payee, plus a flat fee per job that pays anybody, charged
> to the caller and bounded by the `maxFlatFee` it signed. A zero answer hash is not a valid answer. A mid or
> trusted answer counts if the settlement that uses it is included before `revealDeadline + trustedWindow`,
> or if it was published with `postMidAnswer` / `postTrustedAnswer` before that time; a published answer
> MUST be carried by every settlement of the job that is not Agreed. A provider whose reveal is withheld MAY
> publish it with `postReveal` (with its own and the counterparty's signed commit) before `revealDeadline`.
> Providers SHOULD publish when the job is unsettled five minutes before the respective deadline.
> Nothing about a job is on-chain until it settles; the only record is `JobSettled`.
