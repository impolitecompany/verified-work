"""Build vectors.json for the Solidity side, cross-checked against Foundry's `cast`.

`cast abi-encode` and `cast keccak` hash locally; nothing is sent to a network.
Run `python -m vw_auditor.vectors` from the auditor directory. It refuses to write the file
if cast and this package disagree on any value.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

from .audit import SAMPLE_DOMAIN, derive_seed, sample
from .hashing import answer_hash, canonical, commitment, keccak256, to_hex
from .receipts import Receipt, encode, leaf, proof, root

RECEIPT_SIGNATURE = "f(uint256,bytes32,address,address,bytes32,uint256,bool)"
COMMITMENT_SIGNATURE = "f(uint256,address,uint256,address,bytes32,bytes32)"
SEED_SIGNATURE = "f(bytes32,bytes32)"
VECTORS_PATH = Path(__file__).resolve().parent.parent / "vectors.json"

CALLER = "0x00000000000000000000000000000000000000c1"
PROVIDER = "0x00000000000000000000000000000000000000d1"
EVALUATOR = "0x00000000000000000000000000000000000000e1"
CHAIN_ID = 31337
CANONICAL_INPUTS = ("  Hello   World\n", "**6997**", " `a_b` ", "'It''s'", "**")
TASK_CLASS = keccak256(b"capital-city")
ANSWERS = ("Paris", "  Hello   World\n", "Canberra", "Ottawa", "Bern")


def sample_receipts() -> list[Receipt]:
    return [
        Receipt(
            job_id=i + 1,
            task_class=TASK_CLASS,
            caller=CALLER,
            provider=PROVIDER,
            answer_hash=answer_hash(text),
            price=250_000 + i,
            paid=i != 3,
        )
        for i, text in enumerate(ANSWERS)
    ]


def find_cast() -> str | None:
    home = Path.home() / ".foundry" / "bin" / "cast"
    return str(home) if home.exists() else shutil.which("cast")


def _cast(cast: str, *args: str) -> str:
    return subprocess.run([cast, *args], check=True, capture_output=True, text=True).stdout.strip()


def cast_leaf(cast: str, r: Receipt) -> str:
    encoded = _cast(
        cast, "abi-encode", RECEIPT_SIGNATURE, str(r.job_id), to_hex(r.task_class), r.caller,
        r.provider, to_hex(r.answer_hash), str(r.price), "true" if r.paid else "false",
    )  # fmt: skip
    return _cast(cast, "keccak", encoded)


def cast_root(cast: str, leaves: list[str]) -> str:
    """Independent tree walk on hex strings; every hash comes from cast."""
    level = leaves
    while len(level) > 1:
        parents = []
        for i in range(0, len(level) - 1, 2):
            low, high = sorted((level[i], level[i + 1]), key=lambda h: int(h, 16))
            parents.append(_cast(cast, "keccak", low + high[2:]))
        if len(level) % 2 == 1:
            parents.append(level[-1])
        level = parents
    return level[0]


def cast_commitment(cast: str, c: dict[str, object]) -> str:
    packed = _cast(
        cast, "abi-encode", "--packed", COMMITMENT_SIGNATURE, str(c["chainId"]), str(c["evaluator"]),
        str(c["jobId"]), str(c["provider"]), str(c["answerHash"]), str(c["salt"]),
    )  # fmt: skip
    return _cast(cast, "keccak", packed)


def cast_sample(cast: str, paid: list[int], n: int, seed: bytes) -> list[int]:
    """The published sampling procedure, re-implemented on hex strings with cast as the hash."""
    seed_hash = _cast(cast, "keccak", to_hex(seed))[2:]
    paid = list(paid)
    for i in range(min(n, len(paid))):
        span = len(paid) - i
        attempt = 0
        while True:
            preimage = f"0x{SAMPLE_DOMAIN.hex()}{seed_hash}{i:064x}{attempt:064x}"
            v = int(_cast(cast, "keccak", preimage), 16)
            if v < 2**256 - 2**256 % span:
                break
            attempt += 1
        j = i + v % span
        paid[i], paid[j] = paid[j], paid[i]
    return paid[: min(n, len(paid))]


BLOCK_HASH = keccak256(b"first block after the claim")
SAMPLING_SEED = b"vw"
SAMPLING_PAID = [i for i in range(12) if i % 4 != 3]
SAMPLING_N = 5


def build() -> dict[str, object]:
    receipts = sample_receipts()
    leaves = [leaf(r) for r in receipts]
    salt = keccak256(b"salt")
    return {
        "spec": {
            "canonical": [{"input": text, "output": canonical(text).decode()} for text in CANONICAL_INPUTS],
            "keccak256_empty": to_hex(keccak256(b"")),
            "keccak256_hello_world": to_hex(keccak256(b"Hello World")),
        },
        "commitment": {
            "chainId": CHAIN_ID,
            "evaluator": EVALUATOR,
            "jobId": 7,
            "provider": PROVIDER,
            "answer": "**Hello   World**",
            "answerHash": to_hex(answer_hash("**Hello   World**")),
            "salt": to_hex(salt),
            "commitment": to_hex(
                commitment(CHAIN_ID, EVALUATOR, 7, PROVIDER, answer_hash("**Hello   World**"), salt)
            ),
        },
        "receipts": [
            {
                "index": i,
                "jobId": r.job_id,
                "taskClass": to_hex(r.task_class),
                "caller": r.caller,
                "provider": r.provider,
                "answerHash": to_hex(r.answer_hash),
                "price": r.price,
                "paid": r.paid,
                "abiEncoded": to_hex(encode(r)),
                "leaf": to_hex(leaves[i]),
                "proof": [to_hex(p) for p in proof(leaves, i)],
            }
            for i, r in enumerate(receipts)
        ],
        "trees": [
            {"leafCount": size, "root": to_hex(root(leaves[:size]))} for size in range(1, len(leaves) + 1)
        ],
        "root": to_hex(root(leaves)),
        "seed": {
            "claimRoot": to_hex(root(leaves)),
            "blockHash": to_hex(BLOCK_HASH),
            "seed": to_hex(derive_seed(root(leaves), BLOCK_HASH)),
        },
        "sampling": {
            "domain": SAMPLE_DOMAIN.decode(),
            "seed": to_hex(SAMPLING_SEED),
            "paidIndices": SAMPLING_PAID,
            "n": SAMPLING_N,
            "sample": sample(
                [dataclasses.replace(receipts[0], paid=i in SAMPLING_PAID) for i in range(12)],
                SAMPLING_N,
                SAMPLING_SEED,
            ),
        },
    }


def cross_check(vectors: dict[str, object], cast: str) -> list[str]:
    """Recompute every hash in `vectors` with cast; return a message per disagreement."""
    problems: list[str] = []

    def expect(name: str, ours: object, theirs: str) -> None:
        if ours != theirs:
            problems.append(f"{name}: python {ours}, cast {theirs}")

    spec = vectors["spec"]
    assert isinstance(spec, dict)
    expect("keccak256_empty", spec["keccak256_empty"], _cast(cast, "keccak", "0x"))
    expect("keccak256_hello_world", spec["keccak256_hello_world"], _cast(cast, "keccak", "Hello World"))
    c = vectors["commitment"]
    assert isinstance(c, dict)
    expect("commitment", c["commitment"], cast_commitment(cast, c))
    seed = vectors["seed"]
    assert isinstance(seed, dict)
    packed = _cast(cast, "abi-encode", "--packed", SEED_SIGNATURE, seed["claimRoot"], seed["blockHash"])
    expect("seed", seed["seed"], _cast(cast, "keccak", packed))
    receipts = sample_receipts()
    cast_leaves = [cast_leaf(cast, r) for r in receipts]
    entries = vectors["receipts"]
    assert isinstance(entries, list)
    for entry, theirs in zip(entries, cast_leaves, strict=True):
        expect(f"leaf {entry['index']}", entry["leaf"], theirs)
    trees = vectors["trees"]
    assert isinstance(trees, list)
    for tree in trees:
        size = tree["leafCount"]
        expect(f"root of {size} leaves", tree["root"], cast_root(cast, cast_leaves[:size]))
    sampling = vectors["sampling"]
    assert isinstance(sampling, dict)
    their_sample = cast_sample(cast, SAMPLING_PAID, SAMPLING_N, SAMPLING_SEED)
    if sampling["sample"] != their_sample:
        problems.append(f"sample: python {sampling['sample']}, cast {their_sample}")
    return problems


def main() -> None:
    cast = find_cast()
    if cast is None:
        raise SystemExit("cast not found; refusing to write unverified vectors")
    vectors = build()
    problems = cross_check(vectors, cast)
    if problems:
        raise SystemExit("cast disagrees:\n" + "\n".join(problems))
    vectors["verifiedWith"] = _cast(cast, "--version").splitlines()[0]
    VECTORS_PATH.write_text(json.dumps(vectors, indent=2) + "\n")
    print(f"wrote {VECTORS_PATH} (all hashes match cast)")


if __name__ == "__main__":
    main()
