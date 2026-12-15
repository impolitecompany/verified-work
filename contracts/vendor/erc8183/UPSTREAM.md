# Upstream

Source: https://github.com/erc-8183/base-contracts

- Commit: `142e669c1fd318486a4628395b629f033654dd06` (2026-06-30, "Merge pull request #24 from okx/feature/meta-transactions-and-claims")
- Fetched: 2026-12-15
- License: MIT (see `LICENSE` in this directory, copied from the upstream repository root)

## Files

Copied byte for byte from upstream `contracts/`. Do not edit them; re-copy from a newer commit instead.

| File here | Upstream path |
|---|---|
| `ERC8183.sol` | `contracts/ERC8183.sol` |
| `IERC8183Hook.sol` | `contracts/IERC8183Hook.sol` |
| `IDisburser.sol` | `contracts/IDisburser.sol` |
| `mocks/MockUSDC.sol` | `contracts/mocks/MockUSDC.sol` (tests only) |

Not copied: `ERC8183WithAuthorization.sol` (EIP-712 relayed entrypoints; not used by AgreementEvaluator,
which only calls base `ERC8183` functions and therefore also works against that extension), the other
mocks, the upstream tests and the docs.

## Dependencies pinned by upstream `foundry.lock`

| Library | Upstream pin | Vendored here |
|---|---|---|
| openzeppelin-contracts | v5.6.1 `5fd1781b1454fd1ef8e722282f86f9293cacf256` | `lib/openzeppelin-contracts` at that commit (`contracts/` minus `contracts/mocks`, plus LICENSE and package.json) |
| openzeppelin-contracts-upgradeable | v5.6.1 `7bf4727aacdbfaa0f36cbd664654d0c9e1dc52bf` | `lib/openzeppelin-contracts-upgradeable` at that commit (same subset) |
| forge-std | v1.16.1 | `lib/forge-std` v1.18.0, as installed by `forge init --no-git` (tests only) |

Compiler settings match upstream: solc 0.8.28, EVM version cancun, optimizer on with 200 runs.
