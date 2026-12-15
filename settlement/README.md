# WorkSettlement

Gas-minimal settlement for the verified-work market on Tempo. Custody and caller payments run on Tempo's
enshrined MPP payment channel (the `TIP20ChannelReserve` precompile, TIP-1034). Commit and reveal happen
off-chain as EIP-712 signatures; one transaction (or one entry of a batch) settles a whole job.

Status: version 1 (commit 951c368) is deployed on Tempo testnet behind a proxy
(`deployments/42431.json`). The working tree is version 2, which reworks on-chain evidence (see
"Time and evidence"); it is tested locally (116 tests), simulated on Tempo's own nodes with
`eth_simulateV1`, and its upgrade has been simulated against the testnet proxy but not sent. Not audited.

## Message flow

```
caller                    relayer                providers A, B           trusted provider      chain
  | open(payee = WorkSettlement, deposit) ------------------------------------------------------> reserve
  | Voucher(channelId, cumulativeAmount) -->|
  |                                         | pull(descriptor, amount, voucherSig) -------------> credit[caller] += received
  | lock(token, until >= expiry) -------------------------------------------------------------> (caller cannot withdraw)
  | JobAuthorization (signed) ------------->| ----------> A, B
  |                                         | <---------- ProviderCommit (signed) from A and from B
  |                                         | ----------> each provider gets the other's signed commit
  |                                         | <---------- ProviderReveal (signed, names the other's commitment)
  |                                         |   if the answers differ or a reveal is missing:
  |                                         | ------------------------------------> both signed commits (+ reveals)
  |                                         | <------------------------------------ TrustedAnswer (signs both commitments)
  |                                         | settleBatch([...]) -----------------------------> credits move, JobSettled
  |                                   providers: withdraw(token, amount, to) -----------------> tokens out
  | closeChannel(...) or reserve.requestClose + withdraw --------------------------------------> unvouched deposit back
```

Messages (domain `WorkSettlement` / `1` / chainId / proxy address):

- `JobAuthorization(caller, nonce, token, providerA, providerB, trustedProvider, taskClass, specHash,
  maxPriceA, maxPriceB, maxPriceTrusted, maxFeeBps, budget, revealDeadline, expiry)`. Its struct hash is the
  `jobKey`.
- `ProviderCommit(jobKey, provider, price, commitment)`, with
  `commitment = keccak256(jobKey ++ provider ++ answerHash ++ salt)`.
- `ProviderReveal(jobKey, provider, price, answerHash, salt, counterpartyCommitment)`.
- `TrustedAnswer(jobKey, price, commitmentA, commitmentB, answerHash)`.

`vectors.json` has typed data, digests and signatures for all of them (anvil keys 0..4);
`test/Vectors.t.sol` checks the file against the contract.

Outcomes: both reveal the same hash: **Agreed**, both paid. Otherwise the trusted answer decides
(**Escalated**): the trusted provider is paid and so is each low-cost provider whose revealed hash equals the
trusted hash. No trusted answer used or put on record by `revealDeadline + trustedWindow`: **Unresolved**,
nobody is paid, the nonce is consumed. A missing reveal can be claimed only at or after `revealDeadline`;
nothing settles at or after `expiry`. The fee is `feeBps` of each paid price, half added to the caller's charge and half taken from the
payee; the total charge must be within `budget`, each price within its max, and `feeBps <= maxFeeBps`.

## Time and evidence

Let T = `revealDeadline + trustedWindow`.

| What | When it is accepted |
|---|---|
| Agreed settlement | any time before `expiry` |
| A reveal claimed missing | from `revealDeadline` on, unless that provider posted the reveal of the same commitment |
| Trusted answer in a settlement | before T; from T on only if it was posted before T, then until `expiry` |
| `postReveal` | before `revealDeadline` |
| `postTrustedAnswer` | before T and before `expiry` |
| Unresolved settlement | from T on, and only if no trusted answer is on record for the job |

Two attacks this closes (both reproduced against version 1 before the fix, `test/ReviewAttacks.t.sol`):

- **Leaving the trusted answer out.** In version 1 a settler could submit a job as Unresolved from T on
  even though the trusted provider had answered in time, and nobody was paid. Now anyone holding the signed
  answer calls `postTrustedAnswer` before T; from then on an Unresolved settlement of that job is rejected
  (`TrustedAnswerPosted`), whatever commitments the settler presents, and the posted answer stays usable
  until `expiry`. Conversely a trusted answer that was neither used nor posted before T is rejected afterwards
  (`TrustedAnswerLate`), so "answered in time" has one meaning, decided on-chain before T. At T exactly one
  of the two outcomes remains possible; there is no first second to race for.
