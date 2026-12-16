"""One command that runs the whole market against the WorkSettlement contract on Tempo testnet.

    python -m vw_service.testnet_run --password-file FILE --owner NAME --caller NAME \\
        --low-cost NAME NAME NAME --middle NAME --trusted NAME [--tasks 20] [--send]

What it does: starts a relayer and five reference providers on localhost that answer from the recorded
model calls (three low-cost models, a middle rung, a trusted provider); prepares the chain (the owner
puts the middle provider on the contract's mid allowlist with `setMidProvider` and the trusted one on
its trusted allowlist with `setTrustedProvider`, each only if it is not there yet; the caller opens an
MPP channel that pays the contract and locks its credit, or keeps a lock it already has; the relayer
pulls a first voucher); runs N recorded tasks through the full signed protocol, one job per task with
the contract's three-rung ladder (the pair; else the mid provider; else the trusted provider); submits
the settlements in batches (`pullAndSettleBatch` for the batch that carries a voucher, `settleBatch`
for the others), each batch soon enough that no provider's watcher has to act; reads the `JobSettled`
events back; has the providers withdraw what they earned (all but one unit, which keeps their credit
slot alive) and the caller close the channel; and prints the gas of every transaction, the gas per
job, the outcome counts, the watcher alerts and a reconciliation of every balance, which must be exact.
The caller's credit that is left stays in the contract until its lock ends: that withdrawal is
deferred, and the report says so.

WITHOUT `--send` NOTHING IS SENT. Every transaction is executed by the node in `eth_simulateV1`, on
top of the ones simulated before it, so a later step sees what an earlier one did; reads go through
the same simulation. `--send` signs and sends real transactions, on Tempo testnet only.

Limits that hold whatever the arguments say:
- the node must report chain 42431 and the deployment record must be for chain 42431, or it stops;
- the code that signs and sends a transaction is in this file and nowhere else, checks the chain id
  again before every transaction, and is only reachable with `--send`;
- signing keys come from Foundry keystores (`~/.foundry/keystores/NAME`), decrypted in memory with the
  password in `--password-file`. No key and no password is printed, logged or written anywhere.

`--ephemeral-keys` (never with `--send`) replaces the keystores by keys made up for this one process,
so the simulation can be run by somebody who holds no key. The contract owner is then impersonated
inside the simulation, and so is a token holder that funds the made-up caller.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vw_client.bids import StandingBid
from vw_client.caller import JOB_SETTLED_TOPIC, decode_job_settled
from vw_client.canonical import answer_hash, keccak256
from vw_client.provider_cli import ConfigError, serve_in_thread
from vw_client.provider_server import JobCheck, Limits, ProviderNode, RecordedAccess, WatchAlert, create_provider_app
from vw_client.settlement import SETTLEMENT_ABI_TYPE, Domain, JobSettled, LocalSigner, Outcome, from_hex, to_hex
from vw_client.settlement_backend import (
    DESCRIPTOR_ABI_TYPE,
    PULL_AND_SETTLE,
    PULL_REQUEST_ABI_TYPE,
    SETTLE_BATCH,
    ChainSettlement,
    ChannelDescriptor,
    Rpc,
    RpcError,
    SettlementError,
    http_rpc,
    selector,
)

from .config import OUSD, MarketConfig, Settings
from .errors import ApiError
from .market_store import MarketStore
from .relayer import MarketSettings, Relayer
from .store import Store
from .token_vault import TokenCipher

CHAIN_ID = 42431  # Tempo testnet. The only chain this program talks to.
DEFAULT_RPC = "https://rpc.moderato.tempo.xyz"
DEFAULT_DEPLOYMENT = Path(__file__).resolve().parents[3] / "contracts" / "deployments" / f"{CHAIN_ID}.json"
RESERVE = bytes.fromhex("4d50500000000000000000000000000000000000")  # TIP-1034 channel reserve
FEE_MANAGER = bytes.fromhex("feec000000000000000000000000000000000000")  # where Tempo collects gas fees
PATH_USD = bytes.fromhex("20c0000000000000000000000000000000000000")  # the default fee token
# Holds OUSD on testnet. Only ever a `from` inside eth_simulateV1, to fund a caller that has none.
SIMULATION_FUNDER = bytes.fromhex("58aa7ce42e1d13b2919e2ac7e006c4fbc171442c")
TRANSFER_TOPIC = keccak256(b"Transfer(address,address,uint256)")
OPENED_TOPIC = keccak256(b"ChannelOpened(bytes32,address,address,address,address,address,bytes32,bytes32,uint96)")
ROLES = ("owner", "caller", "low1", "low2", "low3", "middle", "trusted")
PROVIDER_ROLES = ROLES[2:]
LOW_COST_MODELS = ("openai-gpt-oss-120b", "deepseek-v4-flash", "google-gemma-3-27b-it")
SETTLE_GRACE = 600


class RunError(Exception):
    """The run cannot start or cannot go on. The message is for the operator and holds no secret."""


class TxFailed(RunError):
    pass


# ---- keys -------------------------------------------------------------------------------------


def load_keystores(names: Mapping[str, str], directory: Path, password_file: Path) -> dict[str, Any]:
    """Decrypts one Foundry keystore per role, in memory. Returns role -> eth_account account.
    Error messages name the keystore, never its content or the password."""
    from eth_account import Account

    try:
        password = password_file.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as error:
        raise RunError(f"the password file cannot be read ({type(error).__name__})") from None
    accounts: dict[str, Any] = {}
    for role, name in names.items():
        if Path(name).name != name or name in ("", ".", ".."):
            raise RunError(f"{role}: a keystore is given by its account name, not by a path")
        try:
            blob = json.loads((directory / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RunError(f"{role}: no readable keystore named {name!r} in {directory}") from None
        try:
            accounts[role] = Account.from_key(Account.decrypt(blob, password))
        except Exception:  # noqa: BLE001 - whatever the library raises, say only this
            raise RunError(f"{role}: keystore {name!r} does not decrypt with the given password") from None
    del password
    if len({account.address for account in accounts.values()}) != len(accounts):
        raise RunError("the seven roles need seven different accounts")
    return accounts


def ephemeral_accounts() -> dict[str, Any]:
    from eth_account import Account

    return {role: Account.from_key(os.urandom(32)) for role in ROLES if role != "owner"}


def load_deployment(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RunError(f"no readable deployment record at {path} (give --deployment)") from None
    if not isinstance(record, dict) or record.get("chainId") != CHAIN_ID:
        raise RunError(f"the deployment record is not for chain {CHAIN_ID}: refusing")
    if record.get("broadcast") is not True:
        raise RunError("the deployment record does not say the contract was actually deployed (broadcast)")
    return record


# ---- the chain: simulate everything, or send -------------------------------------------------------


@dataclass
class TxRecord:
    label: str
    role: str
    sender: str
    to: str
    function: str
    gas_used: int
    sent: bool
    tx_hash: str | None
    logs: list[dict[str, Any]] = field(repr=False, default_factory=list)
    jobs: int = 0
    fee_token: str | None = None
    block: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "step": self.label, "role": self.role, "from": self.sender, "to": self.to, "function": self.function,
            "gas_used": self.gas_used, "jobs": self.jobs, "gas_per_job": self.gas_used // self.jobs if self.jobs else None,
            "status": "sent" if self.sent else "simulated", "tx_hash": self.tx_hash, "fee_token": self.fee_token,
        }  # fmt: skip


def retrying(rpc: Rpc, attempts: int = 4) -> Rpc:
    """Retries reads that fail in transport. A raw transaction is never submitted twice."""
    import httpx

    def call(method: str, params: list[Any]) -> Any:
        for attempt in range(attempts):
            try:
                return rpc(method, params)
            except (httpx.HTTPError, ValueError, KeyError):
                if method == "eth_sendRawTransaction" or attempt + 1 == attempts:
                    raise
                time.sleep(0.5 * (attempt + 1))
        raise AssertionError("unreachable")

    return call


class Chain:
    """Every access to the chain in a run goes through here.

    Simulation (the default): `transact` executes the call in `eth_simulateV1` after every call made so
    far and, when it succeeds, appends it to that history; `read` evaluates a view after the history.
    Nothing is signed and nothing is sent. Sending (`send=True`): `transact` dry-runs the call with
    `eth_call`, signs it with the role's key and sends it; `read` is a plain `eth_call`.
    """

    def __init__(
        self, rpc: Rpc, *, send: bool, senders: Mapping[str, bytes], accounts: Mapping[str, Any],
        fee_token: bytes | None = None, sleep: Callable[[float], None] = time.sleep, receipt_timeout: float = 180.0,
    ) -> None:  # fmt: skip
        chain_id = int(rpc("eth_chainId", []), 16)
        if chain_id != CHAIN_ID:
            raise RunError(f"the node is on chain {chain_id}; this program only talks to chain {CHAIN_ID}")
        self._rpc = rpc
        self.send = send
        self.senders = dict(senders)
        self._accounts = dict(accounts) if send else {}
        self._fee_token = fee_token
        self._sleep = sleep
        self._receipt_timeout = receipt_timeout
        self._lock = threading.RLock()
        self._history: list[dict[str, str]] = []  # simulation: the calls made so far
        self._cache: dict[tuple[int, str, str, str], bytes] = {}
        self._nonces: dict[str, int] = {}
        self._time: tuple[float, int] = (0.0, 0)
        self.transactions: list[TxRecord] = []
        self.raw_sent = 0

    # -- time --

    def now(self) -> int:
        """The timestamp of the latest block, asked for at most twice a second."""
        with self._lock:
            if time.monotonic() - self._time[0] > 0.5:
                block = self._rpc("eth_getBlockByNumber", ["latest", False])
                self._time = (time.monotonic(), int(block["timestamp"], 16))
            return self._time[1]

    def sleep(self, seconds: float) -> None:
        self._sleep(seconds)
        with self._lock:
            self._time = (0.0, 0)

    # -- simulation --

    def _simulate(self, call: dict[str, str]) -> dict[str, Any]:
        """Runs the history and then `call` in one simulated block. Returns the call's result."""
        calls = [*self._history, call]
        blocks = self._rpc("eth_simulateV1", [{"blockStateCalls": [{"calls": calls}], "validation": False}, "latest"])
        results = blocks[0]["calls"]
        for index, earlier in enumerate(results[:-1]):
            if int(earlier["status"], 16) != 1:
                raise RunError(f"simulated step {index + 1} of the history no longer executes: {earlier.get('error')}")
        result: dict[str, Any] = results[-1]
        return result

    @staticmethod
    def _revert(result: Mapping[str, Any]) -> RpcError:
        error = result.get("error") or {}
        data = error.get("data") if isinstance(error.get("data"), str) else result.get("returnData")
        return RpcError(str(error.get("message", "execution reverted")), data if isinstance(data, str) else None)

    # -- reads --

    def read(self, to: bytes, data: bytes, sender: bytes | None = None) -> bytes:
        call = {"from": to_hex(sender or bytes(20)), "to": to_hex(to), "input": to_hex(data)}
        with self._lock:
            if self.send:
                request = {"from": call["from"], "to": call["to"], "data": call["input"]}
                return from_hex(self._rpc("eth_call", [request, "latest"]))
            key = (len(self._history), call["from"], call["to"], call["input"])
            if key not in self._cache:
                result = self._simulate(call)
                if int(result["status"], 16) != 1:
                    raise self._revert(result)
                self._cache[key] = from_hex(result["returnData"])
            return self._cache[key]

    def view(self, to: bytes, signature: str, types: Sequence[str] = (), values: Sequence[Any] = ()) -> int:
        from eth_abi.abi import encode

        return int.from_bytes(self.read(to, selector(signature) + encode(list(types), list(values)))[:32], "big")

    def backend_rpc(self, method: str, params: list[Any]) -> Any:
        """The JSON-RPC function handed to `ChainSettlement` (the relayer's backend and the providers'
        contract reader): reads and simulations only, seen through the simulated history when nothing
        is sent. Any other method is refused, so nothing can be sent through it."""
        if method == "eth_chainId":
            return hex(CHAIN_ID)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(self.now())}
        if method in ("eth_call", "eth_estimateGas"):
            request = params[0]
            sender, to, data = from_hex(request["from"], 20), from_hex(request["to"], 20), from_hex(request["data"])
            if method == "eth_call":
                return to_hex(self.read(to, data, sender))
            with self._lock:
                if self.send:
                    return self._rpc("eth_estimateGas", [request])
                result = self._simulate({"from": request["from"], "to": request["to"], "input": request["data"]})
                if int(result["status"], 16) != 1:
                    raise self._revert(result)
                return str(result["gasUsed"])
        if method in ("eth_blockNumber", "eth_getLogs"):
            return self._rpc(method, params)  # reads of what is really on the chain
        raise RunError(f"refused: the settlement backend asked the node for {method}")

    # -- transactions --

    def transact(self, role: str, label: str, to: bytes, data: bytes, *, jobs: int = 0, function: str = "", keep: bool = True) -> TxRecord:
        """One transaction of `role`. `keep=False` (simulation only): execute it, but do not carry its
        effect into later simulated steps; for calls that are only valid for a limited time."""
        sender = self.senders[role]
        with self._lock:
            if self.send:
                record = self._send(role, label, sender, to, data)
            else:
                call = {"from": to_hex(sender), "to": to_hex(to), "input": to_hex(data)}
                result = self._simulate(call)
                if int(result["status"], 16) != 1:
                    error = self._revert(result)
                    raise TxFailed(f"{label}: the simulation reverts: {error} {error.data or ''}".strip())
                if keep:
                    self._history.append(call)
                record = TxRecord(
                    label, role, to_hex(sender), to_hex(to), function, int(result["gasUsed"], 16), False, None,
                    list(result.get("logs", [])),
                )  # fmt: skip
            record.jobs, record.function = jobs, function
            self.transactions.append(record)
        return record

    def _send(self, role: str, label: str, sender: bytes, to: bytes, data: bytes) -> TxRecord:
        """Signs and sends. The only place in the service that does; reachable only with --send."""
        if not self.send or role not in self._accounts:
            raise RunError("refused: this run is not allowed to send transactions")
        if int(self._rpc("eth_chainId", []), 16) != CHAIN_ID:
            raise RunError(f"refused: the node is no longer on chain {CHAIN_ID}")
        account = self._accounts[role]
        if from_hex(account.address, 20) != sender:
            raise RunError(f"refused: the key for {role} is not the account that must send {label!r}")
        request = {"from": to_hex(sender), "to": to_hex(to), "data": to_hex(data)}
        try:
            self._rpc("eth_call", [request, "latest"])
            estimate = int(self._rpc("eth_estimateGas", [request]), 16)
        except RpcError as error:
            raise TxFailed(f"{label}: the dry run reverts, nothing was sent: {error} {error.data or ''}".strip()) from None
        address = to_hex(sender)
        if address not in self._nonces:
            self._nonces[address] = int(self._rpc("eth_getTransactionCount", [address, "pending"]), 16)
        base_fee = int(self._rpc("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0"), 16)
        priority = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
        fields = {
            "chain_id": CHAIN_ID, "nonce": self._nonces[address], "gas": estimate * 13 // 10 + 30_000,
            "max_fee": 2 * base_fee + priority, "priority": priority,
        }  # fmt: skip
        raw = _signed(account, to, data, fields, self._fee_token)
        tx_hash = to_hex(keccak256(raw))
        try:
            self._rpc("eth_sendRawTransaction", [to_hex(raw)])
        except RpcError as error:
            raise TxFailed(f"{label}: the node refused the transaction: {error}") from None
        self.raw_sent += 1
        self._nonces[address] += 1
        receipt = self._receipt(label, tx_hash)
        if int(receipt["status"], 16) != 1:
            raise TxFailed(f"{label}: transaction {tx_hash} was included and REVERTED")
        block = int(receipt["blockNumber"], 16)
        deadline = time.monotonic() + 30
        while int(self._rpc("eth_getBlockByNumber", ["latest", False])["number"], 16) < block and time.monotonic() < deadline:
            self._sleep(0.3)  # a node behind a load balancer may not have the block yet
        self._time = (0.0, 0)
        return TxRecord(
            label, role, address, to_hex(to), "", int(receipt["gasUsed"], 16), True, tx_hash, list(receipt.get("logs", [])),
            fee_token=receipt.get("feeToken"), block=block,
        )  # fmt: skip

    def _receipt(self, label: str, tx_hash: str) -> dict[str, Any]:
        deadline = time.monotonic() + self._receipt_timeout
        while True:
            receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt is not None:
                found: dict[str, Any] = receipt
                return found
            if time.monotonic() > deadline:
                raise TxFailed(f"{label}: transaction {tx_hash} was sent and no receipt came within {self._receipt_timeout:.0f} s")
            self._sleep(0.5)

    def settled_logs(self, record: TxRecord, contract: bytes) -> list[dict[str, Any]]:
        """The `JobSettled` logs of a transaction: read back from the node with `eth_getLogs` when it was
        sent, taken from the simulation result when it was not."""
        topic, address = to_hex(JOB_SETTLED_TOPIC), to_hex(contract)
        if record.sent and record.block is not None:
            query = {"address": address, "topics": [topic], "fromBlock": hex(record.block), "toBlock": hex(record.block)}
            logs = [log for log in self._rpc("eth_getLogs", [query]) if log.get("transactionHash") == record.tx_hash]
        else:
            logs = record.logs
        return [log for log in logs if str(log["address"]).lower() == address and log["topics"][0] == topic]


