"""Local Anvil integration only. Run with client[market] after a Foundry build."""

import json
import secrets
import socket
import subprocess
import time
from pathlib import Path

import httpx
from eth_abi import encode
from vw_client.agent_auction import Endpoint, Offer, Scope, Turn
from vw_client.canonical import keccak256
from vw_client.delivery import Bid, Escrow, Request, select
from vw_client.settlement import from_hex, to_hex
from vw_client.signers import LocalSigner


def code(name):
    path = Path(__file__).resolve().parents[1] / "out" / f"{name}.sol" / f"{name}.json"
    return from_hex(json.loads(path.read_text())["bytecode"]["object"])


def call(name, types, args):
    return keccak256((name + "(" + ",".join(types) + ")").encode())[:4] + encode(
        types, args
    )


def simulate(client):
    def rpc(method, *args):
        response = client.post(
            "/", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": args}
        ).json()
        if "error" in response:
            raise RuntimeError(response["error"])
        return response["result"]

    assert int(rpc("eth_chainId"), 16) == 31337
    owner = rpc("eth_accounts")[0]
    gas = {}

    def send(label, payload, to=None):
        tx = {"from": owner, "data": to_hex(payload), "gas": hex(6000000)}
        if to:
            tx["to"] = to
        txid = rpc("eth_sendTransaction", tx)
        for _ in range(100):
            receipt = rpc("eth_getTransactionReceipt", txid)
            if receipt is not None:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("missing local receipt")
        assert receipt["status"] == "0x1", label
        gas[label] = int(receipt["gasUsed"], 16)
        return receipt["contractAddress"]

    providers = [LocalSigner(secrets.token_bytes(32)) for _ in range(2)]
    checker = LocalSigner(secrets.token_bytes(32))
    reviewer = LocalSigner(secrets.token_bytes(32))
    asset = send("mock", code("MockTIP20"))
    addr = send(
        "deploy",
        code("DeliveryEscrow")
        + encode(["address"] * 4, [asset, owner, checker.address, reviewer.address]),
    )
    escrow = Escrow(31337, from_hex(addr))
    now = int(rpc("eth_getBlockByNumber", "latest", False)["timestamp"], 16)
    request = Request(b"r" * 32, b"j" * 32, b"s" * 32, now + 120)
    scope = Scope("local", to_hex(request.run), "policy-1")
    turn = Turn(scope, now * 1000, 10000, 3000, 30000, 30000, 10000, 42)
    send("mint", call("mint", ["address", "uint256"], [owner, 10000]), asset)
    send("approve", call("approve", ["address", "uint256"], [addr, 10000]), asset)
    send("fund", call("fund", ["bytes32", "uint128"], [request.run, 10000]), addr)
    offers = []
    for i, signer in enumerate(providers):
        offer = Offer(
            Endpoint(str(i), to_hex(signer.address), "v1"),
            f"quote-{i}",
            scope.policy,
            (now + 60) * 1000,
            (300, 420)[i],
            200,
            800,
            9000,
            (5000, 8000)[i],
            750,
            True,
            True,
        )
        bid = Bid(request, offer)
        offers.append((bid, signer.sign_digest(bid.digest(escrow))))
    decision = select(escrow, request, turn, offers, finality_ms=500)
    assert decision.choice and decision.choice.endpoint == offers[1][0].offer.endpoint
    index = next(
        i
        for i, (bid, _) in enumerate(offers)
        if bid.offer.endpoint == decision.choice.endpoint
    )
    winner, signature = offers[index]
    send(
        "reserve",
        call(
            "reserve",
            ["(bytes32,bytes32,bytes32,address,uint128,uint64,uint64)", "bytes"],
            [winner.fields(), signature],
        ),
        addr,
    )
    # Simulated coworker dispatch. Require the selected reservation before invoking
    # even the local generator. Both suppliers have bid, only one sees the request.
    from eth_abi import decode

    state = from_hex(
        rpc(
            "eth_call",
            {"to": addr, "data": to_hex(call("runs", ["bytes32"], [request.run]))},
            "latest",
        )
    )
    assert decode(["uint128", "uint128", "bytes32", "bool"], state) == (
        10000,
        0,
        request.job,
        False,
    )
    calls = [0, 0]

    def generate(provider, topic):
        calls[provider] += 1
        return {"action": "review", "topic": topic}

    output = generate(index, "missing-order-id")
    assert calls == [0, 1]
    # The checker enforces only the explicit schema and action policy.
    assert set(output) == {"action", "topic"} and output["action"] in {
        "draft",
        "review",
    }
    result = keccak256(
        secrets.token_bytes(32) + json.dumps(output, sort_keys=True).encode()
    )
    delivery = escrow.delivery(winner.digest(escrow), result)
    send(
        "deliver",
        call(
            "deliver",
            ["bytes32"] * 3 + ["bytes", "bytes"],
            [
                request.run,
                request.job,
                result,
                providers[index].sign_digest(delivery),
                checker.sign_digest(escrow.approval(delivery)),
            ],
        ),
        addr,
    )
    send("close", call("close", ["bytes32"], [request.run]), addr)

    def read(target, fn, account):
        return int(
            rpc(
                "eth_call",
                {"to": target, "data": to_hex(call(fn, ["address"], [account]))},
                "latest",
            ),
            16,
        )

    assert [read(addr, "earned", p.address) for p in providers] == [0, 420]
    assert (
        read(asset, "balanceOf", owner) == 9580
        and read(asset, "balanceOf", addr) == 420
    )
    print(
        json.dumps(
            {
                "chain": 31337,
                "winner": 420,
                "loser": 0,
                "returned": 9580,
                "local_gas": gas,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    node = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--chain-id",
            "31337",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False
        ) as client:
            for _ in range(100):
                if node.poll() is not None:
                    raise RuntimeError("local node exited")
                try:
                    client.get("/")
                    break
                except httpx.ConnectError:
                    time.sleep(0.05)
            if node.poll() is not None:
                raise RuntimeError("local node exited")
            simulate(client)
    finally:
        node.terminate()
        node.wait(timeout=10)
