"""The sender against a scripted node: nothing here reaches a network, a chain or AWS.

`FakeChain` answers the JSON-RPC methods the sender uses, checks every raw transaction it is given (signer,
chain, nonce, destination) and mines it or holds it back as the test says."""

from __future__ import annotations

import logging
import os
from typing import Any

import pytest
from eth_account import Account
from vw_client.canonical import keccak256
from vw_client.settlement import to_hex
from vw_client.settlement_backend import RpcError
from vw_client.signers import LocalSigner

from vw_service.config import ConfigError, MarketConfig, Settings
from vw_service.db import SqliteDatabase
from vw_service.sender import FEE_MANAGER, TRANSFER_TOPIC, Sender, SendRefused, fee_micro

CONTRACT = "0x" + "c0" * 20
TOKEN = "0x20c0000000000000000000006a37da5c996874be"
GWEI = 10**9


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeChain:
    def __init__(self, chain_id: int = 42431) -> None:
        self.chain_id, self.base_fee, self.priority = chain_id, 10 * GWEI, 1 * GWEI
        self.nonces: dict[str, int] = {}
        self.pool: dict[str, dict[str, Any]] = {}  # held back: hash -> decoded
        self.receipts: dict[str, dict[str, Any]] = {}
        self.mine, self.status = True, 1
        self.revert_calls = False
        self.estimate = 200_000
        self.refuse: str | None = None
        self.methods: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.wrong_chain_after: int | None = None  # number of eth_chainId calls after which the node changes chain

    def decode(self, raw: bytes) -> dict[str, Any]:
        if raw[0] == 0x76:
            from pytempo import TempoTransaction

            tx = TempoTransaction.decode(raw)
            (call,) = tx.calls
            return {
                "kind": "tempo", "from": str(tx.recover_sender()).lower(), "chain_id": int(tx.chain_id), "nonce": int(tx.nonce),
                "to": "0x" + bytes(call.to).hex(), "data": bytes(call.data), "gas": int(tx.gas_limit), "max_fee": int(tx.max_fee_per_gas),
                "priority": int(tx.max_priority_fee_per_gas), "fee_token": "0x" + bytes(tx.fee_token).hex(), "value": int(call.value),
            }  # fmt: skip
        from eth_account.typed_transactions import TypedTransaction
        from hexbytes import HexBytes

        fields = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
        return {
            "kind": "eip1559", "from": Account.recover_transaction(raw).lower(), "chain_id": int(fields["chainId"]),
            "nonce": int(fields["nonce"]), "to": "0x" + bytes(fields["to"]).hex(), "data": bytes(fields["data"]), "gas": int(fields["gas"]),
            "max_fee": int(fields["maxFeePerGas"]), "priority": int(fields["maxPriorityFeePerGas"]), "fee_token": None,
            "value": int(fields["value"]),
        }  # fmt: skip

    def include(self, tx_hash: str) -> None:
        tx = self.pool.pop(tx_hash)
        for other in [h for h, t in self.pool.items() if t["from"] == tx["from"] and t["nonce"] == tx["nonce"]]:
            del self.pool[other]  # a replaced transaction never gets a receipt
        self.nonces[tx["from"]] = tx["nonce"] + 1
        price = self.base_fee + tx["priority"]
        gas_used = tx["gas"] * 7 // 10
        logs = []
        if tx["fee_token"]:
            logs.append({
                "address": tx["fee_token"], "data": hex(fee_micro(gas_used, price)),
                "topics": [to_hex(TRANSFER_TOPIC), "0x" + "00" * 12 + tx["from"][2:], "0x" + "00" * 12 + FEE_MANAGER.hex()],
            })  # fmt: skip
        self.receipts[tx_hash] = {
            "status": hex(self.status), "blockNumber": "0x10", "gasUsed": hex(gas_used), "effectiveGasPrice": hex(price), "logs": logs,
        }  # fmt: skip

    def __call__(self, method: str, params: list[Any]) -> Any:
        self.methods.append(method)
        if method == "eth_chainId":
            count = self.methods.count("eth_chainId")
            return hex(1 if self.wrong_chain_after is not None and count > self.wrong_chain_after else self.chain_id)
        if method in ("eth_call", "eth_estimateGas"):
            assert params[0]["to"] == CONTRACT
            if self.revert_calls:
                raise RpcError("execution reverted", "0x")
            return hex(self.estimate) if method == "eth_estimateGas" else "0x"
        if method == "eth_getBlockByNumber":
            return {"baseFeePerGas": hex(self.base_fee), "number": "0x10"}
        if method == "eth_maxPriorityFeePerGas":
            return hex(self.priority)
        if method == "eth_getTransactionCount":
            mined = self.nonces.get(params[0].lower(), 0)
            if params[1] == "pending":
                waiting = [t["nonce"] + 1 for t in self.pool.values() if t["from"] == params[0].lower()]
                return hex(max([mined, *waiting]))
            return hex(mined)
        if method == "eth_sendRawTransaction":
            if self.refuse:
                raise RpcError(self.refuse)
            raw = bytes.fromhex(params[0][2:])
            tx = self.decode(raw)
            tx_hash = to_hex(keccak256(raw))
            assert tx["chain_id"] == self.chain_id and tx["value"] == 0
            same = [t for t in self.pool.values() if t["from"] == tx["from"] and t["nonce"] == tx["nonce"]]
            if same and tx["max_fee"] * 10 < same[-1]["max_fee"] * 11:
                raise RpcError("replacement transaction underpriced")
            if not same and tx["nonce"] != self.nonces.get(tx["from"], 0):
                raise RpcError("nonce too low" if tx["nonce"] < self.nonces.get(tx["from"], 0) else "nonce too high")
            self.sent.append(tx | {"hash": tx_hash})
            self.pool[tx_hash] = tx
            if self.mine:
                self.include(tx_hash)
            return tx_hash
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        raise AssertionError(f"the sender asked for {method}")


