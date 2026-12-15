"""Audit policy, SPEC section 4: seeded sampling of paid receipts, rerun, decide.

Published sampling procedure (everything is keccak256; integers are 32-byte big-endian):

    paid  = positions (0-based, batch order) of the receipts with paid == true
    m     = len(paid);  k = min(n, m)
    s     = keccak256(seed)
    for i in 0 .. k-1:                      # partial Fisher-Yates shuffle
        span = m - i
        attempt = 0
        loop:
            v = uint256(keccak256("vw-audit-sample-v1" ++ s ++ uint256(i) ++ uint256(attempt)))
            if v < 2**256 - (2**256 mod span): break     # rejection step, removes modulo bias
            attempt += 1
        j = i + (v mod span)
        swap paid[i], paid[j]
    sample = paid[0 .. k-1]                 # in draw order

The sampled values are indices into the full receipt list, i.e. Merkle leaf indices.
The first k' entries of a sample of size k are the sample of size k' for the same seed, which is
what lets the two-stage rule extend a first-stage sample without a second procedure.

Seed (SPEC v0.1): seed = keccak256(abi.encodePacked(bytes32 claimRoot, bytes32 blockHash)), where
blockHash is the hash of the first block after the one containing the claim. See `derive_seed`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from .claims import BatchClaim, paid_total
from .hashing import address_bytes, bytes32, keccak256, uint256_bytes
from .receipts import Receipt, leaf, proof, root

SAMPLE_DOMAIN = b"vw-audit-sample-v1"
DEFAULT_SAMPLE_SIZE = 20
MIN_SAMPLE_SIZE = 5


class Decision(Enum):
    DISPUTE = "dispute"
    ACCEPT = "accept"
    INSUFFICIENT_SAMPLE = "insufficient_sample"


@dataclass(frozen=True)
class Evidence:
    """One wrong receipt, provable against the claimed root."""

    index: int  # leaf index in the batch
    receipt: Receipt
    leaf: bytes
    proof: tuple[bytes, ...]
    rerun_answer_hash: bytes


@dataclass(frozen=True)
class TwoStage:
    """Optional two-stage rule: rerun n1; accept if wrong <= accept_max, dispute if
    wrong > dispute_above, otherwise rerun n2 more and decide on all n1 + n2 against the tolerance.
    """

    n1: int = 20
    n2: int = 40
    accept_max: int = 0
    dispute_above: int = 3

    @classmethod
    def for_tolerance(cls, max_error_bps: int, n1: int = 20, n2: int = 40) -> TwoStage:
        """Recommended limits: accept one below the stage-one SPEC threshold; dispute early only
        when the combined verdict is already certain. (0, 3) at 5%, (1, 6) at 10%."""
        return cls(n1, n2, max(threshold(max_error_bps, n1) - 1, 0), threshold(max_error_bps, n1 + n2))


@dataclass(frozen=True)
class AuditResult:
    decision: Decision
    claim_mismatches: tuple[str, ...]  # non-empty means immediate dispute, nothing sampled
    sampled_indices: tuple[int, ...]  # the receipts actually rerun, in draw order
    wrong_count: int
    threshold: int  # the limit the wrong count was last compared against
    evidence: tuple[Evidence, ...]
    stages: int = 1


def derive_seed(claim_root: bytes, block_hash: bytes) -> bytes:
    """SPEC section 4: keccak256(abi.encodePacked(bytes32 claimRoot, bytes32 blockHash)).

    `block_hash` is the hash of the first block after the one containing the claim, so the
    provider cannot know the seed when it commits to the batch.
    """
    return keccak256(bytes32(claim_root) + bytes32(block_hash))


def _draw(seed_hash: bytes, i: int, span: int) -> int:
    """Uniform integer in [0, span) derived from keccak256, by rejection sampling."""
    limit = 2**256 - (2**256 % span)
    attempt = 0
    while True:
        preimage = SAMPLE_DOMAIN + seed_hash + uint256_bytes(i) + uint256_bytes(attempt)
        v = int.from_bytes(keccak256(preimage), "big")
        if v < limit:
            return v % span
        attempt += 1


def sample(receipts: Sequence[Receipt], n: int, seed: bytes) -> list[int]:
    """min(n, paid count) distinct indices of paid receipts, uniform, in draw order."""
    if n < 0:
        raise ValueError("n must be non-negative")
    paid = [i for i, r in enumerate(receipts) if r.paid]
    k = min(n, len(paid))
    seed_hash = keccak256(seed)
    for i in range(k):
        j = i + _draw(seed_hash, i, len(paid) - i)
        paid[i], paid[j] = paid[j], paid[i]
    return paid[:k]


def threshold(max_error_bps: int, sample_size: int) -> int:
    """floor(maxErrorBps/10000 * n), in integer arithmetic."""
    return max_error_bps * sample_size // 10_000


def check_claim(claim: BatchClaim, receipts: Sequence[Receipt]) -> list[str]:
    """Recompute the claim from the receipts; return one message per mismatch."""
    problems: list[str] = []
    if claim.job_count != len(receipts):
        problems.append(f"job_count: claimed {claim.job_count}, receipts give {len(receipts)}")
    total = paid_total(receipts)
    if claim.paid_total != total:
        problems.append(f"paid_total: claimed {claim.paid_total}, receipts give {total}")
    if not receipts:
        problems.append("root: no receipts to recompute it from")
    elif root([leaf(r) for r in receipts]) != claim.root:
        problems.append("root: claimed root does not match the receipts")
    want = address_bytes(claim.provider)
    foreign = [r.job_id for r in receipts if address_bytes(r.provider) != want]
    if foreign:
        problems.append(f"provider: receipts for other providers, job ids {foreign[:5]}")
    job_ids = [r.job_id for r in receipts]
    if len(set(job_ids)) != len(job_ids):
        problems.append("job_id: duplicate job ids in the batch")
    return problems


def audit(
    claim: BatchClaim,
    receipts: Sequence[Receipt],
    rerun: Callable[[Receipt], bytes],
    n: int = DEFAULT_SAMPLE_SIZE,
    *,
    seed: bytes,
    two_stage: TwoStage | None = None,
) -> AuditResult:
    """Check the claim, then sample, rerun and decide. `rerun` stands in for the trusted model.

    Default is the SPEC rule: one sample of n, dispute when wrong > floor(tau * sample size).
    With `two_stage`, n is ignored and the TwoStage rule is applied to the first n1 + n2 draws.
    """
    problems = check_claim(claim, receipts)
    if problems:
        return AuditResult(Decision.DISPUTE, tuple(problems), (), 0, 0, ())

    first_size = two_stage.n1 if two_stage else n
    drawn = sample(receipts, first_size + (two_stage.n2 if two_stage else 0), seed)
    first, rest = drawn[:first_size], drawn[first_size:]
    limit = threshold(claim.max_error_bps, len(first))
    if len(first) < MIN_SAMPLE_SIZE:
        return AuditResult(Decision.INSUFFICIENT_SAMPLE, (), tuple(first), 0, limit, ())

    if two_stage and not two_stage.accept_max <= two_stage.dispute_above >= limit:
        raise ValueError("two-stage limits must satisfy accept_max <= dispute_above >= floor(tau * n1)")

    leaves = [leaf(r) for r in receipts]

    def wrong_among(indices: Sequence[int]) -> list[Evidence]:
        found: list[Evidence] = []
        for index in indices:
            rerun_hash = rerun(receipts[index])
            if rerun_hash != receipts[index].answer_hash:
                path = tuple(proof(leaves, index))
                found.append(Evidence(index, receipts[index], leaves[index], path, rerun_hash))
        return found

    def decide(indices: Sequence[int], evidence: list[Evidence], limit: int, stages: int) -> AuditResult:
        disputed = len(evidence) > limit
        return AuditResult(
            Decision.DISPUTE if disputed else Decision.ACCEPT,
            (),
            tuple(indices),
            len(evidence),
            limit,
            tuple(evidence) if disputed else (),
            stages,
        )

    evidence = wrong_among(first)
    if two_stage is None:
        return decide(first, evidence, limit, 1)
    if len(evidence) <= two_stage.accept_max:
        return decide(first, evidence, two_stage.accept_max, 1)
    if len(evidence) > two_stage.dispute_above or not rest:
        return decide(first, evidence, two_stage.dispute_above if rest else limit, 1)
    evidence += wrong_among(rest)
    return decide(drawn, evidence, threshold(claim.max_error_bps, len(drawn)), 2)
