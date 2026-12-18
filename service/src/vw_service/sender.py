"""The sender: signs the relayer's stored batches and submits them. Off unless `VW_MARKET_SEND=1`.

Without it the relayer simulates every settlement, voucher `pull` and answer post, stores the unsigned
transaction as a batch, and an operator sends it and runs `admin confirm-batch`. With it, this module does
the operator's part with the relayer role's key (`vw_client.signers`: a local key, or a key in AWS KMS).

What it will and will not do:

- It sends only a stored batch, only to the configured settlement contract, with no value. It has no way to
  build another call, and the contract OWNER key is never given to the service: upgrades, fees, caps and
  allowlists are done by the owner, outside this program.
- Chain: the node's chain id is read and compared with `VW_MARKET_CHAIN_ID` at the start of every pass and
  again immediately before every broadcast. Mainnet (4217) needs `VW_MARKET_ALLOW_MAINNET=1` in the settings.
- Every transaction is dry-run (`eth_call`, `eth_estimateGas`) from the relayer's address first. A dry run
  that reverts sends nothing.
- Nonce: read from the node (`eth_getTransactionCount(..., "pending")`) for every send, never kept in memory,
  so a restart cannot reuse or skip one. Sends are serialised by a lease in the database (`market_send_state`)
  on top of a process lock, and one transaction is in flight at a time.
- Fee caps: a transaction is not sent when the fee it needs is above `VW_MARKET_MAX_FEE_PER_GAS` or when it
  needs more gas than `VW_MARKET_MAX_GAS` (at most 30M, Tempo's cap). When the day's gas spend, counted with
  the worst case of what is in flight, would pass `VW_MARKET_DAILY_GAS_USD`, sending stops until the next UTC
  day and the log says so at CRITICAL.
- A sent transaction is recorded before it is broadcast. Its receipt goes to the relayer's `confirm` path,
  which marks jobs settled only on what the chain shows. A transaction with no receipt after
  `VW_MARKET_STUCK_SECONDS` is replaced: same nonce, higher fee, still under the cap.
- A batch whose dry run or transaction failed `VW_MARKET_SEND_ATTEMPTS` times is left for the operator.

Gas money: on Tempo the fee is paid in a stablecoin (`VW_MARKET_FEE_TOKEN`), and gas prices are taken to be
in units of 1e-18 US dollars, so `gas * price / 1e12` is the fee in the token's 6-decimal base units. The
spend recorded for a mined transaction is the token transfer to the fee manager in its receipt when there is
one, otherwise `gasUsed * effectiveGasPrice` on that scale.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from vw_client.canonical import keccak256
from vw_client.settlement import from_hex, to_hex
from vw_client.settlement_backend import RpcError
from vw_client.signers import Signer

from .config import TEMPO_MAINNET, MarketConfig
from .db import Database
from .logs import log

_LOG = logging.getLogger("vw_service.sender")

FEE_MANAGER = bytes.fromhex("feec000000000000000000000000000000000000")  # where Tempo collects gas fees
TRANSFER_TOPIC = keccak256(b"Transfer(address,address,uint256)")
PRICE_SCALE = 10**12  # gas price units (1e-18 USD) per base unit of a 6-decimal dollar token
TEMPO_EXTRA_GAS = 60_000  # what a Tempo transaction needs beyond the estimate of the bare call
LEASE_SECONDS = 180
RECONCILE_SECONDS = 60  # how often a batch whose transaction succeeded is read back again
MAX_SENDS_PER_PASS = 20
FINISHED = ("confirmed", "reverted", "refused", "dropped")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS market_sends (
    id {serial},
    batch_id BIGINT NOT NULL,
    nonce BIGINT NOT NULL,
    hashes TEXT NOT NULL,
    gas BIGINT NOT NULL,
    max_fee TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    reserved_micro BIGINT NOT NULL,
    cost_micro BIGINT NOT NULL,
    day TEXT NOT NULL,
    sent_at BIGINT NOT NULL,
    bumped_at BIGINT NOT NULL,
    finished_at BIGINT,
    note TEXT
)""",
    "CREATE INDEX IF NOT EXISTS market_sends_status ON market_sends(status)",
    "CREATE INDEX IF NOT EXISTS market_sends_day ON market_sends(day)",
    """CREATE TABLE IF NOT EXISTS market_send_state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    expires_at BIGINT NOT NULL
)""",
)