def folder(tmp_path: Any, name: str) -> Any:
    (tmp_path / name).mkdir()
    return tmp_path / name


def config(**changes: Any) -> MarketConfig:
    values: dict[str, Any] = {
        "settlement_address": CONTRACT, "rpc_url": "http://node.invalid", "send": True, "chain_id": 42431, "fee_token": TOKEN,
        "max_fee_per_gas": 100 * GWEI, "daily_gas_usd_micro": 5_000_000, "stuck_seconds": 60,
    }  # fmt: skip
    return MarketConfig(**(values | changes))


class Bench:
    def __init__(self, tmp_path: Any, chain: FakeChain | None = None, **changes: Any) -> None:
        self.clock, self.chain = Clock(), chain or FakeChain()
        self.key = os.urandom(32)
        self.signer = LocalSigner(self.key)
        self.address = to_hex(self.signer.address)
        self.batches: list[dict[str, Any]] = []
        self.confirmed: list[tuple[int, str]] = []
        self.shown = True
        self.database = SqliteDatabase(str(tmp_path / "sender.sqlite"))
        self.config = config(**changes)
        self.sender = self.make()

    def make(self) -> Sender:
        return Sender(
            self.config, self.database, self.chain, self.signer, batches=lambda: list(self.batches), confirm=self.confirm,
            clock=self.clock, sleep=self.clock.sleep, receipt_wait=3.0,
        )  # fmt: skip

    def confirm(self, batch_id: int, tx_hash: str) -> dict[str, Any]:
        self.confirmed.append((batch_id, tx_hash))
        if self.shown:
            self.batches[:] = [b for b in self.batches if b["id"] != batch_id]
        return {"confirmed": 1 if self.shown else 0, "not_found": 0 if self.shown else 1}

    def batch(self, batch_id: int, **changes: Any) -> dict[str, Any]:
        transaction = {"chainId": 42431, "to": CONTRACT, "data": "0x12345678" + f"{batch_id:064x}", "gas": hex(200_000), "value": "0x0"}
        batch = {"id": batch_id, "transaction": transaction | changes, "tx_hash": None, "final": False}
        self.batches.append(batch)
        return batch


