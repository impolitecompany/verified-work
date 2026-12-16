# vw_auditor

Off-chain auditor and batch-receipt tooling for the verified work market prototype. It implements
sections 1, 3 and 4 of `../SPEC.md` (v0.1) and nothing else. That spec describes the retired escrow design:
the commitment format here (chainId, evaluator, jobId, provider, answerHash, salt) is that design's, not
the `WorkSettlement` contract's in `../contracts`, and nothing in the current market calls this package yet.
It is independent of `/client`; the two are kept in agreement through `vectors.json`.

## What exists

| Module | Contents |
|---|---|
| `vw_auditor/hashing.py` | `canonical` (v0.1: NFC, whitespace runs to one space, then strip the wrapper characters asterisk, underscore, backtick, double quote, single quote and space from both ends), `answer_hash`, `keccak256` (real Keccak via pycryptodome, not SHA3-256), `commitment` (v0.1: chainId, evaluator, jobId, provider, answerHash, salt; 168 packed bytes) |
| `vw_auditor/receipts.py` | `Receipt`, `encode` (abi.encode, 7 words), `leaf`, Merkle `root`, `proof`, `verify` |
| `vw_auditor/claims.py` | `BatchClaim`, `build_claim(receipts, provider, max_error_bps=500)` |
| `vw_auditor/audit.py` | `derive_seed`, `sample`, `check_claim`, `audit` (single-stage default, optional `TwoStage`) returning an `AuditResult` with evidence |
| `vw_auditor/power.py` | exact hypergeometric `p_dispute`, `min_bond`, `worst_case_bond`, CLI tables |
| `vw_auditor/designs.py` | single-stage design grid against the two targets, exact two-stage operating characteristics |
| `vw_auditor/vectors.py` | writes `vectors.json` after cross-checking every hash against Foundry `cast` |

Merkle tree: leaves stay in batch order; `parent = keccak256(min(a, b) ++ max(a, b))`; a level with an
odd node count promotes its last node unchanged. Proofs verify with OpenZeppelin `MerkleProof.verify`.

`audit(claim, receipts, rerun, n=20, seed=...)`:

1. Recomputes root, job count, paid total, provider and job-id uniqueness from the receipts. Any
   mismatch is an immediate dispute with the reasons in `claim_mismatches`; nothing is sampled.
2. Samples `min(n, paid count)` paid receipts. Fewer than 5 gives `INSUFFICIENT_SAMPLE`.
3. Calls `rerun(receipt)` on each sampled receipt; a different `answer_hash` counts as wrong.
4. Disputes when `wrong > floor(max_error_bps * sample_size / 10000)`, otherwise accepts. A dispute
   carries one `Evidence` per wrong receipt: leaf index, receipt, leaf, Merkle proof against the
   claimed root, and the rerun hash.

## Published sampling procedure

Anyone holding the receipts and the seed can recompute the sample. All hashes are keccak256; `uint256`
means 32 bytes big-endian; `++` is byte concatenation; the domain string is 18 ASCII bytes.

```
paid  = positions (0-based, batch order) of the receipts with paid == true
m     = len(paid);  k = min(n, m)
s     = keccak256(seed)                    # seed is an arbitrary public byte string
for i in 0 .. k-1:                         # partial Fisher-Yates shuffle
    span = m - i
    attempt = 0
    loop:
        v = uint256(keccak256("vw-audit-sample-v1" ++ s ++ uint256(i) ++ uint256(attempt)))
        if v < 2**256 - (2**256 mod span): break      # rejection step, removes modulo bias
        attempt += 1
    j = i + (v mod span)
    swap paid[i], paid[j]
sample = paid[0 .. k-1]                    # in draw order; values are Merkle leaf indices
```

Worked example (in `vectors.json`, reproduced with `cast keccak` alone): seed `0x7677`, paid indices
`[0, 1, 2, 4, 5, 6, 8, 9, 10]`, `n = 5` gives `[4, 6, 1, 9, 2]`.

Seed (SPEC v0.1 section 4): `derive_seed(claim_root, block_hash) =
keccak256(abi.encodePacked(bytes32 claimRoot, bytes32 blockHash))`, where `blockHash` is the hash of
the first block after the one containing the claim, so the provider cannot know the seed when it
commits to the batch. `audit` takes the seed as a required keyword argument and does not fetch a
block hash itself; the caller passes `seed=derive_seed(claim.root, block_hash)`.

A sample of size k begins with the sample of size k' < k for the same seed. The two-stage rule relies
on this: stage two is draws 21..60 of the same procedure.

## Power table

`uv run python -m vw_auditor.power` (optional `--price`, 6-decimal units, default 1000000):