class SendRefused(Exception):
    """A send that must not happen: wrong chain, a batch that is not a call to the contract, a cap."""


@dataclass(frozen=True)
class SendRow:
    id: int
    batch_id: int
    nonce: int
    hashes: tuple[str, ...]
    gas: int
    max_fee: int
    priority: int
    status: str
    reserved_micro: int
    cost_micro: int
    day: str
    sent_at: int
    bumped_at: int
    finished_at: int | None
    note: str | None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "batch": self.batch_id, "nonce": self.nonce, "tx_hashes": list(self.hashes), "gas": self.gas,
            "max_fee_per_gas": self.max_fee, "status": self.status, "gas_cost_micro_usd": self.cost_micro,
            "reserved_micro_usd": self.reserved_micro if self.status == "pending" else 0, "day": self.day,
            "sent_at": self.sent_at, "finished_at": self.finished_at, "note": self.note,
        }  # fmt: skip


_COLUMNS = (
    "id, batch_id, nonce, hashes, gas, max_fee, priority, status, reserved_micro, cost_micro, day, sent_at, bumped_at,"
    " finished_at, note"
)


def _row(r: Any) -> SendRow:
    return SendRow(
        int(r[0]), int(r[1]), int(r[2]), tuple(json.loads(r[3])), int(r[4]), int(r[5]), int(r[6]), str(r[7]), int(r[8]),
        int(r[9]), str(r[10]), int(r[11]), int(r[12]), None if r[13] is None else int(r[13]), r[14],
    )  # fmt: skip


