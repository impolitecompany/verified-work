"""Credit an operator adds by hand (`python -m vw_service.admin add-credit`). Card payments are in card_payments.py."""

from __future__ import annotations

from dataclasses import dataclass

from .store import Store


@dataclass(frozen=True)
class CreditGrant:
    key_id: int
    amount_micro: int
    reference: str
    balance_micro: int


class ManualPayments:
    """An operator vouches that money was received. Takes no money itself."""

    name = "manual"

    def __init__(self, store: Store) -> None:
        self._store = store

    def add_credit(self, key_id: int, amount_micro: int, note: str = "") -> CreditGrant:
        reference = f"manual:{note}" if note else "manual"
        balance = self._store.credit(key_id, amount_micro, reference, funding="paid")
        return CreditGrant(key_id, amount_micro, reference, balance)
