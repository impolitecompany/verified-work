from __future__ import annotations

import pytest

from vw_auditor.claims import build_claim
from vw_auditor.receipts import leaf, root

from .conftest import CALLER, PROVIDER, make_receipts


def test_build_claim_totals() -> None:
    receipts = make_receipts(10, unpaid=frozenset({2, 5}), price=300)
    claim = build_claim(receipts, PROVIDER)
    assert claim.provider == PROVIDER
    assert claim.root == root([leaf(r) for r in receipts])
    assert claim.job_count == 10
    assert claim.paid_total == 8 * 300
    assert claim.max_error_bps == 500
    assert build_claim(receipts, PROVIDER, max_error_bps=100).max_error_bps == 100


def test_build_claim_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        build_claim([], PROVIDER)
    with pytest.raises(ValueError):
        build_claim(make_receipts(3), CALLER)
    with pytest.raises(ValueError):
        build_claim(make_receipts(3), PROVIDER, max_error_bps=10_001)
