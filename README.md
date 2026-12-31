# Verified work market

A market in which a caller pays for a model answer only when independent providers agree on it. A caller
sends a task that has one checkable answer and signs one job authorization. Two low-cost providers answer
independently and commit to their answers; if the answers match, both are paid. If not, a mid-priced
provider decides, and if it cannot, a trusted provider does. Callers fund their jobs through a Tempo
payment channel (MPP), every job message is an EIP-712 signature made off-chain, and a relayer settles
jobs on-chain in batches through the `WorkSettlement` contract.

## Two ways to use it

**The hosted API** is the service Impolite runs from this code at `https://api.impolite.io`, settling on Tempo
mainnet. You call it over HTTPS with an account key: no wallet, no signature and no testnet tokens are needed,
because the service signs and funds each job from its own account at the contract. Start at
[impolite.io/agents.html](https://impolite.io/agents.html) (written for coding agents) or the
[quickstart](https://impolite.io/docs/quickstart.html). Paying per request from a wallet over MPP is optional
and described there.

**This repository** is the reference implementation: the contracts, the caller and provider SDKs and the
service itself. Running it yourself, as described below and in each component's README, uses a wallet and the
testnet deployment recorded here.

## Status

Prototype. The contracts are unaudited wherever they are deployed, the hosted API included, and are
upgradeable by their owner. The deployment recorded in this repository is on a testnet only, with a throwaway
owner key: do not send anything of value to it. The hosted API is an early service with small limits; agreement
between models does not make an answer right, so check an answer before acting on it.

## Layout

| Path | What it is |
|---|---|
| `contracts/` | Foundry project: the `WorkSettlement` contract, its tests, deployment and upgrade scripts, gas measurements and the message test vectors. `contracts/README.md` is the protocol description; `contracts/AUDIT.md` is the context for an auditor |
| `client/` | Python package `vw_client`: the contract's message formats and an in-memory mirror of it, the caller SDK, the provider protocol with a reference provider server, MPP directory adapters, pair selection, a replay over recorded model outputs, and the benchmark (`python -m vw_client.benchmark`), which compares a buyer's current system, one low-cost model and the checked pipeline on the buyer's reviewed examples |
| `service/` | Python package `vw_service`: the relayer and the hosted HTTP API (proposals, answers, vouchers, provider registration, receipts, benchmarks), and a runner for an end-to-end testnet run |
| `auditor/` | Python package `vw_auditor`: batch receipts, Merkle proofs, the sampling audit, and exact detection and bond tables |
| `SPEC.md` | The retired escrow design, kept for the parts of `client/` and `auditor/` that still follow it |

## Testnet deployment

Tempo testnet (Moderato), chain 42431. Record: `contracts/deployments/42431.json`.

| Contract | Address |
|---|---|
| WorkSettlement (proxy) | `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd` |
| WorkSettlement (implementation) | `0x1E238022F568eFc79a1e51195C94952C338c7Fb2` |

The earlier escrow contracts (`AgreementEvaluator` on an ERC-8183 escrow) are retired; their source and
testnet deployment records are in git history, up to commit 34dc9b4.

## Run the checks

Requires Foundry and uv. `make ci` runs everything below.

| Component | Commands, from its directory |
|---|---|
| `contracts/` | `forge fmt --check`, `forge test` |
| `client/` | `uv run ruff check .`, `uv run mypy --strict src`, `uv run pytest -q` |
| `service/` | `uv run ruff check .`, `uv run mypy --strict src`, `uv run pytest -q` |
| `auditor/` | `uv run ruff check .`, `uv run mypy --strict vw_auditor`, `uv run pytest -q` |

The service's tests that need Postgres are skipped unless `VW_TEST_POSTGRES_URL` points at a throwaway
database (see `service/README.md`).

## Licence

GPL-3.0-only for the code written for this project; see `LICENSE`. Third-party code keeps its own licence:
OpenZeppelin Contracts and forge-std (`contracts/lib`) are MIT, with their licence files alongside.
