"""A stand-in for a Tempo testnet node, for tests of the testnet runner: the settlement contract (the
in-memory mirror), the channel reserve, token balances, gas fees, `eth_simulateV1` and transactions that
are really applied when a signed one arrives. It checks what a node checks about a raw transaction:
chain id, signature, nonce. Nothing here touches a network.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from eth_abi import decode, encode
from vw_client.caller import encode_job_settled
from vw_client.canonical import keccak256
from vw_client.settlement import SETTLEMENT_ABI_TYPE, JobAuthorization, Settlement, to_hex, word
from vw_client.settlement_backend import (
    COMPUTE_CHANNEL_ID,
    DESCRIPTOR_ABI_TYPE,
    GET_VOUCHER_DIGEST,
    POST_MID_ANSWER,
    POST_REVEAL,
    POST_REVEAL_TYPES,
    POST_TRUSTED_ANSWER,
    POST_TRUSTED_TYPES,
    PULL,
    PULL_AND_SETTLE,
    PULL_REQUEST_ABI_TYPE,
    REJECTED_SELECTOR,
    SETTLE,
    SETTLE_BATCH,
    ChannelDescriptor,
    MemorySettlement,
    RpcError,
    SettlementError,
    SettlementRejected,
    selector,
    voucher_digest,
)

from vw_service.testnet_run import FEE_MANAGER, OPENED_TOPIC, PATH_USD, RESERVE, TRANSFER_TOPIC

CONTRACT = bytes.fromhex("109dfe04aadf891c3f3445c5395b5577c0b58aad")
OUSD = bytes.fromhex("20c0000000000000000000006a37da5c996874be")
AUTH_FIELDS = (
    "caller", "nonce", "token", "provider_a", "provider_b", "mid_provider", "trusted_provider", "task_class",
    "spec_hash", "max_price_a", "max_price_b", "max_price_mid", "max_price_trusted", "max_fee_bps", "max_flat_fee", "budget",
    "reveal_deadline", "expiry",
)  # fmt: skip
SETTLEMENT_FIELDS = (
    "price_a", "answer_hash_a", "salt_a", "commitment_a", "price_b", "answer_hash_b", "salt_b", "commitment_b",
    "price_mid", "mid_hash", "price_trusted", "trusted_hash", "caller_sig", "sig_a", "sig_b", "mid_sig", "trusted_sig",
)  # fmt: skip


def address_of(value: Any) -> bytes:
    return bytes.fromhex(value[2:]) if isinstance(value, str) else bytes(value)


def auth_from(raw: Any) -> JobAuthorization:
    values = [address_of(v) if isinstance(v, str) else v for v in raw]
    return JobAuthorization(**dict(zip(AUTH_FIELDS, values, strict=True)))


def settlement_from(raw: Any) -> Settlement:
    return Settlement(auth_from(raw[0]), **dict(zip(SETTLEMENT_FIELDS, raw[1:], strict=True)))


def descriptor_from(raw: Any) -> ChannelDescriptor:
    return ChannelDescriptor(*(address_of(v) if isinstance(v, str) else v for v in raw))


def transfer_log(token: bytes, sender: bytes, to: bytes, amount: int) -> dict[str, Any]:
    return {"address": to_hex(token), "topics": [to_hex(TRANSFER_TOPIC), to_hex(word(sender)), to_hex(word(to))], "data": to_hex(word(amount))}


class Revert(Exception):
    def __init__(self, message: str, data: bytes = b"") -> None:
        super().__init__(message)
        self.data = data


@dataclass
class State:
    mirror: MemorySettlement
    balances: dict[tuple[bytes, bytes], int] = field(default_factory=dict)

    def move(self, token: bytes, sender: bytes, to: bytes, amount: int) -> None:
        if self.balances.get((token, sender), 0) < amount:
            raise Revert("insufficient token balance")
        self.balances[(token, sender)] = self.balances.get((token, sender), 0) - amount
        self.balances[(token, to)] = self.balances.get((token, to), 0) + amount


class FakeTempo:
    def __init__(self, owner: bytes, treasury: bytes, chain_id: int = 42431, fee_token: bytes = PATH_USD) -> None:
        box = [1_800_000_000]
        self._box = box
        self.chain_id = chain_id
        self.owner = owner
        self.fee_token = fee_token
        self.state = State(MemorySettlement(chain_id=chain_id, address=CONTRACT, treasury=treasury, fee_bps=200, trusted_window=3600, clock=lambda: box[0]))
        self.state.mirror.set_token_allowed(OUSD)
        self.block = 1000
        self.methods: list[str] = []
        self.sent: list[dict[str, Any]] = []  # every transaction that was really applied
        self.receipts: dict[str, dict[str, Any]] = {}
        self.nonces: dict[bytes, int] = {}
        self.refuse_send = False

    # ---- test controls ----

    @property
    def time(self) -> int:
        return self._box[0]

    def advance(self, seconds: float) -> None:
        self._box[0] += max(1, int(seconds))

    def mint(self, token: bytes, account: bytes, amount: int) -> None:
        self.state.balances[(token, account)] = self.state.balances.get((token, account), 0) + amount

    def balance(self, token: bytes, account: bytes) -> int:
        return self.state.balances.get((token, account), 0)

    # ---- execution ----

    def execute(self, state: State, sender: bytes, to: bytes, data: bytes) -> tuple[bytes, list[dict[str, Any]], int]:
        """Return data, logs, gas used. Raises Revert."""
        head, body = data[:4], data[4:]
        mirror = state.mirror
        try:
            if to == RESERVE:
                return self._reserve(state, sender, head, body)
            if to != CONTRACT:  # a token
                if head == selector("balanceOf(address)"):
                    return word(state.balances.get((to, body[12:32]), 0)), [], 24_000
                if head == selector("transfer(address,uint256)"):
                    receiver, amount = body[12:32], int.from_bytes(body[32:64], "big")
                    state.move(to, sender, receiver, amount)
                    return word(1), [transfer_log(to, sender, receiver, amount)], 50_000
                raise Revert("unknown token function")
            views = {
                selector("feeBps()"): lambda: mirror.fee_bps(),
                selector("flatFee()"): lambda: mirror.flat_fee(),
                selector("maxCreditPerAccount()"): lambda: mirror.max_credit_per_account(),
                selector("maxTotalPerToken()"): lambda: mirror.max_total_per_token(),
                selector("totalCredit(address)"): lambda: mirror.total_credit(body[12:32]),
                selector("trustedWindow()"): lambda: mirror.trusted_window(),
                selector("paused()"): lambda: int(mirror.paused),
                selector("owner()"): lambda: self.owner,
                selector("treasury()"): lambda: mirror.treasury,
                selector("isTokenAllowed(address)"): lambda: int(body[12:32] in mirror._tokens),
                selector("creditOf(address,address)"): lambda: mirror.credit_of(body[12:32], body[44:64]),
                selector("lockedUntil(address,address)"): lambda: mirror.locked_until(body[12:32], body[44:64]),
                selector("isNonceUsed(address,uint256)"): lambda: int(mirror.is_nonce_used(body[12:32], int.from_bytes(body[32:64], "big"))),
                selector("isTrustedProvider(address)"): lambda: int(mirror.is_trusted_provider(body[12:32])),
                selector("isMidProvider(address)"): lambda: int(mirror.is_mid_provider(body[12:32])),
            }
            if head in views:
                return word(views[head]()), [], 25_000
            if head == selector("postedEvidence(bytes32)"):
                return b"".join(mirror.posted_evidence(body[:32])), [], 26_000
            if head in (selector("setTrustedProvider(address,bool)"), selector("setMidProvider(address,bool)")):
                if sender != self.owner:
                    raise Revert("OwnableUnauthorizedAccount", selector("OwnableUnauthorizedAccount(address)") + word(sender))
                mid = head == selector("setMidProvider(address,bool)")
                (mirror.set_mid_provider if mid else mirror.set_trusted_provider)(body[12:32], bool(body[63]))
                return b"", [], 41_000
            if head == selector("lock(address,uint256)"):
                mirror.lock(sender, body[12:32], int.from_bytes(body[32:64], "big"))
                return b"", [], 38_000
            if head == PULL:
                raw, amount, signature = decode([DESCRIPTOR_ABI_TYPE, "uint96", "bytes"], body)
                self._pull(state, descriptor_from(raw), amount, signature)
                return b"", [], 120_000
            if head in (SETTLE, SETTLE_BATCH, PULL_AND_SETTLE):
                return self._settle(state, head, body)
            if head == selector("withdraw(address,uint256,address)"):
                token, amount, receiver = body[12:32], int.from_bytes(body[32:64], "big"), body[76:96]
                mirror.withdraw(sender, token, amount)
                state.move(token, CONTRACT, receiver, amount)
                return b"", [transfer_log(token, CONTRACT, receiver, amount)], 61_000
            if head == selector(f"closeChannel({DESCRIPTOR_ABI_TYPE},uint96,uint96,bytes)"):
                raw, _, capture, _ = decode([DESCRIPTOR_ABI_TYPE, "uint96", "uint96", "bytes"], body)
                descriptor = descriptor_from(raw)
                if sender != descriptor.payer:
                    raise Revert("NotPayer")
                channel_id = descriptor.channel_id(self.chain_id)
                channel = mirror._channels.get(channel_id)
                if channel is None or capture != channel.settled:
                    raise Revert("this stand-in only closes at the settled amount")
                refund = channel.deposit - channel.settled
                del mirror._channels[channel_id]
                state.move(descriptor.token, RESERVE, descriptor.payer, refund)
                return b"", [transfer_log(descriptor.token, RESERVE, descriptor.payer, refund)], 76_000
            if head == POST_REVEAL:
                raw, *rest = decode(POST_REVEAL_TYPES, body)
                mirror.post_reveal(sender, auth_from(raw), *rest)
                return b"", [], 95_000
            if head in (POST_TRUSTED_ANSWER, POST_MID_ANSWER):
                raw, *rest = decode(POST_TRUSTED_TYPES, body)
                (mirror.post_mid_answer if head == POST_MID_ANSWER else mirror.post_trusted_answer)(auth_from(raw), *rest)
                return b"", [], 90_000
        except SettlementRejected as rejected:
            data = REJECTED_SELECTOR + encode(["bytes32", "uint8"], [rejected.job_key, int(rejected.reason)])
            raise Revert(str(rejected), data) from None
        except SettlementError as error:
            raise Revert(str(error)) from None
        raise Revert("unknown function")

    def _reserve(self, state: State, sender: bytes, head: bytes, body: bytes) -> tuple[bytes, list[dict[str, Any]], int]:
        if head == COMPUTE_CHANNEL_ID:
            words = [body[i : i + 32] for i in range(0, 224, 32)]
            fields = [w[12:] if i in (0, 1, 2, 3, 5) else w for i, w in enumerate(words)]
            return ChannelDescriptor(*fields).channel_id(self.chain_id), [], 23_000
        if head == GET_VOUCHER_DIGEST:
            return voucher_digest(body[:32], int.from_bytes(body[32:64], "big"), self.chain_id), [], 23_000
        if head == selector("open(address,address,address,uint96,bytes32,address)"):
            payee, operator, token, deposit, salt, signer = decode(["address", "address", "address", "uint96", "bytes32", "address"], body)
            if address_of(payee) != CONTRACT or int(operator, 16) or int(signer, 16):
                raise Revert("this stand-in only opens channels that pay the contract")
            token = address_of(token)
            state.move(token, sender, RESERVE, deposit)
            descriptor = state.mirror.open_channel(sender, token, deposit, salt)
            channel_id = descriptor.channel_id(self.chain_id)
            opened = {
                "address": to_hex(RESERVE),
                "topics": [to_hex(OPENED_TOPIC), to_hex(channel_id), to_hex(word(sender)), to_hex(word(CONTRACT))],
                "data": to_hex(word(bytes(20)) + word(token) + word(bytes(20)) + salt + descriptor.expiring_nonce_hash + word(deposit)),
            }
            return channel_id, [transfer_log(token, sender, RESERVE, deposit), opened], 540_000
        raise Revert("unknown reserve function")

    def _pull(self, state: State, descriptor: ChannelDescriptor, amount: int, signature: bytes) -> None:
        received = state.mirror.pull(descriptor, amount, signature)
        state.move(descriptor.token, RESERVE, CONTRACT, received)

    def _settle(self, state: State, head: bytes, body: bytes) -> tuple[bytes, list[dict[str, Any]], int]:
        pulls: Any = ()
        if head == SETTLE:
            jobs, strict = [decode([SETTLEMENT_ABI_TYPE], body)[0]], True
        elif head == SETTLE_BATCH:
            jobs, strict = decode([f"{SETTLEMENT_ABI_TYPE}[]", "bool"], body)
        else:
            pulls, jobs, strict = decode([f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"], body)
        for raw, amount, signature in pulls:
            try:
                self._pull(state, descriptor_from(raw), amount, signature)
            except SettlementError:
                if strict:
                    raise
        result = state.mirror.submit([settlement_from(job) for job in jobs], strict=strict)
        logs = [encode_job_settled(event, CONTRACT) for event in result.settled]
        return b"", logs, 60_000 + 110_000 * len(pulls) + 34_000 * len(jobs)

    def _run(self, state: State, call: dict[str, Any]) -> dict[str, Any]:
        data = call.get("input", call.get("data", "0x"))
        try:
            returned, logs, gas = self.execute(state, address_of(call["from"]), address_of(call["to"]), bytes.fromhex(data[2:]))
        except Revert as revert:
            return {
                "status": "0x0", "gasUsed": hex(30_000), "returnData": to_hex(revert.data), "logs": [],
                "error": {"code": 3, "message": f"execution reverted: {revert}", "data": to_hex(revert.data)},
            }  # fmt: skip
        return {"status": "0x1", "gasUsed": hex(gas), "returnData": to_hex(returned), "logs": logs}

    # ---- JSON-RPC ----

    def __call__(self, method: str, params: list[Any]) -> Any:
        self.methods.append(method)
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_getBlockByNumber":
            return {"number": hex(self.block), "timestamp": hex(self.time), "baseFeePerGas": hex(600_000_000)}
        if method == "eth_maxPriorityFeePerGas":
            return hex(5_000_000)
        if method == "eth_getTransactionCount":
            return hex(self.nonces.get(address_of(params[0]), 0))
        if method in ("eth_call", "eth_estimateGas"):
            result = self._run(copy.deepcopy(self.state), params[0])
            if result["status"] != "0x1":
                raise RpcError(result["error"]["message"], result["error"]["data"])
            return result["returnData"] if method == "eth_call" else result["gasUsed"]
        if method == "eth_simulateV1":
            assert params[0]["validation"] is False and len(params[0]["blockStateCalls"]) == 1
            state = copy.deepcopy(self.state)
            return [{"calls": [self._run(state, call) for call in params[0]["blockStateCalls"][0]["calls"]]}]
        if method == "eth_sendRawTransaction":
            return self._send(bytes.fromhex(params[0][2:]))
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        if method == "eth_getLogs":
            query = params[0]
            return [
                log
                for receipt in self.receipts.values()
                for log in receipt["logs"]
                if int(query["fromBlock"], 16) <= int(receipt["blockNumber"], 16) <= int(query["toBlock"], 16)
                and log["address"] == query["address"].lower()
                and log["topics"][0] == query["topics"][0]
            ]
        raise AssertionError(f"the stand-in node was asked for {method}")

    def _send(self, raw: bytes) -> str:
        from eth_account import Account
        from eth_account.typed_transactions import TypedTransaction
        from hexbytes import HexBytes

        if self.refuse_send:
            raise RpcError("the stand-in refuses transactions")
        fields = TypedTransaction.from_bytes(HexBytes(raw)).as_dict()
        sender = address_of(Account.recover_transaction(raw))
        if fields["chainId"] != self.chain_id:
            raise RpcError("invalid chain id")
        if fields["nonce"] != self.nonces.get(sender, 0):
            raise RpcError("nonce too low or too high")
        tx_hash = to_hex(keccak256(raw))
        to, data = bytes(fields["to"]), bytes(fields["data"])
        state = copy.deepcopy(self.state)
        result = self._run(state, {"from": to_hex(sender), "to": to_hex(to), "input": to_hex(data)})
        gas = int(result["gasUsed"], 16)
        if gas > fields["gas"]:
            raise RpcError("intrinsic gas too low")
        if result["status"] != "0x1":
            state = copy.deepcopy(self.state)  # a reverted transaction changes nothing but still pays its fee
        fee = -(-gas * (600_000_000 + fields["maxPriorityFeePerGas"]) // 10**12)
        try:
            state.move(self.fee_token, sender, FEE_MANAGER, fee)
        except Revert:
            raise RpcError("insufficient funds for gas") from None
        self.state = state
        self.nonces[sender] = fields["nonce"] + 1
        self.block += 1
        self.advance(1)
        logs = [*result["logs"], transfer_log(self.fee_token, sender, FEE_MANAGER, fee)]
        for log in logs:
            log["transactionHash"] = tx_hash
        self.receipts[tx_hash] = {
            "status": result["status"], "gasUsed": hex(gas), "blockNumber": hex(self.block), "logs": logs,
            "feeToken": to_hex(self.fee_token), "transactionHash": tx_hash,
        }  # fmt: skip
        self.sent.append({"from": sender, "to": to, "data": data, "hash": tx_hash, "chain_id": fields["chainId"], "status": result["status"]})
        return tx_hash
