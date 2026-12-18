"""A stand-in for a Tempo node as an MPP payer and an MPP server use it: token balances, a Tempo (0x76)
transaction that is really decoded, checked and applied when it arrives, and the receipt, transaction and
block lookups a server makes to verify a payment. Nothing here touches a network.

Both sides reach it through `httpx.MockTransport(node.handle)`, so the stock pympp client and pympp's
server code run unchanged against it.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from eth_hash.auto import keccak
from pytempo import TempoTransaction

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRANSFER_WITH_MEMO_TOPIC = "0x57bc7354aa85aed339e000bccffabbc529466af35f0772c8f8ee1145927de7f0"
TRANSFER, TRANSFER_WITH_MEMO, BALANCE_OF = "a9059cbb", "95777d59", "70a08231"


def _word(value: int | str) -> str:
    if isinstance(value, int):
        return "0x" + value.to_bytes(32, "big").hex()
    return "0x" + "00" * 12 + value[2:].lower()


class FakeTempoNode:
    def __init__(self, chain_id: int = 42431, timestamp: int = 1_700_000_000) -> None:
        self.chain_id = chain_id
        self.timestamp = timestamp
        self.balances: dict[tuple[str, str], int] = {}  # (token, account) -> base units
        self.receipts: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []  # every RPC method asked, in order
        self.sent: list[str] = []  # hashes of the transactions it accepted
        self.block = 16
        self.nonces: dict[str, int] = {}  # sender -> transactions mined
        self.hold = False  # True: eth_sendRawTransaction keeps transactions pending instead of mining them
        self.pending: dict[str, str] = {}  # hash -> raw, held
        self.broadcasts: list[str] = []  # every eth_sendRawTransaction, by hash, repeats included

    def mint(self, token: str, account: str, amount: int) -> None:
        key = (token.lower(), account.lower())
        self.balances[key] = self.balances.get(key, 0) + amount

    def balance(self, token: str, account: str) -> int:
        return self.balances.get((token.lower(), account.lower()), 0)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        batch = body if isinstance(body, list) else [body]
        out = []
        for item in batch:
            self.calls.append(item["method"])
            try:
                out.append({"jsonrpc": "2.0", "id": item["id"], "result": self._call(item["method"], item.get("params") or [])})
            except Exception as error:  # noqa: BLE001 - a node answers a bad call with an error object
                out.append({"jsonrpc": "2.0", "id": item["id"], "error": {"code": -32000, "message": str(error)}})
        return httpx.Response(200, json=out if isinstance(body, list) else out[0])

    def _call(self, method: str, params: list[Any]) -> Any:
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method in ("eth_gasPrice", "eth_maxPriorityFeePerGas"):
            return hex(10**9)
        if method == "eth_estimateGas":
            return hex(100_000)
        if method == "eth_getTransactionCount":
            mined = self.nonces.get(str(params[0]).lower(), 0)
            if len(params) > 1 and params[1] == "pending":
                mined += sum(1 for raw in self.pending.values() if self._sender(raw) == str(params[0]).lower())
            return hex(mined)
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getBlockByNumber":
            return {"number": hex(self.block), "timestamp": hex(self.timestamp), "baseFeePerGas": hex(10**9)}
        if method == "eth_call":
            data = str(params[0].get("data", "0x"))[2:]
            if data[:8] == BALANCE_OF:
                return _word(self.balance(str(params[0]["to"]), "0x" + data[32:72]))
            return "0x" + "00" * 32
        if method == "eth_sendRawTransactionSync":
            return self._send(str(params[0]))
        if method == "eth_sendRawTransaction":
            raw = str(params[0])
            tx_hash = "0x" + keccak(bytes.fromhex(raw[2:])).hex()
            self.broadcasts.append(tx_hash)
            if tx_hash in self.receipts:
                raise ValueError("already known")
            if self.hold:
                self.pending[tx_hash] = raw
            else:
                self._send(raw)
            return tx_hash
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(str(params[0]).lower())
        if method == "eth_getTransactionByHash":
            return self.transactions.get(str(params[0]).lower())
        raise ValueError(f"the fake node does not answer {method}")

    @staticmethod
    def _sender(raw: str) -> str:
        return str(TempoTransaction.decode(bytes.fromhex(raw[2:])).recover_sender()).lower()

    def mine_pending(self) -> None:
        for raw in list(self.pending.values()):
            self._send(raw)
        self.pending.clear()

    def drop_pending(self) -> None:
        """A node restarted, or the transactions were evicted: what was held is forgotten."""
        self.pending.clear()

    def _send(self, raw: str) -> dict[str, Any]:
        """Applies a signed Tempo transaction of token transfers, as a node would: the signer is recovered
        from the signature, the chain id is checked, and a transfer beyond the balance reverts."""
        data = bytes.fromhex(raw[2:])
        transaction = TempoTransaction.decode(data)
        if int(transaction.chain_id) != self.chain_id:
            raise ValueError("wrong chain id")
        sender = str(transaction.recover_sender()).lower()
        tx_hash = "0x" + keccak(data).hex()
        if tx_hash in self.receipts:
            raise ValueError("already known")
        self.nonces[sender] = self.nonces.get(sender, 0) + 1
        logs: list[dict[str, Any]] = []
        moves: list[tuple[str, str, int]] = []
        status = "0x1"
        for call in transaction.calls:
            token, payload = "0x" + bytes(call.to).hex(), bytes(call.data).hex()
            if payload[:8] not in (TRANSFER, TRANSFER_WITH_MEMO):
                raise ValueError("the fake node only knows token transfers")
            to, amount = "0x" + payload[32:72], int(payload[72:136], 16)
            if self.balance(token, sender) - sum(a for t, _, a in moves if t == token) < amount:
                status, logs, moves = "0x0", [], []
                break
            moves.append((token, to, amount))
            logs.append({"address": token, "topics": [TRANSFER_TOPIC, _word(sender), _word(to)], "data": _word(amount)})
            if payload[:8] == TRANSFER_WITH_MEMO:
                memo = "0x" + payload[136:200]
                logs.append(
                    {"address": token, "topics": [TRANSFER_WITH_MEMO_TOPIC, _word(sender), _word(to), memo], "data": _word(amount)}
                )
        for token, to, amount in moves:
            self.mint(token, sender, -amount)
            self.mint(token, to, amount)
        self.block += 1
        receipt = {
            "status": status, "transactionHash": tx_hash, "blockNumber": hex(self.block), "from": sender, "logs": logs,
            "gasUsed": hex(60_000), "effectiveGasPrice": hex(10**9),
        }  # fmt: skip
        self.receipts[tx_hash] = receipt
        self.transactions[tx_hash] = {
            "hash": tx_hash, "from": sender, "blockNumber": hex(self.block),
            "calls": [{"to": "0x" + bytes(c.to).hex(), "value": "0x0", "input": "0x" + bytes(c.data).hex()} for c in transaction.calls],
        }  # fmt: skip
        self.sent.append(tx_hash)
        return receipt
