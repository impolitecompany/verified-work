#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Dry-run tools/e2e.sh against Tempo's own node without sending anything.

e2e.sh cannot be run for real without funded keystores, so this harness checks as much of it as
possible read-only:

  1. `eth_simulateV1` on the node: deploy WorkSettlement inside the simulation, fund a throwaway caller
     from an existing OUSD holder inside the simulation, open the MPP channel exactly as e2e.sh does.
     The simulated receipt of the open is written to a file.
  2. Run e2e.sh in its offline mode (E2E_OFFLINE_DIR): it parses that receipt, builds its EIP-712
     typed-data files, has them signed by this file (`sign` sub-command, throwaway keys, hashing the
     JSON exactly as a wallet would), ABI-encodes every transaction with `cast calldata`, and writes
     the transactions to a file instead of sending them.
  3. `eth_simulateV1` again: the same setup followed by e2e.sh's own transactions, byte for byte.
     Every transaction must succeed and the credits and balances must equal what e2e.sh expects.

Not covered: `cast wallet sign` with a real keystore, `cast send` itself, fee-token selection, and the
script's read-backs and assertions after each real transaction.

Usage (from settlement/, after `forge build`): python tools/e2e_verify.py [testnet] [--batch N]
With `--batch N` the script's batch mode (N + 3 agreed jobs, see e2e.sh) is checked the same way.
Without it, the outcome, flags, mid payment and flat fee of the two JobSettled events are checked as well:
job 1 mid-decided, job 2 escalated past a mid answer that matched neither low-cost answer. The simulated
contract has a flat fee set, so the script's expected amounts include it.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import rlp
from eth_abi import encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tempo_sim import CALLER, FEE_BPS, FLAT_FEE, HOLDER, MP, NETWORKS, OUSD, OWNER, PA, PB, RESERVE, ROOT, TP, ZERO_ADDR, Rpc, call_data, sel  # noqa: E402

ROLES = {"OWNER": OWNER, "CALLER": CALLER, "A": PA, "B": PB, "MID": MP, "TRUSTED": TP}


def sign_main(role, path):
    message = encode_typed_data(full_message=json.load(open(path)))
    print("0x" + bytes(Account.sign_message(message, ROLES[role].key).signature).hex())


