"""ChainBackend: the Backend protocol on the Solidity contracts in ../contracts, for a local Anvil node.

Prototype guard: every transaction and every time-travel call is refused unless the node reports
chain id 31337. Accounts are the node's own unlocked dev accounts (`eth_sendTransaction`); this
module handles no private keys and reads no environment or files other than the forge artifacts.
Needs the optional `chain` dependencies (web3) and `forge build` run in ../contracts.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from web3 import Web3
from web3.contract import Contract
from web3.exceptions import ContractLogicError
from web3.logs import DISCARD

from . import model as m
from .anvil import LOCAL_CHAIN_ID
from .canonical import keccak256
from .model import Address, Job, JobState, Outcome, ProviderRecord, half_fee

DEFAULT_ARTIFACTS = Path(__file__).resolve().parents[3] / "contracts" / "out"
DEFAULT_DEPLOYMENTS = Path(__file__).resolve().parents[3] / "contracts" / "deployments"
ZERO_ADDRESS = "0x" + "00" * 20
POLL = 0.002  # seconds between receipt polls; Anvil mines at once
# AgreementEvaluator.State -> SPEC state. None (0) and Registered (1) have no SPEC equivalent.
STATES = {
    2: JobState.OPEN, 3: JobState.COMMITTED, 4: JobState.REVEALED, 5: JobState.PASSED,
    6: JobState.ESCALATED, 7: JobState.RESOLVED, 8: JobState.REFUNDED,
}  # fmt: skip
# Solidity custom error -> reference exception, where there is a clear correspondence.
ERRORS: dict[str, type[m.BackendError]] = {
    "WrongState": m.InvalidState,
    "NotCommitted": m.InvalidState,
    "Unauthorized": m.NotParticipant,
    "DuplicateParty": m.InvalidParams,
    "BadDeadlines": m.InvalidParams,
    "ZeroAddress": m.InvalidParams,
    "EmptyCommitment": m.InvalidParams,
    "EmptyAnswerHash": m.InvalidParams,
    "OwnableInvalidOwner": m.InvalidParams,
    "OwnableUnauthorizedAccount": m.NotParticipant,
    "ExpiryTooEarly": m.InvalidParams,
    "ExpiryTooShort": m.InvalidParams,
    "FeeTooHigh": m.InvalidParams,
    "NoPrice": m.PriceNotSet,
    "PriceAboveMax": m.PriceTooHigh,
    "BudgetTooSmall": m.BudgetTooSmall,
    "DeadlinePassed": m.DeadlinePassed,
    "CommitmentMismatch": m.BadReveal,
    "RevealNotOpen": m.TooEarly,
    "TrustedWindowOpen": m.TooEarly,
    "UnknownJob": m.UnknownJob,
    "InvalidJob": m.UnknownJob,
    "ERC20InsufficientBalance": m.InsufficientBalance,
}


class ChainError(m.BackendError):
    """A revert with no counterpart in the reference backend, or a failed transaction."""


class NotLocalChain(m.BackendError):
    """The node is not chain id 31337; this prototype never transacts anywhere else."""


@dataclass(frozen=True)
class GasEntry:
    job_id: int | None
    step: str
    gas: int


@dataclass(frozen=True)
class Deployment:
    """Addresses and settings of one deployment, as written by the deploy script to deployments/<chainId>.json.

    `evaluator` and `escrow` are the proxy addresses. `broadcast` is False for a file produced by a
    simulated run: such addresses hold no code until someone really deploys.
    """

    chain_id: int
    broadcast: bool
    evaluator: Address
    evaluator_implementation: Address
    escrow: Address
    escrow_implementation: Address
    token: Address
    seat: Address
    owner: Address
    treasury: Address
    fee_bps: int
    trusted_window: int
    settle_window: int


def load_deployment(chain_id: int, deployments: Path = DEFAULT_DEPLOYMENTS) -> Deployment:
    """Read deployments/<chain_id>.json. A pure file read: no node is contacted and nothing is sent."""
    path = deployments / f"{chain_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"no deployment file for chain {chain_id}: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if int(data["chainId"]) != chain_id:
        raise ValueError(f"{path} is for chain {data['chainId']}, not {chain_id}")
    return Deployment(
        chain_id=chain_id,
        broadcast=bool(data["broadcast"]),
        evaluator=_raw(data["evaluator"]),
        evaluator_implementation=_raw(data["evaluatorImplementation"]),
        escrow=_raw(data["escrow"]),
        escrow_implementation=_raw(data["escrowImplementation"]),
        token=_raw(data["token"]),
        seat=_raw(data["seat"]),
        owner=_raw(data["owner"]),
        treasury=_raw(data["treasury"]),
        fee_bps=int(data["feeBps"]),
        trusted_window=int(data["trustedWindow"]),
        settle_window=int(data["settleWindow"]),
    )


def load_artifact(name: str, artifacts: Path = DEFAULT_ARTIFACTS) -> tuple[list[dict[str, Any]], str]:
    """(abi, creation bytecode) of a forge artifact, for example out/ERC8183.sol/ERC8183.json."""
    path = artifacts / f"{name}.sol" / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing: run `forge build` in the contracts directory")
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["abi"], data["bytecode"]["object"]


def _checksum(address: Address) -> Any:
    if len(address) != 20:
        raise m.InvalidParams("addresses must be 20 bytes")
    return Web3.to_checksum_address(address)


def _raw(address: str) -> Address:
    return bytes.fromhex(address[2:])


def require_local(w3: Web3) -> None:
    if w3.eth.chain_id != LOCAL_CHAIN_ID:
        raise NotLocalChain(f"chain id is {w3.eth.chain_id}, expected {LOCAL_CHAIN_ID} (local Anvil only)")


class ChainBackend:
    """`provider`, `caller` and `trusted` arguments are the transaction senders (unlocked node accounts)."""

    def __init__(
        self, w3: Web3, evaluator_address: Address, *, keeper: Address, artifacts: Path = DEFAULT_ARTIFACTS
    ) -> None:
        require_local(w3)
        self.w3 = w3
        self.keeper = keeper  # sends the permissionless calls (finalize) and mock-token mints
        self.gas_log: list[GasEntry] = []
        evaluator_abi, _ = load_artifact("AgreementEvaluator", artifacts)
        escrow_abi, _ = load_artifact("ERC8183", artifacts)
        token_abi, _ = load_artifact("MockUSDC", artifacts)
        self.evaluator: Contract = w3.eth.contract(address=_checksum(evaluator_address), abi=evaluator_abi)
        call = self.evaluator.functions
        self.escrow: Contract = w3.eth.contract(address=call.escrow().call(), abi=escrow_abi)
        self.token: Contract = w3.eth.contract(address=call.token().call(), abi=token_abi)
        self._seat: str = call.seat().call()
        self._owner: Address = _raw(call.owner().call())
        self.trusted_window = int(call.trustedWindow().call())
        self.settle_window = int(call.settleWindow().call())
        self._chain_id = int(w3.eth.chain_id)
        self._address = evaluator_address
        self._errors: dict[str, str] = {}
        for entry in (*evaluator_abi, *escrow_abi, *token_abi):
            if entry.get("type") == "error":
                signature = f"{entry['name']}({','.join(i['type'] for i in entry['inputs'])})"
                self._errors[keccak256(signature.encode())[:4].hex()] = entry["name"]

    @classmethod
    def attach(
        cls,
        w3: Web3,
        *,
        keeper: Address,
        deployments: Path = DEFAULT_DEPLOYMENTS,
        artifacts: Path = DEFAULT_ARTIFACTS,
    ) -> ChainBackend:
        """Bind to an existing deployment listed in deployments/<chain id of the node>.json.

        Sends nothing. Checks that the evaluator address holds code and that the escrow, token and seat
        the contract reports are the ones in the file. Like the constructor, local chain 31337 only.
        """
        require_local(w3)
        deployment = load_deployment(int(w3.eth.chain_id), deployments)
        if not w3.eth.get_code(_checksum(deployment.evaluator)):
            raise ChainError(f"no contract at the evaluator address in {deployments} (file broadcast flag: "
                             f"{deployment.broadcast})")  # fmt: skip
        backend = cls(w3, deployment.evaluator, keeper=keeper, artifacts=artifacts)
        found = (_raw(backend.escrow.address), _raw(backend.token.address), _raw(backend._seat))
        if found != (deployment.escrow, deployment.token, deployment.seat):
            raise ChainError("the deployment file does not match what the evaluator reports on chain")
        return backend

    # ---- Backend attributes ----------------------------------------------------------

    @property
    def fee_bps(self) -> int:
        return int(self.evaluator.functions.feeBps().call())

    @property
    def treasury(self) -> Address:
        return _raw(self.evaluator.functions.treasury().call())

    @property
    def chain_id(self) -> int:
        return self._chain_id

    @property
    def evaluator_address(self) -> Address:
        return self._address

    # ---- time ------------------------------------------------------------------------

    def now(self) -> int:
        """Timestamp of the latest block. A transaction sent now is mined in a later block."""
        return int(self.w3.eth.get_block("latest")["timestamp"])

    def wait_until(self, timestamp: int) -> None:
        """Anvil time travel: mine one block stamped `timestamp`, so later transactions see now >= timestamp."""
        require_local(self.w3)
        if timestamp > self.now():
            self._rpc("evm_setNextBlockTimestamp", [timestamp])
            self._rpc("evm_mine", [])

    # ---- lifecycle -------------------------------------------------------------------

    def open_job(
        self,
        caller: Address,
        provider_a: Address,
        provider_b: Address,
        trusted: Address,
        task_class: bytes,
        spec_hash: bytes,
        budget: int,
        commit_deadline: int,
        reveal_deadline: int,
        max_price_a: int,
        max_price_b: int,
        max_price_trusted: int,
    ) -> int:
        """Three caller transactions plus the ERC-20 approval. Not atomic: see README."""
        if len(task_class) != 32 or len(spec_hash) != 32:
            raise m.InvalidParams("task_class and spec_hash must be 32 bytes")
        if not 0 <= commit_deadline < 2**48 or not 0 <= reveal_deadline < 2**48 - 2**40:
            raise m.InvalidParams("deadlines must fit uint48")
        if self.balance_of(caller) < budget:  # the contracts only notice at fund, three transactions in
            raise m.InsufficientBalance(f"caller holds {self.balance_of(caller)}, needs {budget}")
        evaluator, escrow = self.evaluator.address, self.escrow.address
        expired_at = reveal_deadline + self.trusted_window + self.settle_window
        create = self.escrow.functions.createJob(self._seat, evaluator, expired_at, "", evaluator, 0)
        receipt = self._send(create, caller, "createJob", None)
        job_id = int(self.escrow.events.JobCreated().process_receipt(receipt, errors=DISCARD)[0]["args"]["jobId"])
        self.gas_log[-1] = GasEntry(job_id, "createJob", self.gas_log[-1].gas)
        params = (
            _checksum(provider_a), _checksum(provider_b), _checksum(trusted), task_class, spec_hash, budget,
            max_price_a, max_price_b, max_price_trusted, commit_deadline, reveal_deadline,
        )  # fmt: skip
        self._send(self.evaluator.functions.openJob(job_id, params), caller, "openJob", job_id)
        self._send(self.token.functions.approve(escrow, budget), caller, "approve", job_id)
        self._send(self.escrow.functions.fund(job_id, self.token.address, budget, b""), caller, "fund", job_id)
        return job_id

    def commit(self, job_id: int, provider: Address, commitment: bytes) -> None:
        if len(commitment) != 32:
            raise m.InvalidParams("commitment must be a bytes32")
        self._send(self.evaluator.functions.commit(job_id, commitment), provider, "commit", job_id)

    def reveal(self, job_id: int, provider: Address, answer_hash: bytes, salt: bytes) -> None:
        if len(answer_hash) != 32 or len(salt) != 32:
            raise m.InvalidParams("answer_hash and salt must be bytes32")
        self._send(self.evaluator.functions.reveal(job_id, answer_hash, salt), provider, "reveal", job_id)

    def escalate(self, job_id: int) -> None:
        """No transaction: the contract escalates by itself (on a mismatching reveal, or by time).

        This only checks that the job is escalated, with the reference backend's exceptions.
        """
        state = self.get_job(job_id).state
        if state is JobState.ESCALATED:
            return
        if state in (JobState.OPEN, JobState.COMMITTED):
            raise m.TooEarly("a missing reveal escalates only at the reveal deadline")
        if state is JobState.REVEALED:
            raise m.InvalidState("hashes are equal: settle instead")
        raise m.InvalidState(f"cannot escalate a job that is {state.name}")

    def submit_trusted(self, job_id: int, trusted: Address, answer_hash: bytes) -> None:
        if len(answer_hash) != 32:
            raise m.InvalidParams("answer_hash must be a bytes32")
        self._send(self.evaluator.functions.submitTrusted(job_id, answer_hash), trusted, "submitTrusted", job_id)

    def settle(self, job_id: int) -> Job:
        self._send(self.evaluator.functions.finalize(job_id), self.keeper, "finalize", job_id)
        return self.get_job(job_id)

    # ---- reads -----------------------------------------------------------------------

    def get_job(self, job_id: int) -> Job:
        data = self.evaluator.functions.getJob(job_id).call()
        (stored, commit_deadline, reveal_deadline, answered, fee_bps, client, trusted, task_class, spec_hash,
         budget, trusted_price, trusted_hash, cheap, price, commitment, answer, revealed) = data  # fmt: skip
        if stored == 0:
            raise m.UnknownJob(f"no job {job_id}")
        if stored == 1:
            raise m.InvalidState(f"job {job_id} is registered on the evaluator but not funded on the escrow")
        a, b = _raw(cheap[0]), _raw(cheap[1])
        job = Job(
            job_id=job_id, caller=_raw(client), provider_a=a, provider_b=b, trusted=_raw(trusted),
            task_class=bytes(task_class), spec_hash=bytes(spec_hash), budget=int(budget),
            commit_deadline=int(commit_deadline), reveal_deadline=int(reveal_deadline),
            trusted_deadline=int(reveal_deadline) + self.trusted_window,
            price_a=int(price[0]), price_b=int(price[1]), price_trusted=int(trusted_price), fee_bps=int(fee_bps),
            state=STATES[int(self.evaluator.functions.stateOf(job_id).call())],  # time-adjusted
        )  # fmt: skip
        for index, provider in enumerate((a, b)):
            if bytes(commitment[index]) != bytes(32):
                job.commitments[provider] = bytes(commitment[index])
            if revealed[index]:
                job.reveals[provider] = bytes(answer[index])
        job.trusted_hash = bytes(trusted_hash) if answered else None
        if job.state in m.TERMINAL:
            logs = self.evaluator.events.Finalized.get_logs(from_block=0, argument_filters={"jobId": job_id})
            final = bytes(logs[0]["args"]["finalHash"])
            job.final_hash = None if final == bytes(32) else final
            for outcome in self.outcomes(job_id):
                if outcome.paid:
                    half = half_fee(outcome.paid, job.fee_bps)
                    job.charges[outcome.provider] = outcome.paid + half
                    job.payouts[outcome.provider] = outcome.paid - half
                    job.fee += 2 * half
            job.refund = job.budget - sum(job.charges.values())
        return job

    def outcomes(self, job_id: int) -> list[Outcome]:
        """Outcome events of the job. The event's bool `paid` becomes the snapshotted price, or 0."""
        data = self.evaluator.functions.getJob(job_id).call()
        if data[0] == 0:
            raise m.UnknownJob(f"no job {job_id}")
        prices = {_raw(data[12][0]): int(data[13][0]), _raw(data[12][1]): int(data[13][1]), _raw(data[6]): int(data[10])}
        logs = self.evaluator.events.Outcome.get_logs(from_block=0, argument_filters={"jobId": job_id})
        result = []
        for log in logs:
            args = log["args"]
            provider = _raw(args["provider"])
            paid = prices[provider] if args["paid"] else 0
            result.append(Outcome(job_id, provider, bytes(args["taskClass"]), paid, bool(args["matchedFinal"])))
        return result

    def price_of(self, provider: Address, task_class: bytes) -> int:
        price = int(self.evaluator.functions.priceOf(_checksum(provider), task_class).call())
        if price == 0:
            raise m.PriceNotSet(f"0x{provider.hex()} has no price for this task class")
        return price

    def provider_records(self, task_class: bytes) -> list[ProviderRecord]:
        """Providers with a standing price for the class (PriceSet events); jobs and passes from Outcome events."""
        events = self.evaluator.events
        offers = events.PriceSet.get_logs(from_block=0, argument_filters={"taskClass": task_class})
        stats: dict[Address, list[int]] = {}
        for log in events.Outcome.get_logs(from_block=0, argument_filters={"taskClass": task_class}):
            entry = stats.setdefault(_raw(log["args"]["provider"]), [0, 0])
            entry[0] += 1
            entry[1] += int(log["args"]["matchedFinal"])
        records = []
        for provider in dict.fromkeys(_raw(log["args"]["provider"]) for log in offers):
            price = int(self.evaluator.functions.priceOf(_checksum(provider), task_class).call())
            if price:
                jobs, passes = stats.get(provider, [0, 0])
                records.append(ProviderRecord(provider, task_class, jobs, passes, price))
        return records

    def balance_of(self, account: Address) -> int:
        return int(self.token.functions.balanceOf(_checksum(account)).call())

    # ---- local test helpers (the reference backend has the same three) ----------------

    def mint(self, account: Address, amount: int) -> None:
        self._send(self.token.functions.mint(_checksum(account), amount), self.keeper, "mint", None)

    def set_price(self, provider: Address, task_class: bytes, price: int) -> None:
        self._send(self.evaluator.functions.setPrice(task_class, price), provider, "setPrice", None)

    def set_fee_bps(self, fee_bps: int) -> None:
        self._send(self.evaluator.functions.setFeeBps(fee_bps), self._owner, "setFeeBps", None)

    def gas_by_step(self, job_id: int) -> dict[str, int]:
        totals: dict[str, int] = {}
        for entry in self.gas_log:
            if entry.job_id == job_id:
                totals[entry.step] = totals.get(entry.step, 0) + entry.gas
        return totals

    # ---- transport -------------------------------------------------------------------

    def _rpc(self, method: str, params: list[Any]) -> Any:
        response = self.w3.provider.make_request(method, params)  # type: ignore[arg-type]
        if "error" in response:
            raise ChainError(f"{method} failed: {response['error']}")
        return response.get("result")

    def _send(self, function: Any, sender: Address, step: str, job_id: int | None) -> Any:
        require_local(self.w3)
        try:
            tx_hash = function.transact({"from": _checksum(sender)})
        except ContractLogicError as error:
            raise self._translate(error, step) from error
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, poll_latency=POLL)
        if receipt["status"] != 1:
            raise ChainError(f"{step} transaction failed")
        self.gas_log.append(GasEntry(job_id, step, int(receipt["gasUsed"])))
        return receipt

    def _translate(self, error: ContractLogicError, step: str) -> m.BackendError:
        data = error.data if isinstance(error.data, str) else ""
        name = self._errors.get(data[2:10], "")
        if name == "AlreadyDone":
            kind: type[m.BackendError] = m.AlreadyCommitted if step == "commit" else m.AlreadyRevealed
        else:
            kind = ERRORS.get(name, ChainError)
        return kind(f"{step} reverted with {name or error}")


