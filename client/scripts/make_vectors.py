"""Regenerate client/vectors.json. Run: uv run python scripts/make_vectors.py

Values come from vw_client; tests/test_canonical.py cross-checks them against `cast` (local hashing).
"""

from __future__ import annotations

import json
from pathlib import Path

from vw_client.canonical import answer_hash, canonical, commitment, commitment_preimage, keccak256

CANONICAL_CASES = [
    "  Hello   World\n",
    "**6997**",
    " `a_b` ",
    "'It''s'",
    "**",
    "",
    "cafe\u0301\t\u00a0 au  lait ",
    "Hello world",
    '_* "x  y" *_',
    "a*b",
]
KECCAK_CASES = ["", "Hello World"]
ANVIL_0 = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
ANVIL_1 = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
EVALUATOR = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
# (chainId, evaluator, jobId, provider, answer, salt)
COMMITMENT_CASES: list[tuple[int, str, int, str, str, str]] = [
    (31337, EVALUATOR, 1, ANVIL_0, "  Hello   World\n", "0x" + "00" * 31 + "01"),
    (31337, EVALUATOR, 1, ANVIL_1, "**6997**", "0x" + bytes(range(32)).hex()),
    (42161, "0x" + "11" * 20, 42, ANVIL_1, "cafe\u0301\t\u00a0 au  lait ", "0x" + bytes(range(32)).hex()),
    (1, "0x" + "00" * 19 + "01", 0, "0x" + "00" * 20, " `a_b` ", "0x" + "00" * 32),
    (2**256 - 1, "0x" + "ee" * 20, 2**256 - 1, "0x" + "ff" * 20, "95095", "0x" + "a5" * 32),
]


def hex0x(data: bytes) -> str:
    return "0x" + data.hex()


def build() -> dict[str, object]:
    commitments = []
    for chain_id, evaluator, job_id, provider, answer, salt in COMMITMENT_CASES:
        args = (chain_id, evaluator, job_id, provider, answer_hash(answer), bytes.fromhex(salt[2:]))
        commitments.append(
            {
                "chainId": str(chain_id),
                "evaluator": evaluator,
                "jobId": str(job_id),
                "provider": provider,
                "answer": answer,
                "answerHash": hex0x(answer_hash(answer)),
                "salt": salt,
                "packed": hex0x(commitment_preimage(*args)),
                "commitment": hex0x(commitment(*args)),
            }
        )
    return {
        "spec": "v0.1",
        "note": "SPEC section 1 vectors. chainId and jobId are decimal strings. All hashes are keccak256. "
        "packed = abi.encodePacked(uint256 chainId, address evaluator, uint256 jobId, address provider, "
        "bytes32 answerHash, bytes32 salt).",
        "canonical": [
            {"answer": a, "canonical": canonical(a).decode("utf-8"), "canonicalHex": hex0x(canonical(a))}
            for a in CANONICAL_CASES
        ],
        "keccak256": [{"utf8": s, "hash": hex0x(keccak256(s.encode("utf-8")))} for s in KECCAK_CASES],
        "commitments": commitments,
    }


if __name__ == "__main__":
    target = Path(__file__).resolve().parent.parent / "vectors.json"
    target.write_text(json.dumps(build(), indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(f"wrote {target}")
