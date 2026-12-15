from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from vw_client.canonical import (
    answer_hash,
    canonical,
    commitment,
    commitment_preimage,
    keccak256,
    to_address,
)

VECTORS = json.loads((Path(__file__).resolve().parent.parent / "vectors.json").read_text(encoding="utf-8"))
CAST = Path.home() / ".foundry" / "bin" / "cast"
COMMITMENT_FIELDS = {
    "chainId", "evaluator", "jobId", "provider", "answer", "answerHash", "salt", "packed", "commitment",
}  # fmt: skip


def unhex(value: str) -> bytes:
    return bytes.fromhex(value.removeprefix("0x"))


def test_spec_vectors() -> None:
    assert canonical("  Hello   World\n") == b"Hello World"
    assert canonical("**6997**") == b"6997"
    assert canonical(" `a_b` ") == b"a_b"
    assert canonical("'It''s'") == b"It''s"
    assert canonical("**") == b""
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert keccak256(b"Hello World").hex() == "592fa743889fc7f92ac2a37bb1f5ba1daf2a5c84741ca0e0061d243a2e6707ba"
    assert answer_hash("  **Hello   World**\n") == keccak256(b"Hello World")


def test_canonical_rules() -> None:
    assert canonical("") == b""
    assert canonical(" \t\n ") == b""
    assert canonical("Hello world") != canonical("Hello World")  # case preserved
    assert canonical("a\r\n\tb") == b"a b"
    assert canonical("a\u00a0\u2003b") == b"a b"  # unicode whitespace collapses too
    assert canonical("cafe\u0301") == "caf\u00e9".encode()  # NFC composes
    assert canonical("\u00e9") == canonical("e\u0301")
    assert canonical('_* "x  y" *_') == b"x y"  # wrappers and spaces peel off in any order
    assert canonical("\u00a0**7**\u00a0") == b"7"  # whitespace collapses before wrappers are stripped
    assert canonical("a*b") == b"a*b" and canonical("snake_case") == b"snake_case"  # inside is untouched
    assert canonical("6997.") == b"6997." and canonical("1,000") == b"1,000"  # not wrappers
    assert canonical("(x)") == b"(x)"


def test_whitespace_is_exactly_str_isspace() -> None:
    pattern = re.compile(r"\s")
    for code in range(0x110000):
        char = chr(code)
        assert bool(pattern.fullmatch(char)) == char.isspace(), hex(code)


def test_commitment_layout() -> None:
    evaluator = to_address("0x5FbDB2315678afecb367f032d93F642f64180aa3")
    provider = to_address("0x70997970C51812dc3A010C7d01b50e0d17dc79C8")
    digest, salt = keccak256(b"x"), bytes(range(32))
    packed = commitment_preimage(31337, evaluator, 7, provider, digest, salt)
    assert len(packed) == 32 + 20 + 32 + 20 + 32 + 32
    assert packed[:32] == (31337).to_bytes(32, "big") and packed[32:52] == evaluator
    assert packed[52:84] == (7).to_bytes(32, "big") and packed[84:104] == provider
    assert packed[104:136] == digest and packed[136:] == salt
    assert commitment(31337, evaluator, 7, provider, digest, salt) == keccak256(packed)
    lower = "0x70997970c51812dc3a010c7d01b50e0d17dc79c8"
    assert commitment(31337, evaluator, 7, lower, digest, salt) == keccak256(packed)


def test_commitment_binds_every_field() -> None:
    base = (31337, bytes([1]) * 20, 7, bytes([2]) * 20, keccak256(b"x"), bytes(32))
    variants = [
        (1, *base[1:]),
        (base[0], bytes([3]) * 20, *base[2:]),
        (*base[:2], 8, *base[3:]),
        (*base[:3], bytes([3]) * 20, *base[4:]),
        (*base[:4], keccak256(b"y"), base[5]),
        (*base[:5], bytes([1]) * 32),
    ]
    digests = {commitment(*base)} | {commitment(*v) for v in variants}  # type: ignore[arg-type]
    assert len(digests) == 7


@pytest.mark.parametrize(
    "args",
    [
        (-1, bytes(20), 1, bytes(20), bytes(32), bytes(32)),
        (2**256, bytes(20), 1, bytes(20), bytes(32), bytes(32)),
        (1, bytes(21), 1, bytes(20), bytes(32), bytes(32)),
        (1, bytes(20), -1, bytes(20), bytes(32), bytes(32)),
        (1, bytes(20), 2**256, bytes(20), bytes(32), bytes(32)),
        (1, bytes(20), 1, bytes(19), bytes(32), bytes(32)),
        (1, bytes(20), 1, bytes(20), bytes(31), bytes(32)),
        (1, bytes(20), 1, bytes(20), bytes(32), bytes(33)),
    ],
)
def test_commitment_rejects_bad_widths(args: tuple[int, bytes, int, bytes, bytes, bytes]) -> None:
    with pytest.raises(ValueError):
        commitment(*args)


def test_vectors_file_matches_code() -> None:
    assert VECTORS["spec"] == "v0.1"
    for case in VECTORS["canonical"]:
        assert canonical(case["answer"]) == unhex(case["canonicalHex"])
        assert canonical(case["answer"]).decode("utf-8") == case["canonical"]
    for case in VECTORS["keccak256"]:
        assert keccak256(case["utf8"].encode("utf-8")) == unhex(case["hash"])
    assert len(VECTORS["commitments"]) >= 4
    for case in VECTORS["commitments"]:
        assert set(case) == COMMITMENT_FIELDS
        digest = answer_hash(case["answer"])
        assert digest == unhex(case["answerHash"])
        args = (
            int(case["chainId"]), case["evaluator"], int(case["jobId"]), case["provider"], digest,
            unhex(case["salt"]),
        )  # fmt: skip
        assert commitment_preimage(*args) == unhex(case["packed"])
        assert commitment(*args) == unhex(case["commitment"])


def _cast(*args: str) -> str:
    return subprocess.run([str(CAST), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(not CAST.exists(), reason="cast not installed")
def test_vectors_match_cast() -> None:
    """Local hashing only: cast keccak and cast abi-encode --packed never touch a network."""
    for case in VECTORS["keccak256"]:
        assert _cast("keccak", "0x" + case["utf8"].encode("utf-8").hex()) == case["hash"]
    for case in VECTORS["commitments"]:
        assert _cast("keccak", "0x" + canonical(case["answer"]).hex()) == case["answerHash"]
        packed = _cast(
            "abi-encode", "--packed", "f(uint256,address,uint256,address,bytes32,bytes32)",
            case["chainId"], case["evaluator"], case["jobId"], case["provider"], case["answerHash"], case["salt"],
        )  # fmt: skip
        assert packed == case["packed"]
        assert _cast("keccak", packed) == case["commitment"]