- **Posted reveal not bound to the poster's commitment.** In version 1 `postReveal` only set a flag, so a
  provider could post a reveal that did not open the commitment it had signed and block the settlement of
  the genuine run. Now `postReveal` also requires the poster's own `ProviderCommit` signature over the
  commitment the reveal opens, stores that commitment, and a settlement is contradicted only if it uses
  that same commitment for the provider while claiming no reveal. Evidence about any other commitment is
  ignored.

**Watcher duty.** Signatures carry no time; the contract can only honour what reached the chain.

- A provider that revealed and sees no `JobSettled`: call `postReveal` before `revealDeadline`.
- A trusted provider that answered and sees no `JobSettled`: call `postTrustedAnswer` before T.
- Margin: the transaction must be included strictly before the deadline's timestamp. Act when the job is
  still unsettled at the deadline minus at least one minute and a few percent of the window (with the
  deployed 3600 s window: five minutes is comfortable). Each post costs about 305,000 gas (one new slot),
  $0.00018 at the floor and $0.0037 at the cap, and is needed only when the relayer did not settle.
- A party that does neither can be settled around: unpaid, while the caller keeps the answer.

Unresolved stays open to any sender, the caller included. Restricting it to the providers was considered
and rejected: an unresolved job and an expired job move the same money, a caller needs only one colluding
provider to get around the restriction, and the relayer would lose the way to record failures to reveal or
to answer. What protects the honest parties is the evidence, not who may submit.

Still possible: a caller-side settler that holds both commit signatures of a job whose providers agreed
off-chain, where neither provider posted its reveal and the relayer never settled, can settle it Unresolved
from T on. That is the watcher duty not being done, not a hole in the rule.

## What the contract verifies, and what it leaves to the parties

On-chain, per job: the caller's signature; for each low-cost provider either its reveal signature (the
contract recomputes its commitment from the opening) or, if it did not reveal, its commit signature; that each
reveal names the other provider's commitment; and, when used, the trusted provider's signature over both
commitments and its allowlisting.

Off-chain rules the parties must follow to be safe:

1. A provider reveals only after it holds the counterparty's **signed** commit, and names that commitment.
2. The trusted provider answers only after it holds both signed commits, and signs both commitments.
3. Before working, a provider checks that the caller's credit covers all its outstanding budgets, that
   `lockedUntil(token, caller) >= expiry`, that `isTrustedProvider(trusted)` is true, and that the current
   `feeBps` is one it accepts.
4. The caller signs vouchers only up to what it is ready to have at stake.

Why a revealed provider's commit signature is not also required on-chain: it adds nothing. The reveal is
signed by the same key and opens exactly the commitment the counterparty's reveal and the trusted answer
name, so the three signatures already agree on one fixed pair of commitments. Requiring the two extra
signatures would cost about 6k gas and 200 bytes per job.

Residual collusion that signatures cannot remove: a signature has no timestamp. A relayer that colludes
with provider B **before B has committed** can show B the answer of A (if A revealed early, against rule 1)
or of the trusted provider (if it answered early, against rule 2), and B then commits to the copied answer.
Rules 1 and 2 close this as long as A and the trusted provider follow them, because both sign the other
commitment they saw. What remains: (a) a trusted provider that colludes can leak its answer before signing;
(b) the relayer plus a provider can always discard a run and start a new job; (c) two colluding low-cost
providers can agree on any answer. The on-chain commit-reveal design had the same (a) and (c).

## Trust

| Party | Trusted for | Not trusted for |
|---|---|---|
| Relayer | liveness, ordering, forwarding messages, off-chain accounting of the caller's concurrent budgets | cannot forge any outcome, cannot move funds except as the signatures say |
| Caller | nothing after `lock`; before it, may withdraw credit | cannot be charged above `budget` per job or outside its nonces |
| Trusted provider | the truth in escalations; not leaking its answer before signing | cannot be paid above `maxPriceTrusted`; only an allowlisted one counts |
| Owner | upgrades (UUPS, two-step ownership), fee up to 20%, treasury, allowlists, pause | pause never blocks `withdraw`, `closeChannel`, `lock`, `postReveal`, `postTrustedAnswer` |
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

The alternative that was not built: one channel per provider with the provider as payee and conditional
vouchers. The reserve has no conditions, so correctness would rest on the caller paying after the fact.

## What was lost against on-chain commit-reveal

