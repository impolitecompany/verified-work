"""Batch claims, SPEC section 3."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .hashing import address_bytes
from .receipts import Receipt, leaf, root

DEFAULT_MAX_ERROR_BPS = 500


@dataclass(frozen=True)
class BatchClaim:
    """ "At most max_error_bps/10000 of the paid receipts in this batch have a wrong answer." """

    provider: str
    root: bytes
    job_count: int  # number of receipts (leaves), paid or not
    paid_total: int  # sum of price over paid receipts
    max_error_bps: int = DEFAULT_MAX_ERROR_BPS


def paid_total(receipts: Sequence[Receipt]) -> int:
    return sum(r.price for r in receipts if r.paid)


def build_claim(
    receipts: Sequence[Receipt], provider: str, max_error_bps: int = DEFAULT_MAX_ERROR_BPS
) -> BatchClaim:
    if not receipts:
        raise ValueError("a batch claim needs at least one receipt")
    if not 0 <= max_error_bps <= 10_000:
        raise ValueError(f"max_error_bps out of range: {max_error_bps}")
    want = address_bytes(provider)
    for r in receipts:
        if address_bytes(r.provider) != want:
            raise ValueError(f"receipt for job {r.job_id} belongs to provider {r.provider}")
    return BatchClaim(
        provider=provider,
        root=root([leaf(r) for r in receipts]),
        job_count=len(receipts),
        paid_total=paid_total(receipts),
        max_error_bps=max_error_bps,
    )