def test_a_batch_is_dry_run_signed_sent_and_confirmed_and_its_gas_is_counted(tmp_path: Any) -> None:
    bench = Bench(tmp_path)
    bench.batch(1)
    bench.batch(2)
    summary = bench.sender.run_once()
    assert (summary["sent"], summary["confirmed"], summary["stopped"]) == (2, 2, None)
    first, second = bench.chain.sent
    # A Tempo transaction paying its fee in the configured token, from the relayer, to the contract, in nonce order.
    assert first["kind"] == "tempo" and first["fee_token"] == TOKEN and first["from"] == bench.address
    assert (first["to"], first["nonce"], second["nonce"]) == (CONTRACT, 0, 1)
    assert first["data"] == bytes.fromhex("12345678" + f"{1:064x}")
    assert first["gas"] == 200_000 * 13 // 10 + 30_000 + 60_000 and first["max_fee"] == 21 * GWEI
    assert bench.confirmed == [(1, first["hash"]), (2, second["hash"])]
    # Before each broadcast: a dry run, the pending nonce from the node, and the chain id once more.
    methods = bench.chain.methods
    at = methods.index("eth_sendRawTransaction")
    assert methods[:at].count("eth_call") == 1 and "eth_estimateGas" in methods[:at]
    assert methods[at - 1] == "eth_chainId" and "eth_getTransactionCount" in methods[:at]
    # The spend is what the receipts show was paid to the fee manager.
    rows = bench.sender.ledger.recent()
    paid = sum(fee_micro(tx["gas"] * 7 // 10, 11 * GWEI) for tx in bench.chain.sent)
    assert [r.status for r in rows] == ["confirmed", "confirmed"] and bench.sender.ledger.spent_today() == paid
    status = bench.sender.status()
    assert status["relayer"] == bench.address and status["in_flight"] == [] and status["gas_spent_today_micro_usd"] == paid
    assert bench.key.hex() not in repr(bench.sender.signer) + str(status)
    # Nothing left to do: a further pass sends nothing.
    assert bench.sender.run_once()["sent"] == 0 and len(bench.chain.sent) == 2


def test_without_a_fee_token_the_transaction_is_plain_eip1559(tmp_path: Any) -> None:
    bench = Bench(tmp_path, FakeChain(31337), chain_id=31337, fee_token="")
    bench.batch(1, chainId=31337)
    assert bench.sender.run_once()["confirmed"] == 1
    (tx,) = bench.chain.sent
    assert tx["kind"] == "eip1559" and tx["from"] == bench.address and tx["gas"] == 200_000 * 13 // 10 + 30_000
    assert bench.sender.ledger.spent_today() == fee_micro(tx["gas"] * 7 // 10, 11 * GWEI)


def test_the_wrong_chain_sends_nothing_at_start_or_before_a_broadcast(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(SendRefused, match="chain 1;"):
        Bench(tmp_path, FakeChain(1))
    for chain_id in (4217, 31337):  # mainnet without the flag cannot even be configured; another allowed chain is still wrong
        if chain_id == 4217:
            with pytest.raises(ConfigError, match="VW_MARKET_ALLOW_MAINNET"):
                config(chain_id=4217, allowed_chains=(42431, 4217))
            with pytest.raises(ConfigError, match="not among"):
                config(chain_id=4217)
        else:
            with pytest.raises(SendRefused):
                Bench(tmp_path, FakeChain(chain_id))
    mainnet = Bench(folder(tmp_path, "mainnet"), FakeChain(4217), chain_id=4217, allowed_chains=(42431, 4217), allow_mainnet=True)
    mainnet.batch(1, chainId=4217)
    assert mainnet.sender.run_once()["confirmed"] == 1  # with both settings, and only then
    # A node that changes chain between the start of a pass and the broadcast: signed, not sent.
    bench = Bench(folder(tmp_path, "changing"))
    bench.batch(7)
    bench.chain.wrong_chain_after = bench.chain.methods.count("eth_chainId") + 1
    with caplog.at_level(logging.CRITICAL, logger="vw_service.sender"):
        summary = bench.sender.run_once()
    assert summary["sent"] == 0 and "chain 1" in summary["stopped"] and bench.chain.sent == []
    assert bench.sender.ledger.recent() == [] and "ALERT sender" in caplog.text
    # A batch that is not a call to the contract on this chain is never sent.
    bench.chain.wrong_chain_after = None
    bench.batches.clear()
    bench.batch(8, to="0x" + "ee" * 20)
    bench.batch(9, chainId=4217)
    bench.batch(10, value="0x1")
    summary = bench.sender.run_once()
    assert summary["sent"] == 0 and set(summary["skipped"]) == {8, 9, 10} and bench.chain.sent == []
    assert set(bench.sender.status()["left_for_operator"]) == {"8", "9", "10"}


def test_a_reverting_dry_run_sends_nothing_and_the_batch_is_left_after_three_tries(tmp_path: Any) -> None:
    bench = Bench(tmp_path)
    bench.batch(1)
    bench.chain.revert_calls = True
    for attempt in (1, 2, 3):
        summary = bench.sender.run_once()
        assert summary["sent"] == 0 and bench.sender.ledger.attempts(1) == attempt
    assert "eth_sendRawTransaction" not in bench.chain.methods
    bench.chain.revert_calls = False
    assert bench.sender.run_once()["skipped"] == {1: "left for the operator after repeated failures"}
    bench.sender.ledger.retry(1)  # the operator's `admin retry-batch`
    assert bench.sender.run_once()["confirmed"] == 1


def test_fee_and_gas_caps_refuse_and_the_daily_cap_stops_sending_until_the_next_day(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    bench = Bench(tmp_path, max_fee_per_gas=15 * GWEI, daily_gas_usd_micro=12_000, max_gas=400_000)
    bench.batch(1)
    # The network wants more than the cap: nothing is sent, and the batch is not counted as failed.
    bench.chain.base_fee = 20 * GWEI
    with caplog.at_level(logging.CRITICAL, logger="vw_service.sender"):
        summary = bench.sender.run_once()
    assert summary["sent"] == 0 and "VW_MARKET_MAX_FEE_PER_GAS" in summary["stopped"] and bench.sender.ledger.attempts(1) == 0
    assert "ALERT sender" in caplog.text
    # Within the cap the max fee is the cap, not twice the base fee.
    bench.chain.base_fee = 10 * GWEI
    assert bench.sender.run_once()["confirmed"] == 1 and bench.chain.sent[0]["max_fee"] == 15 * GWEI
    # A transaction that needs more gas than the cap is left for the operator.
    bench.batch(2)
    bench.chain.estimate = 400_000
    assert bench.sender.run_once()["sent"] == 0 and "2" in bench.sender.status()["left_for_operator"]
    bench.batches.clear()
    bench.chain.estimate = 200_000
    # The daily cap: the worst case of the next transaction would pass it.
    spent = bench.sender.ledger.spent_today()
    worst = fee_micro(200_000 * 13 // 10 + 90_000, 15 * GWEI)
    assert spent + worst <= 12_000 < spent + 2 * worst + worst
    bench.batch(3)
    bench.batch(4)
    bench.batch(5)
    caplog.clear()
    with caplog.at_level(logging.CRITICAL, logger="vw_service.sender"):
        summary = bench.sender.run_once()
    sent_before_stop = summary["sent"]
    assert sent_before_stop < 3 and "daily gas cap reached" in summary["stopped"] and "daily gas cap reached" in caplog.text
    assert bench.sender.ledger.spent_today() <= 12_000
    count = len(bench.chain.sent)
    assert bench.sender.run_once()["stopped"].startswith("daily gas cap reached") and len(bench.chain.sent) == count
    assert bench.sender.status()["stopped"].startswith("daily gas cap reached")
    # A restart does not forget the stop; the next UTC day lifts it.
    bench.sender = bench.make()
    assert bench.sender.run_once()["sent"] == 0
    bench.clock.now += 86_400
    assert bench.sender.run_once()["sent"] >= 1


def test_a_stuck_transaction_is_replaced_at_the_same_nonce_and_survives_a_restart(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    bench = Bench(tmp_path)
    bench.batch(1)
    bench.batch(2)
    bench.chain.mine = False
    summary = bench.sender.run_once()
    assert summary["sent"] == 1 and summary["stopped"] == "a transaction is in flight"
    (first,) = bench.chain.sent
    # In flight: nothing else is sent, in this process or after a restart, and the nonce is not reused.
    assert bench.sender.run_once()["sent"] == 0
    bench.sender = bench.make()
    assert bench.sender.run_once()["sent"] == 0 and len(bench.chain.sent) == 1
    assert bench.sender.status()["in_flight"][0]["nonce"] == 0
    # After the stuck time: one replacement, same nonce and call, fee at least a tenth higher, under the cap.
    bench.clock.now += 61
    summary = bench.sender.run_once()
    assert summary["replaced"] == 1 and len(bench.chain.sent) == 2
    second = bench.chain.sent[1]
    assert (second["nonce"], second["data"], second["gas"]) == (first["nonce"], first["data"], first["gas"])
    assert second["max_fee"] * 10 >= first["max_fee"] * 11 and second["max_fee"] <= bench.config.max_fee_per_gas
    assert bench.sender.run_once()["replaced"] == 0  # not again until it has been stuck for as long once more
    # The replacement is mined: confirmed with its hash, and the queue moves on with the next nonce.
    bench.chain.include(second["hash"])
    bench.chain.mine = True
    summary = bench.sender.run_once()
    assert summary["confirmed"] == 2 and bench.confirmed[0] == (1, second["hash"]) and bench.chain.sent[2]["nonce"] == 1
    # At the fee cap a stuck transaction cannot be replaced: an alert, and no second transaction.
    capped = Bench(folder(tmp_path, "capped"), max_fee_per_gas=21 * GWEI)
    capped.batch(1)
    capped.chain.mine = False
    capped.sender.run_once()
    capped.clock.now += 61
    with caplog.at_level(logging.CRITICAL, logger="vw_service.sender"):
        assert capped.sender.run_once()["replaced"] == 0
    assert len(capped.chain.sent) == 1 and "cannot be replaced" in caplog.text


def test_reverts_refusals_a_taken_nonce_and_an_unshown_batch_count_against_the_batch(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    bench = Bench(tmp_path)
    bench.batch(1)
    bench.chain.status = 0
    summary = bench.sender.run_once()
    assert (summary["sent"], summary["reverted"], summary["confirmed"]) == (1, 1, 0) and bench.confirmed == []
    assert bench.sender.ledger.recent()[0].status == "reverted" and bench.sender.ledger.spent_today() > 0  # a revert costs gas too
    bench.chain.status = 1
    bench.chain.refuse = "insufficient funds for gas"
    assert bench.sender.run_once()["sent"] == 0 and bench.sender.ledger.recent()[0].status == "refused"
    assert bench.sender.ledger.attempts(1) == 2
    bench.chain.refuse = None
    # The transaction succeeds and the chain does not show what the batch was for: the batch stays unsent,
    # and is only read back from now on, never sent again.
    bench.shown = False
    assert bench.sender.run_once()["confirmed"] == 0 and bench.sender.ledger.attempts(1) == 3
    sent = len(bench.chain.sent)
    bench.clock.sleep(61)
    assert bench.sender.run_once()["skipped"] == {1: "read back again later; never sent again"}
    assert len(bench.chain.sent) == sent
    # Someone else used the relayer's nonce while a transaction was in flight.
    other = Bench(folder(tmp_path, "other"))
    other.batch(1)
    other.chain.mine = False
    other.sender.run_once()
    other.chain.pool.clear()
    other.chain.nonces[other.address] = 1
    other.clock.sleep(61)  # a node may count the nonce before it serves the receipt: only after a while is it taken
    with caplog.at_level(logging.CRITICAL, logger="vw_service.sender"):
        other.sender.run_once()
    assert other.sender.ledger.recent()[-1].status == "dropped" and "did not send" in caplog.text


def test_two_senders_on_one_database_do_not_send_at_once(tmp_path: Any) -> None:
    bench = Bench(tmp_path)
    second = bench.make()
    assert bench.sender.ledger.lease("someone else")
    bench.batch(1)
    assert bench.sender.run_once() == {"busy": True} and second.run_once() == {"busy": True} and bench.chain.sent == []
    bench.clock.now += 181  # a holder that died: its lease lapses
    assert second.run_once()["confirmed"] == 1


def test_sending_is_off_by_default_and_needs_every_limit(tmp_path: Any) -> None:
    base = {"VW_MODE": "market", "VW_MARKET_SETTLEMENT_ADDRESS": CONTRACT, "VW_MARKET_RPC_URL": "http://node.invalid"}
    off = Settings.from_env(base).market
    assert off is not None and off.send is False and off.allowed_chains == (31337, 42431) and off.fee_token == off.token
    with pytest.raises(SendRefused, match="sending is off"):
        Sender(off, SqliteDatabase(str(tmp_path / "off.sqlite")), FakeChain(), LocalSigner(os.urandom(32)), batches=list, confirm=lambda b, t: {})
    send = base | {"VW_MARKET_SEND": "1"}
    for missing, wanted in (
        ({}, "VW_MARKET_CHAIN_ID"),
        ({"VW_MARKET_CHAIN_ID": "42431"}, "VW_MARKET_MAX_FEE_PER_GAS"),
        ({"VW_MARKET_CHAIN_ID": "42431", "VW_MARKET_MAX_FEE_PER_GAS": "1000"}, "VW_MARKET_DAILY_GAS_USD"),
        ({"VW_MARKET_CHAIN_ID": "4217", "VW_MARKET_ALLOWED_CHAINS": "4217"}, "VW_MARKET_ALLOW_MAINNET"),
        ({"VW_MARKET_CHAIN_ID": "42431", "VW_MARKET_MAX_GAS": "30000001"}, "VW_MARKET_MAX_GAS"),
        ({"VW_MARKET_CUSTODIAL_KMS_KEY": "alias/one", "VW_MARKET_RELAYER_KMS_KEY": "alias/one"}, "different KMS keys"),
        ({"VW_MARKET_RELAYER_KMS_KEY": "not a key"}, "KMS key id"),
    ):
        with pytest.raises(ConfigError, match=wanted):
            Settings.from_env(send | missing)
    full = Settings.from_env(
        send
        | {
            "VW_MARKET_CHAIN_ID": "4217", "VW_MARKET_ALLOWED_CHAINS": "4217", "VW_MARKET_ALLOW_MAINNET": "1",
            "VW_MARKET_MAX_FEE_PER_GAS": str(50 * GWEI), "VW_MARKET_DAILY_GAS_USD": "2.50", "VW_MARKET_FEE_TOKEN": "none",
            "VW_MARKET_RELAYER_KMS_KEY": "alias/relayer", "VW_MARKET_CUSTODIAL_KMS_KEY": "alias/caller",
        }
    ).market  # fmt: skip
    assert full is not None and full.send and full.daily_gas_usd_micro == 2_500_000 and full.fee_token == "" and full.max_gas == 30_000_000


class FakeKms:
    """boto3's KMS client for secp256k1 signing keys held here. Nothing calls AWS."""

    def __init__(self) -> None:
        from eth_keys import keys

        self._keys: dict[str, Any] = {}
        self._new = lambda: keys.PrivateKey(os.urandom(32))
        self.signed = 0

    def get_public_key(self, **kwargs: Any) -> dict[str, Any]:
        key = self._keys.setdefault(kwargs["KeyId"], self._new())
        spki = bytes.fromhex("3056301006072a8648ce3d020106052b8104000a034200") + b"\x04" + key.public_key.to_bytes()
        return {"PublicKey": spki, "KeySpec": "ECC_SECG_P256K1", "KeyUsage": "SIGN_VERIFY"}

    def sign(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["MessageType"] == "DIGEST"
        self.signed += 1
        signature = self._keys[kwargs["KeyId"]].sign_msg_hash(kwargs["Message"])

        def der_int(value: int) -> bytes:
            raw = value.to_bytes(33, "big").lstrip(b"\x00")
            raw = b"\x00" + raw if raw[0] & 0x80 else raw
            return b"\x02" + bytes([len(raw)]) + raw

        body = der_int(signature.r) + der_int(signature.s)
        return {"Signature": b"\x30" + bytes([len(body)]) + body}


def test_the_service_builds_its_role_keys_from_kms_and_sends_with_the_relayer_key(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from vw_client.signers import KmsSigner

    from vw_service.admin import main as admin
    from vw_service.market_api import build_market
    from vw_service.store import Store

    kms, chain = FakeKms(), FakeChain()
    env = {
        "VW_MODE": "market", "VW_MARKET_SETTLEMENT_ADDRESS": CONTRACT, "VW_MARKET_RPC_URL": "http://node.invalid",
        "VW_MARKET_SEND": "1", "VW_MARKET_CHAIN_ID": "42431", "VW_MARKET_MAX_FEE_PER_GAS": str(100 * GWEI),
        "VW_MARKET_DAILY_GAS_USD": "5", "VW_MARKET_CUSTODIAL_KMS_KEY": "alias/vw-caller", "VW_MARKET_RELAYER_KMS_KEY": "alias/vw-relayer",
        "VW_DB_PATH": str(tmp_path / "service.sqlite3"),
    }  # fmt: skip
    monkeypatch.delenv("VW_MARKET_CUSTODIAL_KEY", raising=False)
    monkeypatch.setenv("VW_MARKET_TOKEN_KEY", os.urandom(32).hex())
    monkeypatch.delenv("VW_MARKET_RELAYER_KEY", raising=False)
    settings = Settings.from_env(env)
    store = Store(settings.database)
    runtime = build_market(settings, store, rpc=chain, kms_client=lambda: kms)
    assert isinstance(runtime.custodial, KmsSigner) and runtime.sender is not None and isinstance(runtime.sender.signer, KmsSigner)
    assert runtime.custodial.address != runtime.sender.signer.address
    # A stored batch (as the relayer stores a `pull`) is signed in KMS and sent from the relayer's address.
    transaction = {"chainId": 42431, "to": CONTRACT, "data": "0xabcdef01", "gas": hex(100_000), "value": "0x0", "purpose": "pull"}
    batch_id = runtime.relayer.db.add_batch(0, transaction, False)
    summary = runtime.sender.run_once()
    (sent,) = chain.sent
    assert summary["sent"] == 1 and sent["from"] == to_hex(runtime.sender.signer.address) and kms.signed == 1
    # The chain (this fake) shows nothing the batch was for, so the existing confirm path keeps it unsent.
    assert summary["confirmed"] == 0 and [b["id"] for b in runtime.relayer.db.batches(unsent_only=True)] == [batch_id]
    # The same key for two roles, or a local key next to a KMS key for one role, does not start.
    with pytest.raises(ConfigError, match="different KMS keys"):
        Settings.from_env(env | {"VW_MARKET_RELAYER_KMS_KEY": "alias/vw-caller"})
    monkeypatch.setenv("VW_MARKET_RELAYER_KEY", "0x" + os.urandom(32).hex())
    with pytest.raises(ConfigError, match="both a local key"):
        build_market(settings, store, rpc=chain, kms_client=lambda: kms)
    # The operator's view, from the database alone.
    assert admin(["--db", env["VW_DB_PATH"], "send-status"]) == 0 and admin(["--db", env["VW_DB_PATH"], "retry-batch", "--id", str(batch_id)]) == 0



def test_a_succeeded_transaction_is_never_sent_again_while_reading_it_back_fails_even_across_restarts(tmp_path: Any) -> None:
    # Production, 2026-12-18: the read-back raised (the node refused its log range), the batch stayed unsent,
    # and every pass sent it again: 12 and 43 NonceUsed rejections. A failed read must never authorize a send.
    bench = Bench(tmp_path)
    bench.batch(1)
    reads: list[str] = []
    failing = {"on": True}

    def confirm(batch_id: int, tx_hash: str) -> dict[str, Any]:
        reads.append(tx_hash)
        if failing["on"]:
            raise RuntimeError("query exceeds max block range 100000")
        bench.batches[:] = [b for b in bench.batches if b["id"] != batch_id]
        return {"confirmed": 1, "not_found": 0}

    bench.confirm = confirm  # type: ignore[method-assign]
    bench.sender = bench.make()
    for _ in range(10):  # many passes, a minute apart: reads are retried, nothing is sent
        bench.sender.run_once()
        bench.clock.sleep(61)
    assert len(bench.chain.sent) == 1 and len(reads) == 10
    bench.sender = bench.make()  # a restart: what was mined is in the database, not in memory
    for _ in range(3):
        bench.sender.run_once()
        bench.clock.sleep(61)
    assert len(bench.chain.sent) == 1
    failing["on"] = False
    assert bench.sender.run_once()["confirmed"] == 1
    assert len(bench.chain.sent) == 1 and len(set(reads)) == 1  # one broadcast, every read of that one transaction
    rows = bench.sender.ledger.recent()
    assert [r.status for r in rows] == ["confirmed"]  # one accounting entry
    assert bench.sender.run_once()["sent"] == 0 and bench.batches == []


def test_reads_back_are_spaced_out_and_alerted_once(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    bench = Bench(tmp_path)
    bench.shown = False
    bench.batch(1)
    for _ in range(20):
        bench.sender.run_once()
        bench.clock.sleep(10)
    assert len(bench.chain.sent) == 1
    assert 3 <= len(bench.confirmed) <= 5  # about one read a minute, not one per pass
    assert sum("read-backs did not show" in r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL) == 1


def test_a_node_that_counts_the_nonce_before_it_serves_the_receipt_does_not_drop_the_batch(tmp_path: Any) -> None:
    chain = FakeChain()
    bench = Bench(tmp_path, chain)
    bench.batch(1)
    hidden: dict[str, Any] = {}
    real = chain.__call__

    def lagging(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt" and params[0] in hidden and hidden[params[0]] > 0:
            hidden[params[0]] -= 1
            return None
        result = real(method, params)
        if method == "eth_sendRawTransaction":
            hidden[result] = 4  # the first four reads of the receipt miss, the nonce is already counted
        return result

    bench.sender = Sender(
        bench.config, bench.database, lagging, bench.signer, batches=lambda: list(bench.batches), confirm=bench.confirm,
        clock=bench.clock, sleep=bench.clock.sleep, receipt_wait=1.0,
    )  # fmt: skip
    for _ in range(5):
        bench.sender.run_once()
        bench.clock.sleep(5)
    assert len(chain.sent) == 1 and bench.batches == []
    assert [r.status for r in bench.sender.ledger.recent()] == ["confirmed"]


def test_sending_a_batch_again_after_a_revert_is_alerted(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    chain = FakeChain()
    chain.status = 0
    bench = Bench(tmp_path, chain)
    bench.batch(1)
    bench.sender.run_once()
    chain.status = 1
    bench.sender.run_once()
    assert len(chain.sent) == 2 and bench.batches == []
    assert any("sending it again" in r.getMessage() for r in caplog.records)


def test_an_alert_is_also_one_json_line_with_event_alert(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    # The alarm counts only {"event":"alert"} lines: a request path cannot produce one.
    bench = Bench(tmp_path)
    with caplog.at_level(logging.INFO, logger="vw_service.sender"):
        bench.sender._alert("batch %d: test %s", 7, "HTTP/1.1 502 from the node")
    lines = [__import__("json").loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    assert lines == [{"ts": lines[0]["ts"], "event": "alert", "source": "sender", "message": "batch 7: test HTTP/1.1 502 from the node"}]
