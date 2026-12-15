"""ChainBackend against the real contracts on a throwaway local Anvil node (chain id 31337 only)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from vw_client import model as m
from vw_client.anvil import find_anvil, running_anvil
from vw_client.backend import LocalBackend, MemoryBackend
from vw_client.canonical import answer_hash, commitment, task_class_id
from vw_client.clock import ManualClock
from vw_client.job import JobResult, run_job
from vw_client.model import Job, JobState, all_in, half_fee
from vw_client.provider import Provider, ScriptedProvider

web3 = pytest.importorskip("web3", reason="web3 is not installed (uv sync --group chain)")
chain_module = pytest.importorskip("vw_client.chain")
ChainBackend = chain_module.ChainBackend
deploy_local = chain_module.deploy_local

pytestmark = [
    pytest.mark.chain,
    pytest.mark.skipif(find_anvil() is None, reason="anvil is not installed"),
    pytest.mark.skipif(
        not (chain_module.DEFAULT_ARTIFACTS / "AgreementEvaluator.sol").exists(),
        reason="forge artifacts missing: run `forge build` in ../contracts",
    ),
]

CLASS = task_class_id("arith")
SPEC = task_class_id("spec")
PRICES = (10_000, 12_000, 100_000)
BUDGET = 150_000
FEE_BPS = 250
START = 10_000_000
NO_CAP = 2**256 - 1
SALT_A, SALT_B = bytes([1]) * 32, bytes([2]) * 32
PROMPT = "What is 6 * 7?"


@dataclass
class Env:
    chain: Any  # ChainBackend
    admin: bytes
    treasury: bytes
    caller: bytes
    a: bytes
    b: bytes
    trusted: bytes
    c: bytes
    outsider: bytes

    @property
    def parties(self) -> tuple[bytes, ...]:
        return (self.caller, self.a, self.b, self.trusted, self.treasury)

    def mirror(self, fee_bps: int = FEE_BPS, prices: tuple[int, int, int] = PRICES) -> MemoryBackend:
        """A reference backend configured like the chain: same addresses, chain id, evaluator, windows."""
        memory = MemoryBackend(
            self.treasury, fee_bps, ManualClock(self.chain.now()), chain_id=self.chain.chain_id,
            evaluator_address=self.chain.evaluator_address, trusted_window=self.chain.trusted_window,
        )  # fmt: skip
        for provider, price in zip((self.a, self.b, self.trusted), prices, strict=True):
            memory.set_price(provider, CLASS, price)
        return memory

    def open(self, backend: LocalBackend, budget: int = BUDGET, caps: tuple[int, int, int] = (NO_CAP,) * 3) -> int:
        now = backend.now()
        return backend.open_job(
            self.caller, self.a, self.b, self.trusted, CLASS, SPEC, budget, now + 300, now + 600, *caps
        )

    def seal(self, backend: LocalBackend, job_id: int, provider: bytes, answer: str, salt: bytes) -> bytes:
        return commitment(backend.chain_id, backend.evaluator_address, job_id, provider, answer_hash(answer), salt)

    def both(self, backend: LocalBackend, job_id: int, answer_a: str, answer_b: str) -> None:
        backend.commit(job_id, self.a, self.seal(backend, job_id, self.a, answer_a, SALT_A))
        backend.commit(job_id, self.b, self.seal(backend, job_id, self.b, answer_b, SALT_B))
        backend.reveal(job_id, self.a, answer_hash(answer_a), SALT_A)
        backend.reveal(job_id, self.b, answer_hash(answer_b), SALT_B)


@pytest.fixture(scope="module")
def node() -> Iterator[Any]:
    with running_anvil() as url:
        assert url.startswith("http://127.0.0.1:")
        yield web3.Web3(web3.Web3.HTTPProvider(url))


@pytest.fixture
def env(node: Any) -> Env:
    accounts = [bytes.fromhex(account[2:]) for account in node.eth.accounts]
    admin, treasury, caller, a, b, trusted, c, outsider = accounts[:8]
    prices = {(a, CLASS): PRICES[0], (b, CLASS): PRICES[1], (trusted, CLASS): PRICES[2]}
    chain = deploy_local(node, admin=admin, treasury=treasury, fee_bps=FEE_BPS, prices=prices)
    chain.mint(caller, START - chain.balance_of(caller))  # balances persist on the shared node
    return Env(chain, admin, treasury, caller, a, b, trusted, c, outsider)


class Raising:
    def solve(self, task_prompt: str) -> str:
        raise RuntimeError("model exploded")


def balances(backend: LocalBackend, env: Env) -> list[int]:
    return [backend.balance_of(party) for party in env.parties]


def run_both(env: Env, a: Provider, b: Provider, trusted: Provider) -> tuple[JobResult, JobResult, list[int], list[int]]:
    """The same run_job call on the chain and on the reference; returns both results and balance changes."""
    memory = env.mirror()
    memory.mint(env.caller, START)
    providers = {env.a: a, env.b: b, env.trusted: trusted}
    deltas = []
    results = []
    for backend in (env.chain, memory):
        before = balances(backend, env)
        result = run_job(backend, env.caller, PROMPT, CLASS, BUDGET, providers, env.trusted, random.Random(7))
        results.append(result)
        deltas.append([after - start for after, start in zip(balances(backend, env), before, strict=True)])
    on_chain, reference = results
    assert on_chain.state is reference.state and on_chain.answer == reference.answer
    assert on_chain.answer_hash == reference.answer_hash and on_chain.escalated == reference.escalated
    assert (on_chain.charges, on_chain.payments) == (reference.charges, reference.payments)
    assert (on_chain.fee, on_chain.refund) == (reference.fee, reference.refund)
    assert deltas[0] == deltas[1]
    return on_chain, reference, deltas[0], deltas[1]


def simple_outcomes(backend: LocalBackend, job_id: int) -> set[tuple[bytes, int, bool]]:
    return {(o.provider, o.paid, o.matched_final) for o in backend.outcomes(job_id)}


# ---- guard -----------------------------------------------------------------------------


def test_refuses_any_chain_but_31337(env: Env, node: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert node.eth.chain_id == 31337 and env.chain.chain_id == 31337
    height = node.eth.block_number
    monkeypatch.setattr(chain_module, "LOCAL_CHAIN_ID", 1)  # as if the node were mainnet
    with pytest.raises(chain_module.NotLocalChain):
        ChainBackend(node, env.chain.evaluator_address, keeper=env.admin)
    with pytest.raises(chain_module.NotLocalChain):
        deploy_local(node, admin=env.admin, treasury=env.treasury, fee_bps=0)
    for call in (
        lambda: env.chain.mint(env.caller, 1),
        lambda: env.chain.set_price(env.a, CLASS, 1),
        lambda: env.chain.commit(1, env.a, bytes([1]) * 32),
        lambda: env.chain.settle(1),
        lambda: env.chain.wait_until(env.chain.now() + 10),
        lambda: env.open(env.chain),
    ):
        with pytest.raises(chain_module.NotLocalChain):
            call()
    assert node.eth.block_number == height  # nothing was sent or mined


# ---- run_job, unchanged, against the contracts ------------------------------------------


def test_happy_path(env: Env) -> None:
    trusted = ScriptedProvider(default="42")
    result, _, delta, _ = run_both(env, ScriptedProvider(default=" **42**\n"), ScriptedProvider(default="`42`"), trusted)
    half_a, half_b = half_fee(PRICES[0], FEE_BPS), half_fee(PRICES[1], FEE_BPS)
    assert result.state is JobState.PASSED and result.answer == "42" and trusted.calls == []
    assert delta == [-(PRICES[0] + half_a + PRICES[1] + half_b), PRICES[0] - half_a, PRICES[1] - half_b, 0,
                     2 * half_a + 2 * half_b]  # fmt: skip
    assert env.chain.balance_of(env.chain.evaluator_address) == 0  # nothing rests in the evaluator
    assert set(env.chain.gas_by_step(result.job_id)) == {"createJob", "openJob", "approve", "fund", "commit",
                                                         "reveal", "finalize"}  # fmt: skip
    records = {r.address: (r.jobs, r.passes, r.price) for r in env.chain.provider_records(CLASS)}
    assert records == {env.a: (1, 1, PRICES[0]), env.b: (1, 1, PRICES[1]), env.trusted: (0, 0, PRICES[2])}


def test_mismatch_resolved_by_trusted_matching_one_side(env: Env) -> None:
    result, _, delta, _ = run_both(
        env, ScriptedProvider(default="41"), ScriptedProvider(default="42"), ScriptedProvider(default="42")
    )
    assert result.state is JobState.RESOLVED and result.escalated and result.answer == "42"
    assert set(result.payments) == {env.b, env.trusted} and delta[1] == 0
    assert simple_outcomes(env.chain, result.job_id) == {
        (env.a, 0, False), (env.b, PRICES[1], True), (env.trusted, PRICES[2], True),
    }  # fmt: skip
    assert env.chain.now() < env.chain.get_job(result.job_id).reveal_deadline  # a mismatch needs no waiting


def test_trusted_matches_neither(env: Env) -> None:
    result, _, delta, _ = run_both(
        env, ScriptedProvider(default="41"), ScriptedProvider(default="40"), ScriptedProvider(default="42")
    )
    half_t = half_fee(PRICES[2], FEE_BPS)
    assert result.state is JobState.RESOLVED and set(result.payments) == {env.trusted}
    assert delta == [-(PRICES[2] + half_t), 0, 0, PRICES[2] - half_t, 2 * half_t]


def test_missing_reveal(env: Env) -> None:
    result, _, _, _ = run_both(env, Raising(), ScriptedProvider(default="42"), ScriptedProvider(default="42"))
    job = env.chain.get_job(result.job_id)
    assert result.state is JobState.RESOLVED and set(result.payments) == {env.b, env.trusted}
    assert env.a not in job.commitments and set(job.reveals) == {env.b}
    assert simple_outcomes(env.chain, result.job_id) == {
        (env.a, 0, False), (env.b, PRICES[1], True), (env.trusted, PRICES[2], True),
    }  # fmt: skip


def test_full_refund_when_the_trusted_provider_times_out(env: Env) -> None:
    result, _, delta, _ = run_both(env, Raising(), Raising(), Raising())
    assert result.state is JobState.REFUNDED and result.answer is None and result.answer_hash is None
    assert result.refund == BUDGET and delta == [0, 0, 0, 0, 0]
    assert env.chain.now() >= env.chain.get_job(result.job_id).trusted_deadline
    assert simple_outcomes(env.chain, result.job_id) == {(env.a, 0, False), (env.b, 0, False), (env.trusted, 0, False)}


def test_price_cap_revert(env: Env) -> None:
    job_id = env.open(env.chain, caps=PRICES)  # a price equal to its maximum is accepted
    assert env.chain.get_job(job_id).state is JobState.OPEN
    for index in range(3):
        caps = tuple(price - (1 if i == index else 0) for i, price in enumerate(PRICES))
        with pytest.raises(m.PriceTooHigh):
            env.open(env.chain, caps=caps)  # type: ignore[arg-type]
    env.chain.set_price(env.b, CLASS, PRICES[1] + 1)  # provider raises its price after the caller ranked it
    with pytest.raises(m.PriceTooHigh):
        env.open(env.chain, caps=PRICES)
    assert env.chain.balance_of(env.caller) == START - BUDGET  # only the first job was funded


def test_reverts_map_to_the_reference_exceptions(env: Env) -> None:
    chain = env.chain
    required = sum(all_in(price, FEE_BPS) for price in PRICES)
    cases: list[tuple[type[Exception], Any]] = [
        (m.BudgetTooSmall, lambda b: env.open(b, budget=required - 1)),
        (m.InsufficientBalance, lambda b: b.open_job(env.outsider, env.a, env.b, env.trusted, CLASS, SPEC, BUDGET,
                                                     b.now() + 300, b.now() + 600, NO_CAP, NO_CAP, NO_CAP)),
        (m.InvalidParams, lambda b: b.open_job(env.caller, env.a, env.a, env.trusted, CLASS, SPEC, BUDGET,
                                               b.now() + 300, b.now() + 600, NO_CAP, NO_CAP, NO_CAP)),
        (m.InvalidParams, lambda b: b.open_job(env.caller, env.a, env.b, env.trusted, CLASS, SPEC, BUDGET,
                                               b.now() + 300, b.now() + 300, NO_CAP, NO_CAP, NO_CAP)),
        (m.PriceNotSet, lambda b: b.open_job(env.caller, env.a, env.c, env.trusted, CLASS, SPEC, BUDGET,
                                             b.now() + 300, b.now() + 600, NO_CAP, NO_CAP, NO_CAP)),
        (m.PriceNotSet, lambda b: b.price_of(env.c, CLASS)),
        (m.UnknownJob, lambda b: b.get_job(10_000)),
    ]  # fmt: skip
    memory = env.mirror()
    memory.mint(env.caller, START)
    for expected, call in cases:
        for backend in (chain, memory):
            with pytest.raises(expected):
                call(backend)

    for backend in (chain, memory):
        job_id = env.open(backend, budget=required)  # exactly the three all-in costs is enough
        seal_a = env.seal(backend, job_id, env.a, "x", SALT_A)
        with pytest.raises(m.NotParticipant):
            backend.commit(job_id, env.outsider, seal_a)
        with pytest.raises(m.InvalidParams):
            backend.commit(job_id, env.a, bytes(32))
        backend.commit(job_id, env.a, seal_a)
        with pytest.raises(m.AlreadyCommitted):
            backend.commit(job_id, env.a, seal_a)
        with pytest.raises(m.TooEarly):
            backend.reveal(job_id, env.a, answer_hash("x"), SALT_A)  # B may still commit
        with pytest.raises(m.TooEarly):
            backend.escalate(job_id)
        backend.commit(job_id, env.b, env.seal(backend, job_id, env.a, "x", SALT_A))  # B copies A's commitment
        with pytest.raises(m.BadReveal):
            backend.reveal(job_id, env.b, answer_hash("x"), SALT_A)  # bound to A's address
        with pytest.raises(m.BadReveal):
            backend.reveal(job_id, env.a, answer_hash("x"), SALT_B)  # bad salt
        backend.reveal(job_id, env.a, answer_hash("x"), SALT_A)
        with pytest.raises(m.AlreadyRevealed):
            backend.reveal(job_id, env.a, answer_hash("x"), SALT_A)
        with pytest.raises(m.InvalidState):
            backend.submit_trusted(job_id, env.trusted, answer_hash("x"))  # not escalated yet
        backend.wait_until(backend.get_job(job_id).reveal_deadline)
        with pytest.raises(m.DeadlinePassed):
            backend.reveal(job_id, env.b, answer_hash("x"), SALT_A)
        backend.escalate(job_id)
        with pytest.raises(m.TooEarly):
            backend.settle(job_id)  # trusted provider may still answer
        with pytest.raises(m.NotParticipant):
            backend.submit_trusted(job_id, env.a, answer_hash("x"))
        backend.submit_trusted(job_id, env.trusted, answer_hash("x"))
        with pytest.raises(m.AlreadyRevealed):
            backend.submit_trusted(job_id, env.trusted, answer_hash("x"))
        job = backend.settle(job_id)
        assert job.state is JobState.RESOLVED and set(job.payouts) == {env.a, env.trusted}
        with pytest.raises(m.InvalidState):
            backend.settle(job_id)

    job_id = env.open(chain)
    chain.wait_until(chain.get_job(job_id).commit_deadline)
    with pytest.raises(m.DeadlinePassed):
        chain.commit(job_id, env.a, bytes([7]) * 32)  # late commit


def test_fee_is_snapshotted_at_open(env: Env) -> None:
    job_id = env.open(env.chain)
    env.chain.set_fee_bps(2_000)
    env.both(env.chain, job_id, "x", "x")
    job = env.chain.settle(job_id)
    assert job.fee_bps == FEE_BPS and env.chain.fee_bps == 2_000
    assert job.payouts[env.a] == PRICES[0] - half_fee(PRICES[0], FEE_BPS)
    with pytest.raises(m.InvalidParams):
        env.chain.set_fee_bps(2_001)


# ---- differential: reference backend versus contracts -------------------------------------


@dataclass(frozen=True)
class Scenario:
    prices: tuple[int, int, int]
    fee_bps: int
    slack: int
    a: str | None  # "x", "y", "silent" (commits, never reveals) or None (never commits)
    b: str | None
    trusted: str | None  # "x", "y", "z" or None (times out)


def scenarios(count: int, seed: int) -> list[Scenario]:
    rng = random.Random(seed)
    cheap = ["x", "x", "y", "silent", None]
    return [
        Scenario(
            prices=(rng.randint(1, 500_000), rng.randint(1, 500_000), rng.randint(1, 2_000_000)),
            fee_bps=rng.choice([0, 1, 30, 250, 333, 1_999, 2_000]),
            slack=rng.choice([0, 1, rng.randint(2, 100_000)]),
            a=rng.choice(cheap),
            b=rng.choice(cheap),
            trusted=rng.choice(["x", "y", "z", None]),
        )
        for _ in range(count)
    ]


def play(backend: LocalBackend, env: Env, scenario: Scenario) -> Job:
    """Drive one scripted job through the Backend protocol only; identical code for both backends."""
    budget = sum(all_in(price, scenario.fee_bps) for price in scenario.prices) + scenario.slack
    now = backend.now()
    job_id = backend.open_job(
        env.caller, env.a, env.b, env.trusted, CLASS, SPEC, budget, now + 300, now + 600, *scenario.prices
    )
    plan = {env.a: (scenario.a, SALT_A), env.b: (scenario.b, SALT_B)}
    for provider, (answer, salt) in plan.items():
        if answer is not None:
            hidden = "x" if answer == "silent" else answer
            backend.commit(job_id, provider, env.seal(backend, job_id, provider, hidden, salt))
    job = backend.get_job(job_id)
    if len(job.commitments) < 2:
        backend.wait_until(job.commit_deadline)
    for provider, (answer, salt) in plan.items():
        if answer in ("x", "y"):
            backend.reveal(job_id, provider, answer_hash(answer), salt)
    job = backend.get_job(job_id)
    if not (len(job.reveals) == 2 and job.reveals[env.a] == job.reveals[env.b]):
        if len(job.reveals) < 2:
            backend.wait_until(job.reveal_deadline)
        backend.escalate(job_id)
        if scenario.trusted is None:
            backend.wait_until(job.trusted_deadline)
        else:
            backend.submit_trusted(job_id, env.trusted, answer_hash(scenario.trusted))
    return backend.settle(job_id)


def test_differential_reference_versus_contracts(env: Env) -> None:
    chain = env.chain
    seen: set[JobState] = set()
    refunds_with_a_reveal = 0
    for index, scenario in enumerate(scenarios(32, seed=20261215)):
        chain.set_fee_bps(scenario.fee_bps)
        memory = env.mirror(scenario.fee_bps, scenario.prices)
        for provider, price in zip((env.a, env.b, env.trusted), scenario.prices, strict=True):
            chain.set_price(provider, CLASS, price)
        budget = sum(all_in(price, scenario.fee_bps) for price in scenario.prices) + scenario.slack
        deltas, jobs = [], []
        for backend in (chain, memory):
            backend.mint(env.caller, budget)
            before = balances(backend, env)
            jobs.append(play(backend, env, scenario))
            deltas.append([after - start for after, start in zip(balances(backend, env), before, strict=True)])
        on_chain, reference = jobs
        label = f"scenario {index}: {scenario}"
        assert deltas[0] == deltas[1], label  # caller, A, B, trusted, treasury
        assert on_chain.state is reference.state, label
        assert on_chain.final_hash == reference.final_hash, label
        assert on_chain.reveals == reference.reveals and on_chain.trusted_hash == reference.trusted_hash, label
        assert (on_chain.charges, on_chain.payouts) == (reference.charges, reference.payouts), label
        assert (on_chain.fee, on_chain.refund, on_chain.fee_bps) == (reference.fee, reference.refund, reference.fee_bps)
        assert sum(on_chain.charges.values()) + on_chain.refund == budget
        assert simple_outcomes(chain, on_chain.job_id) == simple_outcomes(memory, reference.job_id), label
        refunds_with_a_reveal += reference.state is JobState.REFUNDED and bool(reference.reveals)
        assert chain.balance_of(chain.evaluator_address) == 0
        seen.add(reference.state)
    assert seen == {JobState.PASSED, JobState.RESOLVED, JobState.REFUNDED}
    assert refunds_with_a_reveal > 0  # the set covers "revealed, then the trusted provider timed out"
    stats = {r.address: (r.jobs, r.passes) for r in chain.provider_records(CLASS)}
    assert all(stats[p][0] >= stats[p][1] for p in stats) and sum(jobs for jobs, _ in stats.values()) > 0


# ---- behaviour both sides now share ------------------------------------------------------------


def test_refunded_job_leaves_no_record_for_a_provider_that_revealed(env: Env) -> None:
    """Both sides agree: when the trusted provider times out nobody could judge a revealed answer."""
    memory = env.mirror()
    memory.mint(env.caller, START)
    both_revealed = Scenario(PRICES, FEE_BPS, 0, a="x", b="y", trusted=None)
    for backend in (env.chain, memory):
        job = play(backend, env, both_revealed)
        assert job.state is JobState.REFUNDED and job.refund == sum(all_in(p, FEE_BPS) for p in PRICES)
        assert simple_outcomes(backend, job.job_id) == {(env.trusted, 0, False)}
    one_silent = Scenario(PRICES, FEE_BPS, 0, a="x", b="silent", trusted=None)
    for backend in (env.chain, memory):
        job = play(backend, env, one_silent)
        assert simple_outcomes(backend, job.job_id) == {(env.b, 0, False), (env.trusted, 0, False)}
        stats = {r.address: (r.jobs, r.passes) for r in backend.provider_records(CLASS)}
        assert stats == {env.a: (0, 0), env.b: (1, 0), env.trusted: (2, 0)}


def test_zero_answer_hash_is_rejected(env: Env) -> None:
    """Both sides agree: a zero answerHash is refused in reveal and in the trusted submission."""
    zero = bytes(32)
    memory = env.mirror()
    memory.mint(env.caller, START)
    for backend in (env.chain, memory):
        job_id = env.open(backend)
        backend.commit(job_id, env.a, commitment(backend.chain_id, backend.evaluator_address, job_id, env.a, zero, SALT_A))
        backend.commit(job_id, env.b, env.seal(backend, job_id, env.b, "x", SALT_B))
        with pytest.raises(m.InvalidParams):
            backend.reveal(job_id, env.a, zero, SALT_A)
        backend.reveal(job_id, env.b, answer_hash("x"), SALT_B)
        backend.wait_until(backend.get_job(job_id).reveal_deadline)
        backend.escalate(job_id)
        with pytest.raises(m.InvalidParams):
            backend.submit_trusted(job_id, env.trusted, zero)
        backend.submit_trusted(job_id, env.trusted, answer_hash("x"))
        assert set(backend.settle(job_id).payouts) == {env.b, env.trusted}


# ---- deployment layout and the deployments file ---------------------------------------------------


def test_evaluator_and_escrow_sit_behind_proxies(env: Env, node: Any) -> None:
    slot = int("360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc", 16)  # ERC-1967 implementation
    chain = env.chain
    for proxy in (chain.evaluator.address, chain.escrow.address):
        implementation = node.eth.get_storage_at(proxy, slot)[-20:]
        assert int.from_bytes(implementation) != 0 and node.eth.get_code(web3.Web3.to_checksum_address(implementation))
    assert chain.evaluator.functions.owner().call() == web3.Web3.to_checksum_address(env.admin)
    assert chain.escrow.functions.whitelistedHooks(chain.evaluator.address).call()  # the proxy is the hook
    with pytest.raises(web3.exceptions.ContractLogicError):  # initialize runs once
        chain.evaluator.functions.initialize(
            chain.escrow.address, chain.token.address, chain_module.ZERO_ADDRESS, chain.evaluator.address,
            chain.evaluator.address, 0, 1, 1,
        ).call({"from": web3.Web3.to_checksum_address(env.outsider)})  # fmt: skip
    with pytest.raises(m.NotParticipant):  # only the owner sets the fee
        chain._send(chain.evaluator.functions.setFeeBps(1), env.outsider, "setFeeBps", None)


def test_load_deployment_reads_the_committed_files() -> None:
    directory = chain_module.DEFAULT_DEPLOYMENTS
    files = sorted(directory.glob("*.json")) if directory.exists() else []
    if not files:
        pytest.skip("no deployment files in ../contracts/deployments")
    for path in files:
        deployment = chain_module.load_deployment(int(path.stem))
        assert deployment.chain_id == int(path.stem) and 0 <= deployment.fee_bps <= 2_000
        for address in (deployment.evaluator, deployment.escrow, deployment.token, deployment.seat, deployment.owner):
            assert len(address) == 20 and address != bytes(20)
        assert deployment.evaluator != deployment.evaluator_implementation
    with pytest.raises(FileNotFoundError):
        chain_module.load_deployment(999_999_999)


def test_attach_to_an_existing_local_deployment(env: Env, node: Any, tmp_path: Any) -> None:
    import json

    chain = env.chain
    record = {
        "broadcast": True, "chainId": 31337, "deployer": chain.evaluator.functions.owner().call(),
        "escrow": chain.escrow.address, "escrowImplementation": chain.escrow.address,
        "evaluator": chain.evaluator.address, "evaluatorImplementation": chain.token.address,
        "feeBps": FEE_BPS, "owner": chain.evaluator.functions.owner().call(),
        "seat": chain.evaluator.functions.seat().call(), "settleWindow": 3600, "token": chain.token.address,
        "treasury": chain.evaluator.functions.treasury().call(), "trustedWindow": 3600,
    }  # fmt: skip
    (tmp_path / "31337.json").write_text(json.dumps(record), encoding="utf-8")
    height = node.eth.block_number
    attached = ChainBackend.attach(node, keeper=env.admin, deployments=tmp_path)
    assert node.eth.block_number == height  # attaching sends nothing
    assert attached.evaluator_address == chain.evaluator_address and attached.fee_bps == FEE_BPS
    assert {r.address for r in attached.provider_records(CLASS)} == {env.a, env.b, env.trusted}
    job_id = env.open(attached)  # and it is a working backend
    assert chain.get_job(job_id).state is JobState.OPEN

    record["token"] = chain.escrow.address  # a file that disagrees with the chain is refused
    (tmp_path / "31337.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(chain_module.ChainError):
        ChainBackend.attach(node, keeper=env.admin, deployments=tmp_path)
    record["evaluator"] = "0x" + "12" * 20  # an address with no code (as in a simulated deployment file)
    (tmp_path / "31337.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(chain_module.ChainError):
        ChainBackend.attach(node, keeper=env.admin, deployments=tmp_path)


# ---- discrepancies between the contracts and the reference backend, pinned ------------------
# Each test states what each side does. If one of them starts failing, a side changed: update the
# README discrepancy list along with the test.


def test_discrepancy_caller_may_not_be_a_provider_on_chain(env: Env) -> None:
    def open_as_own_provider(backend: LocalBackend) -> int:
        now = backend.now()
        return backend.open_job(env.a, env.a, env.b, env.trusted, CLASS, SPEC, BUDGET, now + 300, now + 600, *PRICES)

    memory = env.mirror()
    memory.mint(env.a, BUDGET)
    env.chain.mint(env.a, BUDGET)
    assert open_as_own_provider(memory) == 1  # the reference allows it
    with pytest.raises(m.InvalidParams):  # DuplicateParty
        open_as_own_provider(env.chain)


def test_discrepancy_failed_open_leaves_an_unfunded_escrow_job(env: Env) -> None:
    first = env.open(env.chain)
    with pytest.raises(m.PriceTooHigh):
        env.open(env.chain, caps=(1, 1, 1))  # createJob succeeded, openJob reverted
    assert env.open(env.chain) == first + 2  # the id in between is a dangling ERC-8183 job
    with pytest.raises(m.UnknownJob):
        env.chain.get_job(first + 1)
    memory = env.mirror()
    memory.mint(env.caller, START)
    first = env.open(memory)
    with pytest.raises(m.PriceTooHigh):
        env.open(memory, caps=(1, 1, 1))
    assert env.open(memory) == first + 1  # the reference open is atomic


def test_discrepancy_unknown_job_errors(env: Env) -> None:
    memory = env.mirror()
    with pytest.raises(m.UnknownJob):
        memory.commit(10_000, env.a, bytes([1]) * 32)
    with pytest.raises(m.InvalidState):  # WrongState: the contract cannot tell "unknown" from "not open"
        env.chain.commit(10_000, env.a, bytes([1]) * 32)
    with pytest.raises(m.UnknownJob):
        memory.settle(10_000)
    with pytest.raises(m.InvalidState):
        env.chain.settle(10_000)


def test_discrepancy_settle_escalates_by_time_on_chain(env: Env) -> None:
    """Missing reveal at the deadline: the reference needs an explicit escalate() first, the contract does not."""
    memory = env.mirror()
    memory.mint(env.caller, START)
    for backend in (env.chain, memory):
        job_id = env.open(backend)
        job = backend.get_job(job_id)
        backend.wait_until(job.trusted_deadline)
        if backend is memory:
            assert backend.get_job(job_id).state is JobState.OPEN
            with pytest.raises(m.InvalidState):
                backend.settle(job_id)
            backend.escalate(job_id)
        else:
            assert backend.get_job(job_id).state is JobState.ESCALATED  # stateOf is time-adjusted
        assert backend.settle(job_id).state is JobState.REFUNDED


def test_discrepancy_expiry_refunds_even_a_passed_job(env: Env) -> None:
    """The escrow job expires at revealDeadline + trustedWindow + settleWindow. finalize after that pays
    nobody: the reference has no expiry and would still pay both providers."""
    chain = env.chain
    memory = env.mirror()
    memory.mint(env.caller, START)
    before = balances(chain, env)
    job_id = env.open(chain)
    env.both(chain, job_id, "x", "x")
    job = chain.get_job(job_id)
    assert job.state is JobState.REVEALED
    chain.wait_until(job.trusted_deadline + chain.settle_window)
    settled = chain.settle(job_id)
    assert settled.state is JobState.REFUNDED and settled.refund == BUDGET and settled.payouts == {}
    assert settled.final_hash == answer_hash("x")  # the agreed hash is still reported
    assert balances(chain, env) == before
    assert simple_outcomes(chain, job_id) == {(env.a, 0, True), (env.b, 0, True)}  # unpaid but matched

    job_id = env.open(memory)
    env.both(memory, job_id, "x", "x")
    memory.wait_until(memory.get_job(job_id).trusted_deadline + 10**9)
    assert memory.settle(job_id).state is JobState.PASSED


def test_discrepancy_price_zero_withdraws_the_offer_on_chain(env: Env) -> None:
    with pytest.raises(m.InvalidParams):
        env.mirror().set_price(env.a, CLASS, 0)
    env.chain.set_price(env.a, CLASS, 0)
    assert env.a not in {r.address for r in env.chain.provider_records(CLASS)}
    with pytest.raises(m.PriceNotSet):
        env.open(env.chain)


# ---- recorded-output replay through the contracts -------------------------------------------


def test_replay_on_chain_matches_the_reference(env: Env, node: Any) -> None:
    from test_replay import HAVE_TASKS

    from vw_client.chain_replay import chain_replay, gas_table
    from vw_client.replay import DEFAULT_CALLS, POOLS, run_replay

    if not HAVE_TASKS:
        pytest.skip("recorded calls or task definitions not present")
    on_chain, backend = chain_replay(node, DEFAULT_CALLS, 0, "best-pair", POOLS[5], 6, chain_module.DEFAULT_ARTIFACTS)
    reference = run_replay(DEFAULT_CALLS, 0, "best-pair", POOLS[5], limit=6)
    assert len(on_chain.rows) == 6
    for row, expected in zip(on_chain.rows, reference.rows, strict=True):
        # Which of the pair is providerA depends on the account addresses, which differ between the two.
        assert (row.task, sorted(row.pair), row.outcome, row.answer_hash) == (
            expected.task, sorted(expected.pair), expected.outcome, expected.answer_hash,
        )  # fmt: skip
        assert (row.charges, row.receipts, row.fee, row.refund) == (
            expected.charges, expected.receipts, expected.fee, expected.refund,
        )  # fmt: skip
    assert on_chain.earned == reference.earned
    table = gas_table(on_chain, backend)
    total = next(row for row in table if row.outcome == "all" and row.step == "total")
    assert total.jobs == 6 and 500_000 < total.mean < 3_000_000
