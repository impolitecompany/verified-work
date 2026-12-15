# Verified work market

A prototype of a settlement layer for AI agent work. A caller posts a task with a canonical answer and a
budget. Two independent low-cost model providers attempt it and commit to their answers. If the answers
match, the job passes and both are paid. If not, a trusted provider settles it. Payment sits in escrow and
is released only on a pass, and every outcome feeds a record that callers use to pick providers. A sampled
audit and a provider bond make cheating unprofitable.

Status: prototype. Unaudited. Nothing is deployed to any network. Do not use it with real funds.

## Layout

| Path | What it is |
|---|---|
| `SPEC.md` | The shared rules: answer canonicalisation and hashing, job lifecycle, fee, receipts, audit policy, ranking |
| `contracts/` | Foundry project. The unmodified ERC-8183 reference escrow (vendored at a pinned commit) plus `AgreementEvaluator`, which runs commit and reveal, pays on agreement, escalates otherwise and applies the fee |
| `client/` | Python package `vw_client`: provider ranking, the job runner, an in-memory backend that is the executable reference for the payment rules, and a replay over recorded real model outputs |
| `auditor/` | Python package `vw_auditor`: batch receipts, Merkle proofs, the sampling audit, and exact detection and bond tables |

The three components share hash test vectors (`client/vectors.json`, `auditor/vectors.json`), and each
checks the others' vectors in its own test suite.

## Run the tests

Requires Foundry and uv.

```
make test
```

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
(`contracts/lib`) are MIT, with their licence files alongside.