def _signed(account: Any, to: bytes, data: bytes, fields: Mapping[str, int], fee_token: bytes | None) -> bytes:
    """The signed transaction bytes: an EIP-1559 transaction, or a Tempo transaction when a fee token is named."""
    if fields["chain_id"] != CHAIN_ID:
        raise RunError("refused: wrong chain id")
    from eth_utils.address import to_checksum_address

    if fee_token is None:
        signed = account.sign_transaction({
            "type": 2, "chainId": CHAIN_ID, "nonce": fields["nonce"], "to": to_checksum_address(to), "value": 0,
            "data": data, "gas": fields["gas"], "maxFeePerGas": fields["max_fee"], "maxPriorityFeePerGas": fields["priority"],
        })  # fmt: skip
        return bytes(signed.raw_transaction)
    from pytempo import Call, TempoTransaction  # type: ignore[import-untyped]

    transaction = TempoTransaction.create(
        chain_id=CHAIN_ID, gas_limit=fields["gas"] + 60_000, max_fee_per_gas=fields["max_fee"],
        max_priority_fee_per_gas=fields["priority"], nonce=fields["nonce"], fee_token=to_hex(fee_token),
        calls=(Call.create(to=to_hex(to), value=0, data=data),),
    )  # fmt: skip
    return bytes(transaction.sign(to_hex(bytes(account.key))).encode())