def deploy_local(
    w3: Web3,
    *,
    admin: Address,
    treasury: Address,
    fee_bps: int,
    trusted_window: int = 3600,
    settle_window: int = 3600,
    prices: Mapping[tuple[Address, bytes], int] | None = None,
    balances: Mapping[Address, int] | None = None,
    artifacts: Path = DEFAULT_ARTIFACTS,
) -> ChainBackend:
    """Deploy MockUSDC and the two UUPS contracts, each behind its own ERC1967Proxy, on local Anvil.

    Mirrors the forge test setUp: the ERC-8183 escrow implementation with initialize(treasury, admin)
    through its proxy constructor; the AgreementEvaluator implementation (no constructor arguments)
    with initialize(escrow, token, reputationSink, owner, treasury, feeBps, trustedWindow,
    settleWindow) through its proxy constructor. The evaluator is the proxy address with the
    implementation ABI everywhere: hook whitelist, commitments, ChainBackend. Then the token is
    allowlisted, escrow fees stay zero, the given standing prices ((provider, task class) -> price)
    are set and the given balances minted.
    Block timestamps are switched to "previous + 1 second" so runs are deterministic.
    """
    require_local(w3)
    w3.provider.make_request("anvil_setBlockTimestampInterval", [1])  # type: ignore[arg-type]
    sender = {"from": _checksum(admin)}

    def deploy(name: str, *args: Any) -> Contract:
        abi, bytecode = load_artifact(name, artifacts)
        receipt = w3.eth.wait_for_transaction_receipt(
            w3.eth.contract(abi=abi, bytecode=bytecode).constructor(*args).transact(sender), poll_latency=POLL
        )
        if receipt["status"] != 1 or receipt["contractAddress"] is None:
            raise ChainError(f"deploying {name} failed")
        return w3.eth.contract(address=receipt["contractAddress"], abi=abi)

    token = deploy("MockUSDC")
    implementation = deploy("ERC8183")
    init = implementation.encode_abi("initialize", args=[_checksum(treasury), _checksum(admin)])
    proxy = deploy("ERC1967Proxy", implementation.address, init)
    escrow = w3.eth.contract(address=proxy.address, abi=implementation.abi)
    evaluator_implementation = deploy("AgreementEvaluator")
    evaluator_init = evaluator_implementation.encode_abi(
        "initialize",
        args=[escrow.address, token.address, ZERO_ADDRESS, _checksum(admin), _checksum(treasury),
              fee_bps, trusted_window, settle_window],
    )  # fmt: skip
    evaluator_proxy = deploy("ERC1967Proxy", evaluator_implementation.address, evaluator_init)
    evaluator = w3.eth.contract(address=evaluator_proxy.address, abi=evaluator_implementation.abi)
    for call in (
        escrow.functions.setHookWhitelist(evaluator.address, True),
        escrow.functions.setPaymentTokenAllowed(token.address, True),
    ):
        w3.eth.wait_for_transaction_receipt(call.transact(sender), poll_latency=POLL)  # type: ignore[arg-type]

    backend = ChainBackend(w3, _raw(evaluator.address), keeper=admin, artifacts=artifacts)
    for (provider, task_class), price in (prices or {}).items():
        backend.set_price(provider, task_class, price)
    for account, amount in (balances or {}).items():
        backend.mint(account, amount)
    return backend
