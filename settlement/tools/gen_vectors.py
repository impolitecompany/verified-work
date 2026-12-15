#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Write vectors.json: EIP-712 typed data, digests and signatures of every WorkSettlement message.

Signed with the first five well-known anvil / hardhat development keys (public test keys, never to be
used for anything of value). test/Vectors.t.sol checks the file against the contract.

Usage (from settlement/): python tools/gen_vectors.py   (needs eth-account)
"""
import json
import sys
from pathlib import Path

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tempo_sim import ROOT, Signer  # noqa: E402

KEYS = {
    "caller": "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    "providerA": "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
    "providerB": "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
    "trusted": "0x7c852118294e51e653712a81e05800f5ef2ec3bb1ea8a4c8b9cf5d05b0a94d1f",
    "stranger": "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a",
}
CHAIN_ID = 31337
CONTRACT = "0x00000000000000000000000000000000005E771E"
TOKEN = "0x20C0000000000000000000006A37dA5c996874bE"
DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
TYPES = {
    "JobAuthorization": [
        ("caller", "address"), ("nonce", "uint256"), ("token", "address"), ("providerA", "address"),
        ("providerB", "address"), ("trustedProvider", "address"), ("taskClass", "bytes32"), ("specHash", "bytes32"),
        ("maxPriceA", "uint256"), ("maxPriceB", "uint256"), ("maxPriceTrusted", "uint256"), ("maxFeeBps", "uint256"),
        ("budget", "uint256"), ("revealDeadline", "uint256"), ("expiry", "uint256"),
    ],
    "ProviderCommit": [("jobKey", "bytes32"), ("provider", "address"), ("price", "uint256"), ("commitment", "bytes32")],
    "ProviderReveal": [
        ("jobKey", "bytes32"), ("provider", "address"), ("price", "uint256"), ("answerHash", "bytes32"),
        ("salt", "bytes32"), ("counterpartyCommitment", "bytes32"),
    ],
    "TrustedAnswer": [
        ("jobKey", "bytes32"), ("price", "uint256"), ("commitmentA", "bytes32"), ("commitmentB", "bytes32"),
        ("answerHash", "bytes32"),
    ],
}


def hx(b):
    return "0x" + b.hex()


def typed(primary, message):
    return {
        "types": {"EIP712Domain": DOMAIN_TYPE, primary: [{"name": n, "type": t} for n, t in TYPES[primary]]},
        "primaryType": primary,
        "domain": {"name": "WorkSettlement", "version": "1", "chainId": CHAIN_ID, "verifyingContract": CONTRACT},
        "message": message,
    }


def entry(primary, message, who, expected_digest):
    data = typed(primary, message)
    signable = encode_typed_data(full_message=data)
    signed = Account.sign_message(signable, KEYS[who])
    digest = keccak(b"\x19\x01" + signable.header + signable.body)
    assert digest == expected_digest, primary  # the wallet-style hash equals the contract-style hash
    return {"signer": Account.from_key(KEYS[who]).address, "typedData": data, "digest": hx(digest), "signature": hx(bytes(signed.signature))}


def main():
    acct = {k: Account.from_key(v).address for k, v in KEYS.items()}
    s = Signer(CHAIN_ID, CONTRACT)
    price_a, price_b, price_t = 10_000, 12_345, 100_000
    auth = (
        acct["caller"], 7, TOKEN, acct["providerA"], acct["providerB"], acct["trusted"],
        b"arith".ljust(32, b"\0"), keccak(text="spec-7"), price_a, price_b, price_t, 200, 123_568, 2_000_000_000, 2_000_086_400,
    )
    names = [n for n, _ in TYPES["JobAuthorization"]]
    auth_msg = {n: (hx(v) if isinstance(v, bytes) else (str(v) if isinstance(v, int) else v)) for n, v in zip(names, auth)}
    jk = s.job_key(auth)
    h_a, h_b, h_t = keccak(text="95095"), keccak(text="101"), keccak(text="95095")
    salt_a, salt_b = keccak(text="salt A"), keccak(text="salt B")
    c_a = s.commitment(jk, acct["providerA"], h_a, salt_a)
    c_b = s.commitment(jk, acct["providerB"], h_b, salt_b)
    out = {
        "note": "Test vectors for WorkSettlement. Keys are the public anvil development keys 0..4. An escalated job: A answers 95095, B answers 101, the trusted provider answers 95095.",
        "chainId": CHAIN_ID,
        "verifyingContract": CONTRACT,
        "domainSeparator": hx(s.domain),
        "accounts": acct,
        "jobKey": hx(jk),
        "answerHashA": hx(h_a), "answerHashB": hx(h_b), "answerHashTrusted": hx(h_t),
        "saltA": hx(salt_a), "saltB": hx(salt_b),
        "commitmentA": hx(c_a), "commitmentB": hx(c_b),
        "priceA": price_a, "priceB": price_b, "priceTrusted": price_t,
        "authorization": entry("JobAuthorization", auth_msg, "caller", s.digest(jk)),
        "commitA": entry("ProviderCommit", {"jobKey": hx(jk), "provider": acct["providerA"], "price": str(price_a), "commitment": hx(c_a)}, "providerA", s.commit_digest(jk, acct["providerA"], price_a, c_a)),
        "commitB": entry("ProviderCommit", {"jobKey": hx(jk), "provider": acct["providerB"], "price": str(price_b), "commitment": hx(c_b)}, "providerB", s.commit_digest(jk, acct["providerB"], price_b, c_b)),
        "revealA": entry("ProviderReveal", {"jobKey": hx(jk), "provider": acct["providerA"], "price": str(price_a), "answerHash": hx(h_a), "salt": hx(salt_a), "counterpartyCommitment": hx(c_b)}, "providerA", s.reveal_digest(jk, acct["providerA"], price_a, h_a, salt_a, c_b)),
        "revealB": entry("ProviderReveal", {"jobKey": hx(jk), "provider": acct["providerB"], "price": str(price_b), "answerHash": hx(h_b), "salt": hx(salt_b), "counterpartyCommitment": hx(c_a)}, "providerB", s.reveal_digest(jk, acct["providerB"], price_b, h_b, salt_b, c_a)),
        "trustedAnswer": entry("TrustedAnswer", {"jobKey": hx(jk), "price": str(price_t), "commitmentA": hx(c_a), "commitmentB": hx(c_b), "answerHash": hx(h_t)}, "trusted", s.trusted_digest(jk, price_t, c_a, c_b, h_t)),
        "expected": {"outcome": "Escalated", "flags": 7, "paidA": 9_900, "paidB": 0, "paidTrusted": 99_000, "fee": 2_200, "callerCharged": 111_100},
    }
    json.dump(out, open(ROOT / "vectors.json", "w"), indent=2)
    print("wrote", ROOT / "vectors.json")


if __name__ == "__main__":
    main()
