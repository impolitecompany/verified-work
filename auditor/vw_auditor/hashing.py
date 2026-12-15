"""Canonical answers and hashes, SPEC section 1.

keccak256 here is the original Keccak (Ethereum), not NIST SHA3-256.
"""

from __future__ import annotations

import unicodedata

from Crypto.Hash import keccak as _keccak

WRAPPERS = "*_`\"' "  # stripped from both ends: * _ ` " ' and the space


def keccak256(data: bytes) -> bytes:
    """Ethereum keccak256 of `data` (32 bytes)."""
    return _keccak.new(digest_bits=256, data=data).digest()


def canonical(answer: str) -> bytes:
    """SPEC v0.1, in order: NFC; every whitespace run becomes one ASCII space; then the wrapper
    characters are removed from both ends until neither end has one. UTF-8 encoded.

    Whitespace is exactly str.isspace(), which is what str.split() with no argument splits on.
    split/join also drops a leading or trailing run, which the wrapper strip would remove anyway
    because the space is a wrapper. Case and everything inside the answer are preserved.
    """
    text = unicodedata.normalize("NFC", answer)
    return " ".join(text.split()).strip(WRAPPERS).encode("utf-8")


def answer_hash(answer: str) -> bytes:
    """answerHash = keccak256(canonical(answer))."""
    return keccak256(canonical(answer))


def to_hex(data: bytes) -> str:
    return "0x" + data.hex()


def from_hex(text: str) -> bytes:
    return bytes.fromhex(text.removeprefix("0x"))


def address_bytes(address: str) -> bytes:
    """Parse a 0x-prefixed 20-byte hex address (any letter case; checksum is not checked)."""
    raw = from_hex(address)
    if not address.startswith("0x") or len(raw) != 20:
        raise ValueError(f"not a 20-byte 0x address: {address!r}")
    return raw


def uint256_bytes(value: int) -> bytes:
    if not 0 <= value < 2**256:
        raise ValueError(f"not a uint256: {value}")
    return value.to_bytes(32, "big")


def bytes32(value: bytes) -> bytes:
    if len(value) != 32:
        raise ValueError(f"expected 32 bytes, got {len(value)}")
    return value


def commitment(
    chain_id: int, evaluator: str, job_id: int, provider: str, answer_hash_: bytes, salt: bytes
) -> bytes:
    """SPEC v0.1: keccak256(abi.encodePacked(uint256 chainId, address evaluator, uint256 jobId,
    address provider, bytes32 answerHash, bytes32 salt)); the preimage is 168 bytes."""
    packed = (
        uint256_bytes(chain_id)
        + address_bytes(evaluator)
        + uint256_bytes(job_id)
        + address_bytes(provider)
        + bytes32(answer_hash_)
        + bytes32(salt)
    )
    return keccak256(packed)
