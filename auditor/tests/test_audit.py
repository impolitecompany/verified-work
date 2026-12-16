from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Callable

import pytest

from vw_auditor.audit import AuditResult, Decision, TwoStage, audit, derive_seed, sample, threshold
from vw_auditor.claims import build_claim
from vw_auditor.hashing import keccak256
from vw_auditor.receipts import Receipt, verify

from .conftest import CALLER, PROVIDER, make_receipts

SEED = b"public-seed-1"
JUNK = keccak256(b"the trusted model disagrees")


def rerun_with_wrong(wrong_job_ids: set[int]) -> Callable[[Receipt], bytes]:
    return lambda r: JUNK if r.job_id in wrong_job_ids else r.answer_hash


def test_sample_is_deterministic_and_seed_dependent() -> None:
    receipts = make_receipts(200)
    first = sample(receipts, 20, SEED)
    assert first == sample(receipts, 20, SEED)
    assert first != sample(receipts, 20, b"public-seed-2")


def test_sample_pinned_vector() -> None:
    """Regression pin for the published procedure; a third party must reproduce this."""
    assert sample(make_receipts(50), 5, b"vw") == [42, 20, 13, 11, 19]


@pytest.mark.parametrize("seed", [bytes([i]) for i in range(25)])
def test_sample_never_repeats_and_only_draws_paid(seed: bytes) -> None:
    unpaid = frozenset(range(0, 60, 3))
    receipts = make_receipts(60, unpaid=unpaid)
    drawn = sample(receipts, 20, seed)
    assert len(drawn) == 20 == len(set(drawn))
    assert all(receipts[i].paid for i in drawn)


def test_sample_takes_every_paid_receipt_when_n_is_larger() -> None:
    receipts = make_receipts(12, unpaid=frozenset({0, 1, 2}))
    assert sorted(sample(receipts, 20, SEED)) == list(range(3, 12))
    assert sample(receipts, 0, SEED) == []


def test_sample_is_roughly_uniform() -> None:
    receipts = make_receipts(10)
    counts = Counter(i for s in range(2000) for i in sample(receipts, 3, s.to_bytes(4, "big")))
    assert set(counts) == set(range(10))
    assert all(480 <= c <= 720 for c in counts.values())  # expectation 600, sd about 20


def test_threshold_is_floor() -> None:
    assert [threshold(500, n) for n in (5, 19, 20, 39, 40)] == [0, 0, 1, 1, 2]


@pytest.mark.parametrize(("n", "bps"), [(20, 500), (40, 500), (20, 1500), (10, 500)])
def test_decision_at_threshold_boundary(n: int, bps: int) -> None:
    receipts = make_receipts(100)
    claim = build_claim(receipts, PROVIDER, max_error_bps=bps)
    drawn = sample(receipts, n, SEED)
    limit = bps * n // 10_000

    at_limit = {receipts[i].job_id for i in drawn[:limit]}
    accepted = audit(claim, receipts, rerun_with_wrong(at_limit), n, seed=SEED)
    assert accepted.decision is Decision.ACCEPT
    assert (accepted.wrong_count, accepted.threshold) == (limit, limit)
    assert accepted.sampled_indices == tuple(drawn)
    assert accepted.evidence == ()

    one_more = {receipts[i].job_id for i in drawn[: limit + 1]}
    disputed = audit(claim, receipts, rerun_with_wrong(one_more), n, seed=SEED)
    assert disputed.decision is Decision.DISPUTE
    assert (disputed.wrong_count, disputed.threshold) == (limit + 1, limit)
    assert disputed.claim_mismatches == ()


def test_default_sample_size_is_twenty() -> None:
    receipts = make_receipts(100)
    result = audit(build_claim(receipts, PROVIDER), receipts, rerun_with_wrong(set()), seed=SEED)
    assert len(result.sampled_indices) == 20 and result.threshold == 1


def test_evidence_proofs_verify_against_claimed_root() -> None:
    receipts = make_receipts(37, unpaid=frozenset({4, 9}))
    claim = build_claim(receipts, PROVIDER)
    wrong_ids = {r.job_id for r in receipts}
    result = audit(claim, receipts, rerun_with_wrong(wrong_ids), seed=SEED)
    assert result.decision is Decision.DISPUTE
    assert len(result.evidence) == result.wrong_count == 20
    assert [e.index for e in result.evidence] == list(result.sampled_indices)
    for item in result.evidence:
        assert item.receipt == receipts[item.index] and item.receipt.paid
        assert item.rerun_answer_hash == JUNK != item.receipt.answer_hash
        assert verify(claim.root, item.leaf, item.proof)


def test_rerun_is_only_called_on_sampled_receipts() -> None:
    receipts = make_receipts(100)
    seen: list[int] = []

    def rerun(r: Receipt) -> bytes:
        seen.append(r.job_id - 1)
        return r.answer_hash

    result = audit(build_claim(receipts, PROVIDER), receipts, rerun, seed=SEED)
    assert tuple(seen) == result.sampled_indices


