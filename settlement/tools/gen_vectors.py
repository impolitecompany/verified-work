#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Write vectors.json: EIP-712 typed data, digests and signatures of every WorkSettlement message.

Signed with the first six well-known anvil / hardhat development keys (public test keys, never to be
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
from tempo_sim import (  # noqa: E402
    AUTH_TYPEHASH, COMMIT_TYPEHASH, MID_TYPEHASH, REVEAL_TYPEHASH, ROOT, TRUSTED_TYPEHASH, Signer,
)

KEYS = {
    "caller": "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    "providerA": "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
    "providerB": "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
    "trusted": "0x7c852118294e51e653712a81e05800f5ef2ec3bb1ea8a4c8b9cf5d05b0a94d1f",
    "stranger": "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a",
    "mid": "0x8b3a350cf5c34c9194ca85829a2df0ec3153be0318b5e2d3348e872092edffba",
}
CHAIN_ID = 31337
CONTRACT = "0x00000000000000000000000000000000005E771E"
TOKEN = "0x20C0000000000000000000006A37dA5c996874bE"
ZERO_ADDR = "0x" + "00" * 20
DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
ANSWER_FIELDS = [
    ("jobKey", "bytes32"), ("price", "uint256"), ("commitmentA", "bytes32"), ("commitmentB", "bytes32"),
    ("answerHash", "bytes32"),
]
TYPES = {
    "JobAuthorization": [
        ("caller", "address"), ("nonce", "uint256"), ("token", "address"), ("providerA", "address"),
        ("providerB", "address"), ("midProvider", "address"), ("trustedProvider", "address"),
        ("taskClass", "bytes32"), ("specHash", "bytes32"), ("maxPriceA", "uint256"), ("maxPriceB", "uint256"),
        ("maxPriceMid", "uint256"), ("maxPriceTrusted", "uint256"), ("maxFeeBps", "uint256"),
        ("maxFlatFee", "uint256"), ("budget", "uint256"), ("revealDeadline", "uint256"), ("expiry", "uint256"),
    ],
    "ProviderCommit": [("jobKey", "bytes32"), ("provider", "address"), ("price", "uint256"), ("commitment", "bytes32")],
    "ProviderReveal": [
        ("jobKey", "bytes32"), ("provider", "address"), ("price", "uint256"), ("answerHash", "bytes32"),
        ("salt", "bytes32"), ("counterpartyCommitment", "bytes32"),
    ],
    "MidAnswer": ANSWER_FIELDS,
    "TrustedAnswer": ANSWER_FIELDS,
}
PRICE_A, PRICE_B, PRICE_M, PRICE_T, FEE_BPS = 10_000, 12_345, 30_000, 100_000, 200


def hx(b):
    return "0x" + b.hex()


def typed(primary, message):
    return {
        "types": {"EIP712Domain": DOMAIN_TYPE, primary: [{"name": n, "type": t} for n, t in TYPES[primary]]},
        "primaryType": primary,
        "domain": {"name": "WorkSettlement", "version": "3", "chainId": CHAIN_ID, "verifyingContract": CONTRACT},
        "message": message,
    }


def entry(primary, message, who, expected_digest):
    data = typed(primary, message)
    signable = encode_typed_data(full_message=data)
    signed = Account.sign_message(signable, KEYS[who])
    digest = keccak(b"\x19\x01" + signable.header + signable.body)
    assert digest == expected_digest, primary  # the wallet-style hash equals the contract-style hash
    return {"signer": Account.from_key(KEYS[who]).address, "typedData": data, "digest": hx(digest), "signature": hx(bytes(signed.signature))}


def job(s, acct, nonce, note, has_mid, answers, expected, flat_fee=0, max_flat_fee=10_000):
    """One job with every message signed. `answers`: decimal strings for A, B, mid, trusted; None for
    the mid or the trusted provider means it did not answer. `flat_fee`: the contract's flat fee when
    the job is settled (contract state, not part of any message); `max_flat_fee`: what the caller signs."""
    budget = 10_100 + 12_468 + 101_000 + (30_300 if has_mid else 0) + max_flat_fee
    auth = (
        acct["caller"], nonce, TOKEN, acct["providerA"], acct["providerB"], acct["mid"] if has_mid else ZERO_ADDR,
        acct["trusted"], b"arith".ljust(32, b"\0"), keccak(text=f"spec-{nonce}"),
        PRICE_A, PRICE_B, PRICE_M if has_mid else 0, PRICE_T, FEE_BPS, max_flat_fee, budget, 2_000_000_000, 2_000_086_400,
    )
    names = [n for n, _ in TYPES["JobAuthorization"]]
    auth_msg = {n: (hx(v) if isinstance(v, bytes) else (str(v) if isinstance(v, int) else v)) for n, v in zip(names, auth)}
    jk = s.job_key(auth)
    h_a, h_b = keccak(text=answers[0]), keccak(text=answers[1])
    salt_a, salt_b = keccak(text=f"salt A {nonce}"), keccak(text=f"salt B {nonce}")
    c_a = s.commitment(jk, acct["providerA"], h_a, salt_a)
    c_b = s.commitment(jk, acct["providerB"], h_b, salt_b)
    pa, pb = acct["providerA"], acct["providerB"]
    out = {
        "note": note,
        "contractFlatFee": flat_fee,
        "jobKey": hx(jk),
        "answers": {"A": answers[0], "B": answers[1], "mid": answers[2], "trusted": answers[3]},
        "answerHashA": hx(h_a), "answerHashB": hx(h_b),
        "saltA": hx(salt_a), "saltB": hx(salt_b),
        "commitmentA": hx(c_a), "commitmentB": hx(c_b),
        "priceA": PRICE_A, "priceB": PRICE_B,
        "hasMidAnswer": answers[2] is not None, "hasTrustedAnswer": answers[3] is not None,
        "authorization": entry("JobAuthorization", auth_msg, "caller", s.digest(jk)),
        "commitA": entry("ProviderCommit", {"jobKey": hx(jk), "provider": pa, "price": str(PRICE_A), "commitment": hx(c_a)}, "providerA", s.commit_digest(jk, pa, PRICE_A, c_a)),
        "commitB": entry("ProviderCommit", {"jobKey": hx(jk), "provider": pb, "price": str(PRICE_B), "commitment": hx(c_b)}, "providerB", s.commit_digest(jk, pb, PRICE_B, c_b)),
        "revealA": entry("ProviderReveal", {"jobKey": hx(jk), "provider": pa, "price": str(PRICE_A), "answerHash": hx(h_a), "salt": hx(salt_a), "counterpartyCommitment": hx(c_b)}, "providerA", s.reveal_digest(jk, pa, PRICE_A, h_a, salt_a, c_b)),
        "revealB": entry("ProviderReveal", {"jobKey": hx(jk), "provider": pb, "price": str(PRICE_B), "answerHash": hx(h_b), "salt": hx(salt_b), "counterpartyCommitment": hx(c_a)}, "providerB", s.reveal_digest(jk, pb, PRICE_B, h_b, salt_b, c_a)),
    }
    if answers[2] is not None:
        h_m = keccak(text=answers[2])
        out["priceMid"], out["answerHashMid"] = PRICE_M, hx(h_m)
        out["midAnswer"] = entry("MidAnswer", {"jobKey": hx(jk), "price": str(PRICE_M), "commitmentA": hx(c_a), "commitmentB": hx(c_b), "answerHash": hx(h_m)}, "mid", s.mid_digest(jk, PRICE_M, c_a, c_b, h_m))
    if answers[3] is not None:
        h_t = keccak(text=answers[3])
        out["priceTrusted"], out["answerHashTrusted"] = PRICE_T, hx(h_t)
        out["trustedAnswer"] = entry("TrustedAnswer", {"jobKey": hx(jk), "price": str(PRICE_T), "commitmentA": hx(c_a), "commitmentB": hx(c_b), "answerHash": hx(h_t)}, "trusted", s.trusted_digest(jk, PRICE_T, c_a, c_b, h_t))
    out["expected"] = expected
    return out


def main():
    acct = {k: Account.from_key(v).address for k, v in KEYS.items()}
    s = Signer(CHAIN_ID, CONTRACT)
    # Outcome values: 0 Agreed, 1 Escalated, 2 Unresolved, 3 MidDecided. Flags: 1 A revealed, 2 B revealed,
    # 4 A matched, 8 B matched, 16 mid answer carried, 32 mid matched.
    jobs = {
        "midDecided": job(
            s, acct, 7, "A answers 95095, B answers 101, the mid provider answers 95095 and decides. No trusted answer.",
            True, ("95095", "101", "95095", None),
            {"outcome": 3, "flags": 1 | 2 | 4 | 16 | 32, "paidA": 9_900, "paidB": 0, "paidMid": 29_700, "paidTrusted": 0, "fee": 800, "flatFee": 0, "callerCharged": 40_400},
        ),
        "escalatedPastMid": job(
            s, acct, 8, "A answers 95095, B answers 101, the mid provider answers 7 (matches neither), the trusted provider answers 95095 and decides.",
            True, ("95095", "101", "7", "95095"),
            {"outcome": 1, "flags": 1 | 2 | 4 | 16, "paidA": 9_900, "paidB": 0, "paidMid": 0, "paidTrusted": 99_000, "fee": 2_200, "flatFee": 0, "callerCharged": 111_100},
        ),
        "noMidProvider": job(
            s, acct, 9, "midProvider is the zero address: a job without a middle rung. A answers 95095, B answers 101, the trusted provider answers 95095.",
            False, ("95095", "101", None, "95095"),
            {"outcome": 1, "flags": 1 | 2 | 4, "paidA": 9_900, "paidB": 0, "paidMid": 0, "paidTrusted": 99_000, "fee": 2_200, "flatFee": 0, "callerCharged": 111_100},
        ),
        "agreedWithFlatFee": job(
            s, acct, 10, "A and B both answer 95095 while the contract's flat fee is 2500 units and the caller signed maxFlatFee 2500. "
            "The caller pays both prices, the percentage fees (100 + 123 on top; the same again is withheld from the providers) and the flat fee once; "
            "`fee` is everything the treasury gets (446 + 2500), `flatFee` the flat part.",
            True, ("95095", "95095", None, None),
            {"outcome": 0, "flags": 1 | 2 | 4 | 8, "paidA": 9_900, "paidB": 12_222, "paidMid": 0, "paidTrusted": 0, "fee": 2_946, "flatFee": 2_500, "callerCharged": 25_068},
            flat_fee=2_500, max_flat_fee=2_500,
        ),
    }
    out = {
        "note": "Test vectors for WorkSettlement. Keys are the public anvil development keys 0..5. Every message of four jobs; test/Vectors.t.sol settles each from this file alone, after setting the contract's flat fee to the job's `contractFlatFee`.",
        "chainId": CHAIN_ID,
        "verifyingContract": CONTRACT,
        "domain": {"name": "WorkSettlement", "version": "3"},
        "domainSeparator": hx(s.domain),
        "typeHashes": {
            "JobAuthorization": hx(AUTH_TYPEHASH), "ProviderCommit": hx(COMMIT_TYPEHASH), "ProviderReveal": hx(REVEAL_TYPEHASH),
            "MidAnswer": hx(MID_TYPEHASH), "TrustedAnswer": hx(TRUSTED_TYPEHASH),
        },
        "accounts": acct,
        "feeBps": FEE_BPS,
        "jobNames": list(jobs),
        "jobs": jobs,
    }
    with open(ROOT / "vectors.json", "w") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    print("wrote", ROOT / "vectors.json")


if __name__ == "__main__":
    main()
