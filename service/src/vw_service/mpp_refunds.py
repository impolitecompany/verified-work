"""The refund sender: sends back, from the address that received an MPP payment, what the purchase did not
cost. Off unless `VW_MPP_AUTO_REFUND=1`; without it refunds stay recorded as owed for the operator.

An MPP `charge` for an answer is an escrow of the most the job can cost (mpp_gateway.py). When the job is
delivered the ledger keeps the job's cost and records the rest as owed (`refund_state = 'owed'`); when nothing
is delivered the whole amount is owed. This module turns owed into sent.

What it will and will not do:

- Who signs: the custodial caller key (`VW_MARKET_CUSTODIAL_KMS_KEY`, or a local key on testnet). It refuses to
  start unless that key's address is `VW_MPP_RECIPIENT`, so a refund only ever moves money that payments
  brought in, out of the account they arrived at.
- What it sends: only `transfer(payer, amount)` on the MPP currency, to the paying address recorded with the
  payment, on the MPP chain, with no value. Nothing else can be built here.
- How much: never more than `refund_due` (the payment less the job's cost, so never more than was paid), less
  the most the refund transfer itself can cost (`gas limit x max fee per gas` of the signed transaction). The
  ledger checks `net + gas <= refund_due <= amount` in the same statement that records the send. A net refund
  below that gas, or below `VW_MPP_MIN_REFUND`, is not sent: it is marked `kept`, with the reason, on the
  payment record.
- Never twice: the signed transaction is written to the payment's row (`refund_raw`, `refund_nonce`, its hash)
  before it is broadcast, and only a row in `owed` can be signed. After a restart, a refund in `sending` is
  looked up by hash and, while its nonce is unused, broadcast again byte for byte; the same signed transaction
  can be mined once at most. A refund is signed again only once the chain proves the first one can never be
  mined: it reverted (no token moved), or its nonce was taken by another transaction while, ten minutes after
  it was sent, the node knows neither its receipt nor the transaction. A successful receipt is always final.
  Each such failure counts; after `MAX_REFUND_ATTEMPTS` the refund is left for the operator.
- One refund in flight at a time, serialised across processes by a lease row on top of a process lock.
- Caps: the network fee must be within `VW_MARKET_MAX_FEE_PER_GAS` (required), gas within
  `VW_MARKET_MAX_GAS`, and the value refunded per UTC day within `VW_MPP_REFUND_DAILY_USD`. Mainnet (4217)
  needs `VW_MARKET_ALLOW_MAINNET=1`, and the node's chain id is checked before every pass and every broadcast.
- When: on the answer jobs' timer (every 30 s), right after the ledger's reconcile, so it survives restarts
  with no state of its own outside the database.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from vw_client.canonical import keccak256
from vw_client.settlement import from_hex, to_hex
from vw_client.settlement_backend import RpcError
from vw_client.signers import Signer

from .config import TEMPO_MAINNET, ConfigError, MarketConfig, MppSettings
from .db import Database
from .logs import log
from .mpp_gateway import EMPTY_REQUEST, PaymentLedger, PaymentRow
from .sender import FEE_MANAGER, TEMPO_EXTRA_GAS, TRANSFER_TOPIC, fee_micro

_LOG = logging.getLogger("vw_service.refunds")

TRANSFER = keccak256(b"transfer(address,uint256)")[:4]
LEASE_SECONDS = 120
EMPTY_REQUEST_SHARE = 10  # refunds of payments for empty requests use at most this fraction of the daily cap
PAYER_SHARE = 2  # a payer who was sent this fraction of the daily cap waits for the next day
MAX_PER_PASS = 20  # refunds sent one after another in a pass, each confirmed before the next is signed
DROP_AFTER_SECONDS = 600  # a refund whose nonce was used is taken as dropped only this long after it was sent
STATE = """CREATE TABLE IF NOT EXISTS mpp_refund_state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    expires_at BIGINT NOT NULL
)"""


def transfer_data(to: str, amount: int) -> bytes:
    return TRANSFER + bytes(12) + from_hex(to, 20) + amount.to_bytes(32, "big")


class Refunder:
    def __init__(
        self,
        settings: MppSettings,
        market: MarketConfig,
        ledger: PaymentLedger,
        database: Database,
        rpc: Callable[[str, list[Any]], Any],
        signer: Signer,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        receipt_wait: float = 5.0,
    ) -> None:
        if not settings.auto_refund:
            raise ConfigError("automatic refunds are off: set VW_MPP_AUTO_REFUND=1 to turn them on")
        if from_hex(settings.recipient, 20) != signer.address:
            raise ConfigError(
                "VW_MPP_AUTO_REFUND refuses to start: refunds are sent by the custodial caller key, so VW_MPP_RECIPIENT "
                f"must be its address ({to_hex(signer.address)})"
            )
        if market.max_fee_per_gas <= 0:
            raise ConfigError("VW_MPP_AUTO_REFUND needs VW_MARKET_MAX_FEE_PER_GAS above zero")
        if settings.chain_id == TEMPO_MAINNET and not market.allow_mainnet:
            raise ConfigError("VW_MPP_AUTO_REFUND on mainnet (4217) needs VW_MARKET_ALLOW_MAINNET=1")
        self.settings, self.market, self.ledger, self.signer = settings, market, ledger, signer
        self._db, self._rpc, self._now, self._sleep, self._receipt_wait = database, rpc, clock, sleep, receipt_wait
        self._token = from_hex(settings.currency, 20)
        self._holder = uuid.uuid4().hex
        self._local = threading.Lock()
        with database.begin(True) as con:
            con.execute(STATE)
        ledger.auto_refund = True

    # -- the lease ------------------------------------------------------------------------------------

    def _lease(self) -> bool:
        now = int(self._now())
        with self._db.begin(True) as con:
            row = con.execute("SELECT value, expires_at FROM mpp_refund_state WHERE name = 'lease'").fetchone()
            if row is not None and row[0] != self._holder and int(row[1]) > now:
                return False
            con.execute("DELETE FROM mpp_refund_state WHERE name = 'lease'")
            con.execute(
                "INSERT INTO mpp_refund_state (name, value, expires_at) VALUES ('lease', ?, ?)", (self._holder, now + LEASE_SECONDS)
            )
        return True

    def _release(self) -> None:
        with self._db.begin(True) as con:
            con.execute("DELETE FROM mpp_refund_state WHERE name = 'lease' AND value = ?", (self._holder,))

    def _alert(self, message: str, *args: Any) -> None:
        _LOG.critical("ALERT refunds: " + message, *args)
        # The line the alarm counts: a JSON field no request can set (request lines carry event "request").
        log(_LOG, "alert", source="refunds", message=(message % args if args else message)[:500])

    # -- one pass -------------------------------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        """Looks at the refund in flight, then sends the next one owed. A second caller, in this process or
        another, gets `{"busy": True}`."""
        with self.exclusive() as free:
            return self._pass() if free else {"busy": True}

    @contextmanager
    def exclusive(self) -> Iterator[bool]:
        """Whether this process may send with the key now; nobody else does until the block ends."""
        if not self._local.acquire(blocking=False):
            yield False
            return
        try:
            if not self._lease():
                yield False
                return
            try:
                yield True
            finally:
                self._release()
        finally:
            self._local.release()

    def _check_chain(self) -> None:
        chain_id = int(self._rpc("eth_chainId", []), 16)
        if chain_id != self.settings.chain_id:
            raise RpcError(f"the node is on chain {chain_id}, refunds are sent on chain {self.settings.chain_id} only")

    def _pass(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"sent": [], "confirmed": [], "kept": [], "failed": [], "stopped": None}
        try:
            self._check_chain()
        except RpcError as error:
            self._alert("%s", error)
            return summary | {"stopped": str(error)}
        for row in self.ledger.refunds_sending():
            self._look(row, summary)
        if self.ledger.refunds_sending():
            return summary | {"stopped": "a refund is in flight"}
        day_start = int(self._now()) // 86400 * 86400
        payer_cap = self.settings.refund_daily_cap // PAYER_SHARE
        for row in self.ledger.refunds_due(MAX_PER_PASS, since=day_start, payer_cap=payer_cap):
            if self.ledger.refunded_since(day_start, payer=row.payer) >= payer_cap:
                continue  # reached within this pass
            if row.refund_reason == EMPTY_REQUEST:
                share = self.settings.refund_daily_cap // EMPTY_REQUEST_SHARE
                if self.ledger.refunded_since(day_start, EMPTY_REQUEST) + row.refund_due > share:
                    summary["stopped"] = "refunds of empty requests wait for the next UTC day"
                    break  # they come last, so no other refund waits behind one
            try:
                outcome = self._send(row)
            except RpcError as error:
                summary["stopped"] = str(error)
                break
            if outcome == "kept":
                summary["kept"].append(row.payment_id)
                continue
            if outcome == "sent":
                summary["sent"].append(row.payment_id)
                deadline = time.monotonic() + self._receipt_wait  # Tempo blocks are well under a second
                while True:
                    sent = self.ledger.get(row.payment_id)
                    if sent is None or sent.refund_state != "sending":
                        break
                    self._look(sent, summary, rebroadcast=False)
                    if time.monotonic() >= deadline or self.ledger.refunds_sending() == []:
                        break
                    self._sleep(0.5)
                if self.ledger.refunds_sending():
                    summary["stopped"] = "a refund is in flight"
                    break
        return summary

    def _send(self, row: PaymentRow) -> str:
        """Signs, records and broadcasts one refund. Returns 'sent', 'kept' or 'skipped'. Raises `RpcError`
        when nothing more may be sent now (a cap, the fee, the chain)."""
        config = self.market
        source = to_hex(self.signer.address)
        estimate_net = row.refund_due
        request = {"from": source, "to": to_hex(self._token), "data": to_hex(transfer_data(row.payer, estimate_net))}
        try:
            estimate = int(self._rpc("eth_estimateGas", [request]), 16)
        except RpcError as error:
            self._alert("refund %s: the transfer's dry run fails (is the recipient funded?): %s", row.payment_id, error)
            raise
        gas = estimate * 13 // 10 + 30_000 + TEMPO_EXTRA_GAS
        if gas > config.max_gas:
            raise RpcError(f"a refund needs {gas} gas, above VW_MARKET_MAX_GAS")
        base_fee = int(str(self._rpc("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0")), 16)
        priority = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
        if config.max_priority_fee_per_gas:
            priority = min(priority, config.max_priority_fee_per_gas)
        if base_fee + priority > config.max_fee_per_gas:
            self._alert("the network fee (%d base + %d priority) is above VW_MARKET_MAX_FEE_PER_GAS; refunds wait", base_fee, priority)
            raise RpcError("the network fee is above VW_MARKET_MAX_FEE_PER_GAS")
        max_fee = min(2 * base_fee + priority, config.max_fee_per_gas)
        refund_gas = fee_micro(gas, max_fee)  # the most this transfer can cost; it comes out of the refund
        net = row.refund_due - refund_gas
        if net < max(refund_gas, self.settings.min_refund, 1):
            note = (
                f"not sent: {row.refund_due} base units owed, the transfer may cost {refund_gas}, "
                f"the dust limit is {self.settings.min_refund}"
            )
            self.ledger.refund_kept(row.payment_id, note)
            _LOG.info("refund of %s kept: %s", row.payment_id, note)
            return "kept"
        day_start = int(self._now()) // 86400 * 86400
        refunded = self.ledger.refunded_since(day_start)
        if refunded + net > self.settings.refund_daily_cap:
            self._alert(
                "the daily refund cap is reached (%d base units sent today, %d next, cap %d); refunds wait for the next UTC day",
                refunded, net, self.settings.refund_daily_cap,
            )  # fmt: skip
            raise RpcError("the daily refund cap is reached")
        nonce = int(self._rpc("eth_getTransactionCount", [source, "pending"]), 16)
        raw = self._signed(transfer_data(row.payer, net), nonce, gas, max_fee, priority)
        tx_hash = to_hex(keccak256(raw))
        self._check_chain()  # again, immediately before the refund is put on record and broadcast
        if not self.ledger.refund_signed(row.payment_id, net=net, gas=refund_gas, nonce=nonce, raw=to_hex(raw), tx_hash=tx_hash):
            return "skipped"  # no longer owed (the operator marked it sent), or the amount does not fit what is owed
        self._broadcast(raw, row.payment_id)
        _LOG.info("refund %s sent: %d base units to %s, transaction %s, nonce %d", row.payment_id, net, row.payer, tx_hash, nonce)
        return "sent"

    def _signed(self, data: bytes, nonce: int, gas: int, max_fee: int, priority: int) -> bytes:
        from pytempo import Call, TempoTransaction  # type: ignore[import-untyped]

        transaction = TempoTransaction.create(
            chain_id=self.settings.chain_id, gas_limit=gas, max_fee_per_gas=max_fee, max_priority_fee_per_gas=priority,
            nonce=nonce, fee_token=to_hex(self._token), calls=(Call.create(to=to_hex(self._token), value=0, data=data),),
        )  # fmt: skip
        return self.signer.sign_transaction(transaction)

    def _broadcast(self, raw: bytes, payment_id: str) -> None:
        try:
            self._rpc("eth_sendRawTransaction", [to_hex(raw)])
        except RpcError as error:
            # Not proof that it was not received: it stays `sending`, and the next pass looks it up and
            # broadcasts the same bytes again until the chain shows what became of it.
            if "already known" not in str(error).lower():
                _LOG.error("refund %s: the node refused the broadcast, it is tried again next pass: %s", payment_id, error)

    def _look(self, row: PaymentRow, summary: dict[str, Any], rebroadcast: bool = True) -> None:
        """What became of a refund in `sending`."""
        tx_hash = row.refund_reference or ""
        receipt = self._rpc("eth_getTransactionReceipt", [tx_hash]) if tx_hash else None
        if isinstance(receipt, dict) and receipt.get("blockNumber") is not None:
            if int(str(receipt.get("status", "0x0")), 16) == 1:
                # Our own signed transfer succeeded, so the token moved (a TIP-20 transfer reverts otherwise).
                # It is never treated as failed from here: that could send the refund twice.
                if not self._moved(receipt, row):
                    self._alert("refund %s: %s succeeded and its receipt shows no matching Transfer log", row.payment_id, tx_hash)
                self.ledger.refund_confirmed(row.payment_id, tx_hash)
                summary["confirmed"].append(row.payment_id)
                _LOG.info("refund %s confirmed in %s, network fee %d base units", row.payment_id, tx_hash, self._fee(receipt))
                return
            self.ledger.refund_failed(row.payment_id, f"{tx_hash} was included and reverted")
            summary["failed"].append(row.payment_id)
            self._alert("refund %s: transaction %s was included and reverted; no token moved", row.payment_id, tx_hash)
            return
        latest = int(self._rpc("eth_getTransactionCount", [to_hex(self.signer.address), "latest"]), 16)
        if row.refund_nonce is not None and latest > row.refund_nonce:
            # The nonce was used and our transaction has no receipt. A node that lags can say that of a mined
            # transaction, so it is believed only after DROP_AFTER_SECONDS and a second lookup by hash.
            if self._now() - (row.refund_sent_at or 0) < DROP_AFTER_SECONDS:
                return
            if self._rpc("eth_getTransactionByHash", [tx_hash]) is not None:
                return  # the node knows it: wait for its receipt
            self.ledger.refund_failed(row.payment_id, f"nonce {row.refund_nonce} was used by another transaction")
            summary["failed"].append(row.payment_id)
            self._alert(
                "refund %s: nonce %d of the custodial key was used by a transaction this sender did not make",
                row.payment_id, row.refund_nonce,
            )  # fmt: skip
            return
        if rebroadcast and row.refund_raw:
            self._broadcast(from_hex(row.refund_raw), row.payment_id)  # the same bytes: mined once at most

    def _moved(self, receipt: dict[str, Any], row: PaymentRow) -> bool:
        """Whether the receipt shows the refund: a Transfer of the token from this key to the payer."""
        for entry in receipt.get("logs", []) or []:
            try:
                topics = [from_hex(topic, 32) for topic in entry["topics"]]
                if from_hex(entry["address"], 20) != self._token or len(topics) < 3 or topics[0] != TRANSFER_TOPIC:
                    continue
                to_payer = topics[1][12:] == self.signer.address and topics[2][12:] == from_hex(row.payer, 20)
                if to_payer and int(str(entry["data"]), 16) == row.refund_amount:
                    return True
            except (KeyError, TypeError, ValueError):
                continue
        return False

    def _fee(self, receipt: dict[str, Any]) -> int:
        paid = 0
        for entry in receipt.get("logs", []) or []:
            try:
                topics = [from_hex(topic, 32) for topic in entry["topics"]]
                if topics[0] == TRANSFER_TOPIC and topics[1][12:] == self.signer.address and topics[2][12:] == FEE_MANAGER:
                    paid += int(str(entry["data"]), 16)
            except (KeyError, TypeError, ValueError, IndexError):
                continue
        if paid:
            return paid
        try:
            return fee_micro(int(str(receipt["gasUsed"]), 16), int(str(receipt["effectiveGasPrice"]), 16))
        except (KeyError, TypeError, ValueError):
            return 0

    def status(self) -> dict[str, Any]:
        day_start = int(self._now()) // 86400 * 86400
        return {
            "automatic": True, "from": to_hex(self.signer.address), "chain_id": self.settings.chain_id,
            "refunded_today": str(self.ledger.refunded_since(day_start)), "daily_cap": str(self.settings.refund_daily_cap),
            "in_flight": [row.payment_id for row in self.ledger.refunds_sending()],
            "day": datetime.fromtimestamp(self._now(), UTC).strftime("%Y-%m-%d"),
        }  # fmt: skip


__all__ = ["Refunder", "transfer_data"]