@pytest.mark.parametrize("paid", [0, 1, 4])
def test_fewer_than_five_paid_is_insufficient(paid: int) -> None:
    receipts = make_receipts(30, unpaid=frozenset(range(paid, 30)))
    claim = build_claim(receipts, PROVIDER)
    result = audit(claim, receipts, rerun_with_wrong({r.job_id for r in receipts}), seed=SEED)
    assert result.decision is Decision.INSUFFICIENT_SAMPLE
    assert len(result.sampled_indices) == paid
    assert result.evidence == ()


def test_five_paid_is_enough_and_small_n_is_not() -> None:
    receipts = make_receipts(30, unpaid=frozenset(range(5, 30)))
    claim = build_claim(receipts, PROVIDER)
    all_wrong = rerun_with_wrong({r.job_id for r in receipts})
    assert audit(claim, receipts, all_wrong, seed=SEED).decision is Decision.DISPUTE
    full = make_receipts(30)
    small = audit(build_claim(full, PROVIDER), full, all_wrong, 4, seed=SEED)
    assert small.decision is Decision.INSUFFICIENT_SAMPLE


def assert_flagged(result: AuditResult, field: str) -> None:
    assert result.decision is Decision.DISPUTE
    assert any(m.startswith(field) for m in result.claim_mismatches)
    assert result.sampled_indices == () and result.evidence == ()


def test_claim_mismatches_are_immediate_disputes() -> None:
    receipts = make_receipts(30)
    claim = build_claim(receipts, PROVIDER)
    honest = rerun_with_wrong(set())
    replace = dataclasses.replace

    assert_flagged(audit(replace(claim, root=keccak256(b"x")), receipts, honest, seed=SEED), "root")
    assert_flagged(audit(replace(claim, job_count=31), receipts, honest, seed=SEED), "job_count")
    assert_flagged(audit(replace(claim, paid_total=1), receipts, honest, seed=SEED), "paid_total")
    assert_flagged(audit(replace(claim, provider=CALLER), receipts, honest, seed=SEED), "provider")

    altered = [replace(receipts[0], price=receipts[0].price + 1), *receipts[1:]]
    result = audit(claim, altered, honest, seed=SEED)
    assert_flagged(result, "root")
    assert_flagged(result, "paid_total")

    assert_flagged(audit(claim, receipts[:-1], honest, seed=SEED), "job_count")
    assert_flagged(audit(claim, [], honest, seed=SEED), "root")

    doubled = [*receipts, receipts[0]]
    assert_flagged(audit(build_claim(doubled, PROVIDER), doubled, honest, seed=SEED), "job_id")


def test_mismatch_disputes_even_when_sample_would_be_too_small() -> None:
    receipts = make_receipts(3)
    claim = dataclasses.replace(build_claim(receipts, PROVIDER), paid_total=0)
    assert_flagged(audit(claim, receipts, rerun_with_wrong(set()), seed=SEED), "paid_total")



def test_derive_seed_is_packed_root_then_block_hash() -> None:
    claim_root, block_hash = keccak256(b"root"), keccak256(b"block")
    assert derive_seed(claim_root, block_hash) == keccak256(claim_root + block_hash)
    assert derive_seed(claim_root, block_hash) != derive_seed(block_hash, claim_root)
    with pytest.raises(ValueError):
        derive_seed(claim_root, b"short")


def test_sample_prefix_property() -> None:
    receipts = make_receipts(200, unpaid=frozenset(range(0, 200, 7)))
    assert sample(receipts, 60, SEED)[:20] == sample(receipts, 20, SEED)


def test_two_stage_recommended_limits() -> None:
    assert TwoStage.for_tolerance(500) == TwoStage(20, 40, 0, 3)
    assert TwoStage.for_tolerance(1000) == TwoStage(20, 40, 1, 6)
    assert TwoStage.for_tolerance(1000, 20, 80) == TwoStage(20, 80, 1, 10)


DEFAULT_RULE = TwoStage(20, 40, 0, 3)


def run_two_stage(wrong_first: int, wrong_rest: int, rule: TwoStage = DEFAULT_RULE) -> AuditResult:
    receipts = make_receipts(200)
    claim = build_claim(receipts, PROVIDER)
    drawn = sample(receipts, rule.n1 + rule.n2, SEED)
    wrong = drawn[:wrong_first] + drawn[rule.n1 : rule.n1 + wrong_rest]
    calls: list[int] = []

    def rerun(r: Receipt) -> bytes:
        calls.append(r.job_id - 1)
        return JUNK if r.job_id - 1 in wrong else r.answer_hash

    result = audit(claim, receipts, rerun, seed=SEED, two_stage=rule)
    assert tuple(calls) == result.sampled_indices == tuple(drawn[: len(calls)])
    for item in result.evidence:
        assert verify(claim.root, item.leaf, item.proof)
    return result