- Data availability and timing proofs: commits and reveals are not on-chain, so "committed before" is
  attested by counter-signatures, not by block order. `postReveal` and `postTrustedAnswer` are the
  fallback (see "Time and evidence"): the data is in the event, so anyone can then build the settlement.
  Each costs the poster about one new storage slot (250k gas).
- Per-job escrow: credit is one balance per caller. The self-imposed `lock` stops withdrawal, but two
  relayers given authorizations over the same credit could overspend it; whoever settles last gets
  `InsufficientCredit`.
- Liveness without the relayer: anyone holding the signatures can settle (settlement is permissionless),
  but the providers must have them. Providers should keep every signature they see.

## Gas

Measured on Tempo's node (testnet 42431, client tempo/v1.19.4) with `eth_simulateV1`, one call per block,
contract deployed inside the simulation; mainnet 4217 gave the same numbers within 0.1% except where noted.
USD = gas x base fee / 1e18, at the floor (0.6 gwei) and at the cap (12 gwei). Full output: `gas/`.
Local numbers are from `forge test --match-contract GasTest --isolate -vv` (mock token and mock reserve).

| Call | Local gas | Tempo gas | USD floor | USD cap |
|---|---:|---:|---:|---:|
| channel open, first / re-open with storage credit | n/a | 294,761 / 56,161 | 0.000177 / 0.000034 | 0.00354 / 0.00067 |
| pull, first (2 new slots) / later | 89,899 (later) | 579,936 / 81,336 | 0.000348 / 0.000049 | 0.00696 / 0.00098 |
| settle, agreed, first job of fresh parties (4 new slots) | n/a | 1,080,749 | 0.000648 | 0.01297 |
| **settle, agreed, steady state** | 89,681 | **89,605** | 0.000054 | 0.00108 |
| settle, agreed, EIP-2098 signatures | | 89,457 | 0.000054 | 0.00107 |
| settle, escalated, trusted matches A | 98,256 | 98,078 | 0.000059 | 0.00118 |
| settle, escalated, B did not reveal | | 99,654 | 0.000060 | 0.00120 |
| settle, escalated after the window with the posted answer | | 104,776 | 0.000063 | 0.00126 |
| settle, unresolved | | 70,142 | 0.000042 | 0.00084 |
| settle, first nonce of a new bitmap word (every 256 jobs) | | 338,851 | 0.000203 | 0.00407 |
| settleBatch 1 / 10 / 50 agreed | 90,711 / 412,821 / 1,851,611 | 90,579 / 411,691 / 1,845,625 | 0.000054 / 0.000247 / 0.001107 | 0.00109 / 0.00494 / 0.02215 |
| **batch marginal per agreed job** | 35,969 | **35,848** | 0.0000215 | 0.00043 |
| settleBatch 10 escalated | 479,881 | 478,779 | 0.000287 | 0.00575 |
| pullAndSettleBatch, 1 voucher + 10 jobs | 469,601 | 459,938 | 0.000276 | 0.00552 |
| postTrustedAnswer / postReveal (one new slot each) | | 303,963 / 312,025 | 0.000182 / 0.000187 | 0.00365 / 0.00374 |
| withdraw, to existing holder / all credit / to a new holder | 62,056 / 79,156 (new holder) | 56,501 / 61,413 / 305,801 | 0.000034 / 0.000037 / 0.000183 | 0.00068 / 0.00074 / 0.00367 |
| closeChannel | 92,748 | 79,363 | 0.000048 | 0.00095 |
| lock | 33,936 | 33,816 | 0.000020 | 0.00041 |
| deploy implementation / proxy + initialize | | 20,932,224 / 1,635,476 | 0.0126 / 0.00098 | 0.251 / 0.0196 |

Version 2 against version 1 on Tempo (the evidence rework): steady single settle 89,456 -> 89,605 (+149),
batch marginal 35,771 -> 35,848 (+77), escalated 97,880 -> 98,078 (+198), unresolved 67,716 -> 70,142
(+2,426, one evidence slot read), runtime 18,453 -> 19,585 bytes. The version 1 output is kept in
`gas/before-evidence-rework-*`.

Targets: steady single settle <= 150,000: met (89,605). Batch marginal well under 100,000: met (35,848).
Local "first" numbers are not comparable: Tempo charges about 250,000 gas for every new storage slot and
271,000 for the first transaction of a new account; the mock chain does not.