```
P(dispute), exact hypergeometric, tau = 5%
wrong = ceil(x * B); dispute when sample wrong count > t = floor(tau * n)

    B   n  t     x=0.2%      x=5%     x=10%     x=25%     x=50%    x=100%
  100  10  0     0.1000    0.4162    0.6695    0.9521    0.9994    1.0000
  100  20  1     0.0000    0.2605    0.6370    0.9851    1.0000    1.0000
  100  40  2     0.0000    0.3139    0.8462    0.9999    1.0000    1.0000
 1000  10  0     0.0199    0.4027    0.6531    0.9445    0.9991    1.0000
 1000  20  1     0.0004    0.2640    0.6108    0.9767    1.0000    1.0000
 1000  40  2     0.0000    0.3229    0.7830    0.9991    1.0000    1.0000
```

B is the number of paid receipts. Two things to read off it:

- The `x=5%` column is a false-dispute rate. A batch sitting exactly at its claimed tolerance is
  disputed 26% of the time at the SPEC default `n = 20`, and a batch at 0.2% wrong is disputed 10%
  of the time at `n = 10, B = 100`, because `floor(0.05 * 10) = 0` tolerates no wrong answer at all.
- At `n = 20` a provider at 10% wrong, twice the tolerance, escapes about 4 audits in 10.

## Bond table

`min_bond(price, batch, x_bps, p_detect)` returns the smallest bond with
`p_detect * bond >= wrong * price`, where `wrong = ceil(x * B)` junk answers cost nothing to produce.
It returns `None` when `p_detect` is 0. `worst_case_bond` maximises over every wrong count above
`floor(tau * B)`, i.e. every share that actually breaks the claim.

```
Minimum bond (token, 6 decimals) at price 1.00 per job, tau = 5%
bond >= wrong * price / P(dispute); worst case is over every wrong count > floor(tau * B)

    B   n      x=10%     x=25%     x=50%    x=100%      worst at wrong
  100  10      14.94     26.26     50.03    100.00     100.00      100
  100  20      15.70     25.38     50.00    100.00     100.00      100
  100  40      11.82     25.00     50.00    100.00     100.00      100
 1000  10     153.12    264.68    500.47   1000.00    1000.00     1000
 1000  20     163.71    255.97    500.01   1000.00    1000.00     1000
 1000  40     127.71    250.21    500.00   1000.00    1000.00     1000
```

The worst case is always the all-junk batch: the bond has to equal the full batch revenue
`B * price`, whatever the sample size. This model assumes a disputed provider keeps the payments and
loses only the bond. If a successful dispute also claws back the batch payout, a smaller bond is
enough; that is a contract decision, not modelled here. Shares at or below the tolerance are excluded
because the claim permits them: up to `floor(tau * B)` junk answers are free by construction.

## Choosing n and the tolerance

Targets: an honest provider whose true error is half the tolerance is disputed under 1% of the time,
and a provider at twice the tolerance is disputed at least 90% of the time. B = 1000.

```
Single-stage designs, B = 1000: dispute when wrong > t = floor(tau * n)
false = P(dispute) at true error tau/2 (target < 1%); detect = P(dispute) at 2*tau (target >= 90%)

 tau    n   t    false   detect  meets both
  5%   20   1   0.0866   0.6108  no
  5%   40   2   0.0741   0.7830  no
  5%   60   3   0.0574   0.8705  no
  5%  180   9   0.0075   0.9933  yes (smallest n that does)
 10%   20   2   0.0736   0.7967  no
 10%   40   4   0.0445   0.9282  no
 10%   60   6   0.0254   0.9728  no
 10%  100  10   0.0077   0.9960  yes (smallest n that does)
```

None of the pairs (40, 5%), (60, 5%), (40, 10%), (60, 10%) meets both targets. All four fail on false
disputes; (40, 10%) and (60, 10%) meet the detection target. With the SPEC rule `t = floor(tau * n)`
the false-dispute target needs `tau * n` of about 9 to 10, which is n = 180 at 5% and n = 100 at 10%.
Of the four requested pairs (60, 10%) is the closest: 2.5% false disputes, 97.3% detection.

## Two-stage rule

`audit(..., two_stage=TwoStage(n1, n2, accept_max, dispute_above))`: rerun the first `n1` draws;
accept if `wrong <= accept_max`; dispute if `wrong > dispute_above`; otherwise rerun the next `n2`
draws and dispute when the combined wrong count exceeds `floor(tau * (n1 + n2))`.
`TwoStage.for_tolerance(bps)` gives `a = floor(tau * n1) - 1` and `r = floor(tau * (n1 + n2))`:
(0, 3) at 5% and (1, 6) at 10% for 20 + 40. With that `r`, an early dispute happens only when the
combined verdict is already certain, so every dispute also satisfies the SPEC criterion on the
receipts actually rerun. `audit` rejects a rule whose `dispute_above` is below `floor(tau * n1)`.
Without `two_stage` the behaviour is the SPEC default, one sample of n = 20.

