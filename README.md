# Verified work market

A market in which a caller pays for a model answer only when independent providers agree on it. A caller
sends a task that has one checkable answer and signs one job authorization. Two low-cost providers answer
independently and commit to their answers; if the answers match, both are paid. If not, a mid-priced
provider decides, and if it cannot, a trusted provider does. Callers fund their jobs through a Tempo
payment channel (MPP), every job message is an EIP-712 signature made off-chain, and a relayer settles
jobs on-chain in batches through the `WorkSettlement` contract.

## Status

Prototype. The contract is unaudited, deployed to a testnet only, and upgradeable by a throwaway owner key.
Do not send anything of value.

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