# ---- the work ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    prompt: str
    task_class: str
    truth: str


@dataclass(frozen=True)
class Workload:
    """What the providers answer from: per model, prompt -> (answer text, cost in nano-dollars)."""

    tasks: tuple[Task, ...]
    answers: Mapping[str, Mapping[str, tuple[str, int]]]  # model name -> table
    mean_cost: Mapping[str, int]  # model name -> nano-dollars per call
    families: Mapping[str, str]
    low_cost: tuple[str, str, str]
    middle: str
    trusted: str


def recorded_workload(count: int, seed: int) -> Workload:
    """`count` recorded tasks and the recorded answers of the five models."""
    from vw_client.provider_cli import recorded_table
    from vw_client.replay import DEFAULT_CALLS, TRUSTED_MODEL, load_task_records
    from vw_client.selection_eval import FAMILIES, MIDDLE_MODEL, load

    data = load()
    if data is None:
        raise RunError("the recorded model calls are not on this machine (see AGENT_ECONOMY_DIR)")
    records = load_task_records(DEFAULT_CALLS.resolve().parent.parent, max(data.tasks) + 1)
    if records is None:
        raise RunError("the recorded task prompts are not on this machine (see AGENT_ECONOMY_DIR)")
    order = sorted(data.tasks)
    random.Random(f"testnet-{seed}").shuffle(order)
    models = (*LOW_COST_MODELS, MIDDLE_MODEL, TRUSTED_MODEL)
    try:
        tables = {model: recorded_table(model) for model in models}
    except ConfigError as error:
        raise RunError(str(error)) from None
    return Workload(
        tuple(Task(records[t].prompt, data.types[t], data.truth[t]) for t in order[:count]),
        {model: table for model, (table, _) in tables.items()}, {model: mean for model, (_, mean) in tables.items()},
        {model: FAMILIES[model] for model in models}, LOW_COST_MODELS, MIDDLE_MODEL, TRUSTED_MODEL,
    )  # fmt: skip


def units(amount: int) -> str:
    return f"{amount / 1e6:.6f}"


