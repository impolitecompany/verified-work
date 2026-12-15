"""The testnet runner against a stand-in node: nothing here reaches a network, and the keys are made
up in each test. Both modes run the same steps; the tests check that the simulation sends nothing and
changes nothing, and that sending is confined to chain 42431 behind --send."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from fake_tempo import CONTRACT, OUSD, FakeTempo
from vw_client.canonical import keccak256
from vw_client.settlement import to_hex
from vw_client.settlement_backend import ChainSettlement

from vw_service import testnet_run
from vw_service.testnet_run import PATH_USD, ROLES, SIMULATION_FUNDER, Chain, RunError, Task, Workload, load_keystores

PASSWORD = "correct horse battery staple"
MODELS = ("low-a", "low-b", "low-c", "mid", "top")
# prompt -> the answer of each model; "" is a model that gives no usable answer.
SCRIPT = {
    "all agree": ("42", "42", "42", "0", "0"),
    "middle decides": ("7", "8", "9", "7", "7"),
    "middle decides again": ("5", "6", "4", "6", "6"),
    "trusted decides": ("1", "2", "3", "9", "2"),
    "agree again": ("10", "10", "10", "0", "0"),
    "one answers": ("77", "", "", "77", "77"),
}
ANSWER = {"all agree": "42", "middle decides": "7", "middle decides again": "6", "trusted decides": "2", "agree again": "10", "one answers": "77"}


def workload(prompts: tuple[str, ...]) -> Workload:
    cost = dict(zip(MODELS, (100_000, 120_000, 110_000, 600_000, 5_000_000), strict=True))
    return Workload(
        tasks=tuple(Task(prompt, "arith", ANSWER[prompt]) for prompt in prompts),
        answers={model: {prompt: (SCRIPT[prompt][i], cost[model]) for prompt in SCRIPT} for i, model in enumerate(MODELS)},
        mean_cost=cost,
        families=dict(zip(MODELS, ("openai", "google", "mistral", "anthropic", "anthropic"), strict=True)),
        low_cost=MODELS[:3], middle="mid", trusted="top",
    )  # fmt: skip


class World:
    def __init__(self, tmp_path: Path, chain_id: int = 42431, fee_token: bytes = PATH_USD) -> None:
        # Throwaway keys derived from fixed strings, so that a seed picks the same provider pairs every time.
        self.keys = {role: Account.from_key(keccak256(f"testnet-run-test:{role}".encode())) for role in ROLES}
        self.address = {role: bytes.fromhex(account.address[2:]) for role, account in self.keys.items()}
        self.node = FakeTempo(self.address["owner"], self.address["owner"], chain_id=chain_id, fee_token=fee_token)
        self.keystores = tmp_path / "keystores"
        self.keystores.mkdir()
        for role, account in self.keys.items():
            (self.keystores / f"vw-{role}").write_text(json.dumps(Account.encrypt(account.key, PASSWORD, kdf="pbkdf2", iterations=2)))
        self.password_file = tmp_path / "password"
        self.password_file.write_text(PASSWORD + "\n")
        self.deployment = tmp_path / "42431.json"
        self.deployment.write_text(json.dumps({
            "broadcast": True, "chainId": 42431, "owner": to_hex(self.address["owner"]), "settlement": to_hex(CONTRACT),
            "tokens": [to_hex(OUSD)], "treasury": to_hex(self.address["owner"]), "feeBps": 200, "trustedWindow": 3600,
        }))  # fmt: skip
        self.out = tmp_path / "report.json"
        for address in self.address.values():
            self.node.mint(fee_token, address, 1_000_000)
        self.node.mint(OUSD, self.address["caller"], 50_000_000)
        self.node.mint(OUSD, SIMULATION_FUNDER, 10**12)

    def accounts(self) -> list[str]:
        return [
            "--password-file", str(self.password_file), "--keystore-dir", str(self.keystores), "--owner", "vw-owner",
            "--caller", "vw-caller", "--low-cost", "vw-low1", "vw-low2", "vw-low3", "--middle", "vw-middle",
            "--trusted", "vw-trusted",
        ]  # fmt: skip

    def run(self, *arguments: str, prompts: tuple[str, ...] = tuple(SCRIPT)[:5], keys: bool = True) -> int:
        argv = [*(self.accounts() if keys else ["--ephemeral-keys"]), "--deployment", str(self.deployment), "--out", str(self.out),
                "--tasks", str(len(prompts)), "--batch-size", "2", *arguments]  # fmt: skip
        return testnet_run.main(argv, rpc=self.node, workload=workload(prompts), sleep=self.node.advance)

    def report(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.out.read_text())
        return loaded


def no_secret_in(text: str, world: World) -> bool:
    return PASSWORD not in text and all(account.key.hex() not in text.replace("0x", "") for account in world.keys.values())


def test_without_send_every_step_is_simulated_and_nothing_is_sent_or_changed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    balances = dict(world.node.state.balances)
    assert world.run() == 0
    printed = capsys.readouterr()
    assert "NOTHING WAS SENT" in printed.out and "RECONCILIATION EXACT" in printed.out
    assert no_secret_in(printed.out + printed.err + world.out.read_text(), world)
    # The node was only read and asked to simulate.
    assert "eth_sendRawTransaction" not in world.node.methods and world.node.sent == []
    assert set(world.node.methods) <= {"eth_chainId", "eth_getBlockByNumber", "eth_simulateV1"}
    assert world.node.state.balances == balances and world.node.state.mirror.total_credit(OUSD) == 0
    assert not world.node.state.mirror.is_trusted_provider(world.address["middle"])
    report = world.report()
    assert report["mode"] == "simulated" and report["transactions_sent"] == 0
    assert all(t["status"] == "simulated" and t["tx_hash"] is None for t in report["transactions"])
    functions = [t["function"] for t in report["transactions"]]
    assert functions[:5] == ["setTrustedProvider", "setTrustedProvider", "open", "lock", "pull"]
    assert functions.count("pullAndSettleBatch") == 1 and "settleBatch" in functions and functions[-1] == "closeChannel"
    assert functions.count("withdraw") >= 3
    # Five requests: two agree, two are decided by the middle provider, one goes on to the trusted provider.
    assert report["request_status"] == {"agreed": 2, "resolved": 3, "no_answer": 0} and report["correct_answers"] == 5
    assert report["outcomes"] == {"agreed": 2, "decided_by_middle": 2, "decided_by_trusted": 1, "unresolved": 0}
    assert report["jobs"] == {"run": 6, "settled": 5, "superseded": 1, "abandoned": 0, "left_queued": 0}
    gas = report["settlement_gas"]
    assert gas["jobs"] == 5 and gas["gas_per_job"] == gas["gas"] // 5 and gas["transactions"] == 3
    reconciliation = report["reconciliation"]
    assert reconciliation["exact"] and reconciliation["conservation"] and all(row["exact"] for row in reconciliation["rows"])
    assert reconciliation["charged_to_caller"] > 0
    assert any("signing and sending" in note for note in report["not_simulated"])


def test_with_send_the_same_steps_are_signed_sent_and_reconcile_exactly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    before = {role: world.node.balance(OUSD, address) for role, address in world.address.items()}
    assert world.run("--send") == 0
    printed = capsys.readouterr()
    assert "RECONCILIATION EXACT" in printed.out and "transactions were sent" in printed.out
    assert no_secret_in(printed.out + printed.err + world.out.read_text(), world)
    report = world.report()
    sent = world.node.sent
    assert report["mode"] == "sent" and report["transactions_sent"] == len(sent) == len(report["transactions"])
    assert all(tx["chain_id"] == 42431 and tx["status"] == "0x1" for tx in sent)
    by_role = {address: role for role, address in world.address.items()}
    assert [by_role[tx["from"]] for tx in sent][:5] == ["owner", "owner", "caller", "caller", "owner"]
    assert [t["tx_hash"] for t in report["transactions"]] == [tx["hash"] for tx in sent]
    # The contract's own books after the run, against the report.
    mirror, reconciliation = world.node.state.mirror, report["reconciliation"]
    assert reconciliation["exact"] and len(mirror.events) == 5 == report["jobs"]["settled"]
    assert mirror.is_trusted_provider(world.address["middle"]) and mirror.is_trusted_provider(world.address["trusted"])
    charged = sum(event.charged for event in mirror.events)
    assert reconciliation["charged_to_caller"] == charged
    for role in ("low1", "low2", "low3", "middle", "trusted"):
        mine = world.address[role]
        earned = sum(
            event.paid(mine) for event in mirror.events if mine in (event.provider_a, event.provider_b, event.trusted_provider)
        )
        assert mirror.credit_of(OUSD, world.address[role]) == 0  # withdrawn
        assert world.node.balance(OUSD, world.address[role]) == before[role] + earned
    assert mirror.credit_of(OUSD, world.address["owner"]) == reconciliation["fee_to_treasury"] > 0
    pulled = reconciliation["pulled_into_credit"]
    assert mirror.credit_of(OUSD, world.address["caller"]) == pulled - charged == reconciliation["caller_credit_left_in_contract"]
    assert world.node.balance(OUSD, world.address["caller"]) == before["caller"] - pulled  # the rest of the deposit came back
    assert mirror._channels == {} and reconciliation["refunded_at_close"] == 50_000
    assert mirror.locked_until(OUSD, world.address["caller"]) == reconciliation["caller_credit_locked_until"]


def test_gas_fees_paid_in_the_payment_token_are_accounted_for_exactly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path, fee_token=OUSD)
    assert world.run("--send", prompts=("all agree", "middle decides")) == 0
    rows = {row["party"]: row for row in world.report()["reconciliation"]["rows"]}
    assert all(row["exact"] for row in rows.values())
    assert all(rows[role]["gas_fees_in_payment_token"] > 0 for role in ("owner", "caller"))
    assert rows["owner"]["token_change"] == -rows["owner"]["gas_fees_in_payment_token"]
    assert "RECONCILIATION EXACT" in capsys.readouterr().out


def test_a_missing_reveal_waits_for_the_deadline_and_the_watcher_posts_the_reveal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    assert world.run("--send", prompts=("all agree", "one answers")) == 0
    report = world.report()
    assert report["reconciliation"]["exact"] and report["jobs"]["left_queued"] == 0
    assert report["outcomes"]["decided_by_middle"] + report["outcomes"]["decided_by_trusted"] == 1
    assert report["request_status"] == {"agreed": 1, "resolved": 1, "no_answer": 0}
    # The provider that answered put its reveal on record five minutes before the deadline: its counterparty
    # never revealed, so the job could not be settled before then.
    (post,) = report["evidence_posts"]
    assert post["ok"] and post["function"] == "postReveal" and post["tx_hash"] in [tx["hash"] for tx in world.node.sent]
    assert any(t["function"] == "postReveal" and t["status"] == "sent" for t in report["transactions"])
    assert "wait for their reveal deadline" in capsys.readouterr().out


def test_ephemeral_keys_simulate_without_any_keystore(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    assert world.run(keys=False, prompts=("all agree", "trusted decides")) == 0
    report = world.report()
    assert world.node.sent == [] and report["reconciliation"]["exact"]
    notes = " ".join(report["not_simulated"])
    assert "made up for this process" in notes and "inside the simulation (impersonated)" in notes
    assert world.run("--send", keys=False) == 1  # never together
    assert "cannot be combined with --send" in capsys.readouterr().err and world.node.sent == []


@pytest.mark.parametrize("send", [(), ("--send",)])
def test_any_chain_but_tempo_testnet_is_refused_before_a_key_is_read(tmp_path: Path, capsys: pytest.CaptureFixture[str], send: tuple[str, ...]) -> None:
    world = World(tmp_path, chain_id=4217)
    for keystore in world.keystores.iterdir():
        keystore.unlink()  # were a key read first, the error would be about the keystore
    assert world.run(*send) == 1
    assert "chain 42431" in capsys.readouterr().err
    assert world.node.methods == ["eth_chainId"] and world.node.sent == []


def test_a_deployment_record_for_another_chain_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    record = json.loads(world.deployment.read_text())
    for change in ({"chainId": 4217}, {"broadcast": False}):
        world.deployment.write_text(json.dumps(record | change))
        assert world.run("--send") == 1
    assert world.node.methods == [] and "refusing" in capsys.readouterr().err


def test_bad_inputs_stop_the_run_before_anything_is_sent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World(tmp_path)
    assert testnet_run.main(["--send", "--deployment", str(world.deployment)], rpc=world.node) == 2  # no accounts named
    world.password_file.write_text("not the password")
    assert world.run("--send") == 1
    error = capsys.readouterr().err
    assert "does not decrypt with the given password" in error and "not the password" not in error
    world.password_file.write_text(PASSWORD)
    with pytest.raises(RunError, match="not by a path"):
        load_keystores({"owner": "../vw-owner"}, world.keystores, world.password_file)
    # A caller that does not hold the deposit: with --send that is an error, and it comes before any transaction.
    world.node.state.balances[(OUSD, world.address["caller"])] = 10
    assert world.run("--send") == 1
    assert "fund the caller" in capsys.readouterr().err
    assert [tx["to"] for tx in world.node.sent] == [CONTRACT, CONTRACT]  # only the two allowlistings had gone out
    # An owner account that is not the contract owner cannot allowlist: nothing at all is sent.
    other = World(tmp_path / "other") if (tmp_path / "other").mkdir() is None else None
    assert other is not None
    other.node.owner = other.address["caller"]
    assert other.run("--send") == 1 and other.node.sent == []
    assert "not the contract owner" in capsys.readouterr().err


def test_the_backend_given_to_the_relayer_and_the_providers_cannot_send(tmp_path: Path) -> None:
    world = World(tmp_path)
    senders = dict(world.address)
    chain = Chain(world.node, send=False, senders=senders, accounts=world.keys)
    with pytest.raises(RunError, match="refused"):
        chain.backend_rpc("eth_sendRawTransaction", ["0x00"])
    with pytest.raises(RunError, match="refused"):
        chain.backend_rpc("eth_sendTransaction", [{}])
    with pytest.raises(RunError, match="not allowed to send"):
        chain._send("owner", "x", senders["owner"], CONTRACT, b"")
    assert chain._accounts == {}  # a simulation does not even keep the accounts
    # With --send, a key is only used for the account that must send.
    sending = Chain(world.node, send=True, senders=senders | {"owner": senders["caller"]}, accounts=world.keys)
    with pytest.raises(RunError, match="not the account"):
        sending._send("owner", "x", senders["caller"], CONTRACT, b"")
    assert world.node.sent == [] and "eth_sendRawTransaction" not in world.node.methods
    # ChainSettlement itself still has nothing that signs or sends.
    assert not [name for name in dir(ChainSettlement) if any(part in name for part in ("send_", "sign", "broadcast", "raw_transaction"))]