Where the gas of a steady single settle goes (derived, not traced): 21,000 intrinsic; about 11,400 calldata
(1,380 bytes); about 25,000 for five storage updates (four credits and the nonce word; the unresolved path
that writes no credit costs 21,700 less); about 9,600 for three `ecrecover`; about 3,500 for the event; about
7,000 for the proxy hop and cold reads of the config; the rest is hashing and decoding. In a batch the
marginal 35,848 is calldata 11,300 + signatures 9,600 + event 3,500 + warm storage about 1,200 + hashing and
decoding about 10,000.

Optimisation done after the first measurement: one packed event word instead of six, credits packed with
the lock in one slot, the fee and treasury read once per batch, no storage write before all checks, free
memory pointer reset per job. Steady settle 90,588 -> 89,456 and marginal 37,326 -> 35,771 on Tempo
(version 1).
What is left is mostly calldata and signatures; the next step would be signature aggregation or dropping
`taskClass`/`specHash` from calldata, neither done.

### Total on-chain cost of a session (existing accounts, Tempo testnet numbers)

Caller pays: open 294,761 + lock 33,816 + closeChannel 79,363 + final withdraw 61,413 = 469,353 gas.
Relayer pays: one pull 81,336 + settlement in batches of 50 (1,845,625 each) + 249,246 for each new nonce
bitmap word (one per 256 nonces).

| Jobs | Total gas | Gas per job | USD floor | USD cap |
|---:|---:|---:|---:|---:|
| 1 | 889,540 (640,294 if the nonce word exists) | 889,540 | 0.00053 | 0.0107 |
| 100 | 4,491,185 | 44,912 | 0.0027 | 0.054 |
| 10,000 | 379,645,529 | 37,965 | 0.228 | 4.56 |

A re-opened channel saves 238,600. First-time costs on top: 250,000 per party for its first credit slot,
271,000 for the first transaction of each new account.

## Risks

- **Token blacklist or pause** (TIP-20 / TIP-403): if the token blocks the contract, nothing moves; if it
  blocks one recipient, only that recipient's `withdraw` fails (it can name another `to`).
- **Receive-policy diversion on withdraw**: a TIP-20 receive policy may redirect or refuse a transfer.
  `withdraw` debits exactly `amount` and does not check what `to` received; choose `to` accordingly.
  `pull` and `deposit` credit the measured balance change, so the ledger never exceeds the balance.
- **Relayer liveness and censorship**: the relayer can delay or drop a job until `expiry` (then nobody is
  paid and the caller keeps its credit). Mitigations: permissionless `settle`, `postReveal`.
- **Upgrade key**: the owner can replace the implementation and so take every credit. Use a multisig and a
  timelock before real value; none is built in.
- **Base fee can rise 20x** (0.6 to 12 gwei); all USD figures have both ends.
- **Fee change**: the owner can raise `feeBps` (max 20%) between a provider's commit and settlement; the
  caller is protected by `maxFeeBps`, a provider only by the 20% bound.
- **Over-commitment** of a caller's credit across concurrent jobs is relayer-accounted (see above).
- Tokens sent to the contract directly are not credited to anyone and cannot be recovered without an upgrade.

## Changes from the brief

1. Three signatures instead of five on the agreed path (reveal signature for a provider that revealed,
   commit signature otherwise); `ProviderReveal` gained `price`.
2. `TrustedAnswer` binds both commitments.
3. `lock(token, until)`: without it the caller could withdraw after the providers worked.
4. No operator: the contract is the payee and calls `reserve.settle` itself, so `pull` is permissionless.
5. `closeChannel` (payer only) and `pullAndSettleBatch` added.
6. Token allowlist gates money coming in (`pull`, `deposit`), not settlement or withdrawal. The trusted
   allowlist is checked only when a trusted answer is used.
7. `JobSettled` carries one packed result word; prices are limited to 2^56 - 1 units.
8. Third signature path through Tempo's signature-verifier precompile for non-secp256k1 accounts (untested
   with a real passkey signature).
9. The evidence fallback is `postReveal` / `postTrustedAnswer` / `clearEvidence`; posting commits
   on-chain was not built.
10. `optimizer_runs` 1,000,000 -> 200 to fit the 24,576-byte limit (19,585 bytes now).

## Version 2 against the deployed version 1

No EIP-712 type and no field of `Settlement`, `JobAuthorization` or `PullRequest` changed; `vectors.json`
is unchanged and a relayer built against it needs no change to settle. What changed in the interface:

- `postReveal` takes one more argument, the poster's own commit signature, before the counterparty's:
  `postReveal(auth, price, answerHash, salt, counterpartyPrice, counterpartyCommitment, revealSig,
  commitSig, counterpartyCommitSig)`. Its selector changed.