```
Two-stage rule, B = 1000: rerun n1; accept if wrong <= a; dispute if wrong > r;
otherwise rerun n2 more and dispute when wrong > floor(tau * (n1 + n2)).
Each cell is P(dispute) / expected receipts rerun. Single-stage rows are for comparison.

 tau rule                        x=0.5%        x=2.5%       x=tau/2       x=2*tau  meets both
  5% 20+40 a=0 r=3        0.0000 /  23.9 0.0477 /  36.0 0.0477 /  36.0 0.7994 /  50.0  no
  5% 40+140 a=1 r=9       0.0000 /  42.0 0.0054 /  77.0 0.0054 /  77.0 0.9197 / 168.7  yes
  5% single n=20          0.0037 /  20.0 0.0866 /  20.0 0.0866 /  20.0 0.6108 /  20.0  no
  5% single n=40          0.0006 /  40.0 0.0741 /  40.0 0.0741 /  40.0 0.7830 /  40.0  no
  5% single n=60          0.0001 /  60.0 0.0574 /  60.0 0.0574 /  60.0 0.8705 /  60.0  no
  5% single n=180         0.0000 / 180.0 0.0075 / 180.0 0.0075 / 180.0 0.9933 / 180.0  yes
 10% 20+40 a=1 r=6        0.0000 /  20.1 0.0003 /  23.5 0.0198 /  30.6 0.9165 /  53.9  no
 10% 20+80 a=1 r=10       0.0000 /  20.3 0.0000 /  26.9 0.0055 /  41.1 0.9304 /  94.6  yes
 10% single n=20          0.0001 /  20.0 0.0119 /  20.0 0.0736 /  20.0 0.7967 /  20.0  no
 10% single n=40          0.0000 /  40.0 0.0023 /  40.0 0.0445 /  40.0 0.9282 /  40.0  no
 10% single n=60          0.0000 /  60.0 0.0004 /  60.0 0.0254 /  60.0 0.9728 /  60.0  no
 10% single n=100         0.0000 / 100.0 0.0000 / 100.0 0.0077 / 100.0 0.9960 / 100.0  yes
```

Reading it:

- 20 + 40 at 5% (a = 0, r = 3) beats single-stage n = 40 on every count: 4.8% false disputes against
  7.4%, 79.9% detection against 78.3%, and 23.9 / 36.0 expected reruns for an honest provider at
  0.5% / 2.5% true error against a flat 40. Against single-stage n = 60 it costs 40% to 60% less for
  honest providers and gives up 7 points of detection. It still misses both targets.
- 20 + 40 at 10% (a = 1, r = 6) has 2.0% false disputes and 91.7% detection at 20.1 / 23.5 expected
  reruns: better than single n = 40 on false disputes at about half the cost, but still over 1%.
- 20 + 80 at 10% (a = 1, r = 10) meets both targets: 0.55% false disputes, 93.0% detection, at
  20.3 / 26.9 / 41.1 expected reruns for true error 0.5% / 2.5% / 5%. The cheapest single-stage rule
  that meets both costs 100 reruns every time.
- At 5% tolerance no rule near this cost meets both; 40 + 140 (a = 1, r = 9) does at 42 / 77
  expected reruns, against 180 single-stage.

Recommendation: tolerance 10% with the two-stage rule 20 + 80, a = 1, r = 10
(`TwoStage.for_tolerance(1000, 20, 80)`). If the second stage must stay at 40, use 10% with
a = 1, r = 6 and accept a 2% false-dispute rate at half the tolerance. The two larger rules were
found by exact evaluation of a handful of candidates, not by an optimiser.

## Running

```
uv sync
uv run pytest
uv run python -m vw_auditor.power
uv run python -m vw_auditor.vectors    # rewrites vectors.json; needs Foundry cast, hashing only
```

`tests/test_vectors.py` re-checks `vectors.json` against `cast` when it is installed and skips that
one test otherwise. `tests/test_client_crosscheck.py` reads `../client/vectors.json` and checks its
v0.1 commitment entries against this package; it skips when the file is absent or still v0.

## vectors.json

For the Solidity and client sides: SPEC section 1 vectors (`spec.canonical` is now a list), one
v0.1 commitment, the seed derivation, five receipts with their
`abi.encode` bytes, leaf and proof against the five-leaf root, the root of the first 1..5 leaves
(covers odd-node promotion), and the sampling example. Leaves, roots, the commitment, the seed and the
sample were all recomputed with `cast abi-encode` / `cast keccak` before the file was written.

## Not done

- No chain integration: nothing reads claims from or writes to a contract, and nothing is deployed
  or broadcast.
- No real model rerun: `rerun` is an injected callable.
- Dispute submission is out of scope: `audit` returns the evidence bundle and stops.
- No block-hash source: `derive_seed` is implemented, but the caller supplies the block hash.
- The `ANSWER:` marker extraction of SPEC section 1 belongs to the provider adapter and is not here.
- The two-stage rule is not in the SPEC; a contract that checks dispute evidence against
  `floor(tau * n)` would need to know the sample size actually used.
- No receipt storage or transport format beyond the `Receipt` dataclass and `vectors.json`.
- Address checksums (EIP-55) are not validated; addresses are compared as bytes.
