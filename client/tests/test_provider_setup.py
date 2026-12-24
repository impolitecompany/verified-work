"""The commands around `serve`: init, probe, the endpoint check before registering, earnings and withdraw,
and how a provider reads settlements from a node that limits log queries. No network, nothing is sent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from vw_client.provider_cli import build_node, main
from vw_client.provider_protocol import PROTOCOL
from vw_client.provider_server import ModelFailure, ModelReply, OpenAICompatibleAccess, create_provider_app
from vw_client.provider_setup import PROBES, SetupError, check_endpoint, init, load_config, probe, usd_units, withdraw
from vw_client.settlement import LocalSigner, from_hex, to_hex
from vw_client.settlement_backend import ChainSettlement, RpcError, selector

CONTRACT, TOKEN = "0x" + "aa" * 20, "0x20c000000000000000000000b9537d11c60e8b50"
INFO = {
    "chain_id": 42431, "settlement": CONTRACT, "token": TOKEN, "fee_bps": 200, "task_classes": ["default"],
    "provider_protocol": PROTOCOL,
}  # fmt: skip


class Node:
    """A scripted JSON-RPC node that, like the public ones, refuses log queries over 100,000 blocks."""

    def __init__(self, chain_id: int = 42431, credit: int = 5_000, wallet: int = 10_000) -> None:
        self.chain_id, self.credit, self.wallet = chain_id, credit, wallet
        self.sent: list[str] = []
        self.queries: list[dict[str, Any]] = []
        self.logs_down = self.refuses = False

    def __call__(self, method: str, params: list[Any]) -> Any:
        if method == "eth_call":
            head = from_hex(params[0]["data"])[:4]
            known = {
                selector("creditOf(address,address)"): self.credit, selector("balanceOf(address)"): self.wallet,
                selector("withdraw(address,uint256,address)"): 0, selector("trustedWindow()"): 3_600,
            }  # fmt: skip
            return "0x" + known[head].to_bytes(32, "big").hex()
        if method == "eth_getLogs":
            self.queries.append(params[0])
            if self.logs_down or int(params[0]["toBlock"], 16) - int(params[0]["fromBlock"], 16) > 100_000:
                raise RpcError("query exceeds max block range 100000", None)
            return []
        if method == "eth_sendRawTransaction" and self.refuses:
            raise RpcError("insufficient funds", None)
        if method == "eth_sendRawTransaction":
            self.sent.append(params[0])
            return "0x" + "77" * 32
        return {
            "eth_chainId": hex(self.chain_id), "eth_blockNumber": hex(36_000_000), "eth_estimateGas": hex(300_000),
            "eth_getBlockByNumber": {"baseFeePerGas": hex(600_000_000)}, "eth_maxPriorityFeePerGas": "0x0",
            "eth_getTransactionCount": "0x0", "eth_getTransactionReceipt": {"status": "0x1"},
        }[method]  # fmt: skip


def made(tmp_path: Path, info: dict[str, Any] = INFO, **changes: Any) -> tuple[Path, Path, str]:
    http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=info)))
    values: dict[str, Any] = {
        "api": "https://api.example/", "name": "Zed Compute", "model": "qwen2.5:1.5b", "base_url": "http://127.0.0.1:11434/v1", "family": "qwen",
        "price_usd": "0.0005", "public_endpoint": "https://me.example/", "http": http,
    }  # fmt: skip
    return init(tmp_path, **(values | changes))


def test_the_name_given_to_init_is_what_the_endpoint_says(tmp_path: Path) -> None:
    config, env = load_config(made(tmp_path)[0], {})
    info = build_node(config, env).info()
    assert (info.name, info.model) == ("Zed Compute", "qwen2.5:1.5b")
    assert type(info).from_json(info.to_json()) == info
    old = {key: value for key, value in info.to_json().items() if key not in ("name", "model")}
    assert type(info).from_json(old).name == ""  # a provider from before names
    for bad in (" ", "x" * 41):
        with pytest.raises(SetupError, match="--name"):
            made(tmp_path / "other", name=bad)


def test_init_writes_a_config_that_serves_a_keyless_model_at_the_asked_price(tmp_path: Path) -> None:
    config_file, secrets_file, address = made(tmp_path)
    assert secrets_file.stat().st_mode & 0o777 == 0o600
    held = json.loads(secrets_file.read_text())
    assert not any(value in config_file.read_text() for value in held.values())
    config, env = load_config(config_file, {})
    node = build_node(config, env, rpc=Node())
    assert to_hex(node.address) == address and node.roles == ("low_cost",) and node.family == "qwen"
    assert node.bid.price("default") == 500  # a model that costs nothing per token is not given away
    # A restart keeps the token its registration carried, so the market can still reach it.
    assert build_node(config, env, rpc=Node()).access_token == node.access_token
    with pytest.raises(SetupError, match="left as it is"):
        made(tmp_path)
    assert json.loads(secrets_file.read_text()) == held


def test_init_explains_a_wrong_market_and_a_wrong_price(tmp_path: Path) -> None:
    with pytest.raises(SetupError, match="did not describe a market"):
        made(tmp_path, {"hello": 1})
    with pytest.raises(SetupError, match="latest version"):
        made(tmp_path, INFO | {"provider_protocol": "vw-provider/9"})
    for price in ("0", "-1", "a lot", "0.0000001", "NaN"):
        with pytest.raises(SetupError):
            made(tmp_path, price_usd=price)
    assert list(tmp_path.iterdir()) == [] and usd_units("0.0005") == 500


def test_the_environment_wins_over_the_secrets_file_and_a_readable_file_is_refused(tmp_path: Path) -> None:
    config_file, secrets_file, _ = made(tmp_path)
    assert load_config(config_file, {"VW_PROVIDER_KEY": "other"})[1]["VW_PROVIDER_KEY"] == "other"
    secrets_file.chmod(0o644)
    with pytest.raises(SetupError, match="chmod 600"):
        load_config(config_file, {})


def test_a_model_without_a_key_gets_no_authorization_header() -> None:
    seen = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ANSWER: 42"}}]})

    http = httpx.Client(transport=httpx.MockTransport(reply))
    for key in ("", "sk"):
        access = OpenAICompatibleAccess(
            base_url="http://m/v1", api_key=key, model="m", in_nano_per_mtok=0, out_nano_per_mtok=0, http=http
        )
        assert access.answer("q", "default").text == "42"
    assert seen == [None, "Bearer sk"]


def test_a_bare_answer_counts_only_where_the_config_allows_it() -> None:
    def ask(text: str, bare: bool) -> str:
        body = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
        http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)))
        access = OpenAICompatibleAccess(
            base_url="http://m/v1", api_key="", model="m", in_nano_per_mtok=0, out_nano_per_mtok=0, http=http, bare=bare
        )
        return access.answer("q", "default").text

    assert ask("42", True) == "42" and ask("ANSWER: 7", True) == "7"
    for text, bare in (("42", False), ("I cannot help with that request.", True), ("The total is 45.00.", True)):
        with pytest.raises(ModelFailure):
            ask(text, bare)


def test_probe_reports_wrong_missing_and_slow_answers() -> None:
    answers = dict(PROBES)

    class Model:
        def __init__(self, wrong: int, broken: bool = False) -> None:
            self.wrong, self.broken = wrong, broken

        def answer(self, prompt: str, task_class: str) -> ModelReply:
            if self.broken:
                raise ModelFailure("upstream call failed: ConnectError")
            self.wrong -= 1
            return ModelReply("nonsense" if self.wrong >= 0 else answers[prompt], 0)

    lines: list[str] = []
    assert probe(Model(0), lines.append) and probe(Model(1), lines.append)
    assert not probe(Model(2), lines.append) and any("WRONG" in line for line in lines)
    assert not probe(Model(0, broken=True), lines.append) and any("ConnectError" in line for line in lines)
    ticks = iter(range(0, 1_000, 7))
    assert probe(Model(0), lines.append, clock=lambda: float(next(ticks))) and lines[-1].startswith("slow")


def test_the_endpoint_check_names_each_way_an_endpoint_can_be_wrong(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    config, env = load_config(made(tmp_path)[0], {})
    node = build_node(config, env, rpc=Node())
    info, served = node.info().to_json(), TestClient(create_provider_app(node), base_url="https://me.example")
    check_endpoint("https://me.example", info, node.access_token, "default", served)
    with pytest.raises(SetupError, match="https URL"):
        check_endpoint("http://me.example", info, node.access_token, "default", served)
    with pytest.raises(SetupError, match="address differ"):
        check_endpoint("https://me.example", info | {"address": "0x" + "01" * 20}, node.access_token, "default", served)
    with pytest.raises(SetupError, match="another access token"):
        check_endpoint("https://me.example", info, "x" * 32, "default", served)

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    for reply, reason in ((broken, "is `serve` running"), (lambda _: httpx.Response(502, text="bad gateway"), "answered 502")):
        with pytest.raises(SetupError, match=reason):
            check_endpoint(
                "https://me.example", info, node.access_token, "default", httpx.Client(transport=httpx.MockTransport(reply))
            )


SIGNER = LocalSigner("0x" + "11" * 32)
HOME = "0x" + "22" * 20


def take(rpc: Node, amount: int | None = None, send: bool = True, to: str = HOME) -> tuple[str | None, list[str]]:
    lines: list[str] = []
    reader = ChainSettlement(rpc, from_hex(CONTRACT, 20))
    return withdraw(rpc, reader, SIGNER, from_hex(TOKEN, 20), to, amount, send, lines.append, lambda _: None), lines


def test_withdraw_sends_only_when_told_to_and_pays_its_fee_in_the_token() -> None:
    import rlp

    rpc = Node()
    tx_hash, lines = take(rpc, send=False)
    assert tx_hash is None and rpc.sent == [] and "$0.004999 of $0.005000" in lines[0]
    assert take(rpc)[0] == "0x" + "77" * 32 and len(rpc.sent) == 1
    raw = from_hex(rpc.sent[0])
    fields = rlp.decode(raw[1:])
    to, _, data = fields[4][0]
    assert raw[0] == 0x76 and int.from_bytes(fields[0], "big") == 42431 and to == from_hex(CONTRACT, 20)
    assert data[:4] == selector("withdraw(address,uint256,address)") and int.from_bytes(data[36:68], "big") == 4_999
    assert data[80:100] == from_hex(HOME, 20) and from_hex(TOKEN, 20) in fields


def test_withdraw_refuses_before_signing() -> None:
    for rpc, amount, to, reason in (
        (Node(credit=1), None, HOME, "nothing to withdraw"),
        (Node(), 5_001, HOME, "nothing to withdraw"),
        (Node(), None, "0x" + "00" * 20, "--to must be"),
        (Node(), None, "me.eth", "--to must be"),
        (Node(wallet=0), None, HOME, "for the fee"),
    ):
        with pytest.raises(SetupError, match=reason):
            take(rpc, amount, to=to)
        assert rpc.sent == []


def test_a_transaction_the_node_refuses_is_reported_as_not_withdrawn() -> None:
    rpc = Node()
    rpc.refuses = True
    with pytest.raises(SetupError, match="nothing was withdrawn: insufficient funds"):
        take(rpc)


def test_a_settlement_is_looked_up_within_what_a_public_node_allows(tmp_path: Path) -> None:
    config, env = load_config(made(tmp_path)[0], {})
    rpc = Node()
    node = build_node(config, env, rpc=rpc)
    assert node._outcome(b"\x01" * 32) == (None, True)
    (query,) = rpc.queries
    assert int(query["toBlock"], 16) == 36_000_000 and int(query["fromBlock"], 16) == 36_000_000 - 99_000
    rpc.logs_down = True
    assert node._outcome(b"\x01" * 32) == (None, False)


def test_the_command_prints_an_error_and_not_a_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["earnings", "--config", str(tmp_path / "none.json")], {}) == 2
    assert "error:" in capsys.readouterr().err