class Run:
    def __init__(self, args: argparse.Namespace, rpc: Rpc | None, workload: Workload | None, out: Callable[[str], None]) -> None:
        self.args = args
        self.say = out
        self.notes: list[str] = []  # what was not, or could not be, simulated
        if args.send and args.ephemeral_keys:
            raise RunError("--ephemeral-keys is for simulation only and cannot be combined with --send")
        if args.tasks < 1 or args.batch_size < 1:
            raise RunError("--tasks and --batch-size must be at least 1")
        self.deployment = load_deployment(args.deployment)
        self.contract = from_hex(str(self.deployment["settlement"]), 20)
        self.token = from_hex(args.token, 20)
        if to_hex(self.token) not in {str(t).lower() for t in self.deployment.get("tokens", [])}:
            raise RunError("the payment token is not one the deployment record allows")
        node = retrying(rpc if rpc is not None else http_rpc(args.rpc, timeout=60.0))
        if int(node("eth_chainId", []), 16) != CHAIN_ID:  # before any key is read
            raise RunError(f"the node is not on chain {CHAIN_ID}: refusing")
        owner_on_record = from_hex(str(self.deployment["owner"]), 20)
        if args.ephemeral_keys:
            accounts = ephemeral_accounts()
            self.notes.append(
                "keys: made up for this process (--ephemeral-keys), so reading and decrypting the Foundry keystores was "
                "not exercised; the contract owner is impersonated inside the simulation for the allowlists and as "
                "the relayer's sender"
            )
        else:
            names = {
                "owner": args.owner, "caller": args.caller, "low1": args.low_cost[0], "low2": args.low_cost[1],
                "low3": args.low_cost[2], "middle": args.middle, "trusted": args.trusted,
            }  # fmt: skip
            accounts = load_keystores(names, args.keystore_dir, args.password_file)
        self.signers = {role: LocalSigner(bytes(account.key)) for role, account in accounts.items()}
        senders = {role: from_hex(account.address, 20) for role, account in accounts.items()}
        senders.setdefault("owner", owner_on_record)
        self.address = senders
        fee_token = from_hex(args.fee_token, 20) if args.fee_token else None
        self.chain = Chain(node, send=args.send, senders=senders, accounts=accounts, fee_token=fee_token, sleep=args.sleep)
        self.reader = ChainSettlement(self.chain.backend_rpc, self.contract, senders["owner"])
        self.workload = workload if workload is not None else recorded_workload(args.tasks, args.seed)
        self.events: dict[bytes, JobSettled] = {}
        self.alerts: list[tuple[str, WatchAlert]] = []
        self.alerts_raised: list[dict[str, Any]] = []  # every watcher alert of the run: none in a normal one
        self.evidence_posts: list[dict[str, Any]] = []
        self.servers: list[tuple[Any, Any]] = []
        self.nodes: dict[str, ProviderNode] = {}
        self.relayer: Relayer | None = None
        self.results: list[tuple[Task, Any]] = []
        self.failed_requests: list[str] = []
        self.simulated_batches = 0

    # -- reads --

    def balance(self, account: bytes, token: bytes | None = None) -> int:
        return self.chain.view(token or self.token, "balanceOf(address)", ["address"], [to_hex(account)])

    def credit(self, account: bytes) -> int:
        return self.reader.credit_of(self.token, account)

    def snapshot(self, parties: Mapping[str, bytes]) -> dict[str, dict[str, int]]:
        return {name: {"token": self.balance(address), "credit": self.credit(address)} for name, address in parties.items()}

    # -- steps --

    def preflight(self) -> None:
        chain, contract = self.chain, self.contract
        if chain.view(contract, "paused()"):
            raise RunError("the contract is paused")
        if not chain.view(contract, "isTokenAllowed(address)", ["address"], [to_hex(self.token)]):
            raise RunError("the contract does not allow the payment token")
        self.fee_bps = self.reader.fee_bps()
        self.trusted_window = self.reader.trusted_window()
        self.treasury = self.chain.read(contract, selector("treasury()"))[12:32]
        owner = self.chain.read(contract, selector("owner()"))[12:32]
        # Two separate allowlists: the middle provider on the mid one, the trusted provider on the trusted one.
        missing = []
        if not self.reader.is_mid_provider(self.address["middle"]):
            missing.append(("middle", "setMidProvider"))
        if not self.reader.is_trusted_provider(self.address["trusted"]):
            missing.append(("trusted", "setTrustedProvider"))
        if missing and owner != self.address["owner"]:
            raise RunError(
                f"{', '.join(role for role, _ in missing)} must be allowlisted and the owner account given is not the "
                f"contract owner ({to_hex(owner)})"
            )
        self.to_allowlist = missing

    def start_market(self) -> None:
        work = self.workload
        classes = tuple(sorted({task.task_class for task in work.tasks}))
        domain = Domain(CHAIN_ID, self.contract)
        clock = self.chain.now
        config = MarketConfig(
            settlement_address=to_hex(self.contract), backend="chain", rpc_url=self.args.rpc, token=to_hex(self.token),
            allow_loopback_http=True, auto_approve=True, flush_inline=False, reveal_window=self.args.reveal_window,
            max_fee_bps=max(200, self.fee_bps), operator_callers=(to_hex(self.address["caller"]),), watch_seconds=0,
        )  # fmt: skip
        directory = Path(self.args.db).parent if self.args.db else Path(tempfile.mkdtemp(prefix="vw-testnet-"))
        self.db_path = self.args.db or str(directory / "testnet_run.sqlite3")
        settings = Settings(db_path=self.db_path, task_classes=classes, mode="market", market=config)
        store = Store(settings.database, clock=clock)
        market = MarketSettings(
            token=self.token, reveal_window=self.args.reveal_window, settle_grace=SETTLE_GRACE,
            max_fee_bps=config.max_fee_bps, auto_approve=True, allow_loopback_http=True, flush_inline=False,
            operator_callers=frozenset({self.address["caller"]}), middle=self.address["middle"],
            top_trusted=self.address["trusted"],
        )  # fmt: skip
        self.relayer = Relayer(
            settings=settings, market=market, store=store,
            market_store=MarketStore(store.database, clock=clock, token_cipher=TokenCipher(os.urandom(32))),
            backend=self.reader, rng=random.Random(self.args.seed), clock=clock,
        )  # fmt: skip
        models = dict(zip(PROVIDER_ROLES, (*work.low_cost, work.middle, work.trusted), strict=True))
        self.models = models
        for role, model in models.items():
            node = ProviderNode(
                signer=self.signers[role], domain=domain, token=self.token, task_classes=classes,
                roles={"middle": ("mid",), "trusted": ("trusted",)}.get(role, ("low_cost",)), family=work.families[model],
                access=RecordedAccess(work.answers[model]), bid=StandingBid(self.fee_bps, work.mean_cost[model]),
                clock=clock, outcome_source=self.events.get, funds_check=JobCheck(self.reader),
                limits=Limits(new_jobs_per_minute=10_000, max_open_exposure=10**12, max_open_jobs=10**6),
                trusted_window=self.trusted_window, on_alert=self._alert_sink(role),
            )  # fmt: skip
            server, thread, endpoint = serve_in_thread(create_provider_app(node))
            self.servers.append((server, thread))
            self.relayer.register(node.registration(endpoint), kind="wrapped")
            self.nodes[role] = node
        worst = max(self.relayer.worst_case(task_class) for task_class in classes)
        self.budget: int = int(self.args.budget) or math.ceil(worst * 1.5 / 1000) * 1000
        if self.budget < worst:
            raise RunError(f"--budget {self.budget} is below what a job can cost at the providers' bids ({worst})")
        # One job per task, each backed with its whole budget until it settles; one budget to spare.
        self.credit_needed = self.budget * (len(work.tasks) + 1)
        self.deposit: int = int(self.args.deposit) or self.credit_needed + int(self.args.refund_margin)
        if self.deposit < self.credit_needed:
            raise RunError(f"--deposit {self.deposit} is below the credit this run needs ({self.credit_needed})")
        self.first_voucher = self.credit_needed - min(1000, self.credit_needed // 2)
        # The contract's caps on money coming in: a voucher that does not fit is refused whole, so the run
        # is stopped here, before anything is sent, with what would fit.
        self.flat_fee = self.reader.flat_fee()
        limits = self.relayer.deposit_limits(self.address["caller"])
        if limits["room"] is not None and self.credit_needed > limits["room"]:
            raise RunError(
                f"this run would bring {units(self.credit_needed)} into the contract for the caller, but its deposit caps "
                f"leave room for {units(limits['room'])} (per account {limits['max_credit_per_account']}, per token "
                f"{limits['max_total_per_token']}; the caller holds {units(limits['credit'])}, all accounts "
                f"{units(limits['total_credit'])}): run fewer --tasks, or have the owner raise the caps (setCaps)"
            )

    def _alert_sink(self, role: str) -> Callable[[WatchAlert], None]:
        def sink(alert: WatchAlert) -> None:
            self.alerts.append((role, alert))

        return sink

    def fund_caller(self) -> int:
        """Checks that the caller holds the deposit. In a simulation a caller that does not is funded
        inside the simulation; returns that amount."""
        caller = self.address["caller"]
        have = self.balance(caller)
        if have >= self.deposit:
            return 0
        if self.args.send:
            raise RunError(
                f"the caller holds {units(have)} of the payment token and this run deposits {units(self.deposit)}: "
                "fund the caller, or lower --tasks, --budget or --deposit. Nothing was sent."
            )
        from eth_abi.abi import encode

        amount = self.deposit - have
        self.chain.senders["simulation funder"] = SIMULATION_FUNDER
        data = selector("transfer(address,uint256)") + encode(["address", "uint256"], [to_hex(caller), amount])
        self.chain.transact("simulation funder", "SIMULATION ONLY: a token holder funds the caller", self.token, data, function="transfer")
        self.chain.transactions.pop()  # not a step of the run
        self.notes.append(
            f"funding: the caller holds {units(have)} of the payment token, short of the {units(self.deposit)} deposit, so "
            f"{units(amount)} was moved to it from {to_hex(SIMULATION_FUNDER)} inside the simulation (impersonated). "
            "With --send the caller must really hold the deposit."
        )
        return amount

    def allowlist(self) -> None:
        from eth_abi.abi import encode

        for role, function in self.to_allowlist:
            data = selector(f"{function}(address,bool)") + encode(["address", "bool"], [to_hex(self.address[role]), True])
            self.chain.transact("owner", f"owner: {function} for the {role} provider", self.contract, data, function=function)

    def prepare(self) -> None:
        from eth_abi.abi import encode

        chain, relayer = self.chain, self.relayer
        assert relayer is not None
        caller = self.address["caller"]
        salt = keccak256(b"vw-testnet-run:" + os.urandom(16))
        zero = "0x" + "00" * 20
        open_data = selector("open(address,address,address,uint96,bytes32,address)") + encode(
            ["address", "address", "address", "uint96", "bytes32", "address"],
            [to_hex(self.contract), zero, to_hex(self.token), self.deposit, salt, zero],
        )
        opened = chain.transact("caller", "caller: open the MPP channel (reserve.open)", RESERVE, open_data, function="open")
        log = next(
            (entry for entry in opened.logs
             if str(entry["address"]).lower() == to_hex(RESERVE) and entry["topics"][0] == to_hex(OPENED_TOPIC)),
            None,
        )  # fmt: skip
        if log is None:
            raise RunError("the channel open emitted no ChannelOpened event")
        words = from_hex(log["data"])
        self.descriptor = ChannelDescriptor(caller, self.contract, bytes(20), self.token, salt, bytes(20), words[128:160])
        if self.reader.channel_id(self.descriptor) != from_hex(log["topics"][1], 32):
            raise RunError("the channel id in the event is not the one the reserve computes for the descriptor")
        self.channel_id = log["topics"][1]
        # The credit must stay put until the last job of this run can no longer be settled.
        needed = chain.now() + self.args.run_seconds + self.args.reveal_window + self.trusted_window + SETTLE_GRACE + 300
        # A lock left by an earlier run is kept: `lock` can only extend one, and one that already reaches
        # far enough needs nothing.
        self.locked_until = self.reader.locked_until(self.token, caller)
        self.lock_found = self.locked_until if self.locked_until > chain.now() else 0
        if self.locked_until < needed:
            data = selector("lock(address,uint256)") + encode(["address", "uint256"], [to_hex(self.token), needed])
            chain.transact("caller", "caller: lock its credit", self.contract, data, function="lock")
            self.locked_until = needed
        elif self.lock_found:
            self.say(f"  caller: credit already locked until unix time {self.locked_until} by an earlier run; lock kept")
        self.send_voucher(self.first_voucher, "relayer: pull the first voucher")

    def sign_voucher(self, cumulative: int) -> bytes:
        digest = self.reader.voucher_digest(self.reader.channel_id(self.descriptor), cumulative)
        return self.signers["caller"].sign_digest(digest)

    def send_voucher(self, cumulative: int, label: str) -> None:
        relayer = self.relayer
        assert relayer is not None
        accepted = relayer.accept_voucher(self.descriptor, cumulative, self.sign_voucher(cumulative))
        batch = next(b for b in relayer.db.batches(unsent_only=True) if b["id"] == accepted["batch"])
        record = self.chain.transact("owner", label, self.contract, from_hex(batch["transaction"]["data"]), function="pull")
        relayer.confirm(batch["id"], self.hash_of(record), lambda auth: None, pulled=self.did_pull)

    @staticmethod
    def did_pull(_tx_hash: str, _voucher: Any) -> bool:
        """The relayer asks whether a voucher was redeemed before it records the batch as sent. Here the
        `pull` was executed just before, by `Chain.transact`, which raises unless it succeeded."""
        return True

    def hash_of(self, record: TxRecord) -> str:
        """The transaction hash, or for a simulated transaction a stand-in that is no hash of anything
        on-chain (the relayer's records need one to mark a batch as handled)."""
        if record.tx_hash is not None:
            return record.tx_hash
        self.simulated_batches += 1
        return to_hex(keccak256(f"simulated, never sent: {self.simulated_batches}".encode()))

    def settle_due(self, limit: int) -> int:
        """Has the relayer build its next batch, submits it, reads the events back, confirms the jobs."""
        from eth_abi.abi import decode, encode

        relayer = self.relayer
        assert relayer is not None
        riding = None
        if self.first_voucher < self.credit_needed:  # the rest of the credit rides in the first batch
            accepted = relayer.accept_voucher(self.descriptor, self.credit_needed, self.sign_voucher(self.credit_needed))
            riding, self.first_voucher = accepted["batch"], self.credit_needed
        flushed = relayer.flush(limit)
        for posted in flushed.get("posted", []):
            if posted.get("transaction"):
                function = str(posted.get("function", "postTrustedAnswer"))
                self.post_evidence("owner", f"relayer: {function} (answer window about to end)", self.contract,
                                   from_hex(posted["transaction"]["data"]), function, posted["batch"])  # fmt: skip
        transaction = flushed.get("transaction")
        if not transaction:
            if riding is not None:  # no job was due: redeem the voucher on its own
                batch = next(b for b in relayer.db.batches(unsent_only=True) if b["id"] == riding)
                record = self.chain.transact("owner", "relayer: pull the second voucher", self.contract,
                                             from_hex(batch["transaction"]["data"]), function="pull")  # fmt: skip
                relayer.confirm(riding, self.hash_of(record), lambda auth: None, pulled=self.did_pull)
            if flushed.get("error"):
                raise RunError(f"the relayer could not build a batch: {flushed['error']}")
            return 0
        data = from_hex(transaction["data"])
        types = [f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"]
        pulls, jobs, strict = decode(types, data[4:])
        if data[:4] != PULL_AND_SETTLE:
            raise RunError("the relayer built a batch with an unexpected function")
        function = "pullAndSettleBatch"
        if not pulls:  # no voucher in it: the plain entry point is enough, and cheaper
            data, function = SETTLE_BATCH + encode(types[1:], [jobs, strict]), "settleBatch"
        label = f"relayer: {function} ({len(pulls)} voucher, {len(jobs)} jobs)" if pulls else f"relayer: {function} ({len(jobs)} jobs)"
        record = self.chain.transact("owner", label, self.contract, data, jobs=len(jobs), function=function)
        found = {}
        for log in self.chain.settled_logs(record, self.contract):
            event = decode_job_settled(log)
            found[event.job_key] = event
        self.events.update(found)
        tx_hash = self.hash_of(record)
        confirmed = relayer.confirm(flushed["batch"], tx_hash, lambda auth: found.get(auth.job_key()))
        if riding is not None:
            relayer.db.set_batch_hash(riding, tx_hash)
        if confirmed["not_found"] or confirmed["confirmed"] != len(jobs):
            raise RunError(
                f"{label}: {confirmed['confirmed']} of {len(jobs)} jobs emitted the JobSettled event that was expected; "
                "stopping before anything is withdrawn"
            )
        return len(jobs)

    def post_evidence(self, role: str, label: str, to: bytes, data: bytes, function: str, batch: int | None = None) -> None:
        relayer = self.relayer
        assert relayer is not None
        entry: dict[str, Any] = {"step": label, "function": function}
        try:
            record = self.chain.transact(role, label, to, data, function=function, keep=False)
            entry |= {"ok": True, "gas_used": record.gas_used, "tx_hash": record.tx_hash}
            if batch is not None:
                relayer.db.set_batch_hash(batch, self.hash_of(record))
                job_key = next(b for b in relayer.db.batches() if b["id"] == batch)["transaction"].get("job_key")
                if job_key:
                    relayer.db.mark_posted(job_key)  # executed just above: on record
        except TxFailed as error:
            entry |= {"ok": False, "error": str(error)}
        self.evidence_posts.append(entry)

    def quiet_provider_log(self) -> None:
        """The reference provider logs every alert at CRITICAL with its whole transaction, for an operator
        who must act on it. Here the alerts come back through `on_alert` and are acted on, so that log
        would only bury the report."""
        import logging

        logger = logging.getLogger("vw_client.provider")
        logger.addHandler(logging.NullHandler())
        logger.propagate = False

    def watchers(self) -> None:
        """The providers' watcher duty: a provider that revealed or answered and sees no settlement
        shortly before the deadline puts its evidence on record. Here the operator holds the providers'
        keys, so the transaction a provider asks for is submitted like any other step."""
        for node in self.nodes.values():
            node.watch()
        while self.alerts:
            role, alert = self.alerts.pop(0)
            self.say(f"  watcher: {role} asks for {alert.function}, {alert.deadline - alert.raised_at} s before its deadline")
            self.alerts_raised.append(
                {"provider": role, "function": alert.function, "job_key": to_hex(alert.job_key),
                 "seconds_before_deadline": alert.deadline - alert.raised_at}
            )  # fmt: skip
            self.post_evidence(role, f"{role}: {alert.function} (watcher duty)", alert.to, alert.data, alert.function)

    def run_tasks(self) -> None:
        relayer = self.relayer
        assert relayer is not None
        pending, oldest = 0, 0
        # A provider that revealed asks for postReveal halfway between its reveal and the reveal deadline
        # (or five minutes before the deadline, if that is later). A batch is therefore submitted when it
        # is full or when its oldest job has waited a quarter of the reveal window, whichever comes first,
        # so that in a normal run every job is settled before any watcher has to act.
        patience = max(1, self.args.reveal_window // 4)
        for index, task in enumerate(self.workload.tasks):
            if pending == 0:
                oldest = self.chain.now()
            try:
                result = relayer.answer_custodial(
                    self.signers["caller"], task.prompt, task.task_class, self.budget, key_id=None, origin="operator"
                )
                self.results.append((task, result))
                pending += 1
            except ApiError as error:
                self.failed_requests.append(f"task {index + 1}: {error.code}: {error.message}")
            self.watchers()
            last = index + 1 == len(self.workload.tasks)
            if pending and (pending >= self.args.batch_size or last or self.chain.now() - oldest >= patience):
                settled = self.settle_due(2 * self.args.batch_size + 2)
                self.say(f"  {index + 1}/{len(self.workload.tasks)} tasks run, batch of {settled} jobs submitted")
                pending = 0
        # Jobs that can only be submitted later (a reveal is missing, so the reveal deadline must pass).
        while True:
            waiting = relayer.db.waiting()
            now = self.chain.now()
            soon = [w for w in waiting if w[1] - now <= self.args.max_wait]
            if not soon:
                break
            due = min(w[1] for w in soon)
            if due > now:
                self.say(f"  {len(soon)} job(s) wait for their reveal deadline: {due - now} s")
                while self.chain.now() < due:
                    self.chain.sleep(min(5.0, max(1.0, due - self.chain.now())))
                    self.watchers()
            if self.settle_due(200) == 0 and all(w[1] <= self.chain.now() for w in soon):
                break  # they were due and the contract did not take them: the report shows them as rejected
        self.left_queued = relayer.db.waiting()
        for node in self.nodes.values():
            node.refresh()

    def wind_down(self, before: Mapping[str, Mapping[str, int]]) -> dict[str, int]:
        """Providers withdraw what they earned in this run; the caller closes the channel.

        A provider whose credit was zero before the run leaves one unit behind: a credit slot that goes
        back to zero is a new slot again at its next payment, which on Tempo costs about 250,000 gas.
        The caller's own leftover credit is not withdrawn here: it is locked (by this run, or by an
        earlier one whose lock is still running) and `withdraw` fails until the lock ends."""
        from eth_abi.abi import encode

        withdrawn = {}
        for role in PROVIDER_ROLES:
            earned = self.credit(self.address[role]) - before[role]["credit"]
            if earned > 0 and before[role]["credit"] == 0:
                earned -= 1
            withdrawn[role] = max(earned, 0)
            if earned > 0:
                data = selector("withdraw(address,uint256,address)") + encode(
                    ["address", "uint256", "address"], [to_hex(self.token), earned, to_hex(self.address[role])]
                )
                self.chain.transact(role, f"{role}: withdraw {units(earned)}", self.contract, data, function="withdraw")
        left = self.credit(self.address["caller"])
        self.caller_withdrawal = {
            "status": "deferred", "credit_left": left, "locked_until": self.locked_until,
            "lock_from_an_earlier_run": bool(self.lock_found and self.lock_found == self.locked_until),
        }  # fmt: skip
        self.say(
            f"  caller: final withdrawal of {units(left)} deferred, its credit is locked until unix time {self.locked_until}"
        )
        d = self.descriptor
        descriptor = (to_hex(d.payer), to_hex(d.payee), to_hex(d.operator), to_hex(d.token), d.salt,
                      to_hex(d.authorized_signer), d.expiring_nonce_hash)  # fmt: skip
        close = selector(f"closeChannel({DESCRIPTOR_ABI_TYPE},uint96,uint96,bytes)") + encode(
            [DESCRIPTOR_ABI_TYPE, "uint96", "uint96", "bytes"], [descriptor, self.credit_needed, self.credit_needed, b""]
        )
        self.chain.transact("caller", "caller: closeChannel (the reserve refunds the rest of the deposit)", self.contract,
                            close, function="closeChannel")  # fmt: skip
        return withdrawn

    def fees_paid(self) -> dict[str, int]:
        """Gas fees each sender paid in the payment token, read from the Transfer logs to the fee manager."""
        paid: dict[str, int] = {}
        token, manager = to_hex(self.token), to_hex(FEE_MANAGER)
        for record in self.chain.transactions:
            for log in record.logs:
                topics = log["topics"]
                if str(log["address"]).lower() != token or topics[0] != to_hex(TRANSFER_TOPIC) or len(topics) != 3:
                    continue
                if "0x" + topics[2][-40:] == manager and "0x" + topics[1][-40:] == record.sender.lower():
                    paid[record.sender.lower()] = paid.get(record.sender.lower(), 0) + int(log["data"], 16)
        return paid

    def reconcile(self, before: Mapping[str, Mapping[str, int]], after: Mapping[str, Mapping[str, int]], withdrawn: Mapping[str, int]) -> dict[str, Any]:
        """Every balance against what the JobSettled events say it must be. Exact, or the run failed."""
        events = list(self.events.values())
        charged, fee = sum(e.charged for e in events), sum(e.fee for e in events)
        paid = dict.fromkeys(PROVIDER_ROLES, 0)
        by_address = {self.address[role]: role for role in PROVIDER_ROLES}
        for event in events:
            for provider, amount in (
                (event.provider_a, event.paid_a), (event.provider_b, event.paid_b), (event.mid_provider, event.paid_mid),
                (event.trusted_provider, event.paid_trusted),
            ):  # fmt: skip
                if amount:
                    paid[by_address[provider]] += amount
        fees = self.fees_paid()
        pulled, refund = self.credit_needed, self.deposit - self.credit_needed
        expected: dict[str, dict[str, int]] = {name: {"token": 0, "credit": 0} for name in before}
        for role in PROVIDER_ROLES:
            expected[role] = {"token": withdrawn[role], "credit": paid[role] - withdrawn[role]}
        expected["caller"] = {"token": refund - self.deposit, "credit": pulled - charged}
        expected["contract"] = {"token": pulled - sum(withdrawn.values()), "credit": 0}
        treasury = next(name for name, address in self.parties.items() if address == self.treasury)
        expected[treasury]["credit"] += fee
        rows, exact = [], charged == sum(paid.values()) + fee
        for name, address in self.parties.items():
            gas_fee = fees.get(to_hex(address), 0)
            want_token = expected[name]["token"] - gas_fee
            got_token = after[name]["token"] - before[name]["token"]
            got_credit = after[name]["credit"] - before[name]["credit"]
            ok = got_token == want_token and got_credit == expected[name]["credit"]
            exact &= ok
            rows.append({
                "party": name, "address": to_hex(address), "token_change": got_token, "token_expected": want_token,
                "gas_fees_in_payment_token": gas_fee, "credit_change": got_credit, "credit_expected": expected[name]["credit"],
                "exact": ok,
            })  # fmt: skip
        return {
            "exact": exact, "charged_to_caller": charged, "paid_to_providers": sum(paid.values()), "fee_to_treasury": fee,
            "conservation": charged == sum(paid.values()) + fee, "pulled_into_credit": pulled, "refunded_at_close": refund,
            "caller_credit_left_in_contract": after["caller"]["credit"], "caller_credit_locked_until": self.locked_until,
            "rows": rows,
        }  # fmt: skip

    # -- the whole run --

    def execute(self) -> dict[str, Any]:
        mode = "SENDING REAL TRANSACTIONS on Tempo testnet" if self.args.send else "simulation only: nothing is sent"
        started = time.monotonic()
        self.say(f"chain {CHAIN_ID}, contract {to_hex(self.contract)}, token {to_hex(self.token)}: {mode}")
        self.preflight()
        self.quiet_provider_log()
        self.parties = {role: self.address[role] for role in ROLES} | {"contract": self.contract}
        if self.treasury not in self.parties.values():
            self.parties["treasury"] = self.treasury
        before = self.snapshot(self.parties)
        try:
            self.allowlist()  # first: the relayer only uses mid and trusted providers the contract allows
            self.start_market()
            self.say(
                f"{len(self.workload.tasks)} tasks, budget {units(self.budget)} per job, channel deposit {units(self.deposit)}, "
                f"credit pulled {units(self.credit_needed)}, fee {self.fee_bps} bps, flat fee {units(self.flat_fee)} per job, "
                f"trusted window {self.trusted_window} s"
            )
            before["caller"]["token"] += self.fund_caller()
            self.prepare()
            self.run_tasks()
            withdrawn = self.wind_down(before)
            after = self.snapshot(self.parties)
            report = self.report(before, after, withdrawn)
            report["seconds"] = round(time.monotonic() - started)
            return report
        finally:
            if self.relayer is not None:
                self.relayer.close()
            for server, _ in self.servers:
                server.should_exit = True
            for _, thread in self.servers:
                thread.join(5)

    def report(self, before: Mapping[str, Mapping[str, int]], after: Mapping[str, Mapping[str, int]], withdrawn: Mapping[str, int]) -> dict[str, Any]:
        events = list(self.events.values())
        outcomes = {
            "agreed": sum(e.outcome is Outcome.AGREED for e in events),
            "decided_by_middle": sum(e.outcome is Outcome.MID_DECIDED for e in events),
            "decided_by_trusted": sum(e.outcome is Outcome.ESCALATED for e in events),
            "unresolved": sum(e.outcome is Outcome.UNRESOLVED for e in events),
        }
        attempts = [result.attempt for _, result in self.results]
        settlements = [t for t in self.chain.transactions if t.jobs]
        jobs = sum(t.jobs for t in settlements)
        gas = sum(t.gas_used for t in settlements)
        correct = sum(result.answer_hash == to_hex(answer_hash(task.truth)) for task, result in self.results)
        if not self.args.send:
            self.notes += [
                (
                    "signing and sending: no transaction was signed, no nonce or fee field was built, nothing reached the "
                    "mempool; inclusion, receipts and reading events back with eth_getLogs were not exercised"
                ),
                (
                    "gas fees: eth_simulateV1 runs with validation off and charges none, so whether each account can pay "
                    "its fees, in which fee token, and the fee part of the reconciliation were not exercised"
                ),
                (
                    "gas figures are the simulation's gasUsed and include what Tempo charges for every account and "
                    "storage slot that is new in this run (about 250,000 gas each: credit slots of accounts never "
                    "paid before, token balances of accounts never funded, one nonce word per 256 jobs), so they are "
                    "above steady-state figures"
                ),
            ]
            if self.evidence_posts:
                self.notes.append(
                    "evidence posts (postReveal, postMidAnswer, postTrustedAnswer) were each simulated on their own and not carried into "
                    "the later simulated steps, because they stop being valid when their deadline passes"
                )
        if self.left_queued:
            self.notes.append(
                f"{len(self.left_queued)} job(s) were left queued: they can only be submitted after "
                f"{max(w[1] for w in self.left_queued)} (unix time), later than this run waits (--max-wait)"
            )
        return {
            "mode": "sent" if self.args.send else "simulated",
            "chain_id": CHAIN_ID, "contract": to_hex(self.contract), "token": to_hex(self.token),
            "channel_id": self.channel_id, "database": self.db_path,
            "tasks": len(self.workload.tasks), "requests_answered": len(self.results), "requests_failed": self.failed_requests,
            "correct_answers": correct,
            "request_status": {s: sum(r.status == s for _, r in self.results) for s in ("agreed", "resolved", "no_answer")},
            "jobs": {
                "run": len(attempts), "settled": len(events),
                "abandoned": sum(a.status == "abandoned" for a in attempts), "left_queued": len(self.left_queued),
            },
            "nonces": sorted(a.auth.nonce for a in attempts),
            "watcher_alerts": self.alerts_raised,
            "caller_withdrawal": self.caller_withdrawal,
            "outcomes": outcomes,
            "transactions": [t.to_json() for t in self.chain.transactions],
            "transactions_sent": self.chain.raw_sent,
            "settlement_gas": {"transactions": len(settlements), "jobs": jobs, "gas": gas, "gas_per_job": gas // jobs if jobs else None},
            "evidence_posts": self.evidence_posts,
            "reconciliation": self.reconcile(before, after, withdrawn),
            "not_simulated": self.notes,
        }  # fmt: skip


def print_report(report: Mapping[str, Any], say: Callable[[str], None]) -> None:
    say("")
    say(f"{'gas':>10}  {'per job':>8}  {'status':<9}  step")
    for t in report["transactions"]:
        per_job = "" if t["gas_per_job"] is None else str(t["gas_per_job"])
        say(f"{t['gas_used']:>10}  {per_job:>8}  {t['status']:<9}  {t['step']}" + (f"  {t['tx_hash']}" if t["tx_hash"] else ""))
    g = report["settlement_gas"]
    say(f"settlement: {g['jobs']} jobs in {g['transactions']} transactions, {g['gas']} gas, {g['gas_per_job']} gas per job")
    say(f"requests: {report['request_status']}, {report['correct_answers']} of {report['requests_answered']} answers correct")
    say(f"jobs: {report['jobs']}")
    say(f"outcomes on-chain: {report['outcomes']}")
    nonces = report["nonces"]
    if nonces:
        words = len({n >> 8 for n in nonces})
        say(f"job nonces: {nonces[0]} to {nonces[-1]}, in {words} word(s) of the contract's nonce bitmap")
    alerts = report["watcher_alerts"]
    say(f"watcher alerts: {len(alerts)}" + ("" if not alerts else " (" + ", ".join(f"{a['provider']} {a['function']}" for a in alerts) + ")"))
    r = report["reconciliation"]
    say("")
    say(f"{'party':<10} {'token change':>14} {'expected':>14} {'credit change':>14} {'expected':>14}  exact")
    for row in r["rows"]:
        say(
            f"{row['party']:<10} {row['token_change']:>14} {row['token_expected']:>14} {row['credit_change']:>14} "
            f"{row['credit_expected']:>14}  {'yes' if row['exact'] else 'NO'}"
        )
    say(
        f"charged to the caller {r['charged_to_caller']} = paid to providers {r['paid_to_providers']} + fee {r['fee_to_treasury']}: "
        f"{'yes' if r['conservation'] else 'NO'}"
    )
    w = report["caller_withdrawal"]
    say(
        f"caller credit left in the contract: {r['caller_credit_left_in_contract']} units, locked until unix time "
        f"{r['caller_credit_locked_until']}" + (" (a lock from an earlier run)" if w["lock_from_an_earlier_run"] else "")
        + "; the caller's final withdrawal is deferred until then"
    )
    say(f"RECONCILIATION {'EXACT' if r['exact'] else 'FAILED'}")
    if report["requests_failed"]:
        say("requests that failed: " + "; ".join(report["requests_failed"]))
    if report["not_simulated"]:
        say("")
        say("not simulated, or not exercised, in this run:")
        for note in report["not_simulated"]:
            say(f"  - {note}")
    say("")
    say(
        f"{report['transactions_sent']} transactions were sent."
        if report["mode"] == "sent"
        else "NOTHING WAS SENT: every step above was executed by the node in eth_simulateV1 only."
    )


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vw_service.testnet_run", description=(__doc__ or "").splitlines()[0])
    p.add_argument("--send", action="store_true", help="sign and send real transactions on Tempo testnet")
    p.add_argument("--password-file", type=Path, help="file holding the password of all the keystores")
    p.add_argument("--keystore-dir", type=Path, default=Path.home() / ".foundry" / "keystores")
    p.add_argument("--owner", help="keystore account: the contract owner, also the relayer that submits batches")
    p.add_argument("--caller", help="keystore account: the caller that pays")
    p.add_argument("--low-cost", nargs=3, metavar="NAME", help="keystore accounts: the three low-cost providers")
    p.add_argument("--middle", help="keystore account: the middle rung")
    p.add_argument("--trusted", help="keystore account: the trusted provider")
    p.add_argument("--ephemeral-keys", action="store_true", help="simulation only: keys made up for this process")
    p.add_argument("--tasks", type=int, default=20)
    p.add_argument("--batch-size", type=int, default=5, help="tasks per settlement batch")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--budget", type=int, default=0, help="token units a job may cost at most (default: 1.5 x the worst case)")
    p.add_argument("--deposit", type=int, default=0, help="token units put into the channel (default: what the run needs)")
    p.add_argument("--refund-margin", type=int, default=50_000, help="deposit above the credit needed; refunded at close")
    p.add_argument("--reveal-window", type=int, default=60, help="seconds from a job's proposal to its reveal deadline")
    p.add_argument("--run-seconds", type=int, default=1800, help="how long the run may take; the caller's lock covers it")
    p.add_argument("--max-wait", type=int, default=900, help="longest wait for a reveal deadline before leaving a job queued")
    p.add_argument("--rpc", default=DEFAULT_RPC)
    p.add_argument("--deployment", type=Path, default=DEFAULT_DEPLOYMENT)
    p.add_argument("--token", default=OUSD)
    p.add_argument("--fee-token", default=None, help="pay gas fees in this token (sends Tempo transactions instead of EIP-1559)")
    p.add_argument("--db", default=None, help="SQLite file for the relayer's records (default: a temp directory)")
    p.add_argument("--out", type=Path, default=None, help="write the full report as JSON")
    return p


def main(argv: list[str], rpc: Rpc | None = None, workload: Workload | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    args = parser().parse_args(argv)
    args.sleep = sleep

    def say(text: str) -> None:
        print(text, flush=True)

    if not args.ephemeral_keys:
        missing = [n for n in ("password_file", "owner", "caller", "low_cost", "middle", "trusted") if getattr(args, n) is None]
        if missing:
            print(
                "error: give --password-file and an account name for --owner, --caller, --low-cost (three), --middle and "
                "--trusted, or --ephemeral-keys for a simulation without keystores",
                file=sys.stderr,
            )  # fmt: skip
            return 2
    try:
        report = Run(args, rpc, workload, say).execute()
    except (RunError, ConfigError, SettlementError, ApiError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print_report(report, say)
    return 0 if report["reconciliation"]["exact"] and not report["requests_failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
