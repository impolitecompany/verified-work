# Verified work market: shared spec (v0.1)

> **Historical.** This document describes the retired escrow design (`AgreementEvaluator` on a vendored
> ERC-8183 escrow), whose contracts were removed from the repository after commit 34dc9b4. The current
> protocol is `WorkSettlement`; its description is `contracts/README.md`. What still follows this document:
> the reference job model in `client/` (`MemoryBackend`, `run_job`, ranking) and the receipt and audit
> tooling in `auditor/`.

Changes from v0 are marked **[v0.1]**.

A caller posts a canonical-answer task with a budget. Two cheap providers attempt it independently.
If their answers match, the job passes and both are paid. If not, a trusted provider attempts, its
answer is taken, and any cheap provider that matched it is paid too. Outcomes feed a reputation record.
We (the operator) are the only auditor at launch. Fees are kept by the operator treasury, not burned,
and are split evenly between the caller and the provider.

Scope of v0: canonical-answer tasks only; USDC-style 6-decimal ERC-20 payments; EVM chain-neutral.

## 1. Canonical answer and hashes (all components must agree byte for byte)

- `canonical(answer)`: **[v0.1]** apply in this order: Unicode NFC; replace every run of whitespace
  with one ASCII space; then repeatedly remove, from both ends, any of the wrapper characters
  `*` `_` `` ` `` `"` `'` and the space, until neither end has one. Case is preserved; nothing inside
  the answer is changed. Encode as UTF-8. "Whitespace" is exactly the characters for which Python's
  `str.isspace()` is true.
- **[v0.1]** Answer format: a provider returns the bare answer. If a model's output contains the marker
  `ANSWER:`, the provider adapter takes the rest of that line after the last marker before canonicalising.
- `answerHash = keccak256(canonical(answer))` (bytes32).
- **[v0.1]** `commitment = keccak256(abi.encodePacked(uint256 chainId, address evaluator, uint256 jobId, address provider, bytes32 answerHash, bytes32 salt))`,
  where `evaluator` is the address of the contract that receives the commitment (the in-memory backend uses a configured address).
- Test vectors (must pass in every component):
  - `canonical("  Hello   World\n")` = `"Hello World"`
  - **[v0.1]** `canonical("**6997**")` = `"6997"`; `canonical(" `a_b` ")` = `"a_b"`; `canonical("'It''s'")` = `"It''s"`; `canonical("**")` = `""`
  - `keccak256("")` = `0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470`
  - `keccak256("Hello World")` = `0x592fa743889fc7f92ac2a37bb1f5ba1daf2a5c84741ca0e0061d243a2e6707ba`

## 2. Job lifecycle (direct lane)

States: Open -> Committed (both commitments in) -> Revealed -> one of
Passed (hashes equal) | Escalated (hashes differ or a reveal is missing at the deadline) -> Resolved | Refunded.

- Open: caller escrows `budget`, names `providerA`, `providerB`, `trustedProvider`, `taskClass` (bytes32),
  `specHash` (bytes32), `commitDeadline`, `revealDeadline`.
- Commit: each cheap provider posts its commitment before `commitDeadline`.
- Reveal: each reveals `(answerHash, salt)` before `revealDeadline`; must match its commitment.
- Passed: both revealed and `answerHash` equal. Each cheap provider is paid its `price`.
- Escalated: the trusted provider submits an `answerHash`. It is paid its price; a cheap provider whose
  revealed hash equals it is paid too. A provider that committed but did not reveal is paid nothing.
- **[v0.1]** Fee, split between caller and provider. For a paid provider with standing price `p`:
  `half = floor(p * feeBps / 20000)`. The caller is charged `p + half`; the provider receives `p - half`;
  the treasury receives `2 * half`. `feeBps` is the total fee, 0..2000. The fee is computed per payment.
  The treasury keeps it. If the underlying escrow has its own platform fee it must be set to zero; the
  evaluator contract applies this rule itself.
- **[v0.1]** Trusted deadline: `trustedDeadline = revealDeadline + trustedWindow`, with `trustedWindow` a
  deployment constant (default 3600 s). "Before a deadline" means strictly `now < deadline`.
- **[v0.1]** Price protection: open carries `maxPriceA`, `maxPriceB`, `maxPriceTrusted`; it fails if a
  provider's standing price at open exceeds its maximum. Prices are snapshotted at open.
- Remainder of the budget returns to the caller. If nobody delivers by the deadlines, full refund.
- Outcome record per provider per job: `(provider, taskClass, paid, matchedFinal)`.

Prices: each provider has a standing `price` per `taskClass` (6-decimal units). The job must satisfy
**[v0.1]** `(priceA + halfA) + (priceB + halfB) + (priceTrusted + halfTrusted) <= budget`, checked at open.

## 3. Batched lane receipts

`Receipt = (uint256 jobId, bytes32 taskClass, address caller, address provider, bytes32 answerHash,
uint256 price, bool paid)`; `leaf = keccak256(abi.encode(Receipt fields in that order))`.
Merkle tree: sorted-pair hashing (OpenZeppelin `MerkleProof` compatible), odd node promoted unchanged.
A batch claim is `(provider, root, jobCount, paidTotal, maxErrorBps)`: "at most maxErrorBps/10000 of the
paid receipts in this batch have a wrong answer". Default `maxErrorBps = 500`.

## 4. Audit policy (operator, off-chain)

Sample `n = 20` paid receipts per batch claim, uniformly without replacement, seeded by a public seed.
**[v0.1]** The seed must not be knowable when the provider commits to the batch:
`seed = keccak256(abi.encodePacked(bytes32 claimRoot, bytes32 blockHash))` where `blockHash` is the hash of the
first block after the one containing the claim.
Re-run each with the trusted model and compare `answerHash`. Dispute when the sample's wrong count
exceeds `floor(maxErrorBps/10000 * n)`. Never dispute on a sample of fewer than 5 receipts.

## 5. Ranking (client, off-chain)

For a task class and budget: for each provider with a record, `passRate = (passes + 1) / (jobs + 2)`,
`score = passRate * (value - price)` where `value = budget`. Eligible if `price <= budget` and
score > 0. Take the top `m = 3` by score and pick 2 of them uniformly at random (pairing must be
unpredictable so that two colluding identities cannot count on meeting each other).

## Rules for all components

No emojis in code. No secrets or `.env` files. Nothing is deployed or broadcast to any network.
Each component lives in its own top-level directory and has its own tests.
