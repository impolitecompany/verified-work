from __future__ import annotations

from collections.abc import Callable

import pytest

from vw_auditor.hashing import answer_hash, keccak256
from vw_auditor.receipts import Receipt

PROVIDER = "0x00000000000000000000000000000000000000d1"
CALLER = "0x00000000000000000000000000000000000000c1"
TASK_CLASS = keccak256(b"test-class")

ReceiptFactory = Callable[..., list[Receipt]]


def make_receipts(count: int, unpaid: frozenset[int] = frozenset(), price: int = 1_000) -> list[Receipt]:
    return [
        Receipt(i + 1, TASK_CLASS, CALLER, PROVIDER, answer_hash(f"answer {i}"), price, i not in unpaid)
        for i in range(count)
    ]


@pytest.fixture
def receipts_factory() -> ReceiptFactory:
    return make_receipts
