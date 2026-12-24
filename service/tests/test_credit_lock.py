"""The custodial caller's credit lock is renewed in time, and says so when it is not."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pytempo import TempoTransaction  # type: ignore[import-untyped]
from test_mpp_refunds import RefundShop, refund_shop
from vw_client.settlement_backend import RpcError

from vw_service.config import ConfigError
from vw_service.credit_lock import ALERT_BELOW, DAY, LOCK, LOCK_FOR, LOOK_EVERY, RENEW_BELOW, RETRY_EVERY, CreditLock


class Chain:
    def __init__(self, chain_id: int) -> None:
        self.chain_id, self.pending, self.base_fee, self.sent = chain_id, 5, 10**9, []  # type: ignore[var-annotated]

    def __call__(self, method: str, params: list[Any]) -> Any:
        if method == "eth_getBlockByNumber":
            return {"baseFeePerGas": hex(self.base_fee)}
        if method == "eth_sendRawTransaction":
            self.sent.append(TempoTransaction.decode(bytes.fromhex(params[0][2:])))
            return "0x"
        if method == "eth_getTransactionCount":
            return hex(self.pending if params[1] == "pending" else 5)
        return hex({"eth_chainId": self.chain_id, "eth_estimateGas": 50_000, "eth_maxPriorityFeePerGas": 10**9}[method])


@dataclasses.dataclass
class Bench:
    shop: RefundShop
    chain: Chain
    lock: CreditLock
    state: dict[str, float]


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    state = {"now": 1_000_000.0, "until": 1_000_000.0 + RENEW_BELOW}
    for shop in refund_shop(tmp_path):
        market = dataclasses.replace(
            shop.refunder.market, chain_id=4217, allowed_chains=(4217,), allow_mainnet=True, token="0x" + "20" * 20
        )  # fmt: skip
        chain = Chain(4217)
        lock = CreditLock(market, shop.world.caller, shop.refunder, chain, lambda: int(state["until"]), lambda: state["now"])
        yield Bench(shop, chain, lock, state)


def test_a_lock_is_renewed_once_when_it_gets_short(bench: Bench) -> None:
    assert bench.lock.run_once() == "long enough" and bench.lock.run_once() == "waiting"
    bench.state["now"] += LOOK_EVERY
    assert bench.lock.run_once() == "sent"
    [transaction] = bench.chain.sent
    [call] = transaction.calls
    until = int(bench.state["now"]) + LOCK_FOR
    assert bytes(call.data) == LOCK + bytes(12) + b"\x20" * 20 + until.to_bytes(32, "big") and call.value == 0
    assert "0x" + bytes(call.to).hex() == bench.lock.market.settlement_address.lower() and transaction.nonce == 5
    bench.state |= {"until": until, "now": bench.state["now"] + RETRY_EVERY}
    assert bench.lock.run_once() == "long enough" and len(bench.chain.sent) == 1


def test_nothing_is_sent_beside_another_transaction_of_the_key(bench: Bench) -> None:
    bench.state["until"] -= DAY
    with bench.shop.refunder.exclusive() as free:
        assert free and bench.lock.run_once() == "busy"
        assert bench.shop.refunder.run_once() == {"busy": True}
    bench.state["now"] += RETRY_EVERY
    bench.chain.pending = 6
    assert bench.lock.run_once() == "pending" and not bench.chain.sent


def test_a_lock_that_stays_short_raises_the_alarm_once_a_day(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    alerts: list[dict[str, Any]] = []
    monkeypatch.setattr("vw_service.credit_lock.log", lambda _, event, **fields: alerts.append({"event": event, **fields}))
    bench.chain.base_fee = 10**12  # above the cap
    bench.state["until"] = bench.state["now"] + ALERT_BELOW + 1
    assert bench.lock.run_once() == "failed" and not alerts
    for _ in range(3):
        bench.state["now"] += RETRY_EVERY
        assert bench.lock.run_once() == "failed"
    assert [(a["event"], a["source"]) for a in alerts] == [("alert", "credit_lock")] and not bench.chain.sent
    bench.state["now"] += DAY
    bench.lock.run_once()
    assert len(alerts) == 2


def test_the_wrong_chain_or_key_sends_nothing(bench: Bench) -> None:
    bench.state["until"] -= DAY
    bench.chain.chain_id = 1
    assert bench.lock.run_once() == "failed" and not bench.chain.sent

    def unreachable() -> int:
        raise RpcError("no node")

    lock = CreditLock(bench.lock.market, bench.shop.world.caller, bench.shop.refunder, bench.chain, unreachable)
    assert lock.run_once() == "failed"
    with pytest.raises(ConfigError):
        CreditLock(bench.lock.market, bench.shop.world.providers["a"].signer, bench.shop.refunder, bench.chain, unreachable)