- New: `postTrustedAnswer(auth, price, commitmentA, commitmentB, answerHash, trustedSig)`, event
  `TrustedAnswerPosted`, error `TrustedWindowPassed()`.
- `evidenceOf(jobKey) -> uint256` is replaced by
  `postedEvidence(jobKey) -> (commitmentA, commitmentB, trustedAnswerStructHash)`.
- `Reason` gained `TrustedAnswerLate` (18) and `TrustedAnswerPosted` (19) at the end; 0..17 are unchanged.
- Behaviour a relayer must know: a settlement that carries a trusted answer must land before
  `revealDeadline + trustedWindow` unless that answer was posted; Unresolved is rejected for a job with a
  posted answer; settlement no longer clears evidence (use `clearEvidence`).
- Storage: one mapping appended to `SettlementStorage`; the old evidence mapping keeps its slot and is no
  longer read (`tools/storage-layout-diff.sh`). Reveals posted under version 1 lose their effect at the
  upgrade and must be posted again.

## Running

```
forge test                                        # 116 tests
forge test --match-contract GasTest --isolate -vv # local gas report
tools/deploy-dry-run.sh                           # Deploy.s.sol against a local anvil, no broadcast
python tools/tempo_sim.py testnet|mainnet         # read-only measurement on Tempo's node (needs eth-account, eth-abi)
python tools/e2e_verify.py testnet [--batch 10]   # read-only check of every transaction e2e.sh builds
tools/storage-layout-diff.sh                      # deployed storage struct against the current one
python tools/gen_vectors.py                       # regenerate vectors.json
```

Deploy (chains 31337 and 42431 only; owner and treasury = the broadcaster; writes `deployments/<chainId>.json`):

```
forge script script/Deploy.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <owner> --broadcast
```

Upgrade the proxy in `deployments/<chainId>.json` (same chains; the sender must be the owner; without
`--broadcast` it only simulates and leaves the file alone):

```
tools/storage-layout-diff.sh
forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --sender <owner address>
forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <owner> --broadcast
```

End to end on testnet (sends transactions; refuses any chain but 42431):

```
tools/e2e.sh --owner <name> --caller <name> --provider-a <name> --provider-b <name> --trusted <name> \
             --password-file <file> [--settlement <proxy>] [--fee-token <token>] [--batch 10]
```

With `--batch 10` it measures steady-state gas from real receipts instead: a warm-up job, then one
`settle`, one `settleBatch` of 1 and one `settleBatch` of 10 agreed jobs in the same nonce word, and it
prints the single-settle gas and the marginal gas per job. It works against version 1 and version 2.

## Proposed text for SPEC.md v0.2 (section 2, direct lane)

> **2. Job lifecycle (direct lane, v0.2).** Custody is an MPP channel on the TIP20ChannelReserve with
> `payee = WorkSettlement` and `operator = 0`. The caller signs cumulative vouchers; anyone may `pull` them,
> which credits the caller inside WorkSettlement. Before a job the caller locks its credit until at least the
> job's `expiry`. A job is one EIP-712 `JobAuthorization`; its struct hash is the `jobKey`. Each low-cost
> provider signs `ProviderCommit(jobKey, provider, price, commitment)` with
> `commitment = keccak256(jobKey ++ provider ++ answerHash ++ salt)`. A provider MUST NOT reveal before it
> holds the other provider's signed commit, and its `ProviderReveal` names that commitment. If the revealed
> hashes differ, or a reveal is missing at `revealDeadline`, the trusted provider, which MUST hold both signed
> commits first, signs `TrustedAnswer(jobKey, price, commitmentA, commitmentB, answerHash)`. Anyone submits
> the signatures to `settle` or `settleBatch` before `expiry`. Agreed: both low-cost providers are paid.
> Escalated: the trusted provider and every low-cost provider whose hash equals the trusted hash are paid.
> No trusted answer by `revealDeadline + trustedWindow`: unresolved, nobody is paid. The fee is `feeBps` of
> each paid price, half charged to the caller and half deducted from the payee. A zero answer hash is not a
> valid answer. A trusted answer counts if the settlement that uses it is included before
> `revealDeadline + trustedWindow`, or if it was published with `postTrustedAnswer` before that time; a
> published answer makes an unresolved settlement of the job invalid. A provider whose reveal is withheld
> MAY publish it with `postReveal` (with its own and the counterparty's signed commit) before
> `revealDeadline`. Providers and the trusted provider SHOULD publish when the job is unsettled five minutes
> before the respective deadline.
> Nothing about a job is on-chain until it settles; the only record is `JobSettled`.