def main():
    args = sys.argv[1:]
    batch = []
    if "--batch" in args:
        i = args.index("--batch")
        batch = ["--batch", str(int(args[i + 1]))]
        del args[i:i + 2]
    net = args[0] if args else "testnet"
    url, chain_id = NETWORKS[net]
    if chain_id != 42431:
        raise SystemExit("e2e.sh is for Tempo testnet only")
    rpc = Rpc(url)
    now = int(rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
    art = json.load(open(ROOT / "out/WorkSettlement.sol/WorkSettlement.json"))
    proxy_art = json.load(open(ROOT / "out/ERC1967Proxy.sol/ERC1967Proxy.json"))
    nonce = int(rpc("eth_getTransactionCount", [OWNER.address, "latest"]), 16)
    impl = to_checksum_address(keccak(rlp.encode([bytes.fromhex(OWNER.address[2:]), nonce]))[12:])
    proxy = to_checksum_address(keccak(rlp.encode([bytes.fromhex(OWNER.address[2:]), nonce + 1]))[12:])
    init = sel("initialize(address,address,uint256,uint256)") + encode(
        ["address", "address", "uint256", "uint256"], [OWNER.address, OWNER.address, FEE_BPS, 3600]
    )
    token = to_checksum_address(OUSD)
    deposit, salt = 1_000_000, keccak(text="e2e-verify-salt")
    pin = {"gas": hex(2_000_000), "maxFeePerGas": hex(100 * 10**9), "maxPriorityFeePerGas": hex(10**9)}
    setup = [
        {"from": HOLDER, "to": OUSD, "input": call_data("transfer(address,uint256)", ["address", "uint256"], [CALLER.address, 5_000_000])},
        {"from": OWNER.address, "input": art["bytecode"]["object"]},
        {"from": OWNER.address, "input": proxy_art["bytecode"]["object"] + encode(["address", "bytes"], [impl, init]).hex()},
        {"from": OWNER.address, "to": proxy, "input": call_data("setTokenAllowed(address,bool)", ["address", "bool"], [token, True])},
        {"from": OWNER.address, "to": proxy, "input": call_data("setTrustedProvider(address,bool)", ["address", "bool"], [TP.address, True])},
        {"from": OWNER.address, "to": proxy, "input": call_data("setMidProvider(address,bool)", ["address", "bool"], [MP.address, True])},
        # A flat fee is set, so that the script's expected amounts are checked with one.
        {"from": OWNER.address, "to": proxy, "input": call_data("setFlatFee(uint256)", ["uint256"], [FLAT_FEE])},
        dict(
            {"from": CALLER.address, "to": RESERVE, "input": call_data(
                "open(address,address,address,uint96,bytes32,address)",
                ["address", "address", "address", "uint96", "bytes32", "address"],
                [proxy, ZERO_ADDR, token, deposit, salt, ZERO_ADDR],
            )},
            **pin,
        ),
    ]

    def simulate(calls):
        res = rpc("eth_simulateV1", [{"blockStateCalls": [{"calls": [c]} for c in calls], "validation": False}, "latest"], timeout=180)
        return [b["calls"][0] for b in res]

    first = simulate(setup)
    assert all(int(c["status"], 16) == 1 for c in first), [c.get("error") for c in first]

    with tempfile.TemporaryDirectory() as tmp:
        receipt = Path(tmp) / "open-receipt.json"
        json.dump({"status": "0x1", "gasUsed": first[-1]["gasUsed"], "transactionHash": "0x" + "00" * 32, "logs": first[-1]["logs"]}, open(receipt, "w"))
        out = Path(tmp) / "offline"
        env = dict(
            os.environ,
            E2E_OFFLINE_DIR=str(out),
            E2E_SIGN_CMD=f"{sys.executable} {Path(__file__).resolve()} sign",
            E2E_OPEN_RECEIPT=str(receipt),
            E2E_OPEN_SALT="0x" + salt.hex(),
            E2E_NOW=str(now),
            E2E_FEE_BPS=str(FEE_BPS),
            E2E_FLAT_FEE=str(FLAT_FEE),
            **{f"E2E_ADDR_{role}": acct.address for role, acct in ROLES.items()},
        )
        run = subprocess.run(
            ["bash", str(ROOT / "tools/e2e.sh"), "--settlement", proxy, *batch], env=env, capture_output=True, text=True, timeout=900
        )
        print(run.stdout[-1500:])
        if run.returncode != 0:
            raise SystemExit("e2e.sh offline run failed:\n" + run.stderr[-3000:])
        txs = [json.loads(line) for line in open(out / "txs.jsonl")]
        expected = json.load(open(out / "expected.json"))

    # The open in txs is replaced by the pinned one from the setup (same call data is asserted).
    assert all("open MPP channel" not in t["label"] for t in txs), "offline mode must not re-send the open"
    views = [
        ("credit A", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, PA.address])),
        ("credit B", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, PB.address])),
        ("credit mid", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, MP.address])),
        ("balance mid", OUSD, call_data("balanceOf(address)", ["address"], [MP.address])),
        ("credit trusted", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, TP.address])),
        ("credit caller", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, CALLER.address])),
        ("credit treasury", proxy, call_data("creditOf(address,address)", ["address", "address"], [token, OWNER.address])),
        ("balance A", OUSD, call_data("balanceOf(address)", ["address"], [PA.address])),
        ("balance B", OUSD, call_data("balanceOf(address)", ["address"], [PB.address])),
        ("balance trusted", OUSD, call_data("balanceOf(address)", ["address"], [TP.address])),
        ("balance caller", OUSD, call_data("balanceOf(address)", ["address"], [CALLER.address])),
        ("balance settlement", OUSD, call_data("balanceOf(address)", ["address"], [proxy])),
        ("channel state", RESERVE, call_data("getChannelState(bytes32)", ["bytes32"], [bytes.fromhex(expected["channelId"][2:])])),
    ]
    calls = setup + [{"from": t["from"], "to": t["to"], "input": t["data"]} for t in txs] + [
        {"from": OWNER.address, "to": to, "input": data} for _, to, data in views
    ]
    res = simulate(calls)
    ok = True
    print(f"{'gas':>10}  e2e.sh transaction, simulated on {net} (first transaction of each new account includes about 250k for account creation)")
    for t, c in zip(txs, res[len(setup):]):
        good = int(c["status"], 16) == 1
        ok &= good
        print(f"{int(c['gasUsed'], 16):>10}  {t['label']}" + ("" if good else f"   FAILED {c.get('error')}"))
    if batch:
        gas = {t["label"]: int(c["gasUsed"], 16) for t, c in zip(txs, res[len(setup):])}
        single = next(g for label, g in gas.items() if "STEADY-STATE SINGLE" in label)
        one = next(g for label, g in gas.items() if "settleBatch (1 agreed" in label)
        many = next(g for label, g in gas.items() if f"settleBatch ({batch[1]} agreed" in label)
        print(f"steady single settle {single}; settleBatch 1: {one}; settleBatch {batch[1]}: {many}; marginal per job {(many - one) // (int(batch[1]) - 1)}")
    v = {name: int(c["returnData"], 16) for (name, _, _), c in zip(views, res[len(setup) + len(txs):])}
    tol = 20_000
    checks = {
        "credit A == 0 after its withdrawal": v["credit A"] == 0,
        "credit B == 0": v["credit B"] == 0,
        "credit mid == 0": v["credit mid"] == 0,
        "mid received what e2e.sh expects (minus gas fees)": max(0, int(expected["earnMid"]) - tol) <= v["balance mid"] <= int(expected["earnMid"]),
        "credit trusted == 0": v["credit trusted"] == 0,
        "credit caller == 0": v["credit caller"] == 0,
        "treasury credit == expected fee": v["credit treasury"] == int(expected["fee"]),
        "settlement token balance == treasury credit": v["balance settlement"] == v["credit treasury"],
        "A received what e2e.sh expects (minus gas fees)": int(expected["earnA"]) - tol <= v["balance A"] <= int(expected["earnA"]),
        "B received what e2e.sh expects (minus gas fees)": max(0, int(expected["earnB"]) - tol) <= v["balance B"] <= int(expected["earnB"]),
        "trusted received what e2e.sh expects (minus gas fees)": int(expected["earnTrusted"]) - tol <= v["balance trusted"] <= int(expected["earnTrusted"]),
        "caller is down exactly the charges (minus gas fees)": 5_000_000 - int(expected["charged"]) - tol <= v["balance caller"] <= 5_000_000 - int(expected["charged"]),
        "channel closed": v["channel state"] == 0,
    }
    if not batch:
        # The two JobSettled events of the pullAndSettleBatch transaction.
        topic = "0x" + keccak(text="JobSettled(bytes32,address,address,address,address,address,address,bytes32,bytes32,bytes32,uint256,uint256,uint256)").hex()
        settle_tx = next(c for t, c in zip(txs, res[len(setup):]) if "pullAndSettleBatch" in t["label"])
        events = {l["topics"][1]: bytes.fromhex(l["data"][2:]) for l in settle_tx["logs"] if l["topics"][0] == topic}

        def word(job, i):
            return int.from_bytes(events[expected[job]][32 * i:32 * i + 32], "big")

        mid_word = int(MP.address, 16)
        checks.update({
            "two JobSettled events": len(events) == 2,
            "job 1 names the mid provider": word("jobKey1", 3) == mid_word,
            "job 1 outcome is MidDecided (3)": word("jobKey1", 8) & 0xFF == 3,
            "job 1 flags: both revealed, A matched, mid carried and matched (55)": (word("jobKey1", 8) >> 8) & 0xFF == 55,
            "job 1 pays the mid provider": word("jobKey1", 9) == int(expected["earnMid"]) > 0,
            "job 1 pays no trusted provider": (word("jobKey1", 8) >> 136) & ((1 << 60) - 1) == 0,
            "job 2 outcome is Escalated (1)": word("jobKey2", 8) & 0xFF == 1,
            "job 2 flags: both revealed, A matched, mid carried, not matched (23)": (word("jobKey2", 8) >> 8) & 0xFF == 23,
            "job 2 pays the mid provider nothing": word("jobKey2", 9) == 0,
            "both jobs carry the flat fee in the event": word("jobKey1", 10) == word("jobKey2", 10) == FLAT_FEE,
            "the fees of the two events sum to the treasury's credit": (word("jobKey1", 8) >> 196) + (word("jobKey2", 8) >> 196) == int(expected["fee"]),
            "job 2 pays the trusted provider": (word("jobKey2", 8) >> 136) & ((1 << 60) - 1) == int(expected["earnTrusted"]),
        })
    for name, good in checks.items():
        print(("  ok   " if good else "  FAIL ") + name)
        ok &= good
    print("values", v, "expected", expected)
    if not ok:
        raise SystemExit("e2e dry run FAILED")
    print("e2e dry run passed: every transaction built by e2e.sh executes on the node with the expected result")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "sign":
        sign_main(sys.argv[2], sys.argv[3])
    else:
        main()
