"""Raises the alarm when accounts hold more paid credit than the custodial caller can spend at the contract.

Paid credit is a promise of answers. Every answer bought with it is a job of the custodial caller, admitted
only while that caller's credit at the settlement contract covers the job's budget. Paid credit above that
credit is credit the service has sold and cannot serve until the contract is funded again.

The comparison is one to one, which is on the careful side: a job is charged what its providers are paid and
the contract's fee, not the price the account paid for it. Trial credit is left out: it is a gift with its
own spend caps. Both amounts are micro-dollars, since the settlement token has six decimals.

Nothing is sent or stored. Short is one `alert` log line a day for as long as it lasts, like the other alarms.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from vw_client.settlement_backend import RpcError

from .logs import log
from .store import DAY, Store

_LOG = logging.getLogger("vw_service.backing")

LOOK_EVERY = 3_600
RETRY_EVERY = 300


class BackingWatch:
    """`credit`: the custodial caller's credit at the contract; `held`: the budgets of its open jobs."""

    def __init__(self, store: Store, credit: Callable[[], int], held: Callable[[], int], clock: Callable[[], float] = time.time) -> None:
        self._store, self._credit, self._held, self._now = store, credit, held, clock
        self._next_look = self._next_alert = 0.0

    def run_once(self) -> str:
        """What was found: 'waiting', 'covered', 'short' or 'failed'."""
        now = self._now()
        if now < self._next_look:
            return "waiting"
        self._next_look = now + RETRY_EVERY
        try:
            credit = self._credit()
        except RpcError as error:
            _LOG.warning("the custodial caller's credit could not be read: %s", error)
            return "failed"
        self._next_look = now + LOOK_EVERY
        paid, free = self._store.paid_credit_outstanding(), max(credit - self._held(), 0)
        log(_LOG, "backing", paid_micro=paid, credit_micro=credit, free_micro=free)
        if paid <= free:
            self._next_alert = 0.0  # the next shortfall is said at once
            return "covered"
        if now >= self._next_alert:
            self._next_alert = now + DAY
            message = (
                f"accounts hold {paid} micro-dollars of paid credit and the custodial caller has {free} free at the "
                f"contract ({credit} less its open jobs): fund the contract, or stop selling credit"
            )
            _LOG.critical("ALERT backing: %s", message)
            log(_LOG, "alert", source="backing", message=message)
        return "short"


__all__ = ["BackingWatch"]
