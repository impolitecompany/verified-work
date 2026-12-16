# Verified work market

A prototype of a settlement layer for AI agent work. A caller posts a task with a canonical answer and a
budget. Two independent low-cost model providers attempt it and commit to their answers. If the answers
match, the job passes and both are paid. If not, a trusted provider settles it. Payment sits in escrow and
is released only on a pass, and every outcome feeds a record that callers use to pick providers. A sampled
audit and a provider bond make cheating unprofitable.

Status: prototype. Unaudited. Deployed to testnets only (see below). Do not use it with real funds.

## Layout

| Path | What it is |
|---|---|
| `SPEC.md` | The shared rules: answer canonicalisation and hashing, job lifecycle, fee, receipts, audit policy, ranking |
| `settlement/` | Foundry project. `WorkSettlement`, the low-gas successor to the escrow path: callers fund through Tempo's payment channel (MPP), every job message is signed off-chain (EIP-712), and a relayer settles jobs in batches; providers are paid only on agreement |
| `contracts/` | Foundry project. The unmodified ERC-8183 reference escrow (vendored at a pinned commit) plus `AgreementEvaluator`, which runs commit and reveal, pays on agreement, escalates otherwise and applies the fee |
| `client/` | Python package `vw_client`: provider ranking, the job runner, an in-memory backend that is the executable reference for the payment rules, and a replay over recorded real model outputs |
| `service/` | Python package `vw_service`: the hosted HTTP API (answers, trials, evaluations, keys and a credit ledger) |
| `auditor/` | Python package `vw_auditor`: batch receipts, Merkle proofs, the sampling audit, and exact detection and bond tables |

The three components share hash test vectors (`client/vectors.json`, `auditor/vectors.json`), and each
checks the others' vectors in its own test suite.

## Run the tests

Requires Foundry and uv.

```
make test
```

## Testnet deployments

Test deployments only: a mock token anyone can mint, a throwaway owner key, and contracts that are unaudited
and upgradeable by that key. Do not send anything of value. Addresses are the same on both chains because the
same deployer used the same nonces. Machine-readable copies are in `contracts/deployments/<chainId>.json`.

| Contract | Address |
|---|---|
| AgreementEvaluator (proxy) | `0xb9496f75ba332C18Be46885FB73f9B2E0fcbBaB0` |
| AgreementEvaluator (implementation) | `0xaeE51F5F6818D54cE0AE02268CD9B4e37180571C` on Tempo testnet, `0x1eD0616C3F0184222bfff103E973A40410e59CA6` on Arc testnet |
| ERC-8183 escrow (proxy) | `0xA79a52db8ff10FbE3ab496F309694995ac8cd08a` |
| ERC-8183 escrow (implementation) | `0x85Ab7532c5806d891829f154FB227d8C0956a54D` |
| ProviderSeat | `0x130603B14e1A88386205d2788a588ce33C24A12d` |
| Mock token (6 decimals) | `0x36746FF37281cac64FDd9b13f08ABe0199Ef427B` |
| Owner, treasury, deployer | `0xD7598fc47caD3D494Ca8c490dC48bD1925A91BDB` |

### WorkSettlement (Tempo testnet only)

Chain 42431, deployed 2026-12-15, same throwaway owner key. Record: `settlement/deployments/42431.json`.

| Contract | Address |
|---|---|
| WorkSettlement (proxy) | `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd` |
| WorkSettlement (implementation) | `0x1E238022F568eFc79a1e51195C94952C338c7Fb2` (fourth version, upgraded in place 2026-12-15) |

End-to-end run (`settlement/tools/e2e.sh`), with a flat fee of 500 units per job and deposit caps set: channel
open, one job decided by the middle provider and one escalated to the trusted provider, settled in a single
transaction `0x1ecaf1250f7ed99497b66ec85a011c0f956eaca74d8eb534e1f9a1b3fce0c42f`, withdrawals, channel close.

### AgreementEvaluator chains

| Chain | Chain id | Deployed | Status |
|---|---|---|---|
| Tempo testnet (Moderato) | 42431 | 2026-12-15 | Current. Implementation bytecode checked against a clean build. One agreed job and one escalated job settled with the expected balances; about 8.2 million gas per job. |
| Arc testnet | 5042002 | 2026-12-15 | Upgraded the same day to implementation `0x1eD0616C3F0184222bfff103E973A40410e59CA6`, bytecode checked against a clean build (the first implementation was built from a working tree that was being edited). Two jobs settled with the expected balances before the upgrade; about 1.37 million gas per job. |

Fee 200 basis points, split between caller and provider; trusted window and settle window 3600 seconds.

## Background

The design comes from an experiment on 12 real LLMs and 180 exact-answer tasks:
https://github.com/koko1123/agent-economy. On that data, pairing the two best low-cost models per task type
and sending disagreements to an expensive model was right 98.3% of the time at $0.0024 of model cost per
job, against 97.2% at $0.0054 for the expensive model alone and 95% at $0.0005 for one good cheap model
alone. Those are synthetic tasks; no real workload has been tested.

## Not done

No chain backend in the client, no payment integration, no prompt encryption, no batched lane on-chain, no
deployment scripts, no external review.

## Licence

GPL-3.0-only for the code written for this project; see `LICENSE`. Vendored third-party code keeps its own
licence: the ERC-8183 reference contracts (`contracts/vendor/erc8183`), OpenZeppelin Contracts and forge-std
(`settlement/lib`) are MIT, with their licence files alongside.