def test_two_stage_accepts_early_without_touching_stage_two() -> None:
    result = run_two_stage(wrong_first=0, wrong_rest=40)
    assert result.decision is Decision.ACCEPT
    assert (result.stages, len(result.sampled_indices), result.wrong_count) == (1, 20, 0)


def test_two_stage_disputes_early_when_verdict_is_certain() -> None:
    result = run_two_stage(wrong_first=4, wrong_rest=0)
    assert result.decision is Decision.DISPUTE
    assert (result.stages, len(result.sampled_indices), result.wrong_count) == (1, 20, 4)
    assert result.threshold == 3 and len(result.evidence) == 4


@pytest.mark.parametrize(("first", "rest"), [(1, 0), (1, 2), (3, 0)])
def test_two_stage_second_stage_accepts_at_combined_threshold(first: int, rest: int) -> None:
    result = run_two_stage(first, rest)
    assert result.decision is Decision.ACCEPT
    assert (result.stages, len(result.sampled_indices)) == (2, 60)
    assert (result.wrong_count, result.threshold) == (first + rest, 3)
    assert result.evidence == ()


@pytest.mark.parametrize(("first", "rest"), [(1, 3), (3, 1), (2, 10)])
def test_two_stage_second_stage_disputes_above_combined_threshold(first: int, rest: int) -> None:
    result = run_two_stage(first, rest)
    assert result.decision is Decision.DISPUTE
    assert (result.stages, len(result.sampled_indices)) == (2, 60)
    assert (result.wrong_count, result.threshold) == (first + rest, 3)
    assert len(result.evidence) == first + rest


def test_two_stage_at_ten_percent() -> None:
    rule = TwoStage.for_tolerance(1000)
    receipts = make_receipts(200)
    claim = build_claim(receipts, PROVIDER, max_error_bps=1000)
    drawn = sample(receipts, 60, SEED)

    def decide(wrong_positions: list[int]) -> tuple[Decision, int, int]:
        ids = {receipts[drawn[i]].job_id for i in wrong_positions}
        r = audit(claim, receipts, rerun_with_wrong(ids), seed=SEED, two_stage=rule)
        return r.decision, r.stages, r.threshold

    assert decide([0]) == (Decision.ACCEPT, 1, 1)
    assert decide(list(range(7))) == (Decision.DISPUTE, 1, 6)
    assert decide([0, 1, 20, 21, 22, 23]) == (Decision.ACCEPT, 2, 6)
    assert decide([0, 1, 20, 21, 22, 23, 24]) == (Decision.DISPUTE, 2, 6)


def test_two_stage_small_batches() -> None:
    rule = TwoStage(20, 40, 0, 3)
    all_wrong = rerun_with_wrong(set(range(1, 100)))
    few = make_receipts(30, unpaid=frozenset(range(4, 30)))
    result = audit(build_claim(few, PROVIDER), few, all_wrong, seed=SEED, two_stage=rule)
    assert result.decision is Decision.INSUFFICIENT_SAMPLE

    # 12 paid: stage one is the whole batch, so the SPEC threshold floor(0.05 * 12) = 0 decides.
    small = make_receipts(12)
    one_wrong = rerun_with_wrong({small[0].job_id})
    result = audit(build_claim(small, PROVIDER), small, one_wrong, seed=SEED, two_stage=rule)
    assert (result.decision, result.stages, result.threshold) == (Decision.DISPUTE, 1, 0)

    # 30 paid: stage two has only 10 more; combined threshold is floor(0.05 * 30) = 1.
    mid = make_receipts(30)
    drawn = sample(mid, 60, SEED)
    two_wrong = rerun_with_wrong({mid[drawn[0]].job_id, mid[drawn[25]].job_id})
    result = audit(build_claim(mid, PROVIDER), mid, two_wrong, seed=SEED, two_stage=rule)
    assert (result.decision, result.stages, result.threshold) == (Decision.DISPUTE, 2, 1)
    assert len(result.sampled_indices) == 30


def test_two_stage_rejects_limits_looser_than_spec() -> None:
    receipts = make_receipts(100)
    claim = build_claim(receipts, PROVIDER)
    honest = rerun_with_wrong(set())
    with pytest.raises(ValueError):
        audit(claim, receipts, honest, seed=SEED, two_stage=TwoStage(20, 40, 0, 0))
    with pytest.raises(ValueError):
        audit(claim, receipts, honest, seed=SEED, two_stage=TwoStage(20, 40, 4, 3))


def test_two_stage_still_checks_the_claim_first() -> None:
    receipts = make_receipts(100)
    claim = dataclasses.replace(build_claim(receipts, PROVIDER), job_count=99)
    result = audit(claim, receipts, rerun_with_wrong(set()), seed=SEED, two_stage=TwoStage())
    assert_flagged(result, "job_count")
