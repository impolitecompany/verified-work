"""PLACEHOLDER: how credit gets onto a key. Checkout is NOT built.

No payment processor is integrated and none is imported. `ManualPayments` is the only
implementation: an operator runs `python -m vw_service.admin add-credit` and the credit appears.
A real implementation of `PaymentProvider` would create a checkout session, wait for the
processor's signed confirmation, and only then write the same ledger credit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .store import Store


@dataclass(frozen=True)
class CreditGrant:
    key_id: int
    amount_micro: int
    reference: str
    balance_micro: int


class PaymentProvider(Protocol):
    """Turns a confirmed payment into ledger credit. Amounts are integer micro-dollars."""

    name: str

    def add_credit(self, key_id: int, amount_micro: int, note: str) -> CreditGrant: ...


class ManualPayments:
    """An operator vouches that money was received. Stands in for checkout; takes no money itself."""

    name = "manual"

    def __init__(self, store: Store) -> None:
        self._store = store

    def add_credit(self, key_id: int, amount_micro: int, note: str = "") -> CreditGrant:
        reference = f"manual:{note}" if note else "manual"
        balance = self._store.credit(key_id, amount_micro, reference, funding="paid")
        return CreditGrant(key_id, amount_micro, reference, balance)
