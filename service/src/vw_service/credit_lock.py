"""Keeps the custodial caller's credit at the contract locked. Off unless `VW_MARKET_RENEW_LOCK=1`.

A job is admitted only while its caller's credit is locked until the job expires, and the contract allows a
lock of at most 30 days. Without a renewal every custodial job is refused on the day the lock runs out.

It sends one kind of transaction, `lock(token, until)` on the settlement contract: no money moves, and a
lock only ever gets longer. It signs with the same key as the refund sender, so it runs under that sender's
lease (`Refunder.exclusive`): the two never take the same nonce. Nothing is stored. What was sent is seen in
the lock itself, and while a transaction of this key is pending nothing more is sent.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from vw_client.canonical import keccak256
from vw_client.settlement import from_hex, to_hex
from vw_client.settlement_backend import RpcError
from vw_client.signers import Signer

from .config import ConfigError, MarketConfig
from .logs import log
from .mpp_refunds import Refunder
from .sender import TEMPO_EXTRA_GAS

_LOG = logging.getLogger("vw_service.credit_lock")

DAY = 86_400
LOCK = keccak256(b"lock(address,uint256)")[:4]
RENEW_BELOW = 15 * DAY
LOCK_FOR = 29 * DAY  # the contract refuses more than 30 days
ALERT_BELOW = 7 * DAY
LOOK_EVERY = 3_600
RETRY_EVERY = 300


class CreditLock:
    def __init__(
        self, market: MarketConfig, signer: Signer, refunder: Refunder, rpc: Callable[[str, list[Any]], Any],
        locked_until: Callable[[], int], clock: Callable[[], float] = time.time,
    ) -> None:  # fmt: skip
        if market.max_fee_per_gas <= 0:
            raise ConfigError("VW_MARKET_RENEW_LOCK needs VW_MARKET_MAX_FEE_PER_GAS above zero")
        if signer.address != refunder.signer.address:
            raise ConfigError("VW_MARKET_RENEW_LOCK signs with the refund sender's key, and the two differ")
        self.market, self.signer = market, signer
        self._refunder, self._rpc, self._locked_until, self._now = refunder, rpc, locked_until, clock
        self._next_look = self._next_alert = 0.0

    def run_once(self) -> str:
        """What was done: 'waiting', 'long enough', 'busy', 'pending', 'sent' or 'failed'."""
        now = self._now()
        if now < self._next_look:
            return "waiting"
        self._next_look = now + RETRY_EVERY
        try:
            left = self._locked_until() - now
        except RpcError as error:
            _LOG.warning("the credit lock could not be read: %s", error)
            return "failed"
        if left >= RENEW_BELOW:
            self._next_look = now + LOOK_EVERY
            return "long enough"
        try:
            outcome = self._renew(int(now) + LOCK_FOR)
        except RpcError as error:
            _LOG.error("the credit lock was not renewed: %s", error)
            outcome = "failed"
        if left < ALERT_BELOW and now >= self._next_alert:
            self._next_alert = now + DAY
            message = f"the credit lock runs out in {max(left, 0) / 3600:.0f} hours and is not renewed yet; last try: {outcome}"
            _LOG.critical("ALERT credit lock: %s", message)
            log(_LOG, "alert", source="credit_lock", message=message)
        return outcome

    def _renew(self, until: int) -> str:
        from pytempo import Call, TempoTransaction  # type: ignore[import-untyped]

        config, source = self.market, to_hex(self.signer.address)
        with self._refunder.exclusive() as free:
            if not free:
                return "busy"
            chain_id = int(self._rpc("eth_chainId", []), 16)
            if chain_id != config.chain_id:
                raise RpcError(f"the node is on chain {chain_id}, not {config.chain_id}")
            nonce, pending = (int(self._rpc("eth_getTransactionCount", [source, tag]), 16) for tag in ("latest", "pending"))
            if pending > nonce:
                return "pending"
            data = LOCK + bytes(12) + from_hex(config.token, 20) + until.to_bytes(32, "big")
            request = {"from": source, "to": config.settlement_address, "data": to_hex(data)}
            gas = int(self._rpc("eth_estimateGas", [request]), 16) * 13 // 10 + 30_000 + TEMPO_EXTRA_GAS
            if gas > config.max_gas:
                raise RpcError(f"it needs {gas} gas, above VW_MARKET_MAX_GAS")
            base_fee = int(str(self._rpc("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0")), 16)
            priority = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
            if config.max_priority_fee_per_gas:
                priority = min(priority, config.max_priority_fee_per_gas)
            if base_fee + priority > config.max_fee_per_gas:
                raise RpcError("the network fee is above VW_MARKET_MAX_FEE_PER_GAS")
            raw = self.signer.sign_transaction(
                TempoTransaction.create(
                    chain_id=chain_id, gas_limit=gas, max_fee_per_gas=min(2 * base_fee + priority, config.max_fee_per_gas),
                    max_priority_fee_per_gas=priority, nonce=nonce, fee_token=config.fee_token or config.token,
                    calls=(Call.create(to=config.settlement_address, value=0, data=data),),
                )
            )  # fmt: skip
            self._rpc("eth_sendRawTransaction", [to_hex(raw)])
        _LOG.info("credit lock: renewal until %d sent in %s", until, to_hex(keccak256(raw)))
        return "sent"


__all__ = ["CreditLock"]