def fee_micro(gas: int, price: int) -> int:
    """What `gas` at `price` costs in micro-dollars (the fee token's base units), rounded up."""
    return -(-gas * price // PRICE_SCALE)


class SendLedger:
    """What was sent, what it cost, and who may send now."""

    def __init__(self, database: Database, clock: Callable[[], float]) -> None:
        self._db, self._now = database, clock
        with self._db.begin(True) as con:
            for statement in SCHEMA:
                con.execute(statement.format(serial=self._db.serial))

    def today(self) -> str:
        return datetime.fromtimestamp(self._now(), UTC).strftime("%Y-%m-%d")

    # -- the lease: one sender at a time, across processes ------------------------------------------

    def lease(self, holder: str, seconds: int = LEASE_SECONDS) -> bool:
        now = int(self._now())
        with self._db.begin(True) as con:
            row = con.execute("SELECT value, expires_at FROM market_send_state WHERE name = 'lease'").fetchone()
            if row is not None and row[0] != holder and int(row[1]) > now:
                return False
            con.execute("DELETE FROM market_send_state WHERE name = 'lease'")
            con.execute("INSERT INTO market_send_state (name, value, expires_at) VALUES ('lease', ?, ?)", (holder, now + seconds))
        return True

    def release(self, holder: str) -> None:
        with self._db.begin(True) as con:
            con.execute("DELETE FROM market_send_state WHERE name = 'lease' AND value = ?", (holder,))

    # -- failures per batch, and the halt ------------------------------------------------------------

    def attempts(self, batch_id: int) -> int:
        with self._db.begin(False) as con:
            row = con.execute("SELECT value FROM market_send_state WHERE name = ?", (f"failed:{batch_id}",)).fetchone()
        return 0 if row is None else int(json.loads(row[0])["attempts"])

    def failed(self, batch_id: int, reason: str, attempts: int | None = None) -> int:
        """One more failure of a batch (or `attempts` outright). Returns the count."""
        name = f"failed:{batch_id}"
        with self._db.begin(True) as con:
            row = con.execute("SELECT value FROM market_send_state WHERE name = ?", (name,)).fetchone()
            count = attempts if attempts is not None else (0 if row is None else int(json.loads(row[0])["attempts"])) + 1
            con.execute("DELETE FROM market_send_state WHERE name = ?", (name,))
            con.execute(
                "INSERT INTO market_send_state (name, value, expires_at) VALUES (?, ?, 0)",
                (name, json.dumps({"attempts": count, "reason": reason[:300]})),
            )
        return count

    def failures(self) -> dict[int, dict[str, Any]]:
        with self._db.begin(False) as con:
            rows = con.execute("SELECT name, value FROM market_send_state WHERE name LIKE ?", ("failed:%",)).fetchall()
        return {int(str(name).split(":", 1)[1]): json.loads(value) for name, value in rows}

    def retry(self, batch_id: int) -> None:
        with self._db.begin(True) as con:
            con.execute("DELETE FROM market_send_state WHERE name = ?", (f"failed:{batch_id}",))

    def halt(self, reason: str) -> None:
        """Stops sending until the end of the UTC day."""
        now = int(self._now())
        with self._db.begin(True) as con:
            con.execute("DELETE FROM market_send_state WHERE name = 'halt'")
            con.execute(
                "INSERT INTO market_send_state (name, value, expires_at) VALUES ('halt', ?, ?)", (reason[:300], (now // 86400 + 1) * 86400)
            )

    def halted(self) -> str | None:
        with self._db.begin(False) as con:
            row = con.execute("SELECT value, expires_at FROM market_send_state WHERE name = 'halt'").fetchone()
        return str(row[0]) if row is not None and int(row[1]) > self._now() else None

    # -- sends ---------------------------------------------------------------------------------------

    def record(self, batch_id: int, nonce: int, tx_hash: str, gas: int, max_fee: int, priority: int) -> SendRow:
        now = int(self._now())
        with self._db.begin(True) as con:
            con.execute(
                f"INSERT INTO market_sends ({_COLUMNS[4:]}) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0, ?, ?, ?, NULL, NULL)",
                (batch_id, nonce, json.dumps([tx_hash]), gas, str(max_fee), str(priority), fee_micro(gas, max_fee), self.today(), now, now),
            )
            row = con.execute(f"SELECT {_COLUMNS} FROM market_sends WHERE batch_id = ? ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
        return _row(row)

    def replaced(self, row: SendRow, tx_hash: str, max_fee: int, priority: int) -> SendRow:
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE market_sends SET hashes = ?, max_fee = ?, priority = ?, reserved_micro = ?, bumped_at = ? WHERE id = ?",
                (json.dumps([*row.hashes, tx_hash]), str(max_fee), str(priority), fee_micro(row.gas, max_fee), int(self._now()), row.id),
            )
            return _row(con.execute(f"SELECT {_COLUMNS} FROM market_sends WHERE id = ?", (row.id,)).fetchone())

    def finish(self, row: SendRow, status: str, cost_micro: int = 0, note: str | None = None) -> None:
        if status not in FINISHED:
            raise ValueError(f"status must be one of {FINISHED}")
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE market_sends SET status = ?, cost_micro = ?, reserved_micro = 0, finished_at = ?, note = ?"
                " WHERE id = ? AND status = 'pending'",
                (status, cost_micro, int(self._now()), None if note is None else note[:300], row.id),
            )

    def mined(self, batch_id: int) -> str | None:
        """The first transaction of the batch that was included and succeeded, if any. Once there is one the
        batch is never sent again: what it did is only read back (see `Sender._reconcile`)."""
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT note FROM market_sends WHERE batch_id = ? AND status = 'confirmed' ORDER BY id LIMIT 1", (batch_id,)
            ).fetchone()
        return None if row is None or not row[0] else str(row[0])

    def sends(self, batch_id: int) -> int:
        with self._db.begin(False) as con:
            return int(con.execute("SELECT COUNT(*) FROM market_sends WHERE batch_id = ?", (batch_id,)).fetchone()[0])

    def pending(self) -> list[SendRow]:
        with self._db.begin(False) as con:
            rows = con.execute(f"SELECT {_COLUMNS} FROM market_sends WHERE status = 'pending' ORDER BY id").fetchall()
        return [_row(r) for r in rows]

    def recent(self, limit: int = 50) -> list[SendRow]:
        with self._db.begin(False) as con:
            rows = con.execute(f"SELECT {_COLUMNS} FROM market_sends ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_row(r) for r in rows]

    def spent_today(self) -> int:
        """Micro-dollars of gas today: what mined transactions cost plus the worst case of those in flight."""
        with self._db.begin(False) as con:
            row = con.execute("SELECT COALESCE(SUM(cost_micro + reserved_micro), 0) FROM market_sends WHERE day = ?", (self.today(),)).fetchone()
        return int(row[0])


class Sender:
    """Signs and submits the relayer's unsent batches. See the module text for the rules it keeps."""

    def __init__(
        self,
        config: MarketConfig,
        database: Database,
        rpc: Callable[[str, list[Any]], Any],
        signer: Signer,
        *,
        batches: Callable[[], list[dict[str, Any]]],
        confirm: Callable[[int, str], Mapping[str, Any]],
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        receipt_wait: float = 20.0,
    ) -> None:
        if not config.send:
            raise SendRefused("sending is off: set VW_MARKET_SEND=1 to turn it on")
        self.config, self.signer, self._rpc = config, signer, rpc
        self.ledger = SendLedger(database, clock)
        self._batches, self._confirm, self._now, self._sleep = batches, confirm, clock, sleep
        self._receipt_wait = receipt_wait
        self._contract = from_hex(config.settlement_address, 20)
        self._fee_token = from_hex(config.fee_token, 20) if config.fee_token else None
        self._holder = uuid.uuid4().hex
        self._local = threading.Lock()
        self._read_at: dict[int, float] = {}  # when each mined batch was last read back
        self.check_chain()

    # -- the checks -----------------------------------------------------------------------------------

    def check_chain(self) -> int:
        """The node's chain id, when it is the configured one and allowed. Raises `SendRefused` otherwise."""
        config = self.config
        chain_id = int(self._rpc("eth_chainId", []), 16)
        if chain_id != config.chain_id or chain_id not in config.allowed_chains:
            raise SendRefused(f"the node is on chain {chain_id}; the settings allow sending on chain {config.chain_id} only")
        if chain_id == TEMPO_MAINNET and not config.allow_mainnet:
            raise SendRefused("sending on mainnet (4217) needs VW_MARKET_ALLOW_MAINNET=1")
        return chain_id

    def _call(self, batch: Mapping[str, Any]) -> tuple[bytes, dict[str, str]]:
        """The batch's call, when it is one the sender may make: to the settlement contract, on the configured
        chain, with no value."""
        transaction = batch.get("transaction") or {}
        try:
            to, data = from_hex(str(transaction["to"]), 20), from_hex(str(transaction["data"]))
            chain_id, value = int(transaction["chainId"]), int(str(transaction.get("value", "0x0")), 16)
        except (KeyError, TypeError, ValueError):
            raise SendRefused("the batch holds no transaction that can be read") from None
        if to != self._contract or chain_id != self.config.chain_id or value != 0 or len(data) < 4:
            raise SendRefused("the batch is not a call to the configured settlement contract on the configured chain")
        return data, {"from": to_hex(self.signer.address), "to": to_hex(to), "data": to_hex(data)}

    def _fees(self) -> tuple[int, int]:
        """(max fee per gas, priority fee per gas) for a transaction sent now. Raises when above the cap."""
        config = self.config
        base_fee = int(self._rpc("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0"), 16)
        priority = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
        if config.max_priority_fee_per_gas:
            priority = min(priority, config.max_priority_fee_per_gas)
        if base_fee + priority > config.max_fee_per_gas:
            raise SendRefused(
                f"the network fee ({base_fee} base + {priority} priority per gas) is above VW_MARKET_MAX_FEE_PER_GAS "
                f"({config.max_fee_per_gas}); nothing is sent until it falls or the cap is raised"
            )
        return min(2 * base_fee + priority, config.max_fee_per_gas), priority

    def _signed(self, data: bytes, nonce: int, gas: int, max_fee: int, priority: int) -> bytes:
        chain_id, to = self.config.chain_id, to_hex(self._contract)
        if self._fee_token is None:
            from eth_utils.address import to_checksum_address

            return self.signer.sign_transaction({
                "type": 2, "chainId": chain_id, "nonce": nonce, "to": to_checksum_address(to), "value": 0, "data": data,
                "gas": gas, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": priority,
            })  # fmt: skip
        from pytempo import Call, TempoTransaction  # type: ignore[import-untyped]

        transaction = TempoTransaction.create(
            chain_id=chain_id, gas_limit=gas, max_fee_per_gas=max_fee, max_priority_fee_per_gas=priority, nonce=nonce,
            fee_token=to_hex(self._fee_token), calls=(Call.create(to=to, value=0, data=data),),
        )  # fmt: skip
        return self.signer.sign_transaction(transaction)

    def _alert(self, message: str, *args: Any) -> None:
        _LOG.critical("ALERT sender: " + message, *args)
        # The line the alarm counts: a JSON field no request can set (request lines carry event "request").
        log(_LOG, "alert", source="sender", message=(message % args if args else message)[:500])

    # -- one pass -------------------------------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        """Looks at what is in flight, then sends unsent batches, oldest first. Safe to call from anywhere:
        a second caller, in this process or another, gets `{"busy": True}`."""
        if not self._local.acquire(blocking=False):
            return {"busy": True}
        try:
            if not self.ledger.lease(self._holder):
                return {"busy": True}
            try:
                return self._pass()
            finally:
                self.ledger.release(self._holder)
        finally:
            self._local.release()

    def _pass(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"sent": 0, "confirmed": 0, "reverted": 0, "replaced": 0, "skipped": {}, "stopped": None}
        try:
            self.check_chain()
        except SendRefused as refusal:
            self._alert("%s", refusal)
            return summary | {"stopped": str(refusal)}
        for row in self.ledger.pending():
            self._look(row, summary)
        if self.ledger.pending():
            return summary | {"stopped": "a transaction is in flight"}
        halted = self.ledger.halted()
        if halted:
            return summary | {"stopped": halted}
        for batch in self._batches()[:MAX_SENDS_PER_PASS]:
            batch_id = int(batch["id"])
            if batch.get("transaction") is None:
                continue
            mined = self.ledger.mined(batch_id)
            if mined is not None:  # it went through: read it back, never send it again
                self._reconcile(batch_id, mined, summary)
                continue
            if self.ledger.attempts(batch_id) >= self.config.send_attempts:
                summary["skipped"][batch_id] = "left for the operator after repeated failures"
                continue
            earlier = self.ledger.sends(batch_id)
            if earlier:
                self._alert("batch %d: sending it again; %d earlier transaction(s) reverted or were dropped", batch_id, earlier)
            try:
                sent = self._send(batch)
            except SendRefused as refusal:  # a cap or the chain: nothing further is sent in this pass
                summary["stopped"] = str(refusal)
                break
            if sent is None:
                summary["skipped"][batch_id] = self.ledger.failures().get(batch_id, {}).get("reason", "not sent")
                continue
            summary["sent"] += 1
            self.ledger.lease(self._holder)
            deadline = self._now() + self._receipt_wait
            while not self._look(sent, summary, replace=False) and self._now() < deadline:
                self._sleep(0.5)
            if self.ledger.pending():
                summary["stopped"] = "a transaction is in flight"
                break
        return summary

    def _send(self, batch: Mapping[str, Any]) -> SendRow | None:
        """Sends one batch. None: not sent, and the reason is counted against the batch. Raises `SendRefused`
        when nothing more may be sent now."""
        config, batch_id = self.config, int(batch["id"])
        try:
            data, request = self._call(batch)
        except SendRefused as refusal:
            self.ledger.failed(batch_id, str(refusal), attempts=config.send_attempts)
            self._alert("batch %d will not be sent: %s", batch_id, refusal)
            return None
        try:
            self._rpc("eth_call", [request, "latest"])
            estimate = int(self._rpc("eth_estimateGas", [request]), 16)
        except RpcError as error:
            count = self.ledger.failed(batch_id, f"the dry run reverts: {error}")
            _LOG.error("batch %d: the dry run reverts, nothing was sent (%d of %d): %s", batch_id, count, config.send_attempts, error)
            return None
        gas = estimate * 13 // 10 + 30_000 + (TEMPO_EXTRA_GAS if self._fee_token is not None else 0)
        if gas > config.max_gas:
            self.ledger.failed(batch_id, f"needs {gas} gas, above VW_MARKET_MAX_GAS", attempts=config.send_attempts)
            self._alert("batch %d needs %d gas, above the cap of %d: not sent", batch_id, gas, config.max_gas)
            return None
        try:
            max_fee, priority = self._fees()
        except SendRefused as refusal:
            self._alert("%s", refusal)
            raise
        spent, cost = self.ledger.spent_today(), fee_micro(gas, max_fee)
        if spent + cost > config.daily_gas_usd_micro:
            reason = (
                f"daily gas cap reached: {spent} micro-USD spent or in flight today, the next transaction may cost {cost}, "
                f"the cap is {config.daily_gas_usd_micro}; sending is stopped until the next UTC day"
            )
            self.ledger.halt(reason)
            self._alert("%s", reason)
            raise SendRefused(reason)
        nonce = int(self._rpc("eth_getTransactionCount", [to_hex(self.signer.address), "pending"]), 16)
        raw = self._signed(data, nonce, gas, max_fee, priority)
        tx_hash = to_hex(keccak256(raw))
        try:
            self.check_chain()  # again, immediately before the broadcast
        except SendRefused as refusal:
            self._alert("%s", refusal)
            raise
        row = self.ledger.record(batch_id, nonce, tx_hash, gas, max_fee, priority)  # on record before it leaves
        try:
            self._rpc("eth_sendRawTransaction", [to_hex(raw)])
        except RpcError as error:
            if "already known" not in str(error).lower():
                self.ledger.finish(row, "refused", note=str(error))
                count = self.ledger.failed(batch_id, f"the node refused the transaction: {error}")
                _LOG.error("batch %d: the node refused the transaction (%d of %d): %s", batch_id, count, config.send_attempts, error)
                return None
        _LOG.info("batch %d sent: nonce %d, transaction %s, gas %d, max fee %d", batch_id, nonce, tx_hash, gas, max_fee)
        return row

    def _look(self, row: SendRow, summary: dict[str, Any], replace: bool = True) -> bool:
        """Reads what became of a sent transaction. True when it is no longer in flight."""
        for tx_hash in reversed(row.hashes):
            receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
            if isinstance(receipt, dict) and receipt.get("blockNumber") is not None:
                self._mined(row, tx_hash, receipt, summary)
                return True
        address = to_hex(self.signer.address)
        if int(self._rpc("eth_getTransactionCount", [address, "latest"]), 16) > row.nonce:
            # A node can count the nonce before it serves the receipt: look once more, and give it time.
            for tx_hash in reversed(row.hashes):
                receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
                if isinstance(receipt, dict) and receipt.get("blockNumber") is not None:
                    self._mined(row, tx_hash, receipt, summary)
                    return True
            if self._now() - row.sent_at < self.config.stuck_seconds:
                return False
            # The nonce was used and none of our transactions has a receipt: something else took it.
            self.ledger.finish(row, "dropped", note="the nonce was used by another transaction")
            self.ledger.failed(row.batch_id, "the nonce was used by another transaction")
            self._alert(
                "batch %d: nonce %d of the relayer was used by a transaction this service did not send; is the relayer key "
                "used elsewhere?", row.batch_id, row.nonce,
            )  # fmt: skip
            return True
        if replace and self._now() - row.bumped_at >= self.config.stuck_seconds:
            self._replace(row, summary)
        return False

    def _mined(self, row: SendRow, tx_hash: str, receipt: Mapping[str, Any], summary: dict[str, Any]) -> None:
        cost = self._cost(receipt)
        if int(str(receipt.get("status", "0x0")), 16) != 1:
            self.ledger.finish(row, "reverted", cost, note=f"{tx_hash} was included and reverted")
            count = self.ledger.failed(row.batch_id, f"{tx_hash} was included and reverted")
            summary["reverted"] += 1
            _LOG.error("batch %d: transaction %s was included and REVERTED (%d of %d)", row.batch_id, tx_hash, count, self.config.send_attempts)
            return
        # Recorded first, in the database: from here on the batch is only read back, across restarts too.
        self.ledger.finish(row, "confirmed", cost, note=tx_hash)
        _LOG.info("batch %d: transaction %s succeeded; gas cost %d micro-USD", row.batch_id, tx_hash, cost)
        self._read_at.pop(row.batch_id, None)
        self._reconcile(row.batch_id, tx_hash, summary)

    def _reconcile(self, batch_id: int, tx_hash: str, summary: dict[str, Any]) -> None:
        """Reads back what a succeeded transaction did for its batch. Only reads: a failure here is retried
        every `RECONCILE_SECONDS` and alerted once, and never leads to another transaction."""
        if self._now() - self._read_at.get(batch_id, float("-inf")) < RECONCILE_SECONDS:
            return
        self._read_at[batch_id] = self._now()
        try:
            result = dict(self._confirm(batch_id, tx_hash))
        except Exception as error:  # noqa: BLE001 - a node or database error: read again later
            result = {"error": str(error)}
        if result.get("confirmed") or result.get("requeued") or result.get("pulled") or result.get("posted"):
            summary["confirmed"] += 1
            self._read_at.pop(batch_id, None)
            self.ledger.retry(batch_id)  # reconciled: no longer among those left for the operator
            _LOG.info("batch %d confirmed by transaction %s: %s", batch_id, tx_hash, result)
            return
        count = self.ledger.failed(batch_id, f"{tx_hash} succeeded and reading it back did not show the batch: {result}")
        summary["skipped"][batch_id] = "read back again later; never sent again"
        if count == self.config.send_attempts:
            self._alert(
                "batch %d: transaction %s succeeded and %d read-backs did not show what it did: %s; it is not sent again",
                batch_id, tx_hash, count, result,
            )  # fmt: skip
        else:
            _LOG.warning("batch %d: transaction %s read back without result (%d): %s", batch_id, tx_hash, count, result)

    def _cost(self, receipt: Mapping[str, Any]) -> int:
        """Micro-dollars a mined transaction cost: the fee token it paid to the fee manager, else gas times price."""
        if self._fee_token is not None:
            paid, payer = 0, self.signer.address
            for entry in receipt.get("logs", []) or []:
                try:
                    topics = [from_hex(topic, 32) for topic in entry["topics"]]
                    if from_hex(entry["address"], 20) != self._fee_token or len(topics) != 3 or topics[0] != TRANSFER_TOPIC:
                        continue
                    if topics[1][12:] == payer and topics[2][12:] == FEE_MANAGER:
                        paid += int(str(entry["data"]), 16)
                except (KeyError, TypeError, ValueError):
                    continue
            if paid:
                return paid
        try:
            return fee_micro(int(str(receipt["gasUsed"]), 16), int(str(receipt["effectiveGasPrice"]), 16))
        except (KeyError, TypeError, ValueError):
            return 0

    def _replace(self, row: SendRow, summary: dict[str, Any]) -> None:
        """A transaction with no receipt for too long: the same call and nonce again with a higher fee."""
        config = self.config
        batch = next((b for b in self._batches() if int(b["id"]) == row.batch_id), None)
        if batch is None:
            return  # the batch is no longer unsent: something confirmed it
        try:
            data, request = self._call(batch)
            self._rpc("eth_call", [request, "latest"])
            wanted_fee, wanted_priority = self._fees()
        except (SendRefused, RpcError) as error:
            _LOG.error("batch %d: transaction %s is stuck and is not replaced: %s", row.batch_id, row.hashes[-1], error)
            return
        max_fee = min(max(wanted_fee, row.max_fee * 5 // 4 + 1), config.max_fee_per_gas)
        priority = min(max(wanted_priority, row.priority * 5 // 4 + 1), max_fee)
        if max_fee * 10 < row.max_fee * 11:  # a node takes a replacement only at a fee at least a tenth higher
            self._alert(
                "batch %d: transaction %s has had no receipt for %d s and cannot be replaced under VW_MARKET_MAX_FEE_PER_GAS",
                row.batch_id, row.hashes[-1], int(self._now() - row.sent_at),
            )  # fmt: skip
            return
        extra = fee_micro(row.gas, max_fee) - row.reserved_micro
        if self.ledger.spent_today() + extra > config.daily_gas_usd_micro:
            self._alert("batch %d: transaction %s is stuck and the daily gas cap leaves no room to replace it", row.batch_id, row.hashes[-1])
            return
        raw = self._signed(data, row.nonce, row.gas, max_fee, priority)
        tx_hash = to_hex(keccak256(raw))
        try:
            self.check_chain()
        except SendRefused as refusal:
            self._alert("%s", refusal)
            return
        self.ledger.replaced(row, tx_hash, max_fee, priority)
        try:
            self._rpc("eth_sendRawTransaction", [to_hex(raw)])
        except RpcError as error:
            _LOG.error("batch %d: the node refused the replacement %s: %s", row.batch_id, tx_hash, error)
            return
        summary["replaced"] += 1
        _LOG.warning("batch %d: transaction %s replaced by %s at max fee %d", row.batch_id, row.hashes[-1], tx_hash, max_fee)

    # -- running and reporting --------------------------------------------------------------------------

    def watch_in_thread(self, interval: float) -> threading.Event:
        """Runs a pass every `interval` seconds in a daemon thread. Set the returned event to stop it."""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(interval):
                try:
                    self.run_once()
                except Exception:  # noqa: BLE001 - the sender must outlive one bad pass (an unreachable node, KMS)
                    _LOG.exception("sender pass failed; batches are not being sent")

        threading.Thread(target=loop, daemon=True, name="relayer-sender").start()
        return stop

    def status(self) -> dict[str, Any]:
        config = self.config
        return {
            "sending": True, "chain_id": config.chain_id, "relayer": to_hex(self.signer.address),
            "fee_token": config.fee_token or None, "max_fee_per_gas": config.max_fee_per_gas, "max_gas": config.max_gas,
            "daily_gas_cap_micro_usd": config.daily_gas_usd_micro, "gas_spent_today_micro_usd": self.ledger.spent_today(),
            "stopped": self.ledger.halted(), "in_flight": [row.public() for row in self.ledger.pending()],
            "left_for_operator": {str(k): v for k, v in self.ledger.failures().items() if v["attempts"] >= config.send_attempts},
        }  # fmt: skip


__all__ = ["SendLedger", "SendRefused", "SendRow", "Sender", "fee_micro"]
