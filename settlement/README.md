# WorkSettlement

Gas-minimal settlement for the verified-work market on Tempo. Custody and caller payments run on Tempo's
enshrined MPP payment channel (the `TIP20ChannelReserve` precompile, TIP-1034). Commit and reveal happen
off-chain as EIP-712 signatures; one transaction (or one entry of a batch) settles a whole job.

Status: tested locally (103 tests) and simulated on Tempo's own nodes with `eth_simulateV1`. Nothing has
been deployed or broadcast anywhere. Not audited.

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
trusted hash. No trusted answer by `revealDeadline + trustedWindow`: **Unresolved**, nobody is paid, the nonce
is consumed. A missing reveal can be claimed only at or after `revealDeadline`; nothing settles at or after
`expiry`. The fee is `feeBps` of each paid price, half added to the caller's charge and half taken from the
payee; the total charge must be within `budget`, each price within its max, and `feeBps <= maxFeeBps`.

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
| Owner | upgrades (UUPS, two-step ownership), fee up to 20%, treasury, allowlists, pause | pause never blocks `withdraw`, `closeChannel`, `lock`, `postReveal` |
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
  attested by counter-signatures, not by block order. `postReveal` is the fallback for a provider whose
  reveal is being withheld: it posts the signed reveal (with the counterparty's signed commit) before the
  deadline, the data is in the event, and a settlement that claims this provider did not reveal is rejected.
  It costs that provider about one new storage slot (250k gas).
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
| pull, first (2 new slots) / later | 89,855 (later) | 579,892 / 81,292 | 0.000348 / 0.000049 | 0.00696 / 0.00098 |
| settle, agreed, first job of fresh parties (4 new slots) | 157,962 (mock) | 1,080,644 | 0.000648 | 0.01297 |
| **settle, agreed, steady state** | 89,564 | **89,456** | 0.000054 | 0.00107 |
| settle, agreed, EIP-2098 signatures | | 89,308 | 0.000054 | 0.00107 |
| settle, escalated, trusted matches A | 98,010 | 97,880 | 0.000059 | 0.00117 |
| settle, escalated, B did not reveal | | 99,136 | 0.000059 | 0.00119 |
| settle, unresolved | | 67,716 | 0.000041 | 0.00081 |
| settle, first nonce of a new bitmap word (every 256 jobs) | | 338,790 | 0.000203 | 0.00407 |
| settleBatch 1 / 10 / 50 agreed | 90,594 / 412,047 / 1,847,917 | 90,508 / 410,879 / 1,841,723 | 0.000054 / 0.000247 / 0.001105 | 0.00109 / 0.00493 / 0.02210 |
| **batch marginal per agreed job** | 35,896 | **35,771** | 0.0000215 | 0.00043 |
| settleBatch 10 escalated | 477,817 | 476,611 | 0.000286 | 0.00572 |
| pullAndSettleBatch, 1 voucher + 10 jobs | 468,849 | 459,052 | 0.000275 | 0.00551 |
| withdraw, to existing holder / all credit / to a new holder | 62,034 / 79,134 | 56,479 / 61,391 / 305,779 | 0.000034 / 0.000037 / 0.000183 | 0.00068 / 0.00074 / 0.00367 |
| closeChannel | 92,726 | 79,341 | 0.000048 | 0.00095 |
| lock | 33,936 | 33,816 | 0.000020 | 0.00041 |
| deploy implementation / proxy + initialize | | 19,781,848 / 1,635,454 | 0.0119 / 0.00098 | 0.237 / 0.0196 |

Targets: steady single settle <= 150,000: met (89,456). Batch marginal well under 100,000: met (35,771).
Local "first" numbers are not comparable: Tempo charges about 250,000 gas for every new storage slot and
271,000 for the first transaction of a new account; the mock chain does not.

Where the gas of a steady single settle goes (derived, not traced): 21,000 intrinsic; about 11,400 calldata
(1,380 bytes); about 25,000 for five storage updates (four credits and the nonce word; the unresolved path
that writes no credit costs 21,700 less); about 9,600 for three `ecrecover`; about 3,500 for the event; about
7,000 for the proxy hop and cold reads of the config; the rest is hashing and decoding. In a batch the
marginal 35,771 is calldata 11,300 + signatures 9,600 + event 3,500 + warm storage about 1,200 + hashing and
decoding about 10,000.

Optimisation done after the first measurement: one packed event word instead of six, credits packed with
the lock in one slot, the fee and treasury read once per batch, no storage write before all checks, free
memory pointer reset per job. Steady settle 90,588 -> 89,456 and marginal 37,326 -> 35,771 on Tempo.
What is left is mostly calldata and signatures; the next step would be signature aggregation or dropping
`taskClass`/`specHash` from calldata, neither done.

### Total on-chain cost of a session (existing accounts, Tempo testnet numbers)

Caller pays: open 294,761 + lock 33,816 + closeChannel 79,341 + final withdraw 61,391 = 469,309 gas.
Relayer pays: one pull 81,292 + settlement in batches of 50 (1,841,723 each) + 249,334 for each new nonce
bitmap word (one per 256 nonces).

| Jobs | Total gas | Gas per job | USD floor | USD cap |
|---:|---:|---:|---:|---:|
| 1 | 889,391 (640,057 if the nonce word exists) | 889,391 | 0.00053 | 0.0107 |
| 100 | 4,483,381 | 44,834 | 0.0027 | 0.054 |
| 10,000 | 378,868,561 | 37,887 | 0.227 | 4.55 |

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
9. The evidence fallback is `postReveal` / `clearEvidence`; posting commits on-chain was not built.
10. `optimizer_runs` 1,000,000 -> 200 to fit the 24,576-byte limit (18,453 bytes now).

## Running

```
forge test                                        # 103 tests
forge test --match-contract GasTest --isolate -vv # local gas report
tools/deploy-dry-run.sh                           # Deploy.s.sol against a local anvil, no broadcast
python tools/tempo_sim.py testnet|mainnet         # read-only measurement on Tempo's node (needs eth-account, eth-abi)
python tools/e2e_verify.py testnet                # read-only check of every transaction e2e.sh builds
python tools/gen_vectors.py                       # regenerate vectors.json
```

Deploy (chains 31337 and 42431 only; owner and treasury = the broadcaster; writes `deployments/<chainId>.json`):

```
forge script script/Deploy.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <owner> --broadcast
```

End to end on testnet (sends transactions; refuses any chain but 42431):

```
tools/e2e.sh --owner <name> --caller <name> --provider-a <name> --provider-b <name> --trusted <name> \
             --password-file <file> [--settlement <proxy>] [--fee-token <token>]
```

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
> valid answer. A provider whose reveal is withheld MAY publish it with `postReveal` before `revealDeadline`.
> Nothing about a job is on-chain until it settles; the only record is `JobSettled`.
