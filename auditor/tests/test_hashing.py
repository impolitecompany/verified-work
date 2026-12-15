from __future__ import annotations

import hashlib
import sys
import unicodedata

import pytest

from vw_auditor.hashing import answer_hash, canonical, commitment, keccak256, to_hex


def test_spec_canonical_vector() -> None:
    assert canonical("  Hello   World\n") == b"Hello World"


def test_spec_keccak_vectors() -> None:
    assert to_hex(keccak256(b"")) == "0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert (
        to_hex(keccak256(b"Hello World"))
        == "0x592fa743889fc7f92ac2a37bb1f5ba1daf2a5c84741ca0e0061d243a2e6707ba"
    )


def test_keccak_is_not_sha3() -> None:
    assert keccak256(b"") != hashlib.sha3_256(b"").digest()


def test_answer_hash_uses_canonical_form() -> None:
    assert answer_hash("  Hello   World\n") == keccak256(b"Hello World")
    assert answer_hash("Hello\t\r\n World") == answer_hash("Hello World")


def test_canonical_preserves_case_and_normalizes_nfc() -> None:
    assert canonical("hello") != canonical("Hello")
    assert canonical("e\u0301") == "\u00e9".encode()
    assert canonical("a\u00a0\u2003b") == b"a b"
    assert canonical("   ") == b""


def test_commitment_is_packed_168_bytes() -> None:
    evaluator = "0x00000000000000000000000000000000000000e1"
    provider = "0x00000000000000000000000000000000000000d1"
    h, salt = keccak256(b"a"), keccak256(b"s")
    packed = (
        (31337).to_bytes(32, "big")
        + bytes.fromhex(evaluator[2:])
        + (7).to_bytes(32, "big")
        + bytes.fromhex(provider[2:])
        + h
        + salt
    )
    assert len(packed) == 168
    assert commitment(31337, evaluator, 7, provider, h, salt) == keccak256(packed)
    assert commitment(1, evaluator, 7, provider, h, salt) != commitment(2, evaluator, 7, provider, h, salt)
    assert commitment(1, evaluator, 7, provider, h, salt) != commitment(1, provider, 7, provider, h, salt)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("**6997**", "6997"),
        (" `a_b` ", "a_b"),
        ("'It''s'", "It''s"),
        ("**", ""),
        ("* _ ` \" ' 42 ' \" ` _ *", "42"),
        ("__init__", "init"),
        ("a * b", "a * b"),
        ("\t**\n  x  y\u2003**\n", "x y"),
        ("", ""),
    ],
)
def test_spec_v01_wrapper_stripping(answer: str, expected: str) -> None:
    assert canonical(answer) == expected.encode()


def reference_canonical(answer: str) -> bytes:
    """SPEC wording taken literally, one step at a time."""
    text = unicodedata.normalize("NFC", answer)
    out: list[str] = []
    in_run = False
    for ch in text:
        if not ch.isspace():
            out.append(ch)
        elif not in_run:
            out.append(" ")
        in_run = ch.isspace()
    collapsed = "".join(out)
    wrappers = set("*_`\"' ")
    while collapsed and collapsed[0] in wrappers:
        collapsed = collapsed[1:]
    while collapsed and collapsed[-1] in wrappers:
        collapsed = collapsed[:-1]
    return collapsed.encode()


def test_canonical_matches_literal_reference_on_every_whitespace_character() -> None:
    spaces = [chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace()]
    assert len(spaces) >= 25
    for ws in spaces:
        for answer in (f"a{ws}b", f"{ws}*a{ws}{ws} b*{ws}", f"*{ws}a{ws}_", ws):
            assert canonical(answer) == reference_canonical(answer), repr(answer)
    assert canonical("a\ufeffb") == "a\ufeffb".encode()  # U+FEFF is not str.isspace()
